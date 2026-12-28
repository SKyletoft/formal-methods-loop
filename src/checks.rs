use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use crate::agda::{
	changed_agda_files, postulate_violations, proof_spec_violations, unsafe_pragma_violations,
};
use crate::display::TaskLogger;
use crate::errors::{Error, StopState};
use crate::gitops::{self, RUSTDOCFLAGS};
use crate::process::{RunSpec, run_command};
use crate::util::tail_text;

const OUTPUT_LIMIT: usize = 2000;
const CHECK_TIMEOUT: Duration = Duration::from_secs(30 * 60);

fn output_text(output: &crate::process::ProcessOutput) -> String {
	let mut parts = Vec::new();
	if !output.stderr.trim().is_empty() {
		parts.push(output.stderr.trim());
	}
	if !output.stdout.trim().is_empty() {
		parts.push(output.stdout.trim());
	}
	parts.join("\n")
}

fn failed(check: &str, output: &crate::process::ProcessOutput, detail: &str) -> String {
	let mut message = format!("{check} failed");
	if !detail.is_empty() {
		message.push_str(&format!(" ({detail})"));
	}
	let text = tail_text(&output_text(output), OUTPUT_LIMIT);
	if !text.is_empty() {
		message.push_str(&format!(":\n{text}"));
	}
	message
}

fn run_check(
	program: &str,
	args: Vec<String>,
	cwd: &Path,
	logger: &TaskLogger,
	stop: &Arc<StopState>,
	env: Vec<(String, String)>,
	echo: bool,
) -> Result<crate::process::ProcessOutput, Error> {
	let mut spec = RunSpec::new(program, args, cwd);
	spec.echo = echo;
	spec.timeout = Some(CHECK_TIMEOUT);
	spec.env_set = env;
	spec.log_cmd = true;
	run_command(spec, &logger.display, Some(logger), stop)
}

fn agda_lib_root(worktree: &Path, path: &Path) -> PathBuf {
	let mut current = path.parent().unwrap_or(worktree).to_path_buf();
	loop {
		if let Ok(entries) = std::fs::read_dir(&current) {
			for entry in entries.filter_map(|e| e.ok()) {
				let name = entry.file_name();
				if name.to_string_lossy().ends_with(".agda-lib") {
					return current;
				}
			}
		}
		if current == worktree || current.parent().is_none() {
			return worktree.to_path_buf();
		}
		current = current.parent().unwrap_or(worktree).to_path_buf();
	}
}

fn rust_violations(
	worktree: &Path,
	manifest: &Path,
	expect_failing_tests: bool,
	logger: &TaskLogger,
	stop: &Arc<StopState>,
) -> Result<Vec<String>, Error> {
	let mut violations = Vec::new();
	let rel = manifest
		.strip_prefix(worktree)
		.unwrap_or(manifest)
		.to_string_lossy()
		.replace('\\', "/");
	let fmt = run_check(
		"cargo",
		vec!["fmt".into(), "--manifest-path".into(), rel.clone()],
		worktree,
		logger,
		stop,
		vec![],
		true,
	)?;
	if !fmt.success() && !fmt.stopped {
		violations.push(failed("cargo fmt", &fmt, ""));
	}
	if fmt.stopped {
		return Err(Error::Stopped);
	}
	let clippy = run_check(
		"cargo",
		vec![
			"clippy".into(),
			"--manifest-path".into(),
			rel.clone(),
			"--all-targets".into(),
			"--".into(),
			"-D".into(),
			"warnings".into(),
		],
		worktree,
		logger,
		stop,
		vec![],
		true,
	)?;
	if clippy.stopped {
		return Err(Error::Stopped);
	}
	if !clippy.success() {
		violations.push(failed("cargo clippy", &clippy, ""));
	}
	let doc = run_check(
		"cargo",
		vec!["doc".into(), "--manifest-path".into(), rel.clone()],
		worktree,
		logger,
		stop,
		vec![("RUSTDOCFLAGS".into(), RUSTDOCFLAGS.into())],
		false,
	)?;
	if doc.stopped {
		return Err(Error::Stopped);
	}
	if !doc.success() {
		violations.push(failed("cargo doc", &doc, "docs must build cleanly"));
	}
	let test_cmd = vec!["test".into(), "--manifest-path".into(), rel.clone()];
	if expect_failing_tests {
		let mut compile_args = test_cmd.clone();
		compile_args.push("--no-run".into());
		let compile = run_check("cargo", compile_args, worktree, logger, stop, vec![], true)?;
		if compile.stopped {
			return Err(Error::Stopped);
		}
		if !compile.success() {
			violations.push(failed(
				"cargo test --no-run",
				&compile,
				"tests must compile",
			));
		} else {
			let test = run_check("cargo", test_cmd, worktree, logger, stop, vec![], true)?;
			if test.stopped {
				return Err(Error::Stopped);
			}
			if test.success() {
				violations.push(
                    "cargo test passed; tests/proofs stage must leave failing tests for implementation; if the functionality is already implemented and the tests pass, start your reply with ALREADY_IMPLEMENTED"
                        .to_string(),
                );
			} else if !output_text(&test).contains("test result: FAILED") {
				violations.push(failed(
					"cargo test",
					&test,
					"failed without a test failure; tests must compile and fail",
				));
			}
		}
	} else {
		let test = run_check("cargo", test_cmd, worktree, logger, stop, vec![], true)?;
		if test.stopped {
			return Err(Error::Stopped);
		}
		if !test.success() {
			violations.push(failed("cargo test", &test, ""));
		}
	}
	Ok(violations)
}

fn agda_violations(
	worktree: &Path,
	base_sha: &str,
	logger: &TaskLogger,
	stop: &Arc<StopState>,
) -> Result<Vec<String>, Error> {
	let mut violations = Vec::new();
	let changed = changed_agda_files(worktree, base_sha)?;
	violations.extend(postulate_violations(worktree, &changed)?);
	violations.extend(unsafe_pragma_violations(worktree, &changed)?);
	for rel in &changed {
		let path = worktree.join(rel);
		if !path.is_file() {
			continue;
		}
		let lib_root = agda_lib_root(worktree, &path);
		let agda_rel = path
			.strip_prefix(&lib_root)
			.unwrap_or(&path)
			.to_string_lossy()
			.replace('\\', "/");
		let output = run_check(
			"agda",
			vec![agda_rel],
			&lib_root,
			logger,
			stop,
			vec![],
			true,
		)?;
		if output.stopped {
			return Err(Error::Stopped);
		}
		if !output.success() {
			violations.push(failed(&format!("agda typecheck {rel}"), &output, ""));
		}
	}
	Ok(violations)
}

pub struct CheckRequest<'a> {
	pub worktree: &'a Path,
	pub base_sha: &'a str,
	pub expect_failing_tests: bool,
	pub check_proofs: bool,
}

pub fn static_check_violations(
	req: &CheckRequest<'_>,
	logger: &TaskLogger,
	stop: &Arc<StopState>,
) -> Result<Vec<String>, Error> {
	if stop.is_requested() {
		return Err(Error::Stopped);
	}
	let mut violations = Vec::new();
	if let Some(manifest) = gitops::cargo_manifest(req.worktree) {
		violations.extend(rust_violations(
			req.worktree,
			&manifest,
			req.expect_failing_tests,
			logger,
			stop,
		)?);
	}
	if stop.is_requested() {
		return Err(Error::Stopped);
	}
	violations.extend(agda_violations(req.worktree, req.base_sha, logger, stop)?);
	if req.check_proofs {
		let changed = changed_agda_files(req.worktree, req.base_sha)?;
		violations.extend(proof_spec_violations(req.worktree, &changed)?);
	}
	Ok(violations)
}
