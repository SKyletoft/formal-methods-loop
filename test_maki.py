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
                    state_path = Path(runtime.env["XDG_STATE_HOME"])
            self.assertFalse(state_path.exists())


if __name__ == "__main__":
    unittest.main()