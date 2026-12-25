import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import display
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


class AsyncCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_async_prints_command_and_output(self):
        with redirect_stdout(io.StringIO()) as captured:
            result = await gitops.run_async([sys.executable, "-c", "print('async output')"])
        output = captured.getvalue()
        self.assertEqual(result.returncode, 0)
        self.assertIn("$", output)
        self.assertIn("async output", output)
        self.assertIn("async output", result.stdout)

    async def test_failing_async_command_raises_task_failure(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(TaskFailure):
                await gitops.run_async([sys.executable, "-c", "raise SystemExit(1)"])

    async def test_async_output_is_buffered_inside_task_output(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "color_enabled", return_value=False),
        ):
            with display.task_output("task one", 0):
                await gitops.run_async(
                    [sys.executable, "-c", "print('buffered output')"]
                )
                self.assertEqual(captured.getvalue(), "")
            output = captured.getvalue()
        self.assertIn("[loop] task output: task one", output)
        self.assertIn("buffered output", output)


class WorktreeSnapshotTests(unittest.TestCase):
    def test_review_creating_untracked_file_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            clean = SimpleNamespace(returncode=0, stdout="", stderr="")
            with_new_file = SimpleNamespace(returncode=0, stdout="new.txt\0", stderr="")
            responses = [clean, clean, clean, with_new_file]
            with patch.object(gitops, "git", side_effect=responses):
                before = gitops.snapshot_worktree(worktree)
                (worktree / "new.txt").write_text("created by review\n")
                with self.assertRaises(TaskFailure):
                    gitops.ensure_worktree_unchanged(worktree, before, "tests")


if __name__ == "__main__":
    unittest.main()