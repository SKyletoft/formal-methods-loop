#!/usr/bin/env python3
import argparse
import hashlib
import os
import re
import tempfile
from collections import deque

import maki
import prompts
from config import MAX_ATTEMPTS, ROOT, THINKING_LEVELS, TODO
from display import fail, log
from errors import SpecFix, TaskFailure
from gitops import (
    cargo_manifest,
    check_base_branch,
    co_author_trailer,
    commit_if_staged,
    current_branch,
    ensure_worktree,
    ensure_worktree_unchanged,
    git,
    loop_trailer,
    revert_task_worktree,
    run,
    snapshot_worktree,
    spec_changes,
)
from maki import jev, maki_check, maki_execute, maki_plan

TASK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*\[[ xX]\]\s+|[-*]\s+(?!\[[ xX]\]\s*$)|\d+[.)]\s+)(.+?)\s*$"
)
AGDA_NAME_RE = re.compile(r"[^\W\d_][\w'\-]*")
AGDA_BLOCK_KEYWORDS = ("record", "data", "postulate")
AGDA_PASS_THROUGH_KEYWORDS = ("open", "import", "private", "public")


def task_key(task):
    return " ".join(task.split()).casefold()


def task_slug(task):
    key = task_key(task)
    slug = re.sub(r"[^a-z0-9]+", "-", key).strip("-")[:40].strip("-") or "task"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


def parse_task_lines(text):
    tasks = []
    for raw in text.splitlines():
        match = TASK_LINE_RE.match(raw)
        if match:
            task = match.group(1).strip()
            if task:
                tasks.append(task)
    return tasks


def enqueue_tasks(tasks, todo, seen, front=False):
    added = []
    for task in tasks:
        key = task_key(task)
        if not key or key in seen:
            continue
        seen.add(key)
        added.append(task)
    if front:
        todo.extendleft(reversed(added))
    else:
        todo.extend(added)
    return added


def load_todo():
    todo, done = deque(), []
    if TODO.exists():
        for line in TODO.read_text().splitlines():
            match = re.match(r"\s*-\s*\[([ xX])\]\s+(.+?)\s*$", line)
            if not match:
                continue
            (done if match.group(1).lower() == "x" else todo).append(match.group(2).strip())
    return todo, done


def save_todo(todo, done):
    lines = ["# Tasks", ""] + [f"- [ ] {task}" for task in todo] + [f"- [x] {task}" for task in done]
    fd, tmp = tempfile.mkstemp(prefix=f".{TODO.name}.", suffix=".tmp", dir=TODO.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, TODO)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_todo_safe(todo, done):
    try:
        save_todo(todo, done)
    except OSError as error:
        log(f"could not save {TODO.name}: {error}; continuing in memory")
        return
    commit_todo(todo, done)


def commit_todo(todo, done):
    try:
        commit_if_staged(
            (TODO.name,),
            ["--", TODO.name],
            f"todo: {len(todo)} pending, {len(done)} done",
            loop_trailer(),
        )
    except (TaskFailure, OSError) as error:
        log(f"could not commit {TODO.name}: {error}")


def strip_agda_comments(text):
    out = []
    i, depth = 0, 0
    while i < len(text):
        if depth:
            if text.startswith("{-", i):
                depth += 1
                i += 2
            elif text.startswith("-}", i):
                depth -= 1
                i += 2
            else:
                out.append(text[i] if text[i] == "\n" else " ")
                i += 1
        elif text.startswith("{-", i):
            depth = 1
            i += 2
        elif text.startswith("--", i):
            while i < len(text) and text[i] != "\n":
                i += 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def agda_definition_names(text):
    text = strip_agda_comments(text)
    name = AGDA_NAME_RE.pattern
    names = set(re.findall(rf"(?m)^\s*({name})\s*[:=]", text))
    names.update(
        re.findall(
            rf"(?m)^\s*(?:record|data|postulate|field|constructor|instance)\s+({name})",
            text,
        )
    )
    names.update(re.findall(rf"(?m)^\s*({name})\s+[^\s:=]+\s*=", text))
    return names


def agda_items(text):
    items = []
    current = None
    for line in strip_agda_comments(text).splitlines():
        if not line.strip():
            continue
        if line[0] in " \t":
            if current is not None:
                current[2].append(line)
            continue
        parts = line.split()
        token = parts[0]
        if token in AGDA_BLOCK_KEYWORDS:
            name = parts[1] if len(parts) > 1 and AGDA_NAME_RE.fullmatch(parts[1]) else None
            definition = True
        elif token == "module":
            name = parts[1] if len(parts) > 1 and AGDA_NAME_RE.fullmatch(parts[1]) else None
            definition = False
        elif token in AGDA_PASS_THROUGH_KEYWORDS or not AGDA_NAME_RE.fullmatch(token):
            name, definition = None, False
        else:
            name, definition = token, True
        if current is not None and definition and current[1] and current[0] == name:
            current[2].append(line)
            continue
        current = (name, definition, [line])
        items.append(current)
    return items


def changed_agda_files(worktree):
    modified = git("diff", "--name-only", "HEAD", "--", "*.agda", cwd=worktree, check=False)
    untracked = git(
        "ls-files", "--others", "--exclude-standard", "--", "*.agda",
        cwd=worktree, check=False,
    )
    if modified.returncode != 0 or untracked.returncode != 0:
        raise TaskFailure(f"could not inspect agda files in {worktree}")
    paths = set(modified.stdout.splitlines()) | set(untracked.stdout.splitlines())
    return sorted(path for path in paths if path and not path.startswith("spec/"))


def proof_spec_violations(worktree, changed):
    """Collect Agda definitions in *changed* files that prove nothing against the spec.

    A definition passes if it mentions a name defined under spec/, or is
    (transitively) referenced by a definition that does; spec-free helpers
    used by spec proofs are allowed. The parser is approximate: it works on
    comment-stripped top-level items, so mixfix operators, private blocks,
    and definitions nested in module blocks are not checked.
    """
    if not changed:
        return []
    spec_names = set()
    for path in sorted(worktree.glob("spec/**/*.agda")):
        try:
            spec_names |= agda_definition_names(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
    definitions = []
    for path in sorted(worktree.rglob("*.agda")):
        rel = path.relative_to(worktree).as_posix()
        if rel.startswith("spec/"):
            continue
        try:
            items = agda_items(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
        definitions.extend((rel, item) for item in items if item[1] and item[0])
    covered = set()
    for index, (_, item) in enumerate(definitions):
        text = "\n".join(item[2])
        if any(
            re.search(rf"(?<![\w'\-]){re.escape(name)}(?![\w'\-])", text)
            for name in spec_names
        ):
            covered.add(index)
    while True:
        progressed = False
        for index in sorted(covered):
            text = "\n".join(definitions[index][1][2])
            for other, (_, oitem) in enumerate(definitions):
                if other in covered or not oitem[0]:
                    continue
                if re.search(rf"(?<![\w'\-]){re.escape(oitem[0])}(?![\w'\-])", text):
                    covered.add(other)
                    progressed = True
        if not progressed:
            break
    return sorted(
        f"{rel}: '{item[0]}' does not prove anything against the spec"
        for index, (rel, item) in enumerate(definitions)
        if rel in set(changed) and index not in covered
    )


def plan_task(task, worktree):
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        prompt = prompts.PLAN.format(task=task)
        if previous:
            prompt += prompts.PLAN_REVISE.format(previous=previous)
        candidate = maki_plan(prompt, cwd=worktree)
        ok = jev(
            prompts.PLAN_ACCEPT_STATE.format(plan=candidate, task=task),
            ["yes", "no"],
        )
        if ok == "yes":
            return candidate
        previous = candidate
        log(f"plan rejected ({attempt}/{MAX_ATTEMPTS})")
    raise TaskFailure(f"no plan accepted for task: {task}")


def triage_task(task):
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        prompt = prompts.TRIAGE.format(task=task)
        if previous:
            prompt += prompts.TRIAGE_REVISE.format(previous=previous)
        answer = maki_plan(prompt).strip()
        if re.fullmatch(r"yes[.!]?", answer, re.IGNORECASE):
            return None
        children = parse_task_lines(answer)
        if children:
            return children
        previous = answer
        log(f"triage returned no usable subtasks ({attempt}/{MAX_ATTEMPTS}) for: {task}")
    return []


def execute_and_review(
    task, plan, worktree, label, execute_prompt, review_prompt, accept_question, check_proofs=False
):
    feedback = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        log(f"{label}: attempt {attempt}/{MAX_ATTEMPTS}")
        output = maki_execute(execute_prompt + feedback, worktree)
        if output.upper().startswith("SPEC_FIX"):
            raise SpecFix(output)
        if check_proofs:
            violations = proof_spec_violations(worktree, changed_agda_files(worktree))
            if violations:
                feedback = prompts.PROOF_CHECK_FAILED.format(
                    violations="\n".join(f"- {violation}" for violation in violations)
                )
                log(f"{label}: rejected by proof check")
                continue
        before = snapshot_worktree(worktree)
        review = maki_check(review_prompt + feedback, worktree)
        ensure_worktree_unchanged(worktree, before, label)
        verdict = jev(
            prompts.REVIEW_STATE.format(
                task=task, plan=plan, review=review, accept_question=accept_question
            ),
            ["accept", "reject"],
        )
        if verdict == "accept":
            return
        feedback = prompts.REVIEW_FEEDBACK.format(review=review)
        log(f"{label}: rejected")
    raise TaskFailure(f"{label} not accepted for task: {task}")


def idle_tasks():
    benchmark = maki_check(prompts.IDLE_BENCHMARK)
    spec = maki_plan(
        prompts.IDLE_SPEC.format(
            root_spec_twitter=ROOT / "spec" / "Twitter.agda",
            root_spec_interface=ROOT / "spec" / "Interface.agda",
        )
    )
    return parse_task_lines(benchmark) + parse_task_lines(spec)


def finalize(task, worktree, branch, base_branch, todo, done):
    check_base_branch(base_branch)
    changed = spec_changes(worktree, base_branch)
    if changed:
        raise TaskFailure("spec files must not be modified: " + ", ".join(changed))
    manifest = cargo_manifest(worktree)
    if manifest is None:
        raise TaskFailure(f"no Cargo.toml found in {worktree}")
    result = run(
        [
            "nix", "develop", "--command", "cargo", "fmt",
            "--manifest-path", str(manifest.relative_to(worktree)),
        ],
        cwd=worktree,
        check=False,
    )
    if result.returncode != 0:
        raise TaskFailure(f"cargo fmt failed:\n{result.stderr or result.stdout}")
    commit_if_staged((), ["-A"], f"task: {task}", co_author_trailer(), cwd=worktree)
    check_base_branch(base_branch)
    merged = git("merge", "--ff-only", branch, cwd=ROOT, check=False)
    if merged.returncode != 0:
        raise TaskFailure(
            f"could not fast-forward {base_branch} to {branch}:\n"
            f"{merged.stderr or merged.stdout}"
        )
    done.append(task)
    save_todo_safe(todo, done)
    removed = git("worktree", "remove", "--force", str(worktree), check=False)
    if removed.returncode != 0:
        log(f"could not remove worktree {worktree}:\n{removed.stderr or removed.stdout}")
    deleted = git("branch", "-d", branch, check=False)
    if deleted.returncode != 0:
        log(f"could not delete branch {branch}:\n{deleted.stderr or deleted.stdout}")


def thinking_level(value):
    if value in THINKING_LEVELS or (value.isdigit() and int(value) > 0):
        return value
    raise argparse.ArgumentTypeError(
        "expected one of " + ", ".join(THINKING_LEVELS) + " or a positive token budget"
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Run the formal-methods task loop with maki.")
    parser.add_argument(
        "--model",
        help="model spec passed to maki as provider/model-id (defaults to maki's last model)",
    )
    parser.add_argument(
        "--thinking",
        type=thinking_level,
        metavar="LEVEL",
        help="thinking level for maki: " + ", ".join(THINKING_LEVELS) + ", or a token budget",
    )
    return parser.parse_args(argv)


def run_task(task, base_branch, todo, seen, done):
    children = triage_task(task)
    if children is not None:
        added = enqueue_tasks(children, todo, seen, front=True)
        if not added:
            log(f"triage returned no usable subtasks for: {task}; moving to back of queue")
            todo.append(task)
            save_todo_safe(todo, done)
            return False
        save_todo_safe(todo, done)
        log(f"split into {len(added)} subtasks")
        return False
    worktree, branch = ensure_worktree(task, base_branch)
    plan = plan_task(task, worktree)
    execute_and_review(
        task,
        plan,
        worktree,
        "tests/proofs",
        prompts.TESTS_EXECUTE.format(task=task, plan=plan, spec=prompts.SPEC_RULE),
        prompts.TESTS_REVIEW.format(task=task, plan=plan, spec=prompts.SPEC_RULE),
        prompts.TESTS_ACCEPT,
        check_proofs=True,
    )
    execute_and_review(
        task,
        plan,
        worktree,
        "implementation",
        prompts.IMPL_EXECUTE.format(task=task, plan=plan, spec=prompts.SPEC_RULE),
        prompts.IMPL_REVIEW.format(task=task, plan=plan),
        prompts.IMPL_ACCEPT,
    )
    finalize(task, worktree, branch, base_branch, todo, done)
    return True


def run_loop():
    base_branch = current_branch()
    todo, done = load_todo()
    save_todo_safe(todo, done)
    seen = {task_key(task) for task in todo} | {task_key(task) for task in done}
    while True:
        if not todo:
            log("idle: looking for tasks")
            while True:
                try:
                    found = idle_tasks()
                    break
                except TaskFailure as error:
                    log(f"idle task scan failed, retrying: {error}")
            added = enqueue_tasks(found, todo, seen)
            if not added:
                log("no tasks remaining")
                return
            save_todo_safe(todo, done)
            for task in added:
                log(f"queued: {task}")
            continue
        task = todo.popleft()
        log(f"task: {task}")
        check_base_branch(base_branch)
        try:
            completed = run_task(task, base_branch, todo, seen, done)
        except TaskFailure as error:
            log(f"task failed: {error}")
            log("reverting worktree and requeueing task")
            revert_task_worktree(task, base_branch)
            todo.append(task)
            save_todo_safe(todo, done)
            continue
        if completed:
            log(f"completed: {task}")


def main(options=None):
    if options is None:
        options = parse_args()
    try:
        with maki.Maki(options.model, options.thinking) as runtime:
            maki.MAKI = runtime
            run_loop()
    except OSError as error:
        fail(f"could not initialize or run the loop: {error}")


if __name__ == "__main__":
    main(parse_args())
