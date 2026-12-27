import io
import string
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

import loop
import prompts


class ArgumentTests(unittest.TestCase):
    def test_parses_model_and_thinking_level(self):
        options = loop.parse_args(["--model", "openrouter/test-model", "--thinking", "high"])
        self.assertEqual(options.model, "openrouter/test-model")
        self.assertEqual(options.thinking, "high")

    def test_parses_stage_model_overrides(self):
        options = loop.parse_args([
            "--model", "openrouter/base",
            "--plan-model", "claude/opus",
            "--impl-model", "openrouter/impl",
            "--review-model", "claude/sonnet",
        ])
        self.assertEqual(options.model, "openrouter/base")
        self.assertEqual(options.plan_model, "claude/opus")
        self.assertEqual(options.impl_model, "openrouter/impl")
        self.assertEqual(options.review_model, "claude/sonnet")

    def test_stage_model_overrides_default_to_none(self):
        options = loop.parse_args([])
        self.assertIsNone(options.plan_model)
        self.assertIsNone(options.impl_model)
        self.assertIsNone(options.review_model)

    def test_parses_stage_thinking_overrides(self):
        options = loop.parse_args([
            "--thinking", "high",
            "--plan-thinking", "low",
            "--impl-thinking", "medium",
            "--review-thinking", "8192",
        ])
        self.assertEqual(options.thinking, "high")
        self.assertEqual(options.plan_thinking, "low")
        self.assertEqual(options.impl_thinking, "medium")
        self.assertEqual(options.review_thinking, "8192")

    def test_stage_thinking_overrides_default_to_none(self):
        options = loop.parse_args([])
        self.assertIsNone(options.plan_thinking)
        self.assertIsNone(options.impl_thinking)
        self.assertIsNone(options.review_thinking)

    def test_rejects_invalid_stage_thinking_level(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                loop.parse_args(["--plan-thinking", "lots"])

    def test_accepts_numeric_thinking_budget(self):
        options = loop.parse_args(["--thinking", "8192"])
        self.assertEqual(options.thinking, "8192")

    def test_defaults_to_three_parallel_tasks(self):
        self.assertEqual(loop.parse_args([]).jobs, 3)

    def test_no_tui_flag_defaults_to_false(self):
        self.assertFalse(loop.parse_args([]).no_tui)
        self.assertTrue(loop.parse_args(["--no-tui"]).no_tui)

    def test_parses_parallel_job_count(self):
        self.assertEqual(loop.parse_args(["--jobs", "5"]).jobs, 5)
        self.assertEqual(loop.parse_args(["-j", "2"]).jobs, 2)
        self.assertEqual(loop.parse_args(["--parallel", "4"]).jobs, 4)

    def test_rejects_non_positive_job_count(self):
        for value in ("0", "-1", "many"):
            with self.subTest(value=value):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        loop.parse_args(["--jobs", value])


class TuiSelectionTests(unittest.TestCase):
    def test_uses_tui_only_when_stdin_and_stdout_are_ttys(self):
        tty = SimpleNamespace(isatty=lambda: True)
        pipe = SimpleNamespace(isatty=lambda: False)
        cases = [(tty, tty, True), (tty, pipe, False), (pipe, tty, False)]
        for stdin, stdout, expected in cases:
            with self.subTest(expected=expected):
                with (
                    patch.object(loop.sys, "stdin", stdin),
                    patch.object(loop.sys, "stdout", stdout),
                ):
                    self.assertIs(loop.use_tui(), expected)

    def test_no_tui_flag_disables_tui_even_with_ttys(self):
        tty = SimpleNamespace(isatty=lambda: True)
        with (
            patch.object(loop.sys, "stdin", tty),
            patch.object(loop.sys, "stdout", tty),
        ):
            self.assertFalse(loop.use_tui(True))
            self.assertTrue(loop.use_tui(False))


class PromptsSmokeTests(unittest.TestCase):
    def test_every_template_formats_with_its_placeholders(self):
        for name in dir(prompts):
            if not name.isupper():
                continue
            template = getattr(prompts, name)
            if not isinstance(template, str):
                continue
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field}
            values = {field: f"<{field}>" for field in fields}
            formatted = template.format(**values)
            for field in fields:
                self.assertIn(f"<{field}>", formatted)

    def test_split_prompts_require_independent_context_free_subtasks(self):
        templates = (
            prompts.TRIAGE,
            prompts.TRIAGE_REVISE,
            prompts.TRIAGE_SPLIT,
            prompts.TRIAGE_SPLIT_REVISE,
        )
        for template in templates:
            self.assertIn("independent and context-free", template)


if __name__ == "__main__":
    unittest.main()