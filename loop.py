#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from collections import deque
from pathlib import Path

ROOT = Path.cwd().resolve()
TODO = ROOT / "todo.md"
WORKTREES = ROOT / ".worktrees"
ALL_TOOLS = "index webfetch websearch bash batch grep glob skill question todo_write read write edit multiedit edit_lines memory task_stop task_message task code_execution view_image list".split()
PROFILES = {
    "plan": {"index", "read", "grep", "glob", "list"},
    "exec": {"index", "read", "write", "edit", "multiedit", "edit_lines", "bash", "grep", "glob", "list"},
    "check": {"index", "read", "bash", "grep", "glob", "list"},
}
SPEC = "The spec is the source of truth; read only spec/Twitter.agda and spec/Interface.agda under spec/, and never modify spec files."
MAX_ATTEMPTS = 3
THINKING_LEVELS = ("off", "adaptive", "minimal", "low", "medium", "high", "xhigh", "max")
TASK_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*\[[ xX]\]\s+|[-*]\s+(?!\[[ xX]\]\s*$)|\d+[.)]\s+)(.+?)\s*$"
)
AGDA_NAME_RE = re.compile(r"[^\W\d_][\w'\-]*")
AGDA_BLOCK_KEYWORDS = ("record", "data", "postulate")
AGDA_PASS_THROUGH_KEYWORDS = ("open", "import", "private", "public")
ANSI_STYLES = {"bold": "1", "dim": "2", "italic": "3", "bold_underline": "1;4"}
MARKDOWN_FENCE_RE = re.compile(r"^\s{0,3}(```+|~~~+)")
MARKDOWN_RULE_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
MARKDOWN_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
MARKDOWN_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
MARKDOWN_CODE_SPAN_RE = re.compile(r"(`[^`]+`)")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
MARKDOWN_BOLD_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*|__(?!\s)(.+?)(?<!\s)__")
MARKDOWN_ITALIC_RE = re.compile(
    r"(?<!\*)\*(?!\s)((?:[^*]|\*(?!\*))+?)(?<!\s)\*(?!\*)"
    r"|(?<![A-Za-z0-9_])_(?!\s)((?:[^_]|_(?![A-Za-z0-9_]))+?)(?<!\s)_(?![A-Za-z0-9_])"
)


class TaskFailure(Exception):
    pass


class SpecFix(TaskFailure):
    pass


def log(message):
    print(f"[loop] {message}", flush=True)


def fail(message, code=1):
    print(f"error: {message}", file=sys.stderr, flush=True)
    sys.exit(code)


def format_command(cmd):
    parts = []
    for part in cmd:
        text = str(part)
        if re.fullmatch(r"[\w@%+=:,./-]+", text):
            parts.append(text)
        else:
            escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            parts.append(f'"{escaped}"')
    return " ".join(parts)


def command_line(cmd):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"{timestamp} $ {format_command(cmd)}"


def ansi(text, style, color):
    if not color:
        return text
    return f"\x1b[{ANSI_STYLES[style]}m{text}\x1b[0m"


def render_inline(text, color):
    parts = []
    for index, part in enumerate(MARKDOWN_CODE_SPAN_RE.split(text)):
        if index % 2:
            parts.append(ansi(part, "dim", color))
            continue
        part = MARKDOWN_LINK_RE.sub(r"\1", part)
        part = MARKDOWN_BOLD_RE.sub(
            lambda m: ansi(m.group(1) or m.group(2), "bold", color) if color else m.group(0),
            part,
        )
        part = MARKDOWN_ITALIC_RE.sub(
            lambda m: ansi(m.group(1) or m.group(2), "italic", color) if color else m.group(0),
            part,
        )
        parts.append(part)
    return "".join(parts)


def render_markdown(text, color=False):
    lines = []
    fenced = False
    width = min(shutil.get_terminal_size((80, 24)).columns, 80)
    for line in text.splitlines():
        if MARKDOWN_FENCE_RE.match(line):
            fenced = not fenced
            lines.append(ansi(line, "dim", color))
        elif fenced:
            lines.append(ansi(line, "dim", color))
        elif MARKDOWN_RULE_RE.match(line):
            lines.append(ansi("─" * width, "dim", color))
        elif (match := MARKDOWN_HEADING_RE.match(line)):
            style = "bold_underline" if len(match.group(1)) <= 2 else "bold"
            lines.append(ansi(render_inline(match.group(2), color), style, color))
        elif (match := MARKDOWN_QUOTE_RE.match(line)):
            lines.append(ansi("│ ", "dim", color) + render_inline(match.group(1), color))
        elif (match := MARKDOWN_LIST_RE.match(line)):
            lines.append(match.group(1) + match.group(2) + " " + render_inline(match.group(3), color))
        else:
            lines.append(render_inline(line, color))
    return lines


def log_prompt(profile, prompt):
    log(f"{profile} prompt:")
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    for line in render_markdown(prompt, color):
        print(line, flush=True)
    print(flush=True)


def run(cmd, cwd=ROOT, check=True, env=None, log_cmd=True):
    if log_cmd:
        log(command_line(cmd))
    result = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    for output in (result.stdout, result.stderr):
        if output:
            print(output, end="", flush=True)
            if not output.endswith("\n"):
                print(flush=True)
    if check and result.returncode != 0:
        raise TaskFailure(f"{' '.join(cmd)} failed in {cwd}:\n{result.stderr or result.stdout}")
    return result


def git(*args, cwd=ROOT, check=True):
    return run(["git", *args], cwd=cwd, check=check)


def maki_state_dir():
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state"
    candidate = base / "maki"
    if candidate.exists():
        return candidate
    legacy = Path.home() / ".maki"
    if legacy.exists():
        return legacy
    return candidate


def read_maki_api_key(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        fail(f"maki OpenRouter credentials not found at {path}; run `maki auth login openrouter`")
    except (OSError, json.JSONDecodeError) as error:
        fail(f"could not read maki OpenRouter credentials at {path}: {error}")
    key = data.get("api_key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key:
        fail(f"maki OpenRouter credentials at {path} have no api_key")
    return key


class Maki:
    def __init__(self, model=None, thinking=None):
        self.model = model
        self.thinking = thinking
        self.api_key = None
        self.env = None
        self._tmp = None

    def __enter__(self):
        source = maki_state_dir()
        auth = source / "auth" / "openrouter.json"
        self.api_key = read_maki_api_key(auth)
        if not self.model:
            model_file = source / "model"
            if model_file.is_file():
                self.model = model_file.read_text(encoding="utf-8").strip() or None
        self._tmp = tempfile.TemporaryDirectory(prefix="fmloop-maki-")
        state_root = Path(self._tmp.name) / "state"
        state_dir = state_root / "maki"
        auth_dir = state_dir / "auth"
        auth_dir.mkdir(parents=True, mode=0o700)
        shutil.copyfile(auth, auth_dir / "openrouter.json")
        os.chmod(auth_dir / "openrouter.json", 0o600)
        if self.thinking is not None:
            (state_dir / "thinking").write_text(self.thinking, encoding="utf-8")
        else:
            source_thinking = source / "thinking"
            if source_thinking.is_file():
                self.thinking = source_thinking.read_text(encoding="utf-8").strip() or None
                shutil.copyfile(source_thinking, state_dir / "thinking")
        self.env = os.environ.copy()
        self.env["XDG_STATE_HOME"] = str(state_root)
        self.env.pop("OPENROUTER_API_KEY", None)
        log(f"maki: model={self.model or 'default'}, thinking={self.thinking or 'default'}")
        return self

    def __exit__(self, *args):
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


MAKI = None


def call_maki(prompt, profile, cwd=ROOT):
    if MAKI is None:
        fail("maki runtime is not initialized")
    allowed = PROFILES[profile]
    cmd = [
        "maki", "--print", "--trust", "--no-plugins", "--exit-on-done",
        "--session-id", str(uuid.uuid4()),
        "--allowed-tools", ",".join(t for t in ALL_TOOLS if t in allowed),
        "--disallowed-tools", ",".join(t for t in ALL_TOOLS if t not in allowed),
    ]
    if MAKI.model:
        cmd.extend(["--model", MAKI.model])
    cmd.extend(["--", prompt])
    log(command_line(cmd[:-1] + ["--", f"<{profile} prompt>"]))
    log_prompt(profile, prompt)
    result = run(cmd, cwd=cwd, env=MAKI.env, log_cmd=False)
    return result.stdout.strip()


def maki_plan(prompt, cwd=ROOT):
    return call_maki(prompt, "plan", cwd)


def maki_execute(prompt, cwd=ROOT):
    return call_maki(prompt, "exec", cwd)


def maki_check(prompt, cwd=ROOT):
    return call_maki(prompt, "check", cwd)


def jev(question, alternatives):
    if MAKI is None:
        fail("maki runtime is not initialized")
    key = MAKI.api_key
    payload = {
        "model": os.environ.get("JEV_MODEL", "typesafe/jev-1.14"),
        "state": question,
        "questions": {
            "decision": {
                "type": "choice",
                "instructions": "Which option best answers the question in the state?",
                "criteria": {choice: choice for choice in alternatives},
            }
        },
    }
    request = urllib.request.Request(
        os.environ.get("JEV_URL", "https://openrouter.ai/api/v1/decisions"),
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        raise TaskFailure(f"jev request failed ({error.code}): {error.read().decode(errors='replace')}")
    except Exception as error:
        raise TaskFailure(f"jev request failed: {error}")
    answers = data.get("answers") if isinstance(data, dict) else None
    answer = answers.get("decision") if isinstance(answers, dict) else None
    if not isinstance(answer, dict):
        raise TaskFailure(f"jev returned no valid decision: {data}")
    choice = answer.get("choice")
    if answer.get("type") != "choice" or choice not in alternatives:
        raise TaskFailure(f"jev returned no valid decision: {data}")
    log(f"jev: {choice}")
    return choice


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
        git("add", "--", TODO.name)
        staged = git("diff", "--cached", "--quiet", "--", TODO.name, check=False)
        if staged.returncode == 1:
            git(
                "commit",
                "-m",
                f"todo: {len(todo)} pending, {len(done)} done",
                "--trailer",
                loop_trailer(),
                "--",
                TODO.name,
            )
        elif staged.returncode != 0:
            log(f"git diff failed:\n{staged.stderr}")
    except (TaskFailure, OSError) as error:
        log(f"could not commit {TODO.name}: {error}")


def current_branch(cwd=ROOT):
    result = git("branch", "--show-current", cwd=cwd, check=False)
    if result.returncode != 0:
        fail(f"could not determine current branch:\n{result.stderr or result.stdout}")
    branch = result.stdout.strip()
    if not branch:
        fail("repository is in detached HEAD state")
    return branch


def ensure_clean_root():
    result = git("status", "--porcelain=v1", "--untracked-files=no", check=False)
    if result.returncode != 0:
        fail(f"could not inspect working tree:\n{result.stderr or result.stdout}")
    dirty = []
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip().strip('"')
        if path == TODO.name:
            continue
        dirty.append(line)
    if dirty:
        fail("main working tree has uncommitted changes:\n" + "\n".join(dirty))


def check_base_branch(branch):
    actual = current_branch()
    if actual != branch:
        fail(f"expected branch {branch}, but {ROOT} is on {actual}")
    ensure_clean_root()


def ensure_worktree(task, base_branch):
    slug = task_slug(task)
    worktree, branch = WORKTREES / slug, f"task/{slug}"
    if worktree.exists():
        current = git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree, check=False)
        if current.returncode != 0 or current.stdout.strip() != branch:
            raise TaskFailure(f"worktree {worktree} exists but is not checked out on {branch}")
        log(f"reusing worktree {worktree}")
        return worktree, branch
    WORKTREES.mkdir(parents=True, exist_ok=True)
    branch_exists = git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False
    ).returncode == 0
    if branch_exists:
        result = git("worktree", "add", str(worktree), branch, check=False)
    else:
        result = git(
            "worktree", "add", "-b", branch, str(worktree), base_branch, check=False
        )
    if result.returncode != 0:
        raise TaskFailure(f"could not create worktree {worktree}:\n{result.stderr or result.stdout}")
    return worktree, branch


def revert_task_worktree(task, base_branch):
    slug = task_slug(task)
    worktree = WORKTREES / slug
    branch = f"task/{slug}"
    if worktree.exists():
        removed = git("worktree", "remove", "--force", str(worktree), check=False)
        if removed.returncode != 0:
            log(f"could not remove worktree {worktree}; resetting it in place")
            git("reset", "--hard", base_branch, cwd=worktree, check=False)
            git("clean", "-fd", cwd=worktree, check=False)
    branch_exists = git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False
    ).returncode == 0
    if branch_exists:
        deleted = git("branch", "-D", branch, check=False)
        if deleted.returncode != 0:
            log(f"could not delete branch {branch}: {deleted.stderr or deleted.stdout}")


def spec_changes(worktree, base_branch):
    tracked = git(
        "diff", "--name-only", base_branch, "--", "spec", cwd=worktree, check=False
    )
    untracked = git(
        "ls-files", "--others", "--exclude-standard", "--", "spec",
        cwd=worktree, check=False,
    )
    if tracked.returncode != 0 or untracked.returncode != 0:
        raise TaskFailure(f"could not inspect spec files in {worktree}")
    return [path for path in tracked.stdout.splitlines() + untracked.stdout.splitlines() if path]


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


def snapshot_worktree(worktree, only_paths=None):
    tracked = git("diff", "--binary", "HEAD", cwd=worktree, check=False)
    if tracked.returncode != 0:
        raise TaskFailure(f"could not inspect {worktree}:\n{tracked.stderr or tracked.stdout}")
    if only_paths is None:
        listed = git(
            "ls-files", "--others", "--exclude-standard", "-z",
            cwd=worktree, check=False,
        )
        if listed.returncode != 0:
            raise TaskFailure(f"could not list untracked files in {worktree}:\n{listed.stderr or listed.stdout}")
        paths = [path for path in listed.stdout.split("\0") if path]
    else:
        paths = sorted(only_paths)
    hashes = {}
    for rel in paths:
        path = worktree / rel
        try:
            if path.is_symlink():
                hashes[rel] = "link:" + os.readlink(path)
            elif path.is_file():
                hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                hashes[rel] = None
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
    return tracked.stdout, hashes


def ensure_worktree_unchanged(worktree, before, label):
    tracked, hashes = snapshot_worktree(worktree, only_paths=before[1].keys())
    if tracked != before[0] or hashes != before[1]:
        raise TaskFailure(f"{label} review modified files in {worktree}; reviews must be read-only")


def plan_task(task, worktree):
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        prompt = f"Write a plan for how to implement the following task:\n{task}"
        if previous:
            prompt += (
                "\n\nThe previous plan was rejected because it did not cover every "
                "question needed to implement the task. Write a revised plan.\n\n"
                f"Previous plan:\n{previous}"
            )
        candidate = maki_plan(prompt, cwd=worktree)
        ok = jev(
            f"{candidate}\n\nDoes this plan answer every question needed to implement "
            f"the following task?\n\n{task}",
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
        prompt = (
            f"Task: {task}\nIs this task reasonable in size? Reply only 'yes' or divide it into "
            "smaller subtasks, one per line, formatted as '- [ ] <title>'."
        )
        if previous:
            prompt += (
                "\n\nYour previous response was not usable. Reply only with 'yes' or "
                f"'- [ ] <title>' lines.\n\nPrevious response:\n{previous}"
            )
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
                feedback = (
                    "\nProof check failed: every proof must prove something against the spec; "
                    "definitions that mention nothing from the spec are only allowed as helpers "
                    "used by such proofs. Fix or remove:\n"
                    + "\n".join(f"- {violation}" for violation in violations)
                )
                log(f"{label}: rejected by proof check")
                continue
        before = snapshot_worktree(worktree)
        review = maki_check(review_prompt + feedback, worktree)
        ensure_worktree_unchanged(worktree, before, label)
        verdict = jev(
            f"Task:\n{task}\n\nPlan:\n{plan}\n\nReview:\n{review}\n\n{accept_question}",
            ["accept", "reject"],
        )
        if verdict == "accept":
            return
        feedback = f"\nPrevious review feedback:\n{review}"
        log(f"{label}: rejected")
    raise TaskFailure(f"{label} not accepted for task: {task}")


def idle_tasks():
    benchmark = maki_check(
        "Run benchmarks/performance analysis in the repo using the Nix devShell. Do not modify files. "
        "Do not repeat tasks already in todo.md. Reply only with new pending tasks as '- [ ] <title>' "
        "lines for performance issues, or nothing."
    )
    spec = maki_plan(
        f"Review {ROOT / 'spec' / 'Twitter.agda'} and {ROOT / 'spec' / 'Interface.agda'} against the repo "
        f"and todo.md. Do not modify files. Ignore tasks already marked done. Reply only with new pending "
        f"tasks as '- [ ] <title>' lines for unhandled spec changes or requirements; if there are no "
        f"pending tasks, break the spec into an initial task list."
    )
    return parse_task_lines(benchmark) + parse_task_lines(spec)


def cargo_manifest(worktree):
    for candidate in (worktree / "Cargo.toml", worktree / "backend" / "Cargo.toml"):
        if candidate.is_file():
            return candidate
    candidates = sorted(
        path for path in worktree.glob("*/Cargo.toml")
        if path.is_file() and path.parent.name not in {"target", ".git", "result", ".maki"}
    )
    return candidates[0] if candidates else None


def co_author_trailer():
    model = MAKI.model if MAKI is not None else None
    name = model.rsplit("/", 1)[-1] if model else "default"
    email = f"maki@{name}"
    return f"Co-authored-by: {email} <{email}>"


def loop_trailer():
    return "Co-authored-by: formal-methods-loop <formal-methods-loop>"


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
    git("add", "-A", cwd=worktree)
    staged = git("diff", "--cached", "--quiet", cwd=worktree, check=False)
    if staged.returncode == 1:
        git("commit", "-m", f"task: {task}", "--trailer", co_author_trailer(), cwd=worktree)
    elif staged.returncode != 0:
        raise TaskFailure(f"git diff failed:\n{staged.stderr}")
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
        (
            f"Task: {task}\nPlan:\n{plan}\n\nWrite basic unit tests and mostly QuickCheck property "
            f"tests, plus matching Agda proofs in backend/ImplProofs.agda. Every property must have a "
            f"proof there, and proofs and property tests must check the same thing; remove any proof "
            f"unrelated to the spec: every proof must state something about the spec, and definitions "
            f"that mention nothing from the spec are only allowed as helpers used by such proofs. Do "
            f"not implement production code. Use the Nix devShell for commands. "
            f"{SPEC} If a required property cannot be proved, start your reply with SPEC_FIX and explain "
            f"the problem and the spec fix needed. Reply done when complete."
        ),
        (
            f"Task: {task}\nPlan:\n{plan}\n\nReview the tests and proofs in the worktree. Reject if they "
            f"do not align with the task goal or spec, if proofs and property tests do not check the same "
            f"thing, if any proof is unrelated or useless, or if a required property is unproved. Do not "
            f"modify files. Run checks with the Nix devShell as needed. {SPEC}"
        ),
        "Should these tests and proofs be accepted?",
        check_proofs=True,
    )
    execute_and_review(
        task,
        plan,
        worktree,
        "implementation",
        (
            f"Task: {task}\nPlan:\n{plan}\n\nImplement this task in Rust following the spec and plan: "
            f"diesel, rocket, sqlite; cache in memory is allowed but store everything in the DB before "
            f"serving; production DB persistent; keep cargo deps conservative and put non-Rust packages "
            f"in flake.nix; ensure the program is runnable with nix run. Run tests/clippy in the Nix "
            f"DevShell. Do not commit or merge. {SPEC} Reply done when complete, or start with SPEC_FIX "
            f"if the spec makes it impossible."
        ),
        (
            f"Task: {task}\nPlan:\n{plan}\n\nReview the implementation in the worktree for spec fidelity, "
            f"performance, DB-before-serving, persistent production DB, dependency/flake rules, and nix "
            f"run runnability. Do not modify files. Run Agda typecheck without postulates, all tests, and "
            f"clippy in the Nix DevShell; all must pass and clippy must be lint-free."
        ),
        "Should this implementation be accepted?",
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
    global MAKI
    if options is None:
        options = parse_args()
    try:
        with Maki(options.model, options.thinking) as maki:
            MAKI = maki
            run_loop()
    except OSError as error:
        fail(f"could not initialize or run the loop: {error}")


if __name__ == "__main__":
    main(parse_args())
