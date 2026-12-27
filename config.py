from pathlib import Path

ROOT = Path.cwd().resolve()
TODO = ROOT / "todo.md"
WORKTREES = ROOT / ".worktrees"
MAX_ATTEMPTS = 5
EXTRA_ATTEMPTS = 3
MAX_TRIAGE_FAILURES = 2
DEFAULT_JOBS = 3
THINKING_LEVELS = ("off", "adaptive", "minimal", "low", "medium", "high", "xhigh", "max")