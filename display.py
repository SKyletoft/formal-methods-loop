import atexit
import contextvars
import datetime
import os
import re
import shutil
import sys
import threading
import time
from contextlib import contextmanager

ANSI_STYLES = {"bold": "1", "dim": "2", "italic": "3", "bold_underline": "1;4"}
ANSI_RESET = "\x1b[0m"
TASK_COLORS = (
    "\x1b[36m",
    "\x1b[35m",
    "\x1b[33m",
    "\x1b[32m",
    "\x1b[34m",
    "\x1b[31m",
)
TASK_COLOR_NAMES = ("cyan", "magenta", "yellow", "green", "blue", "red")
_TUI_BACKEND = None
_TASK_OUTPUT = contextvars.ContextVar("task_output", default=None)
_ACTIVE_OUTPUTS = []
_CURRENT_STAGE = contextvars.ContextVar("task_stage", default=None)
_OUTPUT_LOCK = threading.RLock()
SESSION_STARTED = time.monotonic()
SESSION_SUBMISSIONS_OK = 0
SESSION_COMPLETED_TASKS = 0
SESSION_REJECTS_RETRY = 0
SESSION_REJECTS_ABORTED = 0
STAGE_ORDER = (
    "triage",
    "explore",
    "plan",
    "tests/proofs",
    "implementation",
    "finalize",
    "recovery",
)
STAGE_COUNTS = {stage: 0 for stage in STAGE_ORDER}
RUNNING_TASKS = 0
STATUS_WIDTH = 0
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


def stdout_is_tty():
    try:
        return sys.stdout.isatty()
    except (AttributeError, OSError, ValueError):
        return False


def color_enabled():
    return stdout_is_tty() and not os.environ.get("NO_COLOR")


def _clear_status_locked():
    global STATUS_WIDTH
    if STATUS_WIDTH:
        sys.stdout.write("\r" + " " * STATUS_WIDTH + "\r")
        sys.stdout.flush()
        STATUS_WIDTH = 0


def set_tui_backend(backend):
    global _TUI_BACKEND
    with _OUTPUT_LOCK:
        _TUI_BACKEND = backend


def tui_active():
    return _TUI_BACKEND is not None


def clear_status():
    if _TUI_BACKEND is not None:
        return
    with _OUTPUT_LOCK:
        _clear_status_locked()


def emit(text):
    if not text:
        return
    output = _TASK_OUTPUT.get()
    if output is not None:
        output.write(text)
        return
    backend = _TUI_BACKEND
    if backend is not None:
        backend.write_system(text)
        return
    with _OUTPUT_LOCK:
        _clear_status_locked()
        sys.stdout.write(text)
        sys.stdout.flush()


class TaskOutput:
    def __init__(self, label, color):
        self.label = label
        if isinstance(color, int):
            self.color_index = color
            self.color = TASK_COLORS[color % len(TASK_COLORS)]
        else:
            self.color = color
            self.color_index = TASK_COLORS.index(color) if color in TASK_COLORS else 0
        self._chunks = []

    def write(self, text):
        backend = _TUI_BACKEND
        if backend is not None:
            backend.write_task(self.label, self.color_index, text)
            return
        with _OUTPUT_LOCK:
            self._chunks.append(text)

    def flush(self):
        if _TUI_BACKEND is not None:
            return
        with _OUTPUT_LOCK:
            if not self._chunks:
                return
            body = "".join(self._chunks)
            self._chunks.clear()
            if not body.endswith("\n"):
                body += "\n"
            block = f"[loop] task output: {self.label}\n" + body
            if color_enabled():
                block = "".join(
                    f"{self.color}{line[:-1]}{ANSI_RESET}\n"
                    if line.endswith("\n")
                    else f"{self.color}{line}{ANSI_RESET}"
                    for line in block.splitlines(keepends=True)
                )
            _clear_status_locked()
            sys.stdout.write(block)
            sys.stdout.flush()


@contextmanager
def task_output(label, color_index):
    output = TaskOutput(label, color_index % len(TASK_COLORS))
    backend = _TUI_BACKEND
    if backend is not None:
        backend.open_task(output.label, output.color_index)
    else:
        with _OUTPUT_LOCK:
            _ACTIVE_OUTPUTS.append(output)
    token = _TASK_OUTPUT.set(output)
    try:
        yield output
    finally:
        _TASK_OUTPUT.reset(token)
        backend = _TUI_BACKEND
        if backend is not None:
            backend.close_task(output.label, output.color_index)
        else:
            with _OUTPUT_LOCK:
                if output in _ACTIVE_OUTPUTS:
                    _ACTIVE_OUTPUTS.remove(output)
            output.flush()


def log(message):
    emit(f"[loop] {message}\n")


def reset_session_stats():
    global SESSION_STARTED, SESSION_SUBMISSIONS_OK, SESSION_COMPLETED_TASKS
    global SESSION_REJECTS_RETRY, SESSION_REJECTS_ABORTED, RUNNING_TASKS
    clear_status()
    SESSION_STARTED = time.monotonic()
    SESSION_SUBMISSIONS_OK = 0
    SESSION_COMPLETED_TASKS = 0
    SESSION_REJECTS_RETRY = 0
    SESSION_REJECTS_ABORTED = 0
    RUNNING_TASKS = 0
    for stage in STAGE_COUNTS:
        STAGE_COUNTS[stage] = 0


@contextmanager
def running_task():
    global RUNNING_TASKS
    RUNNING_TASKS += 1
    try:
        yield
    finally:
        RUNNING_TASKS -= 1


@contextmanager
def task_stage(stage):
    previous = _CURRENT_STAGE.get()
    if previous is not None:
        STAGE_COUNTS[previous] -= 1
    STAGE_COUNTS[stage] = STAGE_COUNTS.get(stage, 0) + 1
    token = _CURRENT_STAGE.set(stage)
    try:
        yield
    finally:
        STAGE_COUNTS[stage] -= 1
        if previous is not None:
            STAGE_COUNTS[previous] += 1
        _CURRENT_STAGE.reset(token)


def record_submission_ok():
    global SESSION_SUBMISSIONS_OK
    SESSION_SUBMISSIONS_OK += 1


def record_completed_task():
    global SESSION_COMPLETED_TASKS
    SESSION_COMPLETED_TASKS += 1


def record_reject(retry):
    global SESSION_REJECTS_RETRY, SESSION_REJECTS_ABORTED
    if retry:
        SESSION_REJECTS_RETRY += 1
    else:
        SESSION_REJECTS_ABORTED += 1


def timestamp():
    return datetime.datetime.now().strftime("%H:%M:%S")


def session_status():
    elapsed = max(0, int(time.monotonic() - SESSION_STARTED))
    hours, remainder = divmod(elapsed, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = [
        f"{hours}:{minutes:02d}:{seconds:02d}",
        "::",
        f"completed={SESSION_COMPLETED_TASKS}",
        f"aborted={SESSION_REJECTS_ABORTED}",
        f"running={RUNNING_TASKS}",
    ]
    for stage in STAGE_ORDER:
        count = STAGE_COUNTS[stage]
        if count:
            parts.append(f"{stage}={count}")
    parts.extend([
        f"ok={SESSION_SUBMISSIONS_OK}",
        f"retry={SESSION_REJECTS_RETRY}",
    ])
    return " ".join(parts)


STATUS_COLOR_CODES = {"green": "32", "red": "31"}


def session_status_segments(status=None):
    if status is None:
        status = session_status()
    segments = []
    for part in status.split(" "):
        if part.startswith("completed="):
            style = "green"
        elif part.startswith("aborted="):
            style = "red"
        else:
            style = None
        segments.append((part, style))
    return segments


def _status_line(segments, color):
    parts = []
    for text, style in segments:
        code = STATUS_COLOR_CODES.get(style)
        if color and code:
            parts.append(f"\x1b[{code}m{text}\x1b[0m")
        else:
            parts.append(text)
    return " ".join(parts)


def log_session_status():
    global STATUS_WIDTH
    backend = _TUI_BACKEND
    if backend is not None:
        backend.update_status(session_status())
        return
    status = session_status()
    segments = session_status_segments(status)
    plain = status
    line = _status_line(segments, color_enabled())
    with _OUTPUT_LOCK:
        for output in list(_ACTIVE_OUTPUTS):
            output.flush()
        _clear_status_locked()
        sys.stdout.write(line)
        sys.stdout.flush()
        STATUS_WIDTH = len(plain)


def print_session_status():
    global STATUS_WIDTH
    backend = _TUI_BACKEND
    if backend is not None:
        backend.update_status(session_status())
        return
    status = session_status()
    line = _status_line(session_status_segments(status), color_enabled())
    with _OUTPUT_LOCK:
        _clear_status_locked()
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        STATUS_WIDTH = 0


atexit.register(clear_status)


def fail(message, code=1):
    clear_status()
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
            lines.append(
                match.group(1) + match.group(2) + " " + render_inline(match.group(3), color)
            )
        else:
            lines.append(render_inline(line, color))
    return lines


def log_prompt(profile, prompt):
    in_task = _TASK_OUTPUT.get() is not None
    emit(f"[loop] {profile} prompt:\n")
    color = not in_task and color_enabled()
    for line in render_markdown(prompt, color):
        emit(line + "\n")
    emit("\n")