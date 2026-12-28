use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use crate::display::TaskLogger;
use crate::errors::{Error, StopState, is_connection_error};
use crate::process::{RunSpec, capture, run_command};
use crate::tasks::task_slug;
use crate::util::{shell_quote, tail_text};

const CARGO_TIMEOUT: Duration = Duration::from_secs(30 * 60);
pub const RUSTDOCFLAGS: &str = "-D warnings";

pub fn git_raw(args: &[&str], cwd: &Path) -> Result<crate::process::ProcessOutput, Error> {
	capture("git", args, cwd)
}

pub fn git_check(args: &[&str], cwd: &Path) -> Result<crate::process::ProcessOutput, Error> {
	let output = git_raw(args, cwd)?;
	if output.success() {
		return Ok(output);
	}
	let text = output.combined();
	let message = format!(
		"git {} failed in {}:\n{}",
		args.join(" "),
		cwd.display(),
		tail_text(&text, 4000)
	);
	if is_connection_error(&text) {
		return Err(Error::Connection(message));
	}
	Err(Error::Task(message))
}

pub fn git_text(args: &[&str], cwd: &Path) -> Result<String, Error> {
	Ok(git_check(args, cwd)?.stdout.trim().to_string())
}

pub fn find_root(start: &Path) -> Result<PathBuf, Error> {
	let output = git_raw(&["rev-parse", "--show-toplevel"], start)?;
	if !output.success() {
		return Err(Error::Fatal(format!(
			"not inside a git repository ({}): {}",
			start.display(),
			tail_text(&output.combined(), 500)
		)));
	}
	Ok(PathBuf::from(output.stdout.trim()))
}

pub fn current_branch(root: &Path) -> Result<String, Error> {
	let output = git_raw(&["branch", "--show-current"], root)?;
	if !output.success() {
		return Err(Error::Fatal(format!(
			"could not determine current branch:\n{}",
			tail_text(&output.combined(), 1000)
		)));
	}
	let branch = output.stdout.trim().to_string();
	if branch.is_empty() {
		return Err(Error::Fatal(
			"repository is in detached HEAD state".to_string(),
		));
	}
	Ok(branch)
}

pub fn ensure_clean_root(root: &Path) -> Result<(), Error> {
	let output = git_raw(&["status", "--porcelain=v1", "--untracked-files=no"], root)?;
	if !output.success() {
		return Err(Error::Fatal(format!(
			"could not inspect working tree:\n{}",
			tail_text(&output.combined(), 1000)
		)));
	}
	let mut dirty = Vec::new();
	for line in output.stdout.lines() {
		if line.chars().count() < 4 {
			continue;
		}
		let path = line[3..].trim().trim_matches('"');
		if path == "todo.md" || path == "SPEC_FIX.md" {
			continue;
		}
		dirty.push(line.to_string());
	}
	if !dirty.is_empty() {
		return Err(Error::Fatal(format!(
			"main working tree has uncommitted changes:\n{}",
			dirty.join("\n")
		)));
	}
	Ok(())
}

pub fn check_base_branch(root: &Path, branch: &str) -> Result<(), Error> {
	let actual = current_branch(root)?;
	if actual != branch {
		return Err(Error::Fatal(format!(
			"expected branch {branch}, but {} is on {actual}",
			root.display()
		)));
	}
	ensure_clean_root(root)
}

pub fn ensure_worktree(
	root: &Path,
	worktrees: &Path,
	task: &str,
	base_branch: &str,
	logger: Option<&TaskLogger>,
) -> Result<(PathBuf, String), Error> {
	let slug = task_slug(task);
	let worktree = worktrees.join(&slug);
	let branch = format!("task/{slug}");
	if worktree.exists() {
		if let Some(log) = logger {
			log.line(&format!("recreating stale worktree {}", worktree.display()));
		}
		let _ = git_raw(
			&[
				"worktree",
				"remove",
				"--force",
				worktree.to_str().unwrap_or(""),
			],
			root,
		);
		if worktree.exists() {
			let _ = fs::remove_dir_all(&worktree);
		}
		let _ = git_raw(&["worktree", "prune"], root);
	}
	let branch_exists = git_raw(
		&[
			"show-ref",
			"--verify",
			"--quiet",
			&format!("refs/heads/{branch}"),
		],
		root,
	)
	.map(|o| o.success())
	.unwrap_or(false);
	if branch_exists {
		let _ = git_raw(&["branch", "-D", &branch], root);
	}
	fs::create_dir_all(worktrees)?;
	let output = git_raw(
		&[
			"worktree",
			"add",
			"-b",
			&branch,
			worktree.to_str().unwrap_or(""),
			base_branch,
		],
		root,
	)?;
	if !output.success() {
		return Err(Error::Task(format!(
			"could not create worktree {}:\n{}",
			worktree.display(),
			tail_text(&output.combined(), 4000)
		)));
	}
	Ok((worktree, branch))
}

pub fn revert_task_worktree(
	root: &Path,
	worktrees: &Path,
	task: &str,
	base_branch: &str,
) -> Result<(), Error> {
	let slug = task_slug(task);
	let worktree = worktrees.join(&slug);
	let branch = format!("task/{slug}");
	if worktree.exists() {
		let removed = git_raw(
			&[
				"worktree",
				"remove",
				"--force",
				worktree.to_str().unwrap_or(""),
			],
			root,
		)?;
		if !removed.success() {
			let _ = git_raw(&["rebase", "--abort"], &worktree);
			let _ = git_raw(&["reset", "--hard", base_branch], &worktree);
			let _ = git_raw(&["clean", "-fd"], &worktree);
			let _ = git_raw(
				&[
					"worktree",
					"remove",
					"--force",
					worktree.to_str().unwrap_or(""),
				],
				root,
			);
			let _ = git_raw(&["worktree", "prune"], root);
		}
	}
	let branch_exists = git_raw(
		&[
			"show-ref",
			"--verify",
			"--quiet",
			&format!("refs/heads/{branch}"),
		],
		root,
	)
	.map(|o| o.success())
	.unwrap_or(false);
	if branch_exists {
		let deleted = git_raw(&["branch", "-D", &branch], root)?;
		if !deleted.success() {
			eprintln!(
				"could not delete branch {branch}: {}",
				tail_text(&deleted.combined(), 500)
			);
		}
	}
	Ok(())
}

pub fn merge_base(worktree: &Path, base_branch: &str) -> Result<String, Error> {
	Ok(git_text(&["merge-base", base_branch, "HEAD"], worktree)?)
}

pub fn list_paths(
	worktree: &Path,
	pathspec: &str,
	base_sha: &str,
	untracked: bool,
	label: Option<&str>,
) -> Result<Vec<String>, Error> {
	let what = label.unwrap_or(pathspec);
	let changed = git_raw(&["diff", "--name-only", base_sha, "--", pathspec], worktree)?;
	if !changed.success() {
		return Err(Error::Task(format!(
			"could not inspect {what} files in {}",
			worktree.display()
		)));
	}
	let mut paths: Vec<String> = changed
		.stdout
		.lines()
		.filter(|l| !l.is_empty())
		.map(|l| l.to_string())
		.collect();
	if untracked {
		let others = git_raw(
			&["ls-files", "--others", "--exclude-standard", "--", pathspec],
			worktree,
		)?;
		if !others.success() {
			return Err(Error::Task(format!(
				"could not inspect {what} files in {}",
				worktree.display()
			)));
		}
		paths.extend(
			others
				.stdout
				.lines()
				.filter(|l| !l.is_empty())
				.map(|l| l.to_string()),
		);
	}
	Ok(paths)
}

pub fn spec_changes(worktree: &Path, base_sha: &str) -> Result<Vec<String>, Error> {
	list_paths(worktree, "spec", base_sha, true, None)
}

pub fn commit_if_staged(
	worktree: &Path,
	pathspecs: &[&str],
	add_args: &[&str],
	message: &str,
	trailers: &[String],
) -> Result<bool, Error> {
	let mut add_args_vec: Vec<&str> = vec!["add"];
	add_args_vec.extend_from_slice(add_args);
	if !pathspecs.is_empty() {
		add_args_vec.push("--");
		add_args_vec.extend_from_slice(pathspecs);
	}
	git_check(&add_args_vec, worktree)?;
	let mut diff_args = vec!["diff", "--cached", "--quiet"];
	if !pathspecs.is_empty() {
		diff_args.push("--");
		diff_args.extend_from_slice(pathspecs);
	}
	let staged = git_raw(&diff_args, worktree)?;
	if staged.status.code() == Some(0) {
		return Ok(false);
	}
	if staged.status.code() != Some(1) {
		return Err(Error::Task(format!(
			"git diff failed:\n{}",
			tail_text(&staged.combined(), 2000)
		)));
	}
	let mut commit_args: Vec<String> = vec!["commit".into(), "-m".into(), message.into()];
	for trailer in trailers {
		commit_args.push("--trailer".into());
		commit_args.push(trailer.clone());
	}
	if !pathspecs.is_empty() {
		commit_args.push("--".into());
		commit_args.extend(pathspecs.iter().map(|s| s.to_string()));
	}
	let refs: Vec<&str> = commit_args.iter().map(|s| s.as_str()).collect();
	git_check(&refs, worktree)?;
	Ok(true)
}

pub fn ensure_commit_trailers(
	worktree: &Path,
	base_branch: &str,
	trailers: &[String],
) -> Result<(), Error> {
	let range = format!("{base_branch}..HEAD");
	let logged = git_check(&["log", "--format=%B%x00", &range], worktree)?;
	let bodies: Vec<&str> = logged
		.stdout
		.split('\0')
		.map(|b| b.trim_matches('\n'))
		.filter(|b| !b.is_empty())
		.collect();
	let all_present = !bodies.is_empty()
		&& bodies.iter().all(|body| {
			trailers
				.iter()
				.all(|trailer| body.lines().any(|line| line == trailer))
		});
	if all_present {
		return Ok(());
	}
	let mut checks = Vec::new();
	for trailer in trailers {
		let quoted = shell_quote(trailer);
		checks.push(format!(
            "(git log -1 --format=%B | grep -Fqx {quoted} || git commit --amend --no-edit --trailer {quoted})"
        ));
	}
	let command = checks.join(" && ");
	git_check(&["rebase", base_branch, "--exec", &command], worktree)?;
	Ok(())
}

pub fn cargo_manifest(worktree: &Path) -> Option<PathBuf> {
	for candidate in [
		worktree.join("Cargo.toml"),
		worktree.join("backend").join("Cargo.toml"),
	] {
		if candidate.is_file() {
			return Some(candidate);
		}
	}
	let mut candidates: Vec<PathBuf> = fs::read_dir(worktree)
		.ok()?
		.filter_map(|entry| entry.ok())
		.filter(|entry| entry.file_type().map(|t| t.is_dir()).unwrap_or(false))
		.filter(|entry| {
			!matches!(
				entry.file_name().to_string_lossy().as_ref(),
				"target" | ".git" | "result" | ".maki" | ".worktrees" | ".fmloop"
			)
		})
		.map(|entry| entry.path().join("Cargo.toml"))
		.filter(|path| path.is_file())
		.collect();
	candidates.sort();
	candidates.into_iter().next()
}

pub fn cargo_docs(worktree: &Path, logger: &TaskLogger, stop: &Arc<StopState>) {
	let Some(manifest) = cargo_manifest(worktree) else {
		logger.line("no Cargo.toml in worktree; skipping cargo doc");
		return;
	};
	let rel = manifest
		.strip_prefix(worktree)
		.unwrap_or(&manifest)
		.to_string_lossy()
		.replace('\\', "/");
	let mut spec = RunSpec::new(
		"cargo",
		vec!["doc".into(), "--manifest-path".into(), rel],
		worktree,
	);
	spec.echo = false;
	spec.timeout = Some(CARGO_TIMEOUT);
	spec.env_set
		.push(("RUSTDOCFLAGS".into(), RUSTDOCFLAGS.into()));
	match run_command(spec, &logger.display, Some(logger), stop) {
		Ok(_output) if _output.success() => {}
		Ok(_output) => logger.line(&format!(
			"cargo doc failed in {}; continuing without generated docs",
			worktree.display()
		)),
		Err(err) => logger.line(&format!("cargo doc failed: {err}")),
	}
}

pub fn model_trailer(model: Option<&str>) -> String {
	let name = model
		.and_then(|m| m.rsplit('/').next())
		.filter(|n| !n.is_empty())
		.unwrap_or("default");
	format!("Co-authored-by: maki@{name} <maki@{name}>")
}

pub fn co_author_trailers(models: &[String]) -> Vec<String> {
	let mut trailers = Vec::new();
	for model in models {
		let trailer = model_trailer(if model.is_empty() { None } else { Some(model) });
		if !trailers.contains(&trailer) {
			trailers.push(trailer);
		}
	}
	if trailers.is_empty() {
		trailers.push(model_trailer(None));
	}
	trailers
}

pub fn loop_trailer() -> String {
	"Co-authored-by: formal-methods-loop <formal-methods-loop@example.com>".to_string()
}

pub fn check_base_ancestor(worktree: &Path, base_branch: &str) -> Result<bool, Error> {
	let output = git_raw(
		&["merge-base", "--is-ancestor", base_branch, "HEAD"],
		worktree,
	)?;
	Ok(output.success())
}

pub fn rebase_onto(worktree: &Path, base_branch: &str) -> Result<(), Error> {
	git_check(&["rebase", base_branch], worktree)?;
	Ok(())
}

pub fn merge_ff_only(root: &Path, branch: &str) -> Result<(), Error> {
	let output = git_raw(&["merge", "--ff-only", branch], root)?;
	if !output.success() {
		return Err(Error::Task(format!(
			"could not fast-forward {} to {branch}:\n{}",
			current_branch(root).unwrap_or_else(|_| "current branch".into()),
			tail_text(&output.combined(), 4000)
		)));
	}
	Ok(())
}

pub fn remove_worktree(root: &Path, worktree: &Path) -> Result<(), Error> {
	let output = git_raw(
		&[
			"worktree",
			"remove",
			"--force",
			worktree.to_str().unwrap_or(""),
		],
		root,
	)?;
	if !output.success() {
		eprintln!(
			"could not remove worktree {}: {}",
			worktree.display(),
			tail_text(&output.combined(), 500)
		);
	}
	Ok(())
}

pub fn delete_branch(root: &Path, branch: &str) -> Result<(), Error> {
	let output = git_raw(&["branch", "-d", branch], root)?;
	if !output.success() {
		eprintln!(
			"could not delete branch {branch}: {}",
			tail_text(&output.combined(), 500)
		);
	}
	Ok(())
}
