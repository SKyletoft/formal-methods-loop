import string
import unittest

import loop
import prompts


class ArgumentTests(unittest.TestCase):
    def test_parses_model_and_thinking_level(self):
        options = loop.parse_args(["--model", "openrouter/test-model", "--thinking", "high"])
        self.assertEqual(options.model, "openrouter/test-model")
        self.assertEqual(options.thinking, "high")

    def test_accepts_numeric_thinking_budget(self):
        options = loop.parse_args(["--thinking", "8192"])
        self.assertEqual(options.thinking, "8192")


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


if __name__ == "__main__":
    unittest.main()