import asyncio
import io
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import display
import gitops
import maki
import prompts
import tasks
import workflow
from errors import ConnectionFailure, SpecFix, TaskFailure, TaskRejected

PASTED_TESTS_PROOFS_REPLY = """Complete. Summary of what was done and verified:

## Change

**New file: `backend/tests/classic.rs`** (the only change; no production code, spec, `todo.md`, or `ImplProofs.agda` touched).

## Verification

- `cargo test --test classic` -> 4 failures, all 404 (expected RED state).
- `cargo test --no-fail-fast` -> lib 61, network 7, properties 49, timeline 3, doctests; only the intended `classic` suite fails. No other suite affected.

Not ALREADY_IMPLEMENTED (routes absent), no SPEC_FIX needed (no spec properties involved), not committed (per the working agreement).

done
"""


class TriageTests(unittest.IsolatedAsyncioTestCase):
    async def test_triage_uses_review_model_role(self):
        with patch.object(workflow, "maki_plan", return_value="yes") as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertIsNone(await workflow.triage_task("task"))
        self.assertEqual(maki_plan.call_args.kwargs.get("role"), "review")

    async def test_retries_unusable_triage_response(self):
        with patch.object(
            workflow, "maki_plan", side_effect=["I cannot decide", "- [ ] first\n- [ ] second"]
        ) as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(await workflow.triage_task("task"), ["first", "second"])
        self.assertEqual(maki_plan.call_count, 2)
        self.assertIn("I cannot decide", maki_plan.call_args_list[1].args[0])

    async def test_empty_triage_after_retries_returns_empty(self):
        with patch.object(workflow, "maki_plan", return_value="not a task list") as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(await workflow.triage_task("task"), [])
        self.assertEqual(maki_plan.call_count, workflow.MAX_ATTEMPTS)

    async def test_flagged_task_skips_size_question_and_requires_split(self):
        task = tasks.mark_for_split("huge task")
        with patch.object(
            workflow, "maki_plan", side_effect=["yes", "- [ ] first\n- [ ] second"]
        ) as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(await workflow.triage_task(task), ["first", "second"])
        self.assertEqual(maki_plan.call_count, 2)
        first = maki_plan.call_args_list[0].args[0]
        second = maki_plan.call_args_list[1].args[0]
        self.assertNotIn("reasonable in size", first)
        self.assertNotIn("optional", first)
        self.assertNotIn("yes", first)
        self.assertIn("must be split into smaller tasks", first)
        self.assertIn("Reply only with '- [ ] <title>' lines.", second)
        self.assertNotIn("'yes'", second)

    async def test_flagged_task_never_accepts_yes(self):
        with patch.object(workflow, "maki_plan", return_value="yes") as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    await workflow.triage_task(tasks.mark_for_split("task")), []
                )
        self.assertEqual(maki_plan.call_count, workflow.MAX_ATTEMPTS)

    async def test_triage_filters_pointless_read_only_task(self):
        with patch.object(workflow, "maki_plan", return_value="pointless") as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(await workflow.triage_task("read the spec"), workflow.POINTLESS)
        self.assertIn("pointless", maki_plan.call_args.args[0])
        self.assertIn("read anything", maki_plan.call_args.args[0])

    async def test_triage_accepts_yes_glued_to_narration(self):
        reply = (
            "The `Arbitrary` impl appears to already exist at line 2345. "
            "Let me verify the generator.\n\n"
            'Checking the IDs... (especially "positive" IDs).`yes`'
        )
        with patch.object(workflow, "maki_plan", return_value=reply) as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertIsNone(await workflow.triage_task("task"))
        self.assertEqual(maki_plan.call_count, 1)

    async def test_triage_filters_pointless_forms(self):
        for answer in [
            "pointless",
            "`pointless`",
            "Pointless: read-only task.",
            "The task only reads the spec. pointless",
        ]:
            with self.subTest(answer=answer):
                with patch.object(workflow, "maki_plan", return_value=answer):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(
                            await workflow.triage_task("task"), workflow.POINTLESS
                        )

    async def test_triage_retries_pointless_prose(self):
        with patch.object(
            workflow, "maki_plan", return_value="This task is pointless."
        ) as maki_plan:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(await workflow.triage_task("task"), [])
        self.assertEqual(maki_plan.call_count, workflow.MAX_ATTEMPTS)


class VerdictTests(unittest.IsolatedAsyncioTestCase):
    def test_verdict_accepts_narration_and_markdown(self):
        cases = [
            ("yes", "yes"),
            ("yes", "**Yes**"),
            ("yes", "`yes`"),
            ("yes", "Yes."),
            ("yes", "Yes.\n\nAll questions covered."),
            (
                "yes",
                "The `Arbitrary` impl appears to already exist. Let me check.\n\n"
                'Checking the generator... (especially "positive" IDs).`yes`',
            ),
            ("no", "I vote no"),
            ("accept", "The diff is small. accept"),
            ("reject", "This diverges from the plan. reject"),
        ]
        for word, answer in cases:
            with self.subTest(word=word, answer=answer):
                self.assertTrue(workflow._verdict(answer, word))

    def test_verdict_rejects_prose_containing_the_word(self):
        cases = [
            ("yes", "The plan is complete."),
            ("no", "There is no test for this."),
            ("no", "nope"),
            ("no", "node.js is fine"),
            ("accept", "The plan is not acceptable."),
        ]
        for word, answer in cases:
            with self.subTest(word=word, answer=answer):
                self.assertFalse(workflow._verdict(answer, word))

    def test_pointless_corpus(self):
        for answer in [
            "pointless",
            "`pointless`",
            "- pointless",
            "Pointless: read-only task.",
            "The task only reads the spec. pointless",
        ]:
            with self.subTest(answer=answer):
                self.assertTrue(workflow._pointless(answer))
        for answer in ["This task is pointless.", "The decoder is pointless-free."]:
            with self.subTest(answer=answer):
                self.assertFalse(workflow._pointless(answer))

    def test_spec_fix_corpus(self):
        for output in [
            "SPEC_FIX: the property is unprovable",
            "Done. SPEC_FIX: the spec needs a change",
            "SPEC-FIX: the spec needs a change",
            "SPEC FIX: impossible as written",
            "- **SPEC_FIX**: the property is unprovable",
        ]:
            with self.subTest(output=output):
                self.assertIsNotNone(workflow.SPEC_FIX_RE.search(output))
        for output in [
            "no spec fix needed",
            "no SPEC_FIX needed",
            "Not ALREADY_IMPLEMENTED (routes absent), no SPEC_FIX needed.",
            "specification",
            "done",
            PASTED_TESTS_PROOFS_REPLY,
        ]:
            with self.subTest(output=output):
                self.assertIsNone(workflow.SPEC_FIX_RE.search(output))

    async def test_decision_accepts_verdict_glued_to_narration(self):
        asked = []

        async def ask(prompt, cwd=None):
            asked.append(prompt)
            return "I checked the diff against the plan. accept"

        verdict = await workflow.ask_decision("Accept?", ask, None, "accept", "reject")
        self.assertEqual(verdict, "accept")
        self.assertEqual(len(asked), 1)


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
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", return_value="plan"),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop(max_parallel=1)

        self.assertEqual(processed, ["good task", "bad task"])
        self.assertEqual(triage_calls, ["bad task", "good task", "bad task"])


class FinalizeTests(unittest.IsolatedAsyncioTestCase):
    async def test_runs_cargo_fmt_with_nested_manifest(self):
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
                await workflow.finalize(
                    "task", worktree, "task/branch", "master", deque(), []
                )

        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[:5], ["nix", "develop", "--command", "cargo", "fmt"])
        self.assertEqual(cmd[cmd.index("--manifest-path") + 1], "backend/Cargo.toml")


class CommitCoAuthorTests(unittest.IsolatedAsyncioTestCase):
    async def test_commit_is_co_attributed_to_maki_and_bare_model_name(self):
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
                    workflow,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                ),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
                patch.object(
                    maki,
                    "MAKI",
                    SimpleNamespace(model="llama-cpp/qwen4-35b-a3b-ud-iq4_xs"),
                ),
            ):
                await workflow.finalize(
                    "task", worktree, "task/branch", "master", deque(), []
                )

        commit = next(cmd for cmd in commands if cmd[1] == "commit")
        self.assertIn(
            "Co-authored-by: maki@qwen4-35b-a3b-ud-iq4_xs <maki@qwen4-35b-a3b-ud-iq4_xs>", commit
        )

    async def test_commit_credits_all_models_as_co_authors(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").write_text("[package]\n")
            commands = []

            def fake_git(*args, cwd=None, check=True):
                commands.append(["git", *args])
                if args[:2] == ("diff", "--cached"):
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            models = [
                "openrouter/plan-model",
                "openrouter/impl-model",
                "openrouter/review-model",
            ]
            with (
                patch.object(workflow, "check_base_branch"),
                patch.object(workflow, "spec_changes", return_value=[]),
                patch.object(workflow, "git", side_effect=fake_git),
                patch.object(gitops, "git", side_effect=fake_git),
                patch.object(
                    workflow,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                ),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
                patch.object(
                    maki,
                    "MAKI",
                    SimpleNamespace(model=models[0], all_models=lambda: models),
                ),
            ):
                await workflow.finalize(
                    "task", worktree, "task/branch", "master", deque(), []
                )

        commit = next(cmd for cmd in commands if cmd[1] == "commit")
        for name in ("plan-model", "impl-model", "review-model"):
            self.assertIn(
                f"Co-authored-by: maki@{name} <maki@{name}>",
                commit,
            )

    async def test_model_commit_without_trailer_is_tagged_before_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").write_text("[package]\n")
            commands = []

            def fake_git(*args, cwd=None, check=True):
                commands.append(["git", *args])
                if args[:2] == ("log", "--format=%B%x00"):
                    return SimpleNamespace(
                        returncode=0,
                        stdout="Implement the task\n\0",
                        stderr="",
                    )
                if args[:2] == ("diff", "--cached"):
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch.object(workflow, "check_base_branch"),
                patch.object(workflow, "spec_changes", return_value=[]),
                patch.object(workflow, "git", side_effect=fake_git),
                patch.object(gitops, "git", side_effect=fake_git),
                patch.object(
                    workflow,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                ),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
                patch.object(
                    maki,
                    "MAKI",
                    SimpleNamespace(model="llama-cpp/qwen4-35b-a3b-ud-iq4_xs"),
                ),
            ):
                await workflow.finalize(
                    "task", worktree, "task/branch", "master", deque(), []
                )

        rebase = next(cmd for cmd in commands if cmd[1] == "rebase")
        self.assertIn("git commit --amend --no-edit --trailer", " ".join(rebase))
        self.assertIn(
            "Co-authored-by: maki@qwen4-35b-a3b-ud-iq4_xs <maki@qwen4-35b-a3b-ud-iq4_xs>",
            " ".join(rebase),
        )

    async def test_all_missing_model_trailers_are_added_on_rebase(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").write_text("[package]\n")
            commands = []

            def fake_git(*args, cwd=None, check=True):
                commands.append(["git", *args])
                if args[:2] == ("log", "--format=%B%x00"):
                    return SimpleNamespace(
                        returncode=0,
                        stdout="Implement the task\n\0",
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            models = [
                "openrouter/plan-model",
                "openrouter/impl-model",
                "openrouter/review-model",
            ]
            with (
                patch.object(workflow, "check_base_branch"),
                patch.object(workflow, "spec_changes", return_value=[]),
                patch.object(workflow, "git", side_effect=fake_git),
                patch.object(gitops, "git", side_effect=fake_git),
                patch.object(
                    workflow,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                ),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
                patch.object(
                    maki,
                    "MAKI",
                    SimpleNamespace(model=models[0], all_models=lambda: models),
                ),
            ):
                await workflow.finalize(
                    "task", worktree, "task/branch", "master", deque(), []
                )

        rebase = " ".join(next(cmd for cmd in commands if cmd[1] == "rebase"))
        for name in ("plan-model", "impl-model", "review-model"):
            self.assertIn(
                f"Co-authored-by: maki@{name} <maki@{name}>",
                rebase,
            )

    async def test_branch_is_rebased_when_base_advanced_before_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            (worktree / "Cargo.toml").write_text("[package]\n")
            commands = []

            def fake_git(*args, cwd=None, check=True):
                commands.append(["git", *args])
                if args[:2] == ("merge-base", "--is-ancestor"):
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                if args[:2] == ("log", "--format=%B%x00"):
                    return SimpleNamespace(
                        returncode=0,
                        stdout=(
                            "Implement the task\n\n"
                            "Co-authored-by: maki@qwen <maki@qwen>\n\0"
                        ),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch.object(workflow, "check_base_branch"),
                patch.object(workflow, "spec_changes", return_value=[]),
                patch.object(workflow, "git", side_effect=fake_git),
                patch.object(gitops, "git", side_effect=fake_git),
                patch.object(
                    workflow,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                ),
                patch.object(tasks, "save_todo"),
                patch.object(tasks, "commit_todo"),
                patch.object(maki, "MAKI", SimpleNamespace(model="llama-cpp/qwen")),
            ):
                await workflow.finalize(
                    "task", worktree, "task/branch", "master", deque(), []
                )

        rebase_index = next(
            index
            for index, cmd in enumerate(commands)
            if cmd[:3] == ["git", "rebase", "master"]
        )
        merge_index = next(
            index for index, cmd in enumerate(commands) if cmd[:2] == ["git", "merge"]
        )
        self.assertLess(rebase_index, merge_index)


class ExecuteAndReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_proof_gate_failure_is_retried_with_feedback(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]) as execute,
                patch.object(
                    workflow,
                    "proof_spec_violations",
                    side_effect=[
                        ["backend/ImplProofs.agda: 'x' proves nothing against the spec"],
                        [],
                    ],
                ),
                patch.object(
                    workflow, "changed_agda_files", return_value=["backend/ImplProofs.agda"]
                ),
                patch.object(workflow, "static_check_violations", return_value=[]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow, "maki_check", side_effect=["looks good", "accept"]
                ) as check,
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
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
        self.assertNotIn("exec prompt", execute.call_args_list[1].args[0])
        self.assertFalse(execute.call_args_list[0].kwargs.get("resume", False))
        self.assertTrue(execute.call_args_list[1].kwargs["resume"])
        self.assertEqual(
            execute.call_args_list[0].kwargs["session_id"],
            execute.call_args_list[1].kwargs["session_id"],
        )
        self.assertEqual(check.call_count, 2)

    async def test_first_attempt_thinking_override_is_dropped_after_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]) as execute,
                patch.object(workflow, "static_check_violations", side_effect=[["bad"], []]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(workflow, "maki_check", side_effect=["looks good", "accept"]),
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task",
                    "plan",
                    worktree,
                    "implementation",
                    "exec prompt",
                    "review prompt",
                    "accept?",
                    first_attempt_thinking="low",
                )

        self.assertEqual(execute.call_args_list[0].kwargs.get("thinking"), "low")
        self.assertNotIn("thinking", execute.call_args_list[1].kwargs)

    async def test_static_check_failure_skips_review_and_retries_with_feedback(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]) as execute,
                patch.object(
                    workflow,
                    "static_check_violations",
                    side_effect=[["cargo clippy failed:\nwarning: unused"], []],
                ) as static_checks,
                patch.object(workflow, "snapshot_worktree", return_value=("", {})) as snapshot,
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow, "maki_check", side_effect=["looks good", "accept"]
                ) as check,
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task",
                    "plan",
                    worktree,
                    "implementation",
                    "exec prompt",
                    "review prompt",
                    "accept?",
                )

        self.assertEqual(execute.call_count, 2)
        self.assertIn("cargo clippy failed", execute.call_args_list[1].args[0])
        self.assertFalse(execute.call_args_list[0].kwargs.get("resume", False))
        self.assertTrue(execute.call_args_list[1].kwargs["resume"])
        self.assertEqual(
            execute.call_args_list[0].kwargs["session_id"],
            execute.call_args_list[1].kwargs["session_id"],
        )
        self.assertFalse(static_checks.call_args_list[0].args[1])
        self.assertEqual(check.call_count, 2)
        self.assertEqual(snapshot.call_count, 1)

    async def test_review_rejection_continues_session_with_reviewer_message(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]) as execute,
                patch.object(workflow, "static_check_violations", return_value=[]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow,
                    "maki_check",
                    side_effect=["tests miss edge case", "reject", "fixed", "accept"],
                ),
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task", "plan", worktree, "implementation",
                    "exec prompt", "review prompt", "accept?",
                )

        self.assertEqual(execute.call_count, 2)
        first, second = execute.call_args_list
        self.assertFalse(first.kwargs.get("resume", False))
        self.assertTrue(second.kwargs["resume"])
        self.assertEqual(first.kwargs["session_id"], second.kwargs["session_id"])
        self.assertTrue(first.kwargs["session_id"])
        self.assertIn("tests miss edge case", second.args[0])
        self.assertIn("reviewer rejected", second.args[0])
        self.assertNotIn("exec prompt", second.args[0])

    async def test_reprompts_reviewer_on_unclear_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(workflow, "maki_execute", side_effect=["done"]) as execute,
                patch.object(workflow, "static_check_violations", return_value=[]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow,
                    "maki_check",
                    side_effect=["review text", "not sure", "accept"],
                ) as check,
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task",
                    "plan",
                    worktree,
                    "implementation",
                    "exec prompt",
                    "review prompt",
                    "accept?",
                )

        self.assertEqual(execute.call_count, 1)
        self.assertEqual(check.call_count, 3)
        self.assertIn("not sure", check.call_args_list[2].args[0])

    async def test_already_implemented_allows_passing_tests_and_skips_impl(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            with (
                patch.object(
                    workflow,
                    "maki_execute",
                    return_value="ALREADY_IMPLEMENTED: the behavior exists",
                ),
                patch.object(
                    workflow, "static_check_violations", return_value=[]
                ) as static_checks,
                patch.object(workflow, "changed_agda_files", return_value=[]),
                patch.object(workflow, "proof_spec_violations", return_value=[]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow, "maki_check", side_effect=["looks good", "accept"]
                ) as check,
                redirect_stdout(io.StringIO()),
            ):
                result = await workflow.execute_and_review(
                    "task",
                    "plan",
                    worktree,
                    "tests/proofs",
                    "exec prompt",
                    "review prompt",
                    "accept?",
                    check_proofs=True,
                    expect_failing_tests=True,
                )

        self.assertEqual(result, workflow.ALREADY_IMPLEMENTED)
        self.assertFalse(static_checks.call_args.args[1])
        review_prompt = check.call_args_list[0].args[0]
        self.assertIn("already implemented", review_prompt)
        self.assertIn("production code", review_prompt)
        self.assertIn("Only tests and proofs", review_prompt)

    async def test_negated_markers_in_pasted_reply_do_not_trigger_specfix_or_skip_impl(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    workflow, "maki_execute", return_value=PASTED_TESTS_PROOFS_REPLY
                ),
                patch.object(
                    workflow, "static_check_violations", return_value=[]
                ) as static_checks,
                patch.object(workflow, "changed_agda_files", return_value=[]),
                patch.object(workflow, "proof_spec_violations", return_value=[]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow, "maki_check", side_effect=["looks good", "accept"]
                ) as check,
                redirect_stdout(io.StringIO()),
            ):
                result = await workflow.execute_and_review(
                    "task",
                    "plan",
                    Path(directory),
                    "tests/proofs",
                    "exec prompt",
                    "review prompt",
                    "accept?",
                    check_proofs=True,
                    expect_failing_tests=True,
                )

        self.assertIsNone(result)
        self.assertEqual(static_checks.call_count, 1)
        self.assertTrue(static_checks.call_args.args[1])
        self.assertEqual(check.call_count, 2)
        review_prompt = check.call_args_list[0].args[0]
        self.assertNotIn(prompts.ALREADY_IMPLEMENTED_REVIEW, review_prompt)

    async def test_deviant_already_implemented_markers_are_detected(self):
        deviant_replies = [
            "ALREADY_IMPLEMENTED",
            "**ALREADY_IMPLEMENTED**",
            "`ALREADY_IMPLEMENTED`",
            "done\n\nALREADY_IMPLEMENTED",
            "done\n\n**ALREADY_IMPLEMENTED**",
            "I checked the tests: they cover the decoder. ALREADY_IMPLEMENTED",
            "- ALREADY_IMPLEMENTED",
            "✅ ALREADY_IMPLEMENTED",
            "ALREADY-IMPLEMENTED",
            "ALREADY IMPLEMENTED",
        ]
        for reply in deviant_replies:
            with self.subTest(reply=reply):
                with tempfile.TemporaryDirectory() as directory:
                    with (
                        patch.object(workflow, "maki_execute", return_value=reply),
                        patch.object(
                            workflow, "static_check_violations", return_value=[]
                        ) as static_checks,
                        patch.object(workflow, "changed_agda_files", return_value=[]),
                        patch.object(workflow, "proof_spec_violations", return_value=[]),
                        patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                        patch.object(workflow, "ensure_worktree_unchanged"),
                        patch.object(
                            workflow, "maki_check", side_effect=["looks good", "accept"]
                        ),
                        redirect_stdout(io.StringIO()),
                    ):
                        result = await workflow.execute_and_review(
                            "task",
                            "plan",
                            Path(directory),
                            "tests/proofs",
                            "exec prompt",
                            "review prompt",
                            "accept?",
                            check_proofs=True,
                            expect_failing_tests=True,
                        )
                self.assertEqual(result, workflow.ALREADY_IMPLEMENTED)
                self.assertFalse(static_checks.call_args.args[1])

    async def test_first_attempt_forks_exploration_session(self):
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]) as execute,
                patch.object(workflow, "static_check_violations", side_effect=[["bad"], []]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow, "maki_check", side_effect=["looks good", "accept"]
                ),
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task", "plan", Path(directory), "implementation",
                    "exec prompt", "review prompt", "accept?",
                    exploration_id="explore-1",
                )
        first, second = execute.call_args_list
        self.assertEqual(first.kwargs["session_id"], "explore-1")
        self.assertTrue(first.kwargs["fork_id"])
        self.assertNotIn("resume", first.kwargs)
        self.assertEqual(second.kwargs["session_id"], first.kwargs["fork_id"])
        self.assertTrue(second.kwargs["resume"])


class AlreadyImplementedMarkerTests(unittest.TestCase):
    def test_marker_positions_are_detected(self):
        for reply in [
            "ALREADY_IMPLEMENTED",
            "**ALREADY_IMPLEMENTED**",
            "`ALREADY_IMPLEMENTED`",
            "done\n\nALREADY_IMPLEMENTED",
            "done\n\n**ALREADY_IMPLEMENTED**",
            "I checked the tests: they cover the decoder. ALREADY_IMPLEMENTED",
            "- ALREADY_IMPLEMENTED",
            "✅ ALREADY_IMPLEMENTED",
            "ALREADY-IMPLEMENTED",
            "ALREADY IMPLEMENTED",
            "* ALREADY IMPLEMENTED",
        ]:
            with self.subTest(reply=reply):
                self.assertIsNotNone(workflow.ALREADY_IMPLEMENTED_RE.search(reply))

    def test_prose_mention_is_not_a_marker(self):
        for reply in [
            "The decoder is already implemented in the stub.",
            "Not ALREADY_IMPLEMENTED (routes absent)",
            "Not ALREADY_IMPLEMENTED (routes absent), no SPEC_FIX needed.",
            "done",
            PASTED_TESTS_PROOFS_REPLY,
        ]:
            with self.subTest(reply=reply):
                self.assertIsNone(workflow.ALREADY_IMPLEMENTED_RE.search(reply))

    def test_space_form_only_matches_at_reply_start(self):
        self.assertIsNotNone(
            workflow.ALREADY_IMPLEMENTED_RE.search("* ALREADY IMPLEMENTED")
        )
        self.assertIsNone(
            workflow.ALREADY_IMPLEMENTED_RE.search("done\n\nALREADY IMPLEMENTED")
        )


class PlanTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_reprompts_model_on_unclear_acceptance_answer(self):
        with (
            patch.object(
                workflow,
                "maki_plan",
                side_effect=["candidate", "maybe", "yes"],
            ) as plan,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(await workflow.plan_task("task", Path("/tmp")), "candidate")
        self.assertEqual(plan.call_count, 3)
        self.assertIn("maybe", plan.call_args_list[2].args[0])

    async def test_plan_acceptance_reviews_use_review_model_role(self):
        with (
            patch.object(workflow, "maki_plan", side_effect=["plan", "yes"]) as plan,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(await workflow.plan_task("task", Path("/tmp")), "plan")
        self.assertNotIn("role", plan.call_args_list[0].kwargs)
        self.assertEqual(plan.call_args_list[1].kwargs.get("role"), "review")

    async def test_plan_task_forks_exploration_session(self):
        with (
            patch.object(workflow, "maki_plan", side_effect=["plan", "yes"]) as plan,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                await workflow.plan_task("task", Path("/tmp"), exploration_id="explore-1"),
                "plan",
            )
        first = plan.call_args_list[0].kwargs
        self.assertEqual(first["session_id"], "explore-1")
        self.assertTrue(first["fork_id"])
        self.assertNotIn("resume", first)

    async def test_plan_task_retries_resume_the_fork(self):
        with (
            patch.object(
                workflow, "maki_plan", side_effect=["plan", "no", "plan", "yes"]
            ) as plan,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                await workflow.plan_task("task", Path("/tmp"), exploration_id="explore-1"),
                "plan",
            )
        fork_id = plan.call_args_list[0].kwargs["fork_id"]
        retry = plan.call_args_list[2]
        self.assertEqual(retry.kwargs["session_id"], fork_id)
        self.assertTrue(retry.kwargs["resume"])


class SessionStatsTests(unittest.IsolatedAsyncioTestCase):
    async def test_plan_decisions_update_submission_and_reject_counts(self):
        display.reset_session_stats()
        with (
            patch.object(
                workflow,
                "maki_plan",
                side_effect=["plan", "no", "plan", "yes"],
            ) as plan,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(await workflow.plan_task("task", Path("/tmp")), "plan")
        self.assertEqual(plan.call_count, 4)
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 1)
        self.assertEqual(display.SESSION_REJECTS_RETRY, 1)
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 0)

    async def test_review_decisions_update_submission_and_reject_counts(self):
        display.reset_session_stats()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(workflow, "maki_execute", side_effect=["done", "done"]),
                patch.object(workflow, "static_check_violations", side_effect=[["bad"], []]),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(workflow, "maki_check", side_effect=["review", "accept"]),
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task", "plan", Path(directory), "implementation",
                    "exec prompt", "review prompt", "accept?",
                )
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 1)
        self.assertEqual(display.SESSION_REJECTS_RETRY, 1)
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 0)

    async def test_plan_exhausts_initial_attempts_then_asks_reviewer(self):
        display.reset_session_stats()
        responses = ["plan", "no"] * workflow.MAX_ATTEMPTS + ["no"]
        with (
            patch.object(workflow, "maki_plan", side_effect=responses) as plan,
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(TaskRejected):
                await workflow.plan_task("task", Path("/tmp"))
        self.assertEqual(plan.call_count, workflow.MAX_ATTEMPTS * 2 + 1)
        self.assertIn("worth giving it one more go", plan.call_args_list[-1].args[0])
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 0)
        self.assertEqual(display.SESSION_REJECTS_RETRY, workflow.MAX_ATTEMPTS - 1)
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 1)

    async def test_plan_reviewer_can_grant_extra_attempts(self):
        display.reset_session_stats()
        responses = ["plan", "no"] * workflow.MAX_ATTEMPTS + ["yes", "new plan", "yes"]
        with (
            patch.object(workflow, "maki_plan", side_effect=responses) as plan,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                await workflow.plan_task("task", Path("/tmp")), "new plan"
            )
        self.assertEqual(
            plan.call_count, workflow.MAX_ATTEMPTS * 2 + 1 + 2
        )
        self.assertIn("worth giving it one more go", plan.call_args_list[-3].args[0])
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 1)
        self.assertEqual(
            display.SESSION_REJECTS_RETRY, workflow.MAX_ATTEMPTS
        )
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 0)

    async def test_exhausted_static_check_rejections_count_as_aborted(self):
        display.reset_session_stats()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    workflow,
                    "maki_execute",
                    side_effect=["done"] * workflow.MAX_ATTEMPTS,
                ) as execute,
                patch.object(
                    workflow, "static_check_violations", return_value=[["bad"]]
                ),
                patch.object(workflow, "maki_check", side_effect=["no"]) as check,
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(TaskRejected):
                    await workflow.execute_and_review(
                        "task", "plan", Path(directory), "implementation",
                        "exec prompt", "review prompt", "accept?",
                    )
        self.assertEqual(execute.call_count, workflow.MAX_ATTEMPTS)
        self.assertEqual(check.call_count, 1)
        self.assertIn("worth giving it one more go", check.call_args.args[0])
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 0)
        self.assertEqual(display.SESSION_REJECTS_RETRY, workflow.MAX_ATTEMPTS - 1)
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 1)

    async def test_reviewer_can_grant_extra_attempts(self):
        display.reset_session_stats()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    workflow,
                    "maki_execute",
                    side_effect=["done"] * (workflow.MAX_ATTEMPTS + 1),
                ) as execute,
                patch.object(
                    workflow,
                    "static_check_violations",
                    side_effect=[["bad"]] * workflow.MAX_ATTEMPTS + [[]],
                ),
                patch.object(workflow, "snapshot_worktree", return_value=("", {})),
                patch.object(workflow, "ensure_worktree_unchanged"),
                patch.object(
                    workflow,
                    "maki_check",
                    side_effect=["yes", "looks good", "accept"],
                ) as check,
                redirect_stdout(io.StringIO()),
            ):
                await workflow.execute_and_review(
                    "task", "plan", Path(directory), "implementation",
                    "exec prompt", "review prompt", "accept?",
                )
        self.assertEqual(execute.call_count, workflow.MAX_ATTEMPTS + 1)
        self.assertEqual(check.call_count, 3)
        self.assertIn("worth giving it one more go", check.call_args_list[0].args[0])
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 1)
        self.assertEqual(display.SESSION_REJECTS_RETRY, workflow.MAX_ATTEMPTS)
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 0)

    async def test_extra_attempts_exhausted_aborts_without_asking_again(self):
        display.reset_session_stats()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    workflow,
                    "maki_execute",
                    side_effect=["done"]
                    * (workflow.MAX_ATTEMPTS + workflow.EXTRA_ATTEMPTS),
                ) as execute,
                patch.object(
                    workflow, "static_check_violations", return_value=[["bad"]]
                ),
                patch.object(workflow, "maki_check", side_effect=["yes"]) as check,
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(TaskRejected):
                    await workflow.execute_and_review(
                        "task", "plan", Path(directory), "implementation",
                        "exec prompt", "review prompt", "accept?",
                    )
        self.assertEqual(
            execute.call_count, workflow.MAX_ATTEMPTS + workflow.EXTRA_ATTEMPTS
        )
        self.assertEqual(check.call_count, 1)
        self.assertEqual(display.SESSION_SUBMISSIONS_OK, 0)
        self.assertEqual(
            display.SESSION_REJECTS_RETRY,
            workflow.MAX_ATTEMPTS + workflow.EXTRA_ATTEMPTS - 1,
        )
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 1)


class RunTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_tracks_task_stage_and_running_count(self):
        seen = {}

        async def triage(task):
            seen["triage"] = display.session_status()
            return None

        async def explore(prompt, cwd=None, session_id=None):
            seen["explore"] = display.session_status()
            seen["explore_session"] = session_id
            return ""

        async def plan(task, worktree, exploration_id=None):
            seen["plan"] = display.session_status()
            seen["plan_exploration"] = exploration_id
            return "plan"

        async def execute(*args, **kwargs):
            seen.setdefault("execute", []).append(display.session_status())
            seen.setdefault("execute_explorations", []).append(
                kwargs.get("exploration_id")
            )

        async def finalize(*args, **kwargs):
            seen["finalize"] = display.session_status()

        display.reset_session_stats()
        with (
            display.running_task(),
            patch.object(workflow, "triage_task", side_effect=triage),
            patch.object(workflow, "maki_plan", side_effect=explore),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", side_effect=plan),
            patch.object(workflow, "execute_and_review", side_effect=execute),
            patch.object(workflow, "finalize", side_effect=finalize),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_task("task", "master", deque(), set(), [])

        self.assertIn("running=1", seen["triage"])
        self.assertIn("triage=1", seen["triage"])
        self.assertIn("running=1", seen["explore"])
        self.assertIn("explore=1", seen["explore"])
        self.assertNotIn("triage=", seen["explore"])
        self.assertIn("running=1", seen["plan"])
        self.assertIn("plan=1", seen["plan"])
        self.assertNotIn("triage=", seen["plan"])
        self.assertNotIn("explore=", seen["plan"])
        self.assertIn("tests/proofs=1", seen["execute"][0])
        self.assertIn("implementation=1", seen["execute"][1])
        self.assertIn("finalize=1", seen["finalize"])
        self.assertIn("running=0", display.session_status())
        self.assertTrue(seen["explore_session"])
        self.assertEqual(seen["plan_exploration"], seen["explore_session"])
        self.assertEqual(seen["execute_explorations"], [seen["explore_session"]] * 2)

    async def test_cross_backend_plan_and_impl_skip_exploration_fork(self):
        seen = {}

        async def explore(prompt, cwd=None, session_id=None):
            seen["explore"] = session_id
            return ""

        async def plan(task, worktree, exploration_id=None):
            seen["plan"] = exploration_id
            return "plan"

        async def execute(*args, **kwargs):
            seen.setdefault("execute", []).append(kwargs.get("exploration_id"))

        with (
            patch.object(maki, "MAKI", SimpleNamespace(same_backend=lambda a, b: False)),
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "maki_plan", side_effect=explore),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", side_effect=plan),
            patch.object(workflow, "execute_and_review", side_effect=execute),
            patch.object(workflow, "finalize"),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_task("task", "master", deque(), set(), [])

        self.assertTrue(seen["explore"])
        self.assertEqual(seen["plan"], seen["explore"])
        self.assertEqual(seen["execute"], [None, None])

    async def test_cargo_docs_run_in_background_during_exploration(self):
        events = []
        docs_started = threading.Event()
        docs_finished = threading.Event()

        def docs(worktree):
            events.append(("docs-start", worktree))
            docs_started.set()
            allow_finish.wait(5)
            docs_finished.set()
            events.append(("docs-end", worktree))

        async def explore(prompt, cwd=None, session_id=None):
            await asyncio.sleep(0.01)
            self.assertTrue(docs_started.is_set())
            self.assertFalse(docs_finished.is_set())
            events.append(("explore", cwd))
            allow_finish.set()
            return ""

        allow_finish = threading.Event()
        with (
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "cargo_docs", side_effect=docs),
            patch.object(workflow, "maki_plan", side_effect=explore),
            patch.object(
                workflow, "ensure_worktree", return_value=(Path("/tmp/worktree"), "branch")
            ),
            patch.object(workflow, "plan_task", return_value="plan"),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize"),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_task("task", "master", deque(), set(), [])

        self.assertEqual(
            [(name, path) for name, path in events],
            [
                ("docs-start", Path("/tmp/worktree")),
                ("explore", Path("/tmp/worktree")),
                ("docs-end", Path("/tmp/worktree")),
            ],
        )

    async def test_exploration_waits_for_background_cargo_docs_to_finish(self):
        events = []

        def docs(worktree):
            time.sleep(0.05)
            events.append("docs-end")

        async def explore(prompt, cwd=None, session_id=None):
            events.append("explore")
            return ""

        async def plan(task, worktree, exploration_id=None):
            events.append("plan")
            return "plan"

        with (
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "cargo_docs", side_effect=docs),
            patch.object(workflow, "maki_plan", side_effect=explore),
            patch.object(
                workflow, "ensure_worktree", return_value=(Path("/tmp/worktree"), "branch")
            ),
            patch.object(workflow, "plan_task", side_effect=plan),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize"),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_task("task", "master", deque(), set(), [])

        self.assertEqual(events, ["explore", "docs-end", "plan"])

    async def test_pointless_task_is_marked_done_without_running_stages(self):
        todo = deque(["task"])
        done = []
        with (
            patch.object(workflow, "triage_task", return_value=workflow.POINTLESS),
            patch.object(workflow, "ensure_worktree") as ensure,
            patch.object(workflow, "save_todo_safe") as save,
            redirect_stdout(io.StringIO()),
        ):
            completed = await workflow.run_task("task", "master", todo, set(), done)

        self.assertTrue(completed)
        self.assertEqual(done, ["task"])
        save.assert_called_once()
        ensure.assert_not_called()

    async def test_repeated_empty_triage_drops_the_task(self):
        workflow.reset_triage_failures()
        self.addCleanup(workflow.reset_triage_failures)
        todo = deque(["bad task"])
        done = []
        task = todo.popleft()
        with (
            patch.object(workflow, "triage_task", return_value=[]),
            patch.object(workflow, "save_todo_safe") as save,
            patch.object(workflow, "ensure_worktree") as ensure,
            redirect_stdout(io.StringIO()) as captured,
        ):
            first = await workflow.run_task(task, "master", todo, set(), done)
            self.assertFalse(first)
            self.assertEqual(done, [])
            self.assertEqual(list(todo), [task])
            todo.popleft()
            second = await workflow.run_task(task, "master", todo, set(), done)
            self.assertTrue(second)
            self.assertEqual(list(todo), [])
            self.assertEqual(done, [task])
        self.assertEqual(save.call_count, 2)
        ensure.assert_not_called()
        self.assertIn("dropping task", captured.getvalue())

    async def test_already_implemented_tests_skip_implementation_stage(self):
        with (
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", return_value="plan"),
            patch.object(
                workflow,
                "execute_and_review",
                return_value=workflow.ALREADY_IMPLEMENTED,
            ) as execute,
            patch.object(workflow, "finalize") as finalize,
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_task("task", "master", deque(), set(), [])

        self.assertEqual(execute.call_count, 1)
        self.assertEqual(execute.call_args.args[3], "tests/proofs")
        self.assertEqual(finalize.call_count, 1)

    async def test_run_job_marks_task_as_running(self):
        statuses = []

        async def fake_run_task(*args):
            statuses.append(display.session_status())
            return True

        display.reset_session_stats()
        with (
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            redirect_stdout(io.StringIO()),
        ):
            await workflow._run_job("task", "master", deque(), set(), [], asyncio.Lock(), 0)

        self.assertIn("running=1", statuses[0])
        self.assertIn("completed=0", statuses[0])
        self.assertIn("running=0", display.session_status())
        self.assertIn("completed=1", display.session_status())

    async def test_run_job_does_not_count_split_task_as_completed(self):
        async def fake_run_task(*args):
            return False

        display.reset_session_stats()
        with (
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            redirect_stdout(io.StringIO()),
        ):
            outcome = await workflow._run_job(
                "task", "master", deque(), set(), [], asyncio.Lock(), 0
            )

        self.assertEqual(outcome, "split")
        self.assertEqual(display.SESSION_COMPLETED_TASKS, 0)

    async def test_tests_stage_uses_expect_failing_tests(self):
        with (
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", return_value="plan"),
            patch.object(workflow, "execute_and_review") as execute,
            patch.object(workflow, "finalize"),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_task("task", "master", deque(), set(), [])

        self.assertEqual(execute.call_count, 2)
        self.assertTrue(execute.call_args_list[0].kwargs["check_proofs"])
        self.assertTrue(execute.call_args_list[0].kwargs["expect_failing_tests"])
        self.assertNotIn("first_attempt_thinking", execute.call_args_list[0].kwargs)
        self.assertEqual(execute.call_args_list[1].kwargs["first_attempt_thinking"], "low")
        self.assertFalse(execute.call_args_list[1].kwargs.get("expect_failing_tests", False))


class StopTests(unittest.TestCase):
    def setUp(self):
        workflow.reset_stop()

    def tearDown(self):
        workflow.reset_stop()

    def test_exits_after_completed_task_when_stop_requested(self):
        todo = deque(["one", "two"])
        done = []
        processed = []

        def finalize(task, *args):
            processed.append(task)
            done.append(task)
            workflow.request_stop()

        captured = io.StringIO()
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "triage_task", return_value=None),
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", return_value="plan"),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(captured),
        ):
            workflow.run_loop(max_parallel=1)

        self.assertEqual(processed, ["one"])
        self.assertEqual(list(todo), ["two"])
        self.assertRegex(
            captured.getvalue(),
            r"time=\d{2}:\d{2}:\d{2} exit requested; stopping",
        )

    def test_exits_after_rejection_when_stop_requested(self):
        todo = deque(["too big"])
        done = []
        triage_calls = []

        def triage(task):
            triage_calls.append(task)
            if task == tasks.mark_for_split("too big"):
                return ["part"]
            return None

        def reject(task, worktree, exploration_id=None):
            workflow.request_stop()
            raise TaskRejected("rejected")

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "triage_task", side_effect=triage),
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", side_effect=reject),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize") as finalize,
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop(max_parallel=1)

        revert.assert_called_once_with("too big", "master")
        finalize.assert_not_called()
        self.assertEqual(triage_calls, ["too big", tasks.mark_for_split("too big")])
        self.assertEqual(list(todo), ["part"])

    def test_stdin_eof_requests_stop(self):
        class FakeStdin:
            def __init__(self, chunks):
                self.chunks = list(chunks)

            def isatty(self):
                return True

            def read(self, size=1):
                if self.chunks:
                    return self.chunks.pop(0)
                return ""

        thread = workflow.start_stdin_watcher(FakeStdin(["a", ""]))
        thread.join(timeout=1)
        self.assertTrue(workflow.stop_requested())

    def test_stdin_eof_invokes_on_eof_callback(self):
        class FakeStdin:
            def isatty(self):
                return True

            def read(self, size=1):
                return ""

        calls = []
        thread = workflow.start_stdin_watcher(
            FakeStdin(), on_eof=lambda: calls.append("eof")
        )
        thread.join(timeout=1)
        self.assertTrue(workflow.stop_requested())
        self.assertEqual(calls, ["eof"])

    def test_non_tty_stdin_is_not_watched(self):
        class NotTty:
            def isatty(self):
                return False

        self.assertIsNone(workflow.start_stdin_watcher(NotTty()))
        self.assertFalse(workflow.stop_requested())


class StopNotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workflow.reset_stop()

    def tearDown(self):
        workflow.reset_stop()

    async def test_notify_stop_logs_exit_request_before_task_finishes(self):
        todo = deque(["one"])
        done = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_run_task(task, *args):
            started.set()
            await release.wait()
            return True

        captured = io.StringIO()
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(captured),
        ):
            loop_task = asyncio.create_task(
                workflow.run_loop_async(max_parallel=1)
            )
            await started.wait()
            workflow.request_stop()
            workflow.notify_stop()
            await asyncio.sleep(0.01)
            self.assertRegex(
                captured.getvalue(),
                r"time=\d{2}:\d{2}:\d{2} exit requested; stopping",
            )
            self.assertFalse(loop_task.done())
            release.set()
            await loop_task


class FailureHandlingTests(unittest.TestCase):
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
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", side_effect=[TaskFailure("boom"), "plan"]),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop(max_parallel=1)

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
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(workflow, "plan_task", side_effect=[SpecFix("spec broken"), "plan"]),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop(max_parallel=1)

        revert.assert_called_once_with("impossible task", "master")
        self.assertEqual(processed, ["impossible task"])

    def test_rejected_task_is_split_immediately(self):
        todo = deque(["too big"])
        done = []
        processed = []
        triage_calls = []

        def triage(task):
            triage_calls.append(task)
            if task == tasks.mark_for_split("too big"):
                return ["part one", "part two"]
            return None

        def finalize(task, *args):
            processed.append(task)

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "triage_task", side_effect=triage),
            patch.object(workflow, "maki_plan", return_value=""),
            patch.object(workflow, "ensure_worktree", return_value=(Path("/tmp"), "branch")),
            patch.object(workflow, "cargo_docs"),
            patch.object(
                workflow, "plan_task", side_effect=[TaskRejected("rejected"), "plan", "plan"]
            ),
            patch.object(workflow, "execute_and_review"),
            patch.object(workflow, "finalize", side_effect=finalize),
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop(max_parallel=1)

        revert.assert_called_once_with("too big", "master")
        self.assertEqual(triage_calls[:2], ["too big", tasks.mark_for_split("too big")])
        self.assertEqual(processed, ["part one", "part two"])

    def test_idle_scan_failure_is_retried_not_treated_as_done(self):
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(deque(), [])),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(
                workflow, "idle_tasks", side_effect=[TaskFailure("maki down"), []]
            ) as idle,
            redirect_stdout(io.StringIO()),
        ):
            workflow.run_loop(max_parallel=1)
        self.assertEqual(idle.call_count, 2)


class RejectAccountingTests(unittest.IsolatedAsyncioTestCase):
    async def test_requeued_failure_counts_as_aborted_once(self):
        for error in (TaskFailure("boom"), SpecFix("spec broken")):
            with self.subTest(error=type(error).__name__):
                display.reset_session_stats()
                todo = deque()
                with (
                    patch.object(workflow, "run_task", side_effect=error),
                    patch.object(workflow, "revert_task_worktree"),
                    patch.object(workflow, "save_todo_safe"),
                    redirect_stdout(io.StringIO()),
                ):
                    outcome = await workflow._run_job(
                        "task", "master", todo, set(), [], asyncio.Lock(), 0
                    )
                self.assertEqual(outcome, "failed")
                self.assertEqual(display.SESSION_REJECTS_ABORTED, 1)
                self.assertEqual(display.SESSION_REJECTS_RETRY, 0)
                self.assertEqual(list(todo), ["task"])

    async def test_rejected_attempt_is_not_double_counted(self):
        display.reset_session_stats()
        todo = deque(["task"])

        def reject(*args):
            display.record_reject(retry=False)
            raise TaskRejected("rejected")

        with (
            patch.object(workflow, "run_task", side_effect=reject),
            patch.object(workflow, "revert_task_worktree"),
            patch.object(workflow, "triage_task", return_value=[]),
            patch.object(workflow, "save_todo_safe"),
            redirect_stdout(io.StringIO()),
        ):
            outcome = await workflow._run_job(
                "task", "master", todo, set(), [], asyncio.Lock(), 0
            )
        self.assertEqual(outcome, "rejected")
        self.assertEqual(display.SESSION_REJECTS_ABORTED, 1)


class ConnectionIssueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workflow.reset_stop()
        tasks.reset_network_error()

    def tearDown(self):
        workflow.reset_stop()
        tasks.reset_network_error()

    async def test_idle_connection_failure_exits_without_retrying(self):
        captured = io.StringIO()
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(deque(), [])),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(
                workflow,
                "idle_tasks",
                side_effect=TaskFailure(
                    'error: API error (503): {"message":"connection refused"}'
                ),
            ) as idle,
            redirect_stdout(captured),
        ):
            await workflow.run_loop_async(max_parallel=1)
        self.assertEqual(idle.call_count, 1)
        self.assertIn("exit requested; stopping", captured.getvalue())

    async def test_builtin_connection_error_in_task_requests_stop(self):
        todo = deque(["task"])
        done = []
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(
                workflow,
                "run_task",
                side_effect=ConnectionRefusedError("refused"),
            ),
            patch.object(workflow, "revert_task_worktree") as revert,
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_loop_async(max_parallel=1)
        self.assertTrue(workflow.stop_requested())
        revert.assert_called_once_with("task", "master")
        self.assertEqual(list(todo), ["task"])

    async def test_connection_error_in_task_skips_todo_commit(self):
        todo = deque(["task"])
        done = []
        captured = io.StringIO()
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_if_staged") as commit,
            patch.object(workflow, "check_base_branch"),
            patch.object(
                workflow,
                "run_task",
                side_effect=ConnectionRefusedError("refused"),
            ),
            patch.object(workflow, "revert_task_worktree"),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(captured),
        ):
            await workflow.run_loop_async(max_parallel=1)
        self.assertTrue(tasks.network_error())
        self.assertIn("skipping todo.md commit after network error", captured.getvalue())
        self.assertEqual(commit.call_count, 1)

    async def test_connection_failure_waits_for_running_tasks_before_exiting(self):
        todo = deque(["bad", "good"])
        done = []
        good_started = asyncio.Event()
        release = asyncio.Event()

        async def fake_run_task(task, *args):
            if task == "bad":
                await good_started.wait()
                raise ConnectionFailure("upstream failed")
            good_started.set()
            await release.wait()
            done.append(task)
            return True

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            patch.object(workflow, "revert_task_worktree"),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            loop_task = asyncio.create_task(
                workflow.run_loop_async(max_parallel=2)
            )
            await good_started.wait()
            for _ in range(100):
                if workflow.stop_requested():
                    break
                await asyncio.sleep(0.005)
            self.assertTrue(workflow.stop_requested())
            self.assertFalse(loop_task.done())
            release.set()
            await loop_task

        self.assertEqual(done, ["good"])
        self.assertEqual(list(todo), ["bad"])


class ParallelTests(unittest.IsolatedAsyncioTestCase):
    async def test_runs_up_to_three_tasks_concurrently(self):
        todo = deque(["one", "two", "three", "four"])
        done = []
        active = 0
        peak = 0

        async def fake_run_task(task, *args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            done.append(task)
            return True

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_loop_async(max_parallel=3)

        self.assertEqual(peak, 3)
        self.assertEqual(sorted(done), ["four", "one", "three", "two"])

    async def test_parallel_limit_is_configurable(self):
        todo = deque(["one", "two", "three"])
        done = []
        active = 0
        peak = 0

        async def fake_run_task(task, *args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            done.append(task)
            return True

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            patch.object(workflow, "idle_tasks", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            await workflow.run_loop_async(max_parallel=2)

        self.assertEqual(peak, 2)
        self.assertEqual(sorted(done), ["one", "three", "two"])

    async def test_prints_session_status_periodically_in_terminal(self):
        class TtyStringIO(io.StringIO):
            def isatty(self):
                return True

        todo = deque(["one"])
        done = []

        async def fake_run_task(task, *args):
            await asyncio.sleep(0.05)
            done.append(task)
            return True

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            patch.object(workflow, "idle_tasks", return_value=[]),
            patch.object(workflow, "STATUS_INTERVAL", 0.01),
            patch.object(workflow, "log_session_status") as status,
            redirect_stdout(TtyStringIO()),
        ):
            await workflow.run_loop_async(max_parallel=1)
        self.assertGreaterEqual(status.call_count, 2)
        self.assertEqual(done, ["one"])

    async def test_prints_session_status_one_last_time_on_exit(self):
        class TtyStringIO(io.StringIO):
            def isatty(self):
                return True

        todo = deque([])
        done = []

        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "idle_tasks", return_value=[]),
            patch.object(workflow, "log_session_status"),
            patch.object(workflow, "print_session_status") as final_status,
            redirect_stdout(TtyStringIO()),
        ):
            await workflow.run_loop_async(max_parallel=1)
        final_status.assert_called_once_with()

    async def test_ctrl_d_prints_cancellation_message_before_tasks_finish(self):
        class TtyStringIO(io.StringIO):
            def isatty(self):
                return True

        todo = deque(["one"])
        done = []
        started = asyncio.Event()
        release = asyncio.Event()
        callbacks = []

        async def fake_run_task(task, *args):
            started.set()
            await release.wait()
            done.append(task)
            return True

        def fake_watcher(stream=None, on_eof=None):
            callbacks.append(on_eof)
            return None

        captured = TtyStringIO()
        with (
            patch.object(workflow, "current_branch", return_value="master"),
            patch.object(workflow, "load_todo", return_value=(todo, done)),
            patch.object(tasks, "save_todo"),
            patch.object(tasks, "commit_todo"),
            patch.object(workflow, "check_base_branch"),
            patch.object(workflow, "run_task", side_effect=fake_run_task),
            patch.object(workflow, "idle_tasks", return_value=[]),
            patch.object(workflow, "start_stdin_watcher", side_effect=fake_watcher),
            redirect_stdout(captured),
        ):
            loop_task = asyncio.create_task(
                workflow.run_loop_async(watch_input=True, max_parallel=1)
            )
            await started.wait()
            callbacks[0]()
            await asyncio.sleep(0.01)
            before_release = captured.getvalue()
            release.set()
            await loop_task
        self.assertIn("exit requested; stopping", before_release)
        self.assertEqual(done, ["one"])


class CloseReasonTests(unittest.TestCase):
    def setUp(self):
        workflow.reset_stop()

    def tearDown(self):
        workflow.reset_stop()

    def test_reports_stop_message_for_non_manual_stop(self):
        workflow.request_stop("connection issue: refused")
        self.assertEqual(workflow.close_reason(), "connection issue: refused")

    def test_is_none_for_manual_stop(self):
        workflow.request_stop()
        self.assertIsNone(workflow.close_reason())

    def test_reports_no_tasks_remaining_when_not_stopped(self):
        self.assertEqual(workflow.close_reason(), "no tasks remaining")

    def test_formats_full_traceback_for_exception(self):
        try:
            raise ValueError("boom")
        except ValueError as error:
            reason = workflow.close_reason(error)
        self.assertIn("Traceback", reason)
        self.assertIn("ValueError: boom", reason)


if __name__ == "__main__":
    unittest.main()