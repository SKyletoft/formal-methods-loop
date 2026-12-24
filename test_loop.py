import io
import json
import os
import sys
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agda
import errors
import gitops
import loop
import maki
import tasks
import workflow


class TaskParsingTests(unittest.TestCase):
    def test_parses_only_list_items(self):
        text = "No issues found.\n- [ ] one\n1. two\n* [ ] three\n"
        self.assertEqual(tasks.parse_task_lines(text), ["one", "two", "three"])

    def test_ignores_empty_list_items(self):
        self.assertEqual(tasks.parse_task_lines("- [ ]\n- [ ]   \nplain text\n"), [])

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


class TriageTests(unittest.TestCase):
    def test_retries_unusable_triage_response(self):
        with patch.object(
            workflow, "maki_plan", side_effect=["I cannot decide", "- [ ] first\n- [ ] second"]
        ) as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(workflow.triage_task("task"), ["first", "second"])
        self.assertEqual(maki_plan.call_count, 2)
        self.assertIn("I cannot decide", maki_plan.call_args_list[1].args[0])

    def test_empty_triage_after_retries_returns_empty(self):
        with patch.object(workflow, "maki_plan", return_value="not a task list") as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(workflow.triage_task("task"), [])
        self.assertEqual(maki_plan.call_count, workflow.MAX_ATTEMPTS)


class LoopTests(unittest.TestCase):
    def test_triage_without_subtasks_moves_task_to_back_of_queue(self):
        todo = deque(["bad task", "good task"])
        done = []
        triage_calls = []
        processed = []

        def triage(task):
            triage_calls.append(task)
            if task == "bad task" and triage_calls.count(task) == 1:
                return []
            return None

        def finalize(task, *args):
            processed.append(task)
            done.append(task)

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "triage_task", side_effect=triage),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "plan_task", return_value="plan"),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop()

        self.assertEqual(processed, ["good task", "bad task"])
        self.assertEqual(triage_calls, ["bad task", "good task", "bad task"])


class FinalizeTests(unittest.TestCase):
    def test_runs_cargo_fmt_with_nested_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "backend").mkdir()
            (worktree / "backend" / "Cargo.toml").write_text("[package]\n")
            calls = []
            completed = SimpleNamespace(returncode=0, stdout="", stderr="")

            def fake_run(cmd, cwd=None, check=True, env=None):
                calls.append(cmd)
                return completed

            with (
                patch.object(workflow, "check_base_branch"),
                patch.object(workflow, "spec_changes", return_value=[]),
                patch.object(workflow, "run", side_effect=fake_run),
                patch.object(workflow, "git", return_value=completed),
                patch.object(gitops, "git", return_value=completed),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
            ):
                workflow.finalize("task", worktree, "task/branch", "master", deque(), [])

        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[:5], ["nix", "develop", "--command", "cargo", "fmt"])
        self.assertEqual(cmd[cmd.index("--manifest-path") + 1], "backend/Cargo.toml")


class ArgumentTests(unittest.TestCase):
    def test_parses_model_and_thinking_level(self):
        options = loop.parse_args(["--model", "openrouter/test-model", "--thinking", "high"])
        self.assertEqual(options.model, "openrouter/test-model")
        self.assertEqual(options.thinking, "high")

    def test_accepts_numeric_thinking_budget(self):
        options = loop.parse_args(["--thinking", "8192"])
        self.assertEqual(options.thinking, "8192")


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


class CommandOutputTests(unittest.TestCase):
    def test_run_prints_command_and_output(self):
        with redirect_stdout(io.StringIO()) as captured:
            gitops.run([sys.executable, "-c", "print('command output')"])
        output = captured.getvalue()
        self.assertIn("$", output)
        self.assertIn("command output", output)
        self.assertNotIn("'\"'\"'", output)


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


class CommitCoAuthorTests(unittest.TestCase):
    def test_commit_is_co_attributed_to_maki_and_bare_model_name(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").write_text("[package]\n")
            commands = []

            def fake_git(*args, cwd=None, check=True):
                commands.append(["git", *args])
                if args[:2] == ("diff", "--cached"):
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch.object(workflow, "check_base_branch"),
                patch.object(workflow, "spec_changes", return_value=[]),
                patch.object(workflow, "git", side_effect=fake_git),
                patch.object(gitops, "git", side_effect=fake_git),
                patch.object(
                    workflow, "run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")
                ),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
                patch.object(maki, "MAKI", SimpleNamespace(model="llama-cpp/qwen4-35b-a3b-ud-iq4_xs")),
            ):
                workflow.finalize("task", worktree, "task/branch", "master", deque(), [])

        commit = next(cmd for cmd in commands if cmd[1] == "commit")
        self.assertIn(
            "Co-authored-by: maki@qwen4-35b-a3b-ud-iq4_xs <maki@qwen4-35b-a3b-ud-iq4_xs>", commit
        )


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
            self.assertIn("Co-authored-by: formal-methods-loop <formal-methods-loop>", commit)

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
                patch.object(gitops, "git", side_effect=errors.TaskFailure("git is broken")),
                redirect_stdout(io.StringIO()) as captured,
            ):
                tasks.save_todo_safe(deque(["one"]), [])

            self.assertIn("could not commit", captured.getvalue())


class ProofSpecGateTests(unittest.TestCase):
    SPEC = (
        "module Interface where\n"
        "\n"
        "record Account : Set where\n"
        "  field\n"
        "    handle : Set\n"
        "    posts : Set\n"
    )

    def make_worktree(self, proofs):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        worktree = Path(directory.name)
        (worktree / "spec").mkdir()
        (worktree / "spec" / "Interface.agda").write_text(self.SPEC)
        for name, text in proofs.items():
            path = worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return worktree

    def test_proof_referencing_spec_passes(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "open import Interface\n"
                "\n"
                "account-handle : Account → Set\n"
                "account-handle account = handle account\n"
            ),
        })
        self.assertEqual(
            agda.proof_spec_violations(worktree, ["backend/ImplProofs.agda"]), []
        )

    def test_unrelated_proof_is_rejected(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "open import Interface\n"
                "\n"
                "unrelated : Set\n"
                "unrelated = Set\n"
            ),
        })
        violations = agda.proof_spec_violations(worktree, ["backend/ImplProofs.agda"])
        self.assertEqual(len(violations), 1)
        self.assertIn("unrelated", violations[0])

    def test_helper_used_by_spec_proof_is_allowed(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "open import Interface\n"
                "\n"
                "identity : Set → Set\n"
                "identity thing = thing\n"
                "\n"
                "account-handle : Account → Set\n"
                "account-handle account = identity (handle account)\n"
            ),
        })
        self.assertEqual(
            agda.proof_spec_violations(worktree, ["backend/ImplProofs.agda"]), []
        )

    def test_transitive_helpers_are_allowed(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "open import Interface\n"
                "\n"
                "helper-a : Set → Set\n"
                "helper-a thing = thing\n"
                "\n"
                "helper-b : Set → Set\n"
                "helper-b thing = helper-a thing\n"
                "\n"
                "account-handle : Account → Set\n"
                "account-handle account = handle (helper-b account)\n"
            ),
        })
        self.assertEqual(
            agda.proof_spec_violations(worktree, ["backend/ImplProofs.agda"]), []
        )

    def test_unused_helper_is_rejected(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "open import Interface\n"
                "\n"
                "unused-helper : Set → Set\n"
                "unused-helper thing = thing\n"
                "\n"
                "account-handle : Account → Set\n"
                "account-handle account = handle account\n"
            ),
        })
        violations = agda.proof_spec_violations(worktree, ["backend/ImplProofs.agda"])
        self.assertEqual(len(violations), 1)
        self.assertIn("unused-helper", violations[0])

    def test_comments_do_not_count_as_spec_references(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "-- about Account and handle\n"
                "unrelated : Set\n"
                "unrelated = Set\n"
            ),
        })
        violations = agda.proof_spec_violations(worktree, ["backend/ImplProofs.agda"])
        self.assertEqual(len(violations), 1)
        self.assertIn("unrelated", violations[0])

    def test_reference_from_unchanged_file_covers_new_helper(self):
        worktree = self.make_worktree({
            "backend/Helpers.agda": (
                "module Helpers where\n"
                "\n"
                "identity : Set → Set\n"
                "identity thing = thing\n"
            ),
            "backend/OldProofs.agda": (
                "module OldProofs where\n"
                "\n"
                "open import Interface\n"
                "open import Helpers\n"
                "\n"
                "account-handle : Account → Set\n"
                "account-handle account = identity (handle account)\n"
            ),
        })
        self.assertEqual(
            agda.proof_spec_violations(worktree, ["backend/Helpers.agda"]), []
        )

    def test_unchanged_violating_files_are_not_flagged(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "unrelated : Set\n"
                "unrelated = Set\n"
            ),
        })
        self.assertEqual(agda.proof_spec_violations(worktree, []), [])

    def test_changed_agda_files_lists_modified_and_untracked(self):
        def fake_git(*args, cwd=None, check=True):
            if args[:2] == ("diff", "--name-only"):
                stdout = "backend/ImplProofs.agda\nspec/Twitter.agda\n"
            else:
                stdout = "backend/New.agda\n"
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        with patch.object(gitops, "git", side_effect=fake_git):
            self.assertEqual(
                agda.changed_agda_files(Path("/tmp")),
                ["backend/ImplProofs.agda", "backend/New.agda"],
            )

    def test_proof_gate_failure_is_retried_with_feedback(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]) as execute,
                patch.object(
                    workflow,
                    "proof_spec_violations",
                    side_effect=[["backend/ImplProofs.agda: 'x' proves nothing against the spec"], []],
                ),
                patch.object(
                    workflow, "changed_agda_files", return_value=["backend/ImplProofs.agda"]
                ),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(workflow, "maki_check", return_value="looks good") as check,
                patch.object(workflow, "jev", return_value="accept"),
                redirect_stdout(io.StringIO()),
            ):
                workflow.execute_and_review(
                    "task",
                    "plan",
                    worktree,
                    "tests/proofs",
                    "exec prompt",
                    "review prompt",
                    "accept?",
                    check_proofs=True,
                )

        self.assertEqual(execute.call_count, 2)
        self.assertIn("proves nothing against the spec", execute.call_args_list[1].args[0])
        self.assertEqual(check.call_count, 1)


class FailureHandlingTests(unittest.TestCase):
    def test_failing_command_raises_task_failure(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(errors.TaskFailure):
                gitops.run([sys.executable, "-c", "raise SystemExit(1)"])

    def test_task_failure_reverts_and_requeues_then_succeeds(self):
        todo = deque(["flaky task"])
        done = []
        processed = []

        def finalize(task, *args):
            processed.append(task)
            done.append(task)

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "plan_task", side_effect=[errors.TaskFailure("boom"), "plan"]),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop()

        revert.assert_called_once_with("flaky task", "master")
        self.assertEqual(processed, ["flaky task"])

    def test_specfix_requeues_and_retries_task(self):
        todo = deque(["impossible task"])
        done = []
        processed = []

        def finalize(task, *args):
            processed.append(task)

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "plan_task", side_effect=[errors.SpecFix("spec broken"), "plan"]),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop()

        revert.assert_called_once_with("impossible task", "master")
        self.assertEqual(processed, ["impossible task"])

    def test_idle_scan_failure_is_retried_not_treated_as_done(self):
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(deque(), [])),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(
                workflow, "idle_tasks", side_effect=[errors.TaskFailure("maki down"), []]
            ) as idle,
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop()
        self.assertEqual(idle.call_count, 2)


if __name__ == "__main__":
    unittest.main()
