import datetime
import os
import re
import shutil
import sys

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