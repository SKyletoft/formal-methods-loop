import json
import os
import shlex
import shutil
import tempfile
import uuid
from pathlib import Path

from config import ROOT
from display import command_line, fail, log, log_prompt, log_session_status
from errors import ConnectionFailure, TaskFailure, is_connection_error
from gitops import model_trailer, run, run_async

ALL_TOOLS = (
    "index webfetch websearch bash batch grep glob skill question todo_write "
    "read write edit multiedit edit_lines memory task_stop task_message task "
    "code_execution view_image list"
).split()
PROFILES = {
    "plan": {"index", "read", "grep", "glob", "list", "task", "skill"},
    "exec": {
        "index", "read", "write", "edit", "multiedit", "edit_lines",
        "bash", "grep", "glob", "list", "task", "skill", "code_execution",
    },
    "check": {
        "index", "read", "bash", "grep", "glob", "list",
        "task", "skill", "code_execution",
    },
}
CLAUDE_PROFILES = {
    "plan": ["Read", "Grep", "Glob", "Agent", "Skill"],
    "exec": ["Read", "Write", "Edit", "Bash", "Grep", "Glob", "Agent", "Skill"],
    "check": ["Read", "Bash", "Grep", "Glob", "Agent", "Skill"],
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


PROFILE_ROLES = {"plan": "plan", "exec": "impl", "check": "review"}
MODEL_ROLES = ("plan", "impl", "review")


def model_backend(model):
    return "claude" if claude_model_spec(model) is not None else "maki"


class Maki:
    def __init__(
        self,
        model=None,
        thinking=None,
        plan_model=None,
        impl_model=None,
        review_model=None,
        plan_thinking=None,
        impl_thinking=None,
        review_thinking=None,
    ):
        self.model = model
        self.thinking = thinking
        self.plan_model = plan_model
        self.impl_model = impl_model
        self.review_model = review_model
        self.plan_thinking = plan_thinking
        self.impl_thinking = impl_thinking
        self.review_thinking = review_thinking
        self.env = None
        self.claude_env = None
        self._tmp = None
        self._auth_template = None
        self._thinking_envs = {}

    def _stage_models(self):
        overrides = {
            "plan": self.plan_model,
            "impl": self.impl_model,
            "review": self.review_model,
        }
        return {role: overrides[role] or self.model for role in MODEL_ROLES}

    def _stage_thinkings(self):
        overrides = {
            "plan": self.plan_thinking,
            "impl": self.impl_thinking,
            "review": self.review_thinking,
        }
        return {
            role: overrides[role] if overrides[role] is not None else self.thinking
            for role in MODEL_ROLES
        }

    def model_for(self, profile, role=None):
        role = role or PROFILE_ROLES[profile]
        return self._stage_models()[role]

    def all_models(self):
        models = []
        for model in self._stage_models().values():
            if model not in models:
                models.append(model)
        return models

    def thinking_for(self, profile, role=None):
        role = role or PROFILE_ROLES[profile]
        return self._stage_thinkings()[role]

    def same_backend(self, profile_a, profile_b):
        return model_backend(self.model_for(profile_a)) == model_backend(
            self.model_for(profile_b)
        )

    def __enter__(self):
        source = maki_state_dir()
        auth = source / "auth" / "openrouter.json"
        if not self.model:
            model_file = source / "model"
            if model_file.is_file():
                self.model = model_file.read_text(encoding="utf-8").strip() or None
        stage_models = self._stage_models()
        uses_maki = any(model_backend(model) == "maki" for model in stage_models.values())
        explicit_thinking = self.thinking is not None
        source_thinking = source / "thinking"
        if not explicit_thinking and source_thinking.is_file():
            self.thinking = source_thinking.read_text(encoding="utf-8").strip() or None
        self._tmp = tempfile.TemporaryDirectory(prefix="fmloop-maki-")
        self._auth_template = None
        self._thinking_envs = {}
        hooks = Path(self._tmp.name) / "hooks"
        hooks.mkdir()
        hook = hooks / "prepare-commit-msg"
        hook_lines = ["#!/bin/sh\n", 'message="$1"\n']
        trailers = []
        for model in self.all_models():
            trailer = model_trailer(model)
            if trailer not in trailers:
                trailers.append(trailer)
        for trailer in trailers:
            hook_lines.append(
                f"trailer={shlex.quote(trailer)}\n"
                'if ! grep -Fqx "$trailer" "$message"; then\n'
                '    git interpret-trailers --in-place --trailer "$trailer" "$message"\n'
                "fi\n"
            )
        hook.write_text("".join(hook_lines), encoding="utf-8")
        hook.chmod(0o755)
        base_env = os.environ.copy()
        config_count = int(base_env.get("GIT_CONFIG_COUNT", "0"))
        base_env[f"GIT_CONFIG_KEY_{config_count}"] = "core.hooksPath"
        base_env[f"GIT_CONFIG_VALUE_{config_count}"] = str(hooks)
        base_env["GIT_CONFIG_COUNT"] = str(config_count + 1)
        self.claude_env = base_env
        if not uses_maki:
            self.env = base_env
        else:
            read_maki_api_key(auth)
            state_root = Path(self._tmp.name) / "state"
            state_dir = state_root / "maki"
            auth_dir = state_dir / "auth"
            auth_dir.mkdir(parents=True, mode=0o700)
            (state_dir / "sessions").mkdir(mode=0o700)
            shutil.copyfile(auth, auth_dir / "openrouter.json")
            os.chmod(auth_dir / "openrouter.json", 0o600)
            self._auth_template = auth_dir / "openrouter.json"
            if explicit_thinking:
                (state_dir / "thinking").write_text(self.thinking, encoding="utf-8")
            elif source_thinking.is_file():
                shutil.copyfile(source_thinking, state_dir / "thinking")
            self.env = dict(base_env)
            self.env["XDG_STATE_HOME"] = str(state_root)
            self.env.pop("OPENROUTER_API_KEY", None)
        self._log_models(stage_models)
        return self

    def _log_models(self, stage_models):
        stage_thinkings = self._stage_thinkings()
        models = set(stage_models.values())
        thinkings = set(stage_thinkings.values())
        if len(models) == 1 and len(thinkings) == 1:
            model = next(iter(models))
            thinking = next(iter(thinkings))
            log(
                f"{model_backend(model)}: model={model or 'default'}, "
                f"thinking={thinking or 'default'}"
            )
            return
        parts = []
        for role in MODEL_ROLES:
            model = stage_models[role]
            thinking = stage_thinkings[role]
            parts.append(
                f"{role}={model or 'default'} "
                f"({model_backend(model)}, thinking={thinking or 'default'})"
            )
        log("stages: " + ", ".join(parts))

    def env_for_thinking(self, thinking=None):
        if thinking is None or thinking == self.thinking:
            return self.env
        env = self._thinking_envs.get(thinking)
        if env is not None:
            return env
        state_root = Path(self._tmp.name) / f"thinking-{len(self._thinking_envs)}"
        state_dir = state_root / "maki"
        auth_dir = state_dir / "auth"
        auth_dir.mkdir(parents=True, mode=0o700)
        shutil.copyfile(self._auth_template, auth_dir / "openrouter.json")
        os.chmod(auth_dir / "openrouter.json", 0o600)
        (state_dir / "thinking").write_text(thinking, encoding="utf-8")
        (state_dir / "sessions").symlink_to(
            Path(self.env["XDG_STATE_HOME"]) / "maki" / "sessions",
            target_is_directory=True,
        )
        env = dict(self.env)
        env["XDG_STATE_HOME"] = str(state_root)
        self._thinking_envs[thinking] = env
        return env

    def __exit__(self, *args):
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


MAKI = None


def _session_args(session_id, resume, fork_id=None):
    if fork_id:
        if not session_id:
            raise ValueError("fork_id requires a session_id")
        return ["--resume", session_id, "--fork-session", "--session-id", fork_id]
    if resume:
        if not session_id:
            raise ValueError("resume requires a session_id")
        return ["--resume", session_id]
    if session_id:
        return ["--session-id", session_id]
    return None


def _maki_invocation(
    prompt, profile, session_id=None, resume=False, fork_id=None, model=None
):
    allowed = PROFILES[profile]
    cmd = [
        "maki", "--print", "--trust", "--no-plugins", "--exit-on-done",
    ]
    cmd.extend(_session_args(session_id, resume, fork_id) or ["--session-id", str(uuid.uuid4())])
    cmd.extend([
        "--allowed-tools", ",".join(t for t in ALL_TOOLS if t in allowed),
        "--disallowed-tools", ",".join(t for t in ALL_TOOLS if t not in allowed),
    ])
    if model:
        cmd.extend(["--model", model])
    cmd.extend(["--", prompt])
    return cmd


def _claude_invocation(
    prompt, profile, thinking=None, session_id=None, resume=False, fork_id=None,
    model=None,
):
    spec = claude_model_spec(model)
    tools = CLAUDE_PROFILES[profile]
    cmd = ["claude", "-p", "--output-format", "text"]
    cmd.extend(_session_args(session_id, resume, fork_id) or ["--no-session-persistence"])
    if spec:
        cmd.extend(["--model", spec])
    cmd.extend(["--tools", ",".join(tools)])
    cmd.append("--allowedTools")
    cmd.extend(tools)
    cmd.extend(["--disallowedTools", "mcp__*"])
    env = dict(MAKI.claude_env)
    if thinking is None:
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
    return cmd, env


def _log_call(cmd, profile, prompt):
    log(command_line(cmd[:-1] + ["--", f"<{profile} prompt>"]))
    log_prompt(profile, prompt)


def _prepare_call(
    prompt, profile, thinking=None, session_id=None, resume=False, fork_id=None,
    role=None,
):
    if MAKI is None:
        fail("maki runtime is not initialized")
    model = MAKI.model_for(profile, role)
    if thinking is None:
        thinking = MAKI.thinking_for(profile, role)
    if claude_model_spec(model) is not None:
        cmd, env = _claude_invocation(
            prompt, profile, thinking,
            session_id=session_id, resume=resume, fork_id=fork_id,
            model=model,
        )
        backend = "claude"
    else:
        cmd = _maki_invocation(
            prompt, profile, session_id=session_id, resume=resume, fork_id=fork_id,
            model=model,
        )
        env = MAKI.env_for_thinking(thinking)
        backend = "maki"
    _log_call(cmd, profile, prompt)
    return cmd, env, backend


def _json_error(data):
    if isinstance(data, dict):
        if (
            data.get("error")
            or data.get("is_error")
            or data.get("success") is False
            or data.get("ok") is False
        ):
            return True
        if "error" in str(data.get("type", "")).lower():
            return True
        status = data.get("status", data.get("code"))
        if isinstance(status, int) and status >= 400:
            return True
        if isinstance(status, str):
            if status.isdigit() and int(status) >= 400:
                return True
            if status.lower() in {"error", "failed", "failure"}:
                return True
        message = data.get("message")
        if isinstance(message, str) and is_connection_error(message):
            return True
        return any(_json_error(value) for value in data.values())
    if isinstance(data, list):
        return any(_json_error(value) for value in data)
    return False


# A backend prefixes API errors with a short single-line header, e.g.
# "API error (403): {...}". Anything longer or multiline in front of the
# JSON is model prose, not an error header.
_MAX_ERROR_PREFIX = 120


def _api_error_issue(text):
    """True when the whole text is a short single-line prefix plus one JSON
    value shaped like an API error response. Model replies that merely
    contain JSON examples (with error fields or connection words) are not
    errors: the JSON must be the entire response."""
    stripped = text.strip()
    if not stripped:
        return False
    index = 0
    while index < len(stripped) and stripped[index] not in "{[":
        index += 1
    if index == len(stripped):
        try:
            data = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            return False
        return isinstance(data, str) and is_connection_error(data)
    prefix = stripped[:index]
    if "\n" in prefix or len(prefix) > _MAX_ERROR_PREFIX:
        return False
    try:
        data, end = json.JSONDecoder().raw_decode(stripped[index:])
    except (json.JSONDecodeError, ValueError):
        return False
    if stripped[index + end:].strip():
        return False
    if isinstance(data, str):
        return is_connection_error(data)
    return _json_error(data)


def _failure_connection_issue(error, cwd):
    """Detect connection issues in a failed backend call using only the
    backend's captured output, never the command line (which embeds the
    prompt and could mention connection words from the task itself)."""
    output = getattr(error, "output", None)
    if output is None:
        message = str(error)
        marker = f" failed in {cwd}:\n"
        if marker in message:
            output = message.split(marker, 1)[1]
        elif ":\n" in message:
            output = message.split(":\n", 1)[1]
        else:
            output = message
    return _api_error_issue(output) or is_connection_error(output)


def _check_output(result, backend):
    output = result.stdout.strip()
    if _api_error_issue(output):
        raise ConnectionFailure(f"{backend} reported a connection issue: {output}")
    return output


def _run_call(cmd, env, backend, cwd):
    try:
        result = run(cmd, cwd=cwd, env=env, log_cmd=False)
    except FileNotFoundError as error:
        raise TaskFailure(f"could not run {backend}: {error}")
    except TaskFailure as error:
        if _failure_connection_issue(error, cwd):
            raise ConnectionFailure(str(error)) from error
        raise
    finally:
        log_session_status()
    return _check_output(result, backend)


async def _run_call_async(cmd, env, backend, cwd):
    try:
        result = await run_async(cmd, cwd=cwd, env=env, log_cmd=False)
    except FileNotFoundError as error:
        raise TaskFailure(f"could not run {backend}: {error}")
    except TaskFailure as error:
        if _failure_connection_issue(error, cwd):
            raise ConnectionFailure(str(error)) from error
        raise
    finally:
        log_session_status()
    return _check_output(result, backend)


def call_maki(
    prompt, profile, cwd=ROOT, thinking=None, session_id=None, resume=False, fork_id=None,
    role=None,
):
    cmd, env, backend = _prepare_call(
        prompt, profile, thinking,
        session_id=session_id, resume=resume, fork_id=fork_id, role=role,
    )
    return _run_call(cmd, env, backend, cwd)


async def call_maki_async(
    prompt, profile, cwd=ROOT, thinking=None, session_id=None, resume=False, fork_id=None,
    role=None,
):
    cmd, env, backend = _prepare_call(
        prompt, profile, thinking,
        session_id=session_id, resume=resume, fork_id=fork_id, role=role,
    )
    return await _run_call_async(cmd, env, backend, cwd)


def call_claude(
    prompt, profile, cwd=ROOT, thinking=None, session_id=None, resume=False, fork_id=None,
    role=None,
):
    if MAKI is None:
        fail("maki runtime is not initialized")
    if thinking is None:
        thinking = MAKI.thinking_for(profile, role)
    cmd, env = _claude_invocation(
        prompt, profile, thinking,
        session_id=session_id, resume=resume, fork_id=fork_id,
        model=MAKI.model_for(profile, role),
    )
    _log_call(cmd, profile, prompt)
    return _run_call(cmd, env, "claude", cwd)


async def call_claude_async(
    prompt, profile, cwd=ROOT, thinking=None, session_id=None, resume=False, fork_id=None,
    role=None,
):
    if MAKI is None:
        fail("maki runtime is not initialized")
    if thinking is None:
        thinking = MAKI.thinking_for(profile, role)
    cmd, env = _claude_invocation(
        prompt, profile, thinking,
        session_id=session_id, resume=resume, fork_id=fork_id,
        model=MAKI.model_for(profile, role),
    )
    _log_call(cmd, profile, prompt)
    return await _run_call_async(cmd, env, "claude", cwd)


async def maki_plan(
    prompt, cwd=ROOT, session_id=None, resume=False, fork_id=None, role=None
):
    if role is None:
        return await call_maki_async(
            prompt, "plan", cwd,
            session_id=session_id, resume=resume, fork_id=fork_id,
        )
    return await call_maki_async(
        prompt, "plan", cwd,
        session_id=session_id, resume=resume, fork_id=fork_id, role=role,
    )


async def maki_execute(
    prompt, cwd=ROOT, thinking=None, session_id=None, resume=False, fork_id=None
):
    return await call_maki_async(
        prompt, "exec", cwd, thinking=thinking,
        session_id=session_id, resume=resume, fork_id=fork_id,
    )


async def maki_check(
    prompt, cwd=ROOT, session_id=None, resume=False, fork_id=None
):
    return await call_maki_async(
        prompt, "check", cwd,
        session_id=session_id, resume=resume, fork_id=fork_id,
    )