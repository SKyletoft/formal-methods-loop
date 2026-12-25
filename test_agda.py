import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agda
import gitops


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


class PostulateTests(unittest.TestCase):
    def make_worktree(self, files):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        worktree = Path(directory.name)
        for name, text in files.items():
            path = worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return worktree

    def test_postulate_is_reported_with_file_and_line(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "\n"
                "postulate\n"
                "  foo : Set\n"
            ),
        })
        violations = agda.postulate_violations(worktree, ["backend/ImplProofs.agda"])
        self.assertEqual(len(violations), 1)
        self.assertIn("backend/ImplProofs.agda:3", violations[0])
        self.assertIn("postulate", violations[0])

    def test_inline_postulate_is_reported(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": "module ImplProofs where\npostulate foo : Set\n",
        })
        violations = agda.postulate_violations(worktree, ["backend/ImplProofs.agda"])
        self.assertEqual(len(violations), 1)
        self.assertIn("backend/ImplProofs.agda:2", violations[0])

    def test_commented_postulate_is_ignored(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "-- postulate\n"
                "{- postulate\n"
                "  foo : Set\n"
                "-}\n"
            ),
        })
        self.assertEqual(
            agda.postulate_violations(worktree, ["backend/ImplProofs.agda"]), []
        )

    def test_spec_postulate_is_allowed(self):
        worktree = self.make_worktree({
            "spec/Interface.agda": "module Interface where\npostulate\n  foo : Set\n",
        })
        self.assertEqual(
            agda.postulate_violations(worktree, ["spec/Interface.agda"]), []
        )

    def test_postulate_prefix_identifier_is_not_flagged(self):
        worktree = self.make_worktree({
            "backend/ImplProofs.agda": (
                "module ImplProofs where\n"
                "postulateFoo : Set\n"
                "postulateFoo = Set\n"
            ),
        })
        self.assertEqual(
            agda.postulate_violations(worktree, ["backend/ImplProofs.agda"]), []
        )


if __name__ == "__main__":
    unittest.main()