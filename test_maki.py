import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import maki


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
                    self.assertEqual(runtime.api_key, "from-maki")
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


if __name__ == "__main__":
    unittest.main()