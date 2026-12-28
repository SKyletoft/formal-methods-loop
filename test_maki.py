import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import maki
from errors import ConnectionFailure, TaskFailure


def make_state(directory, api_key="from-maki", model=None, thinking=None, auth=True):
    source = Path(directory) / "maki"
    source.mkdir(parents=True, exist_ok=True)
    if auth:
        (source / "auth").mkdir(parents=True, exist_ok=True)
        (source / "auth" / "openrouter.json").write_text(json.dumps({"api_key": api_key}))
    if model is not None:
        (source / "model").write_text(model)
    if thinking is not None:
        (source / "thinking").write_text(thinking)
    return source


def call_runtime(
    model="claude/opus", thinking=None, profile="exec", stdout="  result  \n",
    call_thinking=None, session_id=None, resume=False, fork_id=None, role=None,
    plan_model=None, impl_model=None, review_model=None,
    plan_thinking=None, impl_thinking=None, review_thinking=None,
):
    with tempfile.TemporaryDirectory() as directory:
        make_state(directory, model=model)
        with patch.dict(
            os.environ,
            {
                "XDG_STATE_HOME": directory,
                "OPENROUTER_API_KEY": "from-env",
                "MAX_THINKING_TOKENS": "parent",
            },
        ):
            with maki.Maki(
                thinking=thinking,
                plan_model=plan_model,
                impl_model=impl_model,
                review_model=review_model,
                plan_thinking=plan_thinking,
                impl_thinking=impl_thinking,
                review_thinking=review_thinking,
            ) as runtime:
                completed = SimpleNamespace(stdout=stdout)
                with patch.object(maki, "MAKI", runtime), \
                     patch.object(maki, "run", return_value=completed) as run, \
                     patch.object(maki, "log_prompt"), \
                     redirect_stdout(io.StringIO()):
                    output = maki.call_maki(
                        "do the task", profile, thinking=call_thinking,
                        session_id=session_id, resume=resume, fork_id=fork_id,
                        role=role,
                    )
                return output, run.call_args, runtime


class MakiStateTests(unittest.TestCase):
    def test_uses_maki_auth_and_thinking_file(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "maki"
            (source / "auth").mkdir(parents=True)
            (source / "auth" / "openrouter.json").write_text(
                json.dumps({"api_key": "from-maki"})
            )
            (source / "thinking").write_text("max")
            (source / "model").write_text("openrouter/saved-model\n")
            with patch.dict(
                os.environ,
                {"XDG_STATE_HOME": directory, "OPENROUTER_API_KEY": "from-env"},
            ):
                with maki.Maki(thinking="high") as runtime:
                    state = Path(runtime.env["XDG_STATE_HOME"]) / "maki"
                    self.assertEqual(runtime.model, "openrouter/saved-model")
                    self.assertNotIn("OPENROUTER_API_KEY", runtime.env)
                    self.assertEqual((state / "thinking").read_text(), "high")
                    self.assertEqual(
                        json.loads((state / "auth" / "openrouter.json").read_text())["api_key"],
                        "from-maki",
                    )
                    hooks = Path(runtime.env["GIT_CONFIG_VALUE_0"])
                    hook = hooks / "prepare-commit-msg"
                    self.assertEqual(runtime.env["GIT_CONFIG_KEY_0"], "core.hooksPath")
                    self.assertTrue(hook.is_file())
                    self.assertTrue(os.access(hook, os.X_OK))
                    self.assertIn(
                        "Co-authored-by: maki@saved-model <maki@saved-model>",
                        hook.read_text(),
                    )
                    state_path = Path(runtime.env["XDG_STATE_HOME"])
            self.assertFalse(state_path.exists())
            self.assertFalse(hooks.exists())

    def test_claude_model_uses_claude_env_without_openrouter_auth(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="claude/opus\n", thinking="max\n", auth=False)
            with patch.dict(
                os.environ,
                {
                    "XDG_STATE_HOME": directory,
                    "OPENROUTER_API_KEY": "from-env",
                    "ANTHROPIC_API_KEY": "from-anthropic",
                },
            ):
                with maki.Maki() as runtime:
                    temp = Path(runtime._tmp.name)
                    self.assertEqual(runtime.model, "claude/opus")
                    self.assertEqual(runtime.thinking, "max")
                    self.assertFalse(hasattr(runtime, "api_key"))
                    self.assertEqual(runtime.env["XDG_STATE_HOME"], directory)
                    self.assertEqual(runtime.env["OPENROUTER_API_KEY"], "from-env")
                    self.assertEqual(runtime.env["ANTHROPIC_API_KEY"], "from-anthropic")
                    self.assertFalse((temp / "state").exists())
                    self.assertEqual(runtime.env["GIT_CONFIG_KEY_0"], "core.hooksPath")
                    hooks = Path(runtime.env["GIT_CONFIG_VALUE_0"])
                    self.assertEqual(hooks, temp / "hooks")
                    hook = hooks / "prepare-commit-msg"
                    self.assertTrue(hook.is_file())
                    self.assertTrue(os.access(hook, os.X_OK))
                    self.assertIn(
                        "Co-authored-by: maki@opus <maki@opus>",
                        hook.read_text(),
                    )
            self.assertFalse(temp.exists())

    def test_claude_model_flag_overrides_saved_model(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/saved-model")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(model="claude/sonnet") as runtime:
                    self.assertEqual(runtime.model, "claude/sonnet")
                    hook = Path(runtime.env["GIT_CONFIG_VALUE_0"]) / "prepare-commit-msg"
                    self.assertIn(
                        "Co-authored-by: maki@sonnet <maki@sonnet>",
                        hook.read_text(),
                    )


class ClaudeModelSpecTests(unittest.TestCase):
    def test_detects_only_claude_prefix(self):
        self.assertEqual(maki.claude_model_spec("claude/opus"), "opus")
        self.assertEqual(maki.claude_model_spec("claude/sonnet"), "sonnet")
        self.assertIsNone(maki.claude_model_spec("openrouter/saved-model"))
        self.assertIsNone(maki.claude_model_spec(None))


class ClaudeCallTests(unittest.TestCase):
    def test_call_maki_builds_claude_command(self):
        output, call, runtime = call_runtime(thinking="high", profile="check")
        self.assertEqual(output, "result")
        cmd = call.args[0]
        self.assertEqual(
            cmd,
            [
                "claude", "-p", "--output-format", "text", "--no-session-persistence",
                "--model", "opus",
                "--tools", "Read,Bash,Grep,Glob,Agent,Skill",
                "--allowedTools", "Read", "Bash", "Grep", "Glob", "Agent", "Skill",
                "--disallowedTools", "mcp__*",
                "--effort", "high",
                "--", "do the task",
            ],
        )
        self.assertEqual(call.kwargs["cwd"], maki.ROOT)
        self.assertIs(call.kwargs["log_cmd"], False)
        env = call.kwargs["env"]
        self.assertIsNot(env, runtime.env)

    def test_claude_uses_chosen_session_and_resumes_it(self):
        _, call, _ = call_runtime(model="claude/opus", session_id="session-1")
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "session-1")
        self.assertNotIn("--resume", cmd)
        self.assertNotIn("--no-session-persistence", cmd)

        _, call, _ = call_runtime(
            model="claude/opus", session_id="session-1", resume=True
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], "session-1")
        self.assertNotIn("--session-id", cmd)
        self.assertNotIn("--no-session-persistence", cmd)

    def test_claude_forks_session_into_chosen_id(self):
        _, call, _ = call_runtime(
            model="claude/opus", session_id="parent-1", fork_id="fork-1"
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], "parent-1")
        self.assertIn("--fork-session", cmd)
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "fork-1")
        self.assertNotIn("--no-session-persistence", cmd)

    def test_profile_tool_mappings(self):
        expected = {
            "plan": ["Read", "Grep", "Glob", "Agent", "Skill"],
            "exec": ["Read", "Write", "Edit", "Bash", "Grep", "Glob", "Agent", "Skill"],
            "check": ["Read", "Bash", "Grep", "Glob", "Agent", "Skill"],
        }
        self.assertEqual(maki.CLAUDE_PROFILES, expected)
        for profile, tools in expected.items():
            with self.subTest(profile=profile):
                _, call, _ = call_runtime(profile=profile)
                cmd = call.args[0]
                tools_index = cmd.index("--tools")
                self.assertEqual(cmd[tools_index + 1], ",".join(tools))
                allowed_index = cmd.index("--allowedTools")
                self.assertEqual(cmd[allowed_index + 1:allowed_index + 1 + len(tools)], tools)
                self.assertEqual(cmd[allowed_index + 1 + len(tools)], "--disallowedTools")

    def test_thinking_mapping(self):
        cases = [
            ("low", ["--effort", "low"], None),
            ("medium", ["--effort", "medium"], None),
            ("high", ["--effort", "high"], None),
            ("xhigh", ["--effort", "xhigh"], None),
            ("max", ["--effort", "max"], None),
            ("minimal", ["--effort", "low"], None),
            ("adaptive", [], None),
            ("off", [], "0"),
            ("4096", [], "4096"),
        ]
        for thinking, effort, tokens in cases:
            with self.subTest(thinking=thinking):
                _, call, runtime = call_runtime(thinking=thinking)
                cmd = call.args[0]
                tail = cmd[cmd.index("--disallowedTools") + 2:cmd.index("--")]
                self.assertEqual(tail, effort)
                env = call.kwargs["env"]
                self.assertIsNot(env, runtime.env)
                expected_tokens = tokens if tokens is not None else "parent"
                self.assertEqual(env["MAX_THINKING_TOKENS"], expected_tokens)
                self.assertEqual(runtime.env["MAX_THINKING_TOKENS"], "parent")

    def test_call_thinking_override_uses_effort(self):
        _, call, _ = call_runtime(thinking="high", call_thinking="low")
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")

    def test_maki_model_still_uses_maki_command(self):
        output, call, runtime = call_runtime(model="openrouter/saved-model", thinking="high")
        self.assertEqual(output, "result")
        cmd = call.args[0]
        self.assertEqual(cmd[0], "maki")
        self.assertNotIn("nix", cmd)
        self.assertIn("--print", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "openrouter/saved-model")
        allowed = cmd[cmd.index("--allowed-tools") + 1].split(",")
        self.assertEqual(set(allowed), maki.PROFILES["exec"])
        disallowed = cmd[cmd.index("--disallowed-tools") + 1].split(",")
        self.assertEqual(set(disallowed), set(maki.ALL_TOOLS) - maki.PROFILES["exec"])
        self.assertEqual(cmd[-2:], ["--", "do the task"])
        self.assertNotIn("OPENROUTER_API_KEY", runtime.env)
        self.assertTrue(
            Path(runtime.env["XDG_STATE_HOME"]).parent.name.startswith("fmloop-maki-")
        )

    def test_profile_tool_sets(self):
        self.assertEqual(
            maki.PROFILES,
            {
                "plan": {"index", "read", "grep", "glob", "list", "task", "skill"},
                "exec": {
                    "index", "read", "write", "edit", "multiedit", "edit_lines",
                    "bash", "grep", "glob", "list", "task", "skill", "code_execution",
                },
                "check": {
                    "index", "read", "bash", "grep", "glob", "list",
                    "task", "skill", "code_execution",
                },
            },
        )
        for tools in maki.PROFILES.values():
            self.assertTrue(tools <= set(maki.ALL_TOOLS))

    def test_maki_uses_chosen_session_and_resumes_it(self):
        _, call, _ = call_runtime(model="openrouter/saved-model", session_id="session-1")
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "session-1")
        self.assertNotIn("--resume", cmd)

        _, call, _ = call_runtime(
            model="openrouter/saved-model", session_id="session-1", resume=True
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], "session-1")
        self.assertNotIn("--session-id", cmd)

    def test_maki_forks_session_into_chosen_id(self):
        _, call, _ = call_runtime(
            model="openrouter/saved-model", session_id="parent-1", fork_id="fork-1"
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], "parent-1")
        self.assertIn("--fork-session", cmd)
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "fork-1")

    def test_session_args_require_session_id(self):
        with self.assertRaises(ValueError):
            maki._session_args(None, True)
        with self.assertRaises(ValueError):
            maki._session_args(None, False, fork_id="fork-1")

    def test_prints_session_status_after_call(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="claude/opus")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    completed = SimpleNamespace(stdout="done\n")
                    with patch.object(maki, "MAKI", runtime), \
                         patch.object(maki, "run", return_value=completed), \
                         patch.object(maki, "log_prompt"), \
                         patch.object(maki, "log_session_status") as status, \
                         redirect_stdout(io.StringIO()):
                        self.assertEqual(maki.call_maki("do the task", "exec"), "done")
                    status.assert_called_once_with()

    def test_claude_launch_failure_is_task_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="claude/opus")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    with patch.object(maki, "MAKI", runtime), \
                         patch.object(maki, "run", side_effect=FileNotFoundError("nix")), \
                         patch.object(maki, "log_prompt"), \
                         redirect_stdout(io.StringIO()):
                        with self.assertRaises(TaskFailure) as caught:
                            maki.call_maki("do the task", "exec")
                        self.assertIn("claude", str(caught.exception))

    def test_maki_launch_failure_is_task_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/saved-model")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    with patch.object(maki, "MAKI", runtime), \
                         patch.object(maki, "run", side_effect=FileNotFoundError("maki")), \
                         patch.object(maki, "log_prompt"), \
                         redirect_stdout(io.StringIO()):
                        with self.assertRaises(TaskFailure) as caught:
                            maki.call_maki("do the task", "exec")
                        self.assertIn("maki", str(caught.exception))


class ConnectionOutputTests(unittest.TestCase):
    def test_bare_json_error_output_is_not_connection_failure(self):
        stdout = '{"type":"error","error":{"message":"upstream failed"}}\n'
        output, _, _ = call_runtime(model="openrouter/base", stdout=stdout)
        self.assertEqual(output, stdout.strip())

    def test_subagent_prefixed_api_error_is_connection_failure(self):
        with self.assertRaises(ConnectionFailure) as caught:
            call_runtime(
                model="openrouter/base",
                stdout='sub-agent error: API error (404): {"error":"missing"}\n',
            )
        self.assertIn("API error (404)", str(caught.exception))

    def test_prefixed_api_error_json_is_connection_failure(self):
        with self.assertRaises(ConnectionFailure) as caught:
            call_runtime(
                model="openrouter/base",
                stdout='API error (403): {"error":{"message":"forbidden","code":403}}\n',
            )
        self.assertIn("API error (403)", str(caught.exception))

    def test_prefixed_api_error_status_code_json_is_connection_failure(self):
        with self.assertRaises(ConnectionFailure):
            call_runtime(
                model="openrouter/base",
                stdout='API error (429): {"code":429,"message":"rate limited"}\n',
            )

    def test_maki_failed_call_with_api_error_is_connection_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    error = TaskFailure(
                        'maki failed in /tmp:\n'
                        'API error (503): {"error":{"message":"upstream failed"}}'
                    )
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run", side_effect=error),
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        with self.assertRaises(ConnectionFailure):
                            maki.call_maki("do the task", "exec")

    def test_maki_failed_call_with_bare_json_error_is_not_connection_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    error = TaskFailure(
                        'maki failed in /tmp:\n'
                        '{"type":"error","error":{"message":"upstream failed"}}'
                    )
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run", side_effect=error),
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        with self.assertRaises(TaskFailure) as caught:
                            maki.call_maki("do the task", "exec")
                    self.assertNotIsInstance(caught.exception, ConnectionFailure)

    def test_maki_json_connection_message_is_not_an_error(self):
        stdout = '{"message":"connection refused"}\n'
        output, _, _ = call_runtime(model="openrouter/base", stdout=stdout)
        self.assertEqual(output, stdout.strip())

    def test_dashes_output_is_not_an_error(self):
        output, _, _ = call_runtime(model="openrouter/base", stdout="---\n")
        self.assertEqual(output, "---")

    def test_plain_output_mentioning_connection_is_not_an_error(self):
        output, _, _ = call_runtime(
            model="openrouter/base",
            stdout="Plan the connection error handling.\n",
        )
        self.assertEqual(output, "Plan the connection error handling.")

    def test_json_reply_without_error_fields_is_not_an_error(self):
        output, _, _ = call_runtime(
            model="openrouter/base",
            stdout='[{"title":"add feature"}]\n',
        )
        self.assertEqual(output, '[{"title":"add feature"}]')

    def test_model_reply_with_json_code_block_is_not_an_error(self):
        stdout = (
            "The Twitter API returns rate limits; handle them like this:\n\n"
            "```json\n"
            '{"retry": true, "note": "connection timeout", "error": "example"}\n'
            "```\n"
        )
        output, _, _ = call_runtime(model="openrouter/base", stdout=stdout)
        self.assertEqual(output, stdout.strip())

    def test_error_json_with_trailing_prose_is_not_an_error(self):
        stdout = '{"error":{"message":"forbidden"}}\nLet me help with something else.'
        output, _, _ = call_runtime(model="openrouter/base", stdout=stdout)
        self.assertEqual(output, stdout.strip())

    def test_multiline_prefix_before_error_json_is_not_an_error(self):
        stdout = "Here is what happened:\nAPI error (403): {\"error\":\"nope\"}"
        output, _, _ = call_runtime(model="openrouter/base", stdout=stdout)
        self.assertEqual(output, stdout.strip())

    def test_failed_call_output_attribute_with_api_error_is_connection_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    error = TaskFailure("maki failed in /tmp:\nwarning: API error (500): boom")
                    error.output = "warning: API error (500): boom"
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run", side_effect=error),
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        with self.assertRaises(ConnectionFailure):
                            maki.call_maki("do the task", "exec")

    def test_failed_call_output_attribute_with_connection_message_is_not_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    error = TaskFailure("maki failed in /tmp:\nconnection refused")
                    error.output = "connection refused"
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run", side_effect=error),
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        with self.assertRaises(TaskFailure) as caught:
                            maki.call_maki("do the task", "exec")
                    self.assertNotIsInstance(caught.exception, ConnectionFailure)

    def test_connection_word_in_prompt_only_is_not_connection_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    error = TaskFailure(
                        "maki -- print connection timeout task failed in /tmp:\n"
                        "model not found"
                    )
                    error.output = "model not found"
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run", side_effect=error),
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        with self.assertRaises(TaskFailure) as caught:
                            maki.call_maki("do the task", "exec")
                    self.assertNotIsInstance(caught.exception, ConnectionFailure)


class StageModelTests(unittest.TestCase):
    def test_stage_overrides_apply_per_profile_and_fall_back_to_model(self):
        kwargs = dict(
            model="openrouter/base",
            plan_model="openrouter/plan-model",
            impl_model="openrouter/impl-model",
            review_model="openrouter/review-model",
        )
        cases = [
            ("plan", "openrouter/plan-model"),
            ("exec", "openrouter/impl-model"),
            ("check", "openrouter/review-model"),
        ]
        for profile, expected in cases:
            with self.subTest(profile=profile):
                _, call, runtime = call_runtime(profile=profile, **kwargs)
                cmd = call.args[0]
                self.assertEqual(cmd[0], "maki")
                self.assertEqual(cmd[cmd.index("--model") + 1], expected)
                self.assertEqual(
                    runtime.model_for(profile),
                    expected,
                )
        _, call, _ = call_runtime(model="openrouter/base")
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "openrouter/base")

    def test_role_override_uses_review_model_with_plan_profile(self):
        _, call, _ = call_runtime(
            model="openrouter/base",
            plan_model="openrouter/plan-model",
            review_model="openrouter/review-model",
            profile="plan",
            role="review",
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "openrouter/review-model")
        allowed = cmd[cmd.index("--allowed-tools") + 1].split(",")
        self.assertEqual(set(allowed), maki.PROFILES["plan"])

    def test_mixed_backends_select_backend_per_profile(self):
        _, plan_call, _ = call_runtime(
            model="openrouter/base",
            plan_model="claude/plan-opus",
            impl_model="openrouter/impl-model",
            profile="plan",
        )
        plan_cmd = plan_call.args[0]
        self.assertEqual(plan_cmd[0], "claude")
        self.assertEqual(plan_cmd[plan_cmd.index("--model") + 1], "plan-opus")
        _, impl_call, _ = call_runtime(
            model="openrouter/base",
            plan_model="claude/plan-opus",
            impl_model="openrouter/impl-model",
            profile="exec",
        )
        impl_cmd = impl_call.args[0]
        self.assertEqual(impl_cmd[0], "maki")
        self.assertEqual(impl_cmd[impl_cmd.index("--model") + 1], "openrouter/impl-model")
        self.assertNotEqual(plan_call.kwargs["env"], impl_call.kwargs["env"])
        self.assertFalse(
            Path(plan_call.kwargs["env"]["XDG_STATE_HOME"]).parent.name.startswith(
                "fmloop-maki-"
            )
        )
        self.assertTrue(
            Path(impl_call.kwargs["env"]["XDG_STATE_HOME"]).parent.name.startswith(
                "fmloop-maki-"
            )
        )

    def test_commit_hook_uses_impl_model_override(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(impl_model="openrouter/impl-model") as runtime:
                    hook = Path(runtime.env["GIT_CONFIG_VALUE_0"]) / "prepare-commit-msg"
                    text = hook.read_text()
                    self.assertIn(
                        "Co-authored-by: maki@impl-model <maki@impl-model>",
                        text,
                    )
                    self.assertIn(
                        "Co-authored-by: maki@base <maki@base>",
                        text,
                    )

    def test_commit_hook_credits_all_stage_models(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(
                    model="openrouter/base",
                    plan_model="openrouter/plan-model",
                    impl_model="openrouter/impl-model",
                    review_model="openrouter/review-model",
                ) as runtime:
                    hook = Path(runtime.env["GIT_CONFIG_VALUE_0"]) / "prepare-commit-msg"
                    text = hook.read_text()
                    self.assertEqual(
                        runtime.all_models(),
                        [
                            "openrouter/plan-model",
                            "openrouter/impl-model",
                            "openrouter/review-model",
                        ],
                    )
                    for name in ("plan-model", "impl-model", "review-model"):
                        self.assertIn(
                            f"Co-authored-by: maki@{name} <maki@{name}>",
                            text,
                        )

    def test_all_models_deduplicates_shared_stage_models(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(plan_model="openrouter/shared") as runtime:
                    self.assertEqual(
                        runtime.all_models(),
                        ["openrouter/shared", "openrouter/base"],
                    )

    def test_same_backend_compares_stage_models(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(plan_model="claude/opus") as runtime:
                    self.assertTrue(runtime.same_backend("exec", "check"))
                    self.assertFalse(runtime.same_backend("plan", "exec"))


class StageThinkingTests(unittest.TestCase):
    def test_stage_thinking_overrides_apply_per_profile(self):
        kwargs = dict(
            model="claude/opus",
            thinking="high",
            plan_thinking="low",
            impl_thinking="medium",
            review_thinking="max",
        )
        cases = [
            ("plan", ["--effort", "low"]),
            ("exec", ["--effort", "medium"]),
            ("check", ["--effort", "max"]),
        ]
        for profile, effort in cases:
            with self.subTest(profile=profile):
                _, call, runtime = call_runtime(profile=profile, **kwargs)
                cmd = call.args[0]
                tail = cmd[cmd.index("--disallowedTools") + 2:cmd.index("--")]
                self.assertEqual(tail, effort)
                self.assertEqual(
                    runtime.thinking_for(profile),
                    {"plan": "low", "exec": "medium", "check": "max"}[profile],
                )

    def test_stage_thinking_falls_back_to_generic_thinking(self):
        _, call, _ = call_runtime(
            model="claude/opus", thinking="high", plan_thinking="low", profile="exec"
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")

    def test_role_override_uses_review_thinking_with_plan_profile(self):
        _, call, _ = call_runtime(
            model="claude/opus",
            plan_thinking="low",
            review_thinking="max",
            profile="plan",
            role="review",
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")

    def test_call_thinking_override_beats_stage_thinking(self):
        _, call, _ = call_runtime(
            model="claude/opus",
            impl_thinking="high",
            call_thinking="low",
            profile="exec",
        )
        cmd = call.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")

    def test_maki_stage_thinking_uses_separate_state_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/base")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(thinking="high", impl_thinking="low") as runtime:
                    completed = SimpleNamespace(stdout="done\n")
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run", return_value=completed) as run,
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        maki.call_maki("do the task", "exec")
                    state = Path(run.call_args.kwargs["env"]["XDG_STATE_HOME"]) / "maki"
                    self.assertEqual((state / "thinking").read_text(), "low")
                    primary = Path(runtime.env["XDG_STATE_HOME"]) / "maki"
                    self.assertEqual((primary / "thinking").read_text(), "high")


class ThinkingOverrideTests(unittest.TestCase):
    def test_maki_override_uses_separate_state_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/saved-model")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki(thinking="high") as runtime:
                    default_env = runtime.env
                    override = runtime.env_for_thinking("low")
                    self.assertIsNot(override, default_env)
                    self.assertEqual(
                        (Path(override["XDG_STATE_HOME"]) / "maki" / "thinking").read_text(),
                        "low",
                    )
                    self.assertEqual(
                        (Path(default_env["XDG_STATE_HOME"]) / "maki" / "thinking").read_text(),
                        "high",
                    )
                    self.assertTrue(
                        (
                            Path(override["XDG_STATE_HOME"])
                            / "maki"
                            / "auth"
                            / "openrouter.json"
                        ).is_file()
                    )
                    primary_sessions = Path(default_env["XDG_STATE_HOME"]) / "maki" / "sessions"
                    override_sessions = Path(override["XDG_STATE_HOME"]) / "maki" / "sessions"
                    self.assertTrue(override_sessions.is_symlink())
                    self.assertEqual(override_sessions.resolve(), primary_sessions.resolve())
                    self.assertIs(runtime.env_for_thinking("low"), override)
                    self.assertIs(runtime.env_for_thinking(None), default_env)
                    self.assertIs(runtime.env_for_thinking("high"), default_env)
                    completed = SimpleNamespace(stdout="done\n")
                    with patch.object(maki, "MAKI", runtime), \
                         patch.object(maki, "run", return_value=completed) as run, \
                         patch.object(maki, "log_prompt"), \
                         redirect_stdout(io.StringIO()):
                        maki.call_maki("do the task", "exec", thinking="low")
                    env = run.call_args.kwargs["env"]
                    self.assertEqual(
                        (Path(env["XDG_STATE_HOME"]) / "maki" / "thinking").read_text(),
                        "low",
                    )


class AsyncCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_maki_async_uses_async_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="claude/opus")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    completed = SimpleNamespace(stdout="  result  \n")
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "run_async", return_value=completed) as run_async,
                        patch.object(maki, "log_prompt"),
                        redirect_stdout(io.StringIO()),
                    ):
                        output = await maki.call_maki_async("do the task", "exec")
                    self.assertEqual(output, "result")
                    cmd = run_async.call_args.args[0]
                    self.assertEqual(cmd[0], "claude")
                    self.assertIs(run_async.call_args.kwargs["log_cmd"], False)

    async def test_maki_plan_awaits_async_call(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/saved-model")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "call_maki_async") as call,
                        redirect_stdout(io.StringIO()),
                    ):
                        call.return_value = "result"
                        self.assertEqual(await maki.maki_plan("prompt"), "result")
                    call.assert_awaited_once_with(
                        "prompt", "plan", maki.ROOT,
                        session_id=None, resume=False, fork_id=None,
                    )

    async def test_maki_execute_forwards_session_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            make_state(directory, model="openrouter/saved-model")
            with patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
                with maki.Maki() as runtime:
                    with (
                        patch.object(maki, "MAKI", runtime),
                        patch.object(maki, "call_maki_async") as call,
                        redirect_stdout(io.StringIO()),
                    ):
                        call.return_value = "result"
                        self.assertEqual(
                            await maki.maki_execute(
                                "prompt", session_id="sid", resume=True, thinking="low"
                            ),
                            "result",
                        )
                    call.assert_awaited_once_with(
                        "prompt", "exec", maki.ROOT, thinking="low",
                        session_id="sid", resume=True, fork_id=None,
                    )


if __name__ == "__main__":
    unittest.main()