import re
import sys
import threading

import prompts
from agda import changed_agda_files, proof_spec_violations
from checks import static_check_violations
from config import MAX_ATTEMPTS, ROOT
from display import log, record_pass, record_reject, reset_session_stats
from errors import SpecFix, TaskFailure, TaskRejected
from gitops import (
    cargo_manifest,
    check_base_branch,
    co_author_trailer,
    commit_if_staged,
    current_branch,
    ensure_commit_trailers,
    ensure_worktree,
    ensure_worktree_unchanged,
    git,
    revert_task_worktree,
    run,
    snapshot_worktree,
    spec_changes,
)
from maki import maki_check, maki_execute, maki_plan
from tasks import (
    enqueue_tasks,
    load_todo,
    mark_for_split,
    needs_split,
    parse_task_lines,
    save_todo_safe,
    task_key,
)

_STOP_REQUESTED = False


def reset_stop():
    global _STOP_REQUESTED
    _STOP_REQUESTED = False


def request_stop():
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def stop_requested():
    return _STOP_REQUESTED


def start_stdin_watcher(stream=None):
    stream = stream or sys.stdin
    try:
        if not stream.isatty():
            return None
    except (AttributeError, OSError):
        return None

    def watch():
        while not stop_requested():
            try:
                char = stream.read(1)
            except (OSError, ValueError):
                return
            if char in ("", b""):
                request_stop()
                return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


def ask_decision(prompt, ask, cwd, accept, reject):
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        question = prompt
        if previous:
            question += prompts.DECISION_REVISE.format(
                previous=previous, accept=accept, reject=reject
            )
        answer = ask(question, cwd).strip()
        if re.fullmatch(rf"{re.escape(accept)}[.!]?", answer, re.IGNORECASE):
            return accept
        if re.fullmatch(rf"{re.escape(reject)}[.!]?", answer, re.IGNORECASE):
            return reject
        previous = answer
        log(f"decision response unclear ({attempt}/{MAX_ATTEMPTS})")
    return None


def plan_task(task, worktree):
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        prompt = prompts.PLAN.format(task=task)
        if previous:
            prompt += prompts.PLAN_REVISE.format(previous=previous)
        candidate = maki_plan(prompt, cwd=worktree)
        ok = ask_decision(
            prompts.PLAN_ACCEPT_STATE.format(plan=candidate, task=task),
            maki_plan,
            worktree,
            "yes",
            "no",
        )
        if ok == "yes":
            record_pass()
            return candidate
        record_reject()
        previous = candidate
        log(f"plan rejected ({attempt}/{MAX_ATTEMPTS})")
    raise TaskRejected(f"no plan accepted for task: {task}")


def triage_task(task):
    split_required = needs_split(task)
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if split_required:
            prompt = prompts.TRIAGE_SPLIT.format(task=task)
        else:
            prompt = prompts.TRIAGE.format(task=task)
        if previous:
            if split_required:
                prompt += prompts.TRIAGE_SPLIT_REVISE.format(previous=previous)
            else:
                prompt += prompts.TRIAGE_REVISE.format(previous=previous)
        answer = maki_plan(prompt).strip()
        if not split_required and re.fullmatch(r"yes[.!]?", answer, re.IGNORECASE):
            return None
        children = parse_task_lines(answer)
        if children:
            return children
        previous = answer
        log(f"triage returned no usable subtasks ({attempt}/{MAX_ATTEMPTS}) for: {task}")
    return []


def execute_and_review(
    task,
    plan,
    worktree,
    label,
    execute_prompt,
    review_prompt,
    accept_question,
    check_proofs=False,
    expect_failing_tests=False,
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
                record_reject()
                feedback = prompts.PROOF_CHECK_FAILED.format(
                    violations="\n".join(f"- {violation}" for violation in violations)
                )
                log(f"{label}: rejected by proof check")
                continue
        violations = static_check_violations(worktree, expect_failing_tests)
        if violations:
            record_reject()
            feedback = prompts.STATIC_CHECK_FAILED.format(
                violations="\n".join(f"- {violation}" for violation in violations)
            )
            log(f"{label}: rejected by static checks")
            continue
        before = snapshot_worktree(worktree)
        review = maki_check(review_prompt + feedback, worktree)
        verdict = ask_decision(
            prompts.REVIEW_STATE.format(
                task=task, plan=plan, review=review, accept_question=accept_question
            ),
            maki_check,
            worktree,
            "accept",
            "reject",
        )
        ensure_worktree_unchanged(worktree, before, label)
        if verdict == "accept":
            record_pass()
            return
        record_reject()
        feedback = prompts.REVIEW_FEEDBACK.format(review=review)
        log(f"{label}: rejected")
    raise TaskRejected(f"{label} not accepted for task: {task}")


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
    trailer = co_author_trailer()
    commit_if_staged((), ["-A"], f"task: {task}", trailer, cwd=worktree)
    ensure_commit_trailers(worktree, base_branch, trailer)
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
        expect_failing_tests=True,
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


def run_loop(watch_input=False):
    reset_session_stats()
    reset_stop()
    if watch_input:
        start_stdin_watcher()
    base_branch = current_branch()
    todo, done = load_todo()
    save_todo_safe(todo, done)
    seen = {task_key(task) for task in todo} | {task_key(task) for task in done}
    while True:
        if not todo:
            if stop_requested():
                log("exit requested; stopping")
                return
            log("idle: looking for tasks")
            while True:
                try:
                    found = idle_tasks()
                    break
                except TaskFailure as error:
                    log(f"idle task scan failed, retrying: {error}")
                    if stop_requested():
                        log("exit requested; stopping")
                        return
            if stop_requested():
                log("exit requested; stopping")
                return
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
            rejected = isinstance(error, TaskRejected)
            if rejected:
                log("reverting worktree and splitting task into smaller tasks")
            else:
                log("reverting worktree and requeueing task")
            revert_task_worktree(task, base_branch)
            if rejected:
                try:
                    children = triage_task(mark_for_split(task))
                except TaskFailure as split_error:
                    log(f"could not split task: {split_error}")
                    children = []
                added = enqueue_tasks(children, todo, seen, front=True)
                if added:
                    log(f"split into {len(added)} subtasks")
                else:
                    log(f"could not split task; moving to back of queue: {task}")
                    todo.append(mark_for_split(task))
            else:
                todo.append(task)
            save_todo_safe(todo, done)
            if rejected and stop_requested():
                log("exit requested; stopping after rejection")
                return
            continue
        if completed:
            log(f"completed: {task}")
            if stop_requested():
                log("exit requested; stopping after completed task")
                return