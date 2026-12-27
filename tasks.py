import hashlib
import os
import re
import tempfile
from collections import deque

from config import TODO
from display import log
from errors import TaskFailure
from gitops import commit_if_staged, loop_trailer

TASK_LINE_RE = re.compile(
    r"^\s*(?:>+\s*)*(?:[*_]+\s*)?"
    r"(?:[-*]\s*\[[ xX]\]\s+"
    r"|\[[ xX]\]\s+"
    r"|[-*]\s+(?!\[[ xX]\]\s*$)"
    r"|\d+[.)]\s+)"
    r"(.+?)\s*$"
)
SPLIT_FLAG = "[needs to be split into smaller tasks]"
_network_error = False


def reset_network_error():
    global _network_error
    _network_error = False


def note_network_error():
    global _network_error
    _network_error = True


def network_error():
    return _network_error


def task_key(task):
    return " ".join(task.split()).casefold()


def needs_split(task):
    return SPLIT_FLAG in task


def mark_for_split(task):
    if needs_split(task):
        return task
    return f"{task} {SPLIT_FLAG}"


def task_slug(task):
    key = task_key(task)
    slug = re.sub(r"[^a-z0-9]+", "-", key).strip("-")[:40].strip("-") or "task"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


def _clean_task_title(text):
    """Strip markdown emphasis, inline code, and checkbox markers from a title."""
    text = text.strip()
    while text:
        cleaned = re.sub(r"^\[[ xX]\]\s*", "", text)
        cleaned = re.sub(r"^[*_`]+\s*", "", cleaned)
        cleaned = re.sub(r"\s*[*_`]+$", "", cleaned)
        cleaned = cleaned.strip()
        if cleaned == text:
            break
        text = cleaned
    return text


def parse_task_lines(text):
    tasks = []
    for raw in text.splitlines():
        match = TASK_LINE_RE.match(raw)
        if match:
            task = _clean_task_title(match.group(1))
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
    lines = (
        ["# Tasks", ""]
        + [f"- [ ] {task}" for task in todo]
        + [f"- [x] {task}" for task in done]
    )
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
    if network_error():
        log(f"skipping {TODO.name} commit after network error; state kept on disk only")
        return
    try:
        commit_if_staged(
            (TODO.name,),
            ["--", TODO.name],
            f"todo: {len(todo)} pending, {len(done)} done",
            loop_trailer(),
        )
    except (TaskFailure, OSError) as error:
        log(f"could not commit {TODO.name}: {error}")