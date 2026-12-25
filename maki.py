import json
import os
import shlex
import shutil
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from config import ROOT
from display import command_line, fail, log, log_prompt
from errors import TaskFailure
from gitops import model_trailer, run

ALL_TOOLS = "index webfetch websearch bash batch grep glob skill question todo_write read write edit multiedit edit_lines memory task_stop task_message task code_execution view_image list".split()
PROFILES = {
    "plan": {"index", "read", "grep", "glob", "list"},
    "exec": {"index", "read", "write", "edit", "multiedit", "edit_lines", "bash", "grep", "glob", "list"},
    "check": {"index", "read", "bash", "grep", "glob", "list"},
}
CLAUDE_PROFILES = {
    "plan": ["Read", "Grep", "Glob"],
    "exec": ["Read", "Write", "Edit", "Bash", "Grep", "Glob"],
    "check": ["Read", "Bash", "Grep", "Glob"],
}


def claude_model_spec(model):
    prefix = "claude/"
    if isinstance(model, str) and model.startswith(prefix):
        return model[len(prefix):]
    return None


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
        claude_spec = claude_model_spec(self.model)
        explicit_thinking = self.thinking is not None
        source_thinking = source / "thinking"
        if not explicit_thinking and source_thinking.is_file():
            self.thinking = source_thinking.read_text(encoding="utf-8").strip() or None
        self._tmp = tempfile.TemporaryDirectory(prefix="fmloop-maki-")
        hooks = Path(self._tmp.name) / "hooks"
        hooks.mkdir()
        hook = hooks / "prepare-commit-msg"
        hook.write_text(
            "#!/bin/sh\n"
            'message="$1"\n'
            f"trailer={shlex.quote(model_trailer(self.model))}\n"
            'if ! grep -Fqx "$trailer" "$message"; then\n'
            '    git interpret-trailers --in-place --trailer "$trailer" "$message"\n'
            "fi\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        self.env = os.environ.copy()
        config_count = int(self.env.get("GIT_CONFIG_COUNT", "0"))
        self.env[f"GIT_CONFIG_KEY_{config_count}"] = "core.hooksPath"
        self.env[f"GIT_CONFIG_VALUE_{config_count}"] = str(hooks)
        self.env["GIT_CONFIG_COUNT"] = str(config_count + 1)
        if claude_spec is not None:
            self.env["NIXPKGS_ALLOW_UNFREE"] = "1"
            backend = "claude"
        else:
            state_root = Path(self._tmp.name) / "state"
            state_dir = state_root / "maki"
            auth_dir = state_dir / "auth"
            auth_dir.mkdir(parents=True, mode=0o700)
            shutil.copyfile(auth, auth_dir / "openrouter.json")
            os.chmod(auth_dir / "openrouter.json", 0o600)
            if explicit_thinking:
                (state_dir / "thinking").write_text(self.thinking, encoding="utf-8")
            elif source_thinking.is_file():
                shutil.copyfile(source_thinking, state_dir / "thinking")
            self.env["XDG_STATE_HOME"] = str(state_root)
            self.env.pop("OPENROUTER_API_KEY", None)
            backend = "maki"
        log(f"{backend}: model={self.model or 'default'}, thinking={self.thinking or 'default'}")
        return self

    def __exit__(self, *args):
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


MAKI = None


def call_maki(prompt, profile, cwd=ROOT):
    if MAKI is None:
        fail("maki runtime is not initialized")
    if claude_model_spec(MAKI.model) is not None:
        return call_claude(prompt, profile, cwd)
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


def call_claude(prompt, profile, cwd=ROOT):
    if MAKI is None:
        fail("maki runtime is not initialized")
    spec = claude_model_spec(MAKI.model)
    tools = CLAUDE_PROFILES[profile]
    cmd = [
        "nix", "shell", "--impure", "nixpkgs#claude-code", "-c",
        "claude", "-p", "--output-format", "text", "--no-session-persistence",
    ]
    if spec:
        cmd.extend(["--model", spec])
    cmd.extend(["--tools", ",".join(tools)])
    cmd.append("--allowedTools")
    cmd.extend(tools)
    cmd.extend(["--disallowedTools", "mcp__*"])
    env = dict(MAKI.env)
    thinking = MAKI.thinking
    if thinking in {"low", "medium", "high", "xhigh", "max"}:
        cmd.extend(["--effort", thinking])
    elif thinking == "minimal":
        cmd.extend(["--effort", "low"])
    elif thinking == "off":
        env["MAX_THINKING_TOKENS"] = "0"
    elif isinstance(thinking, str) and thinking.isdigit() and int(thinking) > 0:
        env["MAX_THINKING_TOKENS"] = thinking
    cmd.extend(["--", prompt])
    log(command_line(cmd[:-1] + ["--", f"<{profile} prompt>"]))
    log_prompt(profile, prompt)
    try:
        result = run(cmd, cwd=cwd, env=env, log_cmd=False)
    except FileNotFoundError as error:
        raise TaskFailure(f"could not run claude via nix shell: {error}")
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