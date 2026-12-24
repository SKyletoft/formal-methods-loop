import unittest

import display


class DisplaySmokeTests(unittest.TestCase):
    def test_format_command_quotes_words_with_spaces(self):
        self.assertEqual(display.format_command(["echo", "a b"]), 'echo "a b"')

    def test_render_markdown_plain_text(self):
        self.assertEqual(
            display.render_markdown("# Title\n\nsome `code` here"),
            ["Title", "", "some `code` here"],
        )


if __name__ == "__main__":
    unittest.main()