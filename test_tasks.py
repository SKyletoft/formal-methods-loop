import io
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gitops
import tasks
from errors import TaskFailure


class TaskParsingTests(unittest.TestCase):
    def test_parses_only_list_items(self):
        text = "No issues found.\n- [ ] one\n1. two\n* [ ] three\n"
        self.assertEqual(tasks.parse_task_lines(text), ["one", "two", "three"])

    def test_ignores_empty_list_items(self):
        self.assertEqual(tasks.parse_task_lines("- [ ]\n- [ ]   \nplain text\n"), [])

    def test_parses_markdown_tolerant_task_lines(self):
        text = (
            "> - [ ] quoted task\n"
            "**[ ] bold checkbox**\n"
            "- **[ ] bold in bullet**\n"
            "- [ ] `code title`\n"
            "1) numbered\n"
            "2. also numbered\n"
        )
        self.assertEqual(
            tasks.parse_task_lines(text),
            [
                "quoted task",
                "bold checkbox",
                "bold in bullet",
                "code title",
                "numbered",
                "also numbered",
            ],
        )

    def test_strips_markdown_from_captured_titles(self):
        self.assertEqual(tasks.parse_task_lines("- **Add decoder**"), ["Add decoder"])
        self.assertEqual(tasks.parse_task_lines("- [ ] `decode`"), ["decode"])
        self.assertEqual(tasks.parse_task_lines("**[ ] Add decoder**"), ["Add decoder"])

    def test_title_that_is_only_markdown_is_skipped(self):
        self.assertEqual(tasks.parse_task_lines("- [ ] **"), [])

    def test_task_key_normalizes_whitespace_and_case(self):
        self.assertEqual(tasks.task_key("  Add   X "), tasks.task_key("add x"))

    def test_task_slug_is_unique_for_long_shared_prefixes(self):
        prefix = "a" * 60
        self.assertNotEqual(tasks.task_slug(prefix + "one"), tasks.task_slug(prefix + "two"))


class QueueTests(unittest.TestCase):
    def test_enqueue_skips_seen_tasks_and_appends(self):
        todo = deque(["existing"])
        seen = {tasks.task_key("existing")}
        added = tasks.enqueue_tasks(["new", "new", "existing"], todo, seen)
        self.assertEqual(added, ["new"])
        self.assertEqual(list(todo), ["existing", "new"])
        self.assertEqual(tasks.enqueue_tasks(["new"], todo, seen), [])

    def test_enqueue_front_preserves_order(self):
        todo = deque(["existing"])
        seen = set()
        added = tasks.enqueue_tasks(["first", "second"], todo, seen, front=True)
        self.assertEqual(added, ["first", "second"])
        self.assertEqual(list(todo), ["first", "second", "existing"])


class TodoFileTests(unittest.TestCase):
    def test_round_trip_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as directory:
            todo_path = Path(directory) / "todo.md"
            with patch.object(tasks, "TODO", todo_path):
                tasks.save_todo(deque(["pending one", "pending two"]), ["finished"])
                pending, done = tasks.load_todo()

            self.assertEqual(list(pending), ["pending one", "pending two"])
            self.assertEqual(done, ["finished"])
            self.assertEqual(list(Path(directory).iterdir()), [todo_path])


class TodoCommitTests(unittest.TestCase):
    def make_fake_git(self, commands, staged):
        def fake_git(*args, cwd=None, check=True):
            commands.append(["git", *args])
            if args[:2] == ("diff", "--cached"):
                return SimpleNamespace(returncode=staged, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return fake_git

    def test_save_todo_safe_commits_todo_with_loop_co_author(self):
        with tempfile.TemporaryDirectory() as directory:
            todo_path = Path(directory) / "todo.md"
            commands = []
            with (
                patch.object(tasks, "TODO", todo_path),
                patch.object(gitops, "git", side_effect=self.make_fake_git(commands, staged=1)),
                redirect_stdout(io.StringIO()),
            ):
                tasks.save_todo_safe(deque(["pending one"]), ["finished"])

            self.assertEqual(
                todo_path.read_text(),
                "# Tasks\n\n- [ ] pending one\n- [x] finished\n",
            )
            commit = next(cmd for cmd in commands if cmd[1] == "commit")
            self.assertIn("todo: 1 pending, 1 done", commit)
            self.assertIn(
                "Co-authored-by: formal-methods-loop <formal-methods-loop@example.com>", commit
            )

    def test_unchanged_todo_is_not_committed(self):
        with tempfile.TemporaryDirectory() as directory:
            todo_path = Path(directory) / "todo.md"
            commands = []
            with (
                patch.object(tasks, "TODO", todo_path),
                patch.object(gitops, "git", side_effect=self.make_fake_git(commands, staged=0)),
                redirect_stdout(io.StringIO()),
            ):
                tasks.save_todo_safe(deque(["pending one"]), [])

            self.assertFalse([cmd for cmd in commands if cmd[1] == "commit"])

    def test_commit_failure_is_logged_not_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            todo_path = Path(directory) / "todo.md"
            with (
                patch.object(tasks, "TODO", todo_path),
                patch.object(gitops, "git", side_effect=TaskFailure("git is broken")),
                redirect_stdout(io.StringIO()) as captured,
            ):
                tasks.save_todo_safe(deque(["one"]), [])

            self.assertIn("could not commit", captured.getvalue())

    def test_todo_commit_is_skipped_after_network_error(self):
        with tempfile.TemporaryDirectory() as directory:
            todo_path = Path(directory) / "todo.md"
            commands = []
            tasks.note_network_error()
            try:
                with (
                    patch.object(tasks, "TODO", todo_path),
                    patch.object(
                        gitops, "git", side_effect=self.make_fake_git(commands, staged=1)
                    ),
                    redirect_stdout(io.StringIO()) as captured,
                ):
                    tasks.save_todo_safe(deque(["pending one"]), [])
            finally:
                tasks.reset_network_error()

            self.assertFalse([cmd for cmd in commands if cmd[1] == "commit"])
            self.assertIn(
                "skipping todo.md commit after network error", captured.getvalue()
            )
            self.assertEqual(todo_path.read_text(), "# Tasks\n\n- [ ] pending one\n")


if __name__ == "__main__":
    unittest.main()