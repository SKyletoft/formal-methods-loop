import os

from agda import changed_agda_files, postulate_violations
from gitops import cargo_manifest, run

OUTPUT_LIMIT = 2000


def _output(result):
    return "\n".join(part for part in (result.stderr, result.stdout) if part)


def _tail(text, limit=OUTPUT_LIMIT):
    text = text.strip()
    if len(text) <= limit:
        return text
    return "...\n" + text[-limit:]


def _failed(check, result, detail=""):
    message = f"{check} failed"
    if detail:
        message += f" ({detail})"
    output = _tail(_output(result))
    if output:
        message += f":\n{output}"
    return message


def _agda_lib_root(worktree, path):
    current = path.parent
    while True:
        if any(current.glob("*.agda-lib")):
            return current
        if current == worktree or current.parent == current:
            return worktree
        current = current.parent


def _rust_violations(worktree, manifest, expect_failing_tests):
    violations = []
    rel = manifest.relative_to(worktree).as_posix()
    fmt = run(
        ["nix", "develop", "--command", "cargo", "fmt", "--manifest-path", rel],
        cwd=worktree,
        check=False,
    )
    if fmt.returncode != 0:
        violations.append(_failed("cargo fmt", fmt))
    clippy = run(
        [
            "nix", "develop", "--command", "cargo", "clippy",
            "--manifest-path", rel, "--all-targets", "--", "-D", "warnings",
        ],
        cwd=worktree,
        check=False,
    )
    if clippy.returncode != 0:
        violations.append(_failed("cargo clippy", clippy))
    doc = run(
        ["nix", "develop", "--command", "cargo", "doc", "--manifest-path", rel],
        cwd=worktree,
        check=False,
        env={**os.environ, "RUSTDOCFLAGS": "-D warnings"},
        echo=False,
    )
    if doc.returncode != 0:
        violations.append(_failed("cargo doc", doc, "docs must build cleanly"))
    test_cmd = ["nix", "develop", "--command", "cargo", "test", "--manifest-path", rel]
    if expect_failing_tests:
        compile_result = run([*test_cmd, "--no-run"], cwd=worktree, check=False)
        if compile_result.returncode != 0:
            violations.append(
                _failed("cargo test --no-run", compile_result, "tests must compile")
            )
        else:
            test_result = run(test_cmd, cwd=worktree, check=False)
            if test_result.returncode == 0:
                violations.append(
                    "cargo test passed; tests/proofs stage must leave failing tests "
                    "for implementation; if the functionality is already implemented and "
                    "the tests pass, start your reply with ALREADY_IMPLEMENTED"
                )
            elif "test result: FAILED" not in _output(test_result):
                violations.append(
                    _failed(
                        "cargo test",
                        test_result,
                        "failed without a test failure; tests must compile and fail",
                    )
                )
    else:
        test_result = run(test_cmd, cwd=worktree, check=False)
        if test_result.returncode != 0:
            violations.append(_failed("cargo test", test_result))
    return violations


def _agda_violations(worktree):
    violations = []
    changed = changed_agda_files(worktree)
    violations.extend(postulate_violations(worktree, changed))
    for rel in changed:
        path = worktree / rel
        if not path.is_file():
            continue
        lib_root = _agda_lib_root(worktree, path)
        agda_rel = path.relative_to(lib_root).as_posix()
        result = run(
            ["nix", "develop", "--command", "agda", agda_rel],
            cwd=lib_root,
            check=False,
        )
        if result.returncode != 0:
            violations.append(_failed(f"agda typecheck {rel}", result))
    return violations


def static_check_violations(worktree, expect_failing_tests=False):
    violations = []
    manifest = cargo_manifest(worktree)
    if manifest is not None:
        violations.extend(_rust_violations(worktree, manifest, expect_failing_tests))
    violations.extend(_agda_violations(worktree))
    return violations
