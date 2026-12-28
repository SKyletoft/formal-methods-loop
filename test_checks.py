import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import checks


def completed(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class StaticCheckTests(unittest.TestCase):
    def make_worktree(self, manifest="backend/Cargo.toml", agda_lib="backend"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        worktree = Path(directory.name)
        if manifest:
            (worktree / manifest).parent.mkdir(parents=True, exist_ok=True)
            (worktree / manifest).write_text("[package]\n")
        if agda_lib:
            (worktree / agda_lib).mkdir(parents=True, exist_ok=True)
            (worktree / agda_lib / "Impl.agda-lib").write_text("name: impl\n")
        return worktree

    def run_checks(
        self, worktree, responses, expect_failing_tests=False, changed=None, postulates=None
    ):
        calls = []
        responses = list(responses)

        def fake_run(cmd, cwd=None, check=True, **kwargs):
            calls.append((cmd, cwd, check))
            return responses.pop(0)

        changed = ["backend/ImplProofs.agda"] if changed is None else changed
        postulates = [] if postulates is None else postulates
        with (
            patch.object(checks, "run", side_effect=fake_run),
            patch.object(checks, "changed_agda_files", return_value=changed),
            patch.object(checks, "postulate_violations", return_value=postulates),
            redirect_stdout(io.StringIO()),
        ):
            violations = checks.static_check_violations(
                worktree, expect_failing_tests=expect_failing_tests
            )
        return violations, calls

    def test_tests_stage_commands_and_manifest_relative_paths(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        responses = [
            completed(),
            completed(),
            completed(),
            completed(),
            completed(returncode=101, stdout="test result: FAILED. 1 passed; 1 failed\n"),
            completed(),
        ]
        violations, calls = self.run_checks(worktree, responses, expect_failing_tests=True)
        self.assertEqual(violations, [])
        self.assertEqual(
            [cmd for cmd, _, _ in calls],
            [
                [
                    "nix", "develop", "--command", "cargo", "fmt",
                    "--manifest-path", "backend/Cargo.toml",
                ],
                [
                    "nix", "develop", "--command", "cargo", "clippy",
                    "--manifest-path", "backend/Cargo.toml",
                    "--all-targets", "--", "-D", "warnings",
                ],
                [
                    "nix", "develop", "--command", "cargo", "doc",
                    "--manifest-path", "backend/Cargo.toml",
                ],
                [
                    "nix", "develop", "--command", "cargo", "test",
                    "--manifest-path", "backend/Cargo.toml", "--no-run",
                ],
                [
                    "nix", "develop", "--command", "cargo", "test",
                    "--manifest-path", "backend/Cargo.toml",
                ],
                ["nix", "develop", "--command", "agda", "ImplProofs.agda"],
            ],
        )
        self.assertEqual(calls[0][1], worktree)
        self.assertEqual(calls[5][1], worktree / "backend")
        self.assertTrue(all(check is False for _, _, check in calls))

    def test_implementation_stage_runs_passing_tests(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, calls = self.run_checks(
            worktree, [completed(), completed(), completed(), completed(), completed()]
        )
        self.assertEqual(violations, [])
        self.assertEqual(
            calls[2][0],
            [
                "nix", "develop", "--command", "cargo", "doc",
                "--manifest-path", "backend/Cargo.toml",
            ],
        )
        self.assertEqual(
            calls[3][0],
            [
                "nix", "develop", "--command", "cargo", "test",
                "--manifest-path", "backend/Cargo.toml",
            ],
        )

    def test_tests_stage_rejects_passing_tests(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, _ = self.run_checks(
            worktree,
            [completed(), completed(), completed(), completed(), completed(), completed()],
            expect_failing_tests=True,
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("must leave failing tests", violations[0])
        self.assertIn("ALREADY_IMPLEMENTED", violations[0])

    def test_tests_stage_rejects_compile_failure(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, calls = self.run_checks(
            worktree,
            [
                completed(),
                completed(),
                completed(),
                completed(returncode=101, stderr="error[E0425]\n"),
                completed(),
            ],
            expect_failing_tests=True,
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("cargo test --no-run", violations[0])
        self.assertIn("tests must compile", violations[0])
        self.assertNotIn(
            [
                "nix", "develop", "--command", "cargo", "test",
                "--manifest-path", "backend/Cargo.toml",
            ],
            [cmd for cmd, _, _ in calls],
        )

    def test_tests_stage_rejects_non_test_failure(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, _ = self.run_checks(
            worktree,
            [
                completed(),
                completed(),
                completed(),
                completed(),
                completed(returncode=101, stderr="error: could not compile\n"),
                completed(),
            ],
            expect_failing_tests=True,
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("without a test failure", violations[0])

    def test_implementation_stage_rejects_failing_tests(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, _ = self.run_checks(
            worktree,
            [
                completed(),
                completed(),
                completed(),
                completed(returncode=101, stdout="test result: FAILED. 0 passed; 1 failed\n"),
                completed(),
            ],
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("cargo test failed", violations[0])
        self.assertIn("test result: FAILED", violations[0])

    def test_doc_build_failure_is_a_violation(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, _ = self.run_checks(
            worktree,
            [
                completed(),
                completed(),
                completed(returncode=1, stderr="error: unresolved link to `foo`\n"),
                completed(),
                completed(),
            ],
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("cargo doc failed", violations[0])
        self.assertIn("docs must build cleanly", violations[0])
        self.assertIn("unresolved link", violations[0])

    def test_doc_gate_denies_warnings(self):
        worktree = self.make_worktree()
        (worktree / "backend" / "ImplProofs.agda").write_text("module ImplProofs where\n")
        calls = []

        def fake_run(cmd, cwd=None, check=True, env=None, **kwargs):
            calls.append((cmd, env, kwargs))
            return completed()

        with (
            patch.object(checks, "run", side_effect=fake_run),
            patch.object(checks, "changed_agda_files", return_value=[]),
            redirect_stdout(io.StringIO()),
        ):
            checks.static_check_violations(worktree)

        doc_calls = [(env, kwargs) for cmd, env, kwargs in calls if "doc" in cmd]
        self.assertEqual(len(doc_calls), 1)
        self.assertEqual(doc_calls[0][0].get("RUSTDOCFLAGS"), "-D warnings")
        self.assertIs(doc_calls[0][1].get("echo"), False)

    def test_missing_manifest_skips_rust_checks(self):
        worktree = self.make_worktree(manifest=None, agda_lib=None)
        violations, calls = self.run_checks(worktree, [], changed=[])
        self.assertEqual(violations, [])
        self.assertEqual(calls, [])

    def test_agda_library_root_is_nearest_ancestor(self):
        worktree = self.make_worktree(manifest=None)
        (worktree / "backend" / "sub").mkdir()
        (worktree / "backend" / "sub" / "Proof.agda").write_text("module Proof where\n")
        violations, calls = self.run_checks(
            worktree, [completed()], changed=["backend/sub/Proof.agda"]
        )
        self.assertEqual(violations, [])
        self.assertEqual(calls[0][1], worktree / "backend")
        self.assertEqual(calls[0][0][-1], "sub/Proof.agda")

    def test_agda_library_root_falls_back_to_worktree(self):
        worktree = self.make_worktree(manifest=None, agda_lib=None)
        (worktree / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, calls = self.run_checks(worktree, [completed()], changed=["ImplProofs.agda"])
        self.assertEqual(violations, [])
        self.assertEqual(calls[0][1], worktree)

    def test_missing_changed_agda_file_is_skipped(self):
        worktree = self.make_worktree(manifest=None)
        violations, calls = self.run_checks(worktree, [], changed=["backend/Gone.agda"])
        self.assertEqual(violations, [])
        self.assertEqual(calls, [])

    def test_agda_failure_reports_output(self):
        worktree = self.make_worktree(manifest=None)
        (worktree / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, _ = self.run_checks(
            worktree,
            [completed(returncode=1, stderr="ImplProofs.agda:1,1-5: parse error\n")],
            changed=["ImplProofs.agda"],
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("agda typecheck ImplProofs.agda", violations[0])
        self.assertIn("parse error", violations[0])

    def test_postulate_violations_are_included(self):
        worktree = self.make_worktree(manifest=None)
        (worktree / "ImplProofs.agda").write_text("module ImplProofs where\npostulate\n  x : Set\n")
        with (
            patch.object(checks, "run", return_value=completed()),
            patch.object(checks, "changed_agda_files", return_value=["ImplProofs.agda"]),
            redirect_stdout(io.StringIO()),
        ):
            violations = checks.static_check_violations(worktree)
        self.assertTrue(
            any(
                "ImplProofs.agda:2" in violation and "postulate" in violation
                for violation in violations
            )
        )

    def test_output_is_bounded(self):
        worktree = self.make_worktree(manifest=None)
        (worktree / "ImplProofs.agda").write_text("module ImplProofs where\n")
        violations, _ = self.run_checks(
            worktree,
            [completed(returncode=1, stderr="x" * 5000)],
            changed=["ImplProofs.agda"],
        )
        self.assertEqual(len(violations), 1)
        self.assertLess(len(violations[0]), checks.OUTPUT_LIMIT + 200)


if __name__ == "__main__":
    unittest.main()
