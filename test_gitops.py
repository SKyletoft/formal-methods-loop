import io
import sys
import unittest
from contextlib import redirect_stdout

import gitops
from errors import TaskFailure


class CommandOutputTests(unittest.TestCase):
    def test_run_prints_command_and_output(self):
        with redirect_stdout(io.StringIO()) as captured:
            gitops.run([sys.executable, "-c", "print('command output')"])
        output = captured.getvalue()
        self.assertIn("$", output)
        self.assertIn("command output", output)
        self.assertNotIn("'\"'\"'", output)


class RunFailureTests(unittest.TestCase):
    def test_failing_command_raises_task_failure(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(TaskFailure):
                gitops.run([sys.executable, "-c", "raise SystemExit(1)"])


if __name__ == "__main__":
    unittest.main()