import io
import os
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


    def test_run_with_echo_false_hides_output_but_captures_it(self):
        with redirect_stdout(io.StringIO()) as captured:
            result = gitops.run(
                [sys.executable, "-c", "print('hidden output')"],
                log_cmd=False,
                echo=False,
            )
        self.assertNotIn("hidden output", captured.getvalue())
        self.assertIn("hidden output", result.stdout)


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


    async def test_async_echo_false_hides_output_but_captures_it(self):
        with redirect_stdout(io.StringIO()) as captured:
            result = await gitops.run_async(
                [sys.executable, "-c", "print('hidden async output')"],
                log_cmd=False,
                echo=False,
            )
        self.assertNotIn("hidden async output", captured.getvalue())
        self.assertIn("hidden async output", result.stdout)


class CargoDocsTests(unittest.TestCase):
    def test_runs_cargo_doc_for_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").touch()
            completed = SimpleNamespace(returncode=0, stdout="", stderr="")
            with (
                patch.object(gitops, "cargo_manifest", return_value=worktree / "Cargo.toml"),
                patch.object(gitops, "run", return_value=completed) as run,
                redirect_stdout(io.StringIO()),
            ):
                gitops.cargo_docs(worktree)
            self.assertEqual(
                run.call_args.args[0],
                ["nix", "develop", "--command", "cargo", "doc", "--manifest-path", "Cargo.toml"],
            )
            self.assertEqual(run.call_args.kwargs["cwd"], worktree)
            self.assertEqual(run.call_args.kwargs["env"].get("RUSTDOCFLAGS"), "-D warnings")
            self.assertFalse(run.call_args.kwargs["check"])
            self.assertFalse(run.call_args.kwargs["echo"])

    def test_rustdoc_env_keeps_existing_env(self):
        with patch.dict(os.environ, {"RUSTFLAGS": "-C target-cpu=native"}):
            env = gitops.rustdoc_env()
        self.assertEqual(env["RUSTDOCFLAGS"], "-D warnings")
        self.assertEqual(env["RUSTFLAGS"], "-C target-cpu=native")

    def test_skips_when_no_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(gitops, "cargo_manifest", return_value=None),
                patch.object(gitops, "run") as run,
                redirect_stdout(io.StringIO()),
            ):
                gitops.cargo_docs(worktree)
            run.assert_not_called()

    def test_failure_is_logged_not_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").touch()
            failed = SimpleNamespace(returncode=101, stdout="", stderr="boom")
            with (
                patch.object(gitops, "cargo_manifest", return_value=worktree / "Cargo.toml"),
                patch.object(gitops, "run", return_value=failed),
                redirect_stdout(io.StringIO()) as captured,
            ):
                gitops.cargo_docs(worktree)
            self.assertIn("cargo doc failed", captured.getvalue())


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