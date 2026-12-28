use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread;
use std::time::Duration;

use regex::Regex;

use crate::config::{
	EXTRA_ATTEMPTS, MAX_ATTEMPTS, MAX_TASK_FAILURES, MAX_TRIAGE_FAILURES, Options, Paths,
};
use crate::display::{Display, TaskLogger, timestamp};
use crate::errors::{Error, StopState, is_connection_error};
use crate::gitops;
use crate::maki::{self, CallOptions, MakiRuntime};
use crate::prompts::Prompts;
use crate::tasks::{self, TodoState, task_key};
use crate::util::{TempDir, atomic_write, copy_tree_excluding, tail_text};

pub struct Context {
	pub paths: Paths,
	pub options: Options,
	pub prompts: Prompts,
	pub runtime: MakiRuntime,
	pub display: Display,
	pub stop: Arc<StopState>,
	pub base_branch: String,
	pub state: Mutex<TodoState>,
	pub seen: Mutex<HashSet<String>>,
	pub triage_failures: Mutex<HashMap<String, usize>>,
	pub task_failures: Mutex<HashMap<String, usize>>,
	pub color_index: Mutex<usize>,
	pub spec_fix_hit: std::sync::atomic::AtomicBool,
}

impl Context {
	pub fn new(
		paths: Paths,
		options: Options,
		prompts: Prompts,
		runtime: MakiRuntime,
		display: Display,
		stop: Arc<StopState>,
	) -> Result<Self, Error> {
		let base_branch = gitops::current_branch(&paths.root)?;
		Ok(Self {
			paths,
			options,
			prompts,
			runtime,
			display,
			stop,
			base_branch,
			state: Mutex::new(TodoState::default()),
			seen: Mutex::new(HashSet::new()),
			triage_failures: Mutex::new(HashMap::new()),
			task_failures: Mutex::new(HashMap::new()),
			color_index: Mutex::new(0),
			spec_fix_hit: std::sync::atomic::AtomicBool::new(false),
		})
	}

	pub fn save_state_locked(&self, state: &TodoState) {
		tasks::save_todo_safe(&self.paths.root, &self.paths.todo, state, &self.display);
	}

	pub fn enqueue(&self, items: &[String], front: bool) -> Vec<String> {
		let mut state = match self.state.lock() {
			Ok(s) => s,
			Err(_) => return Vec::new(),
		};
		let mut seen = match self.seen.lock() {
			Ok(s) => s,
			Err(_) => return Vec::new(),
		};
		let added = tasks::enqueue_tasks(items, &mut state.todo, &mut seen, front);
		if !added.is_empty() {
			self.save_state_locked(&state);
		}
		added
	}
}

pub fn preflight(ctx: &Context) -> Result<(), Error> {
	let mut missing = Vec::new();
	for tool in ["git", "cargo", "agda"] {
		if crate::process::find_program(tool).is_none() {
			missing.push(tool);
		}
	}
	let mut need_maki = false;
	let mut need_claude = false;
	for profile in ["plan", "exec", "check"] {
		let model = ctx.runtime.model_for(profile, None);
		if maki::model_backend(model.as_deref()) == "claude" {
			need_claude = true;
		} else {
			need_maki = true;
		}
	}
	if need_maki && crate::process::find_program("maki").is_none() {
		missing.push("maki");
	}
	if need_claude && crate::process::find_program("claude").is_none() {
		missing.push("claude");
	}
	if !missing.is_empty() {
		missing.sort();
		missing.dedup();
		return Err(Error::Fatal(format!(
			"required tools not found on PATH: {}",
			missing.join(", ")
		)));
	}
	gitops::check_base_branch(&ctx.paths.root, &ctx.base_branch)
}

#[derive(Debug)]
pub enum JobOutcome {
	Completed,
	Split,
}

#[derive(Debug)]
pub enum TriageOutcome {
	Reasonable,
	Pointless,
	Children(Vec<String>),
	Unusable,
}

struct PinnedFiles {
	files: HashMap<String, Vec<u8>>,
}

impl PinnedFiles {
	fn capture(worktree: &Path) -> Result<Self, Error> {
		let mut files = HashMap::new();
		for rel in test_or_proof_paths(worktree)? {
			let bytes = fs::read(worktree.join(&rel))
				.map_err(|err| Error::Task(format!("could not read pinned file {rel}: {err}")))?;
			files.insert(rel, bytes);
		}
		Ok(Self { files })
	}

	fn verify_and_restore(&self, worktree: &Path) -> Result<Option<String>, Error> {
		let mut changed = Vec::new();
		let current = test_or_proof_paths(worktree)?;
		for rel in &current {
			if !self.files.contains_key(rel) {
				let path = worktree.join(rel);
				if path.is_file() {
					fs::remove_file(&path)?;
					changed.push(format!("removed added test/proof file {rel}"));
				}
			}
		}
		for (rel, original) in &self.files {
			let path = worktree.join(rel);
			let same = fs::read(&path)
				.map(|bytes| &bytes == original)
				.unwrap_or(false);
			if !same {
				if let Some(parent) = path.parent() {
					fs::create_dir_all(parent)?;
				}
				fs::write(&path, original)?;
				changed.push(format!("restored modified test/proof file {rel}"));
			}
		}
		if changed.is_empty() {
			Ok(None)
		} else {
			Ok(Some(changed.join("; ")))
		}
	}
}

fn test_or_proof_paths(worktree: &Path) -> Result<Vec<String>, Error> {
	let mut paths = Vec::new();
	let mut stack = vec![worktree.to_path_buf()];
	while let Some(dir) = stack.pop() {
		let entries = match fs::read_dir(&dir) {
			Ok(entries) => entries,
			Err(_) => continue,
		};
		for entry in entries.filter_map(|e| e.ok()) {
			let name = entry.file_name();
			let name = name.to_string_lossy();
			let Ok(file_type) = entry.file_type() else {
				continue;
			};
			if file_type.is_dir() {
				if name.starts_with('.') || matches!(name.as_ref(), "target" | "result") {
					continue;
				}
				stack.push(entry.path());
			} else if file_type.is_file() {
				let rel = entry
					.path()
					.strip_prefix(worktree)
					.unwrap_or(&entry.path())
					.to_string_lossy()
					.replace('\\', "/");
				let in_tests = rel.starts_with("backend/tests/")
					|| rel.starts_with("tests/")
					|| rel.contains("/tests/");
				let proof_file = rel.ends_with(".agda") && !rel.starts_with("spec/");
				if in_tests || proof_file {
					paths.push(rel);
				}
			}
		}
	}
	paths.sort();
	paths.dedup();
	Ok(paths)
}

fn review_copy(worktree: &Path) -> Result<TempDir, Error> {
	let tmp = TempDir::new("fmloop-review")?;
	copy_tree_excluding(
		worktree,
		tmp.path(),
		&["target", ".git", ".worktrees", ".fmloop", "result"],
	)?;
	Ok(tmp)
}

fn idle_copy(root: &Path) -> Result<TempDir, Error> {
	let tmp = TempDir::new("fmloop-idle")?;
	copy_tree_excluding(
		root,
		tmp.path(),
		&["target", ".git", ".worktrees", ".fmloop", "result"],
	)?;
	Ok(tmp)
}

pub fn run_loop(ctx: Context) -> Result<i32, Error> {
	ctx.display.reset_stats();
	let (todo, done) = {
		let mut state = ctx
			.state
			.lock()
			.map_err(|_| Error::Fatal("state lock poisoned".into()))?;
		*state = tasks::load_todo(&ctx.paths.todo);
		let todo: Vec<String> = state.todo.iter().cloned().collect();
		let done: Vec<String> = state.done.clone();
		(todo, done)
	};
	{
		let mut seen = ctx
			.seen
			.lock()
			.map_err(|_| Error::Fatal("seen lock poisoned".into()))?;
		for task in todo.iter().chain(done.iter()) {
			seen.insert(task_key(task));
		}
		if let Ok(state) = ctx.state.lock() {
			for task in &state.blocked {
				seen.insert(task_key(task));
			}
		}
	}
	{
		let state = ctx
			.state
			.lock()
			.map_err(|_| Error::Fatal("state lock poisoned".into()))?;
		if !ctx.paths.todo.exists() {
			ctx.save_state_locked(&state);
		}
	}
	ctx.runtime.log_models(&ctx.display);

	let done_flag = Arc::new(AtomicBool::new(false));
	let ticker = if ctx.display.headless_tty() {
		let display = ctx.display.clone();
		let done_flag = done_flag.clone();
		Some(thread::spawn(move || {
			while !done_flag.load(Ordering::SeqCst) {
				display.print_status_line();
				for _ in 0..10 {
					if done_flag.load(Ordering::SeqCst) {
						return;
					}
					thread::sleep(Duration::from_millis(100));
				}
			}
		}))
	} else {
		None
	};

	let mut fatal: Option<Error> = None;

	let ctx_ref = &ctx;
	std::thread::scope(|scope| {
		let mut running: Vec<(
			String,
			std::thread::ScopedJoinHandle<'_, Result<JobOutcome, Error>>,
		)> = Vec::new();
		loop {
			if ctx.stop.is_requested() {
				// no new tasks while stopping
			} else {
				loop {
					if running.len() >= ctx.options.jobs.max(1) {
						break;
					}
					let next = {
						let mut state = match ctx.state.lock() {
							Ok(s) => s,
							Err(_) => break,
						};
						if state.todo.is_empty() {
							break;
						}
						let task = state.todo.pop_front().unwrap();
						state.in_progress.push(task.clone());
						ctx.save_state_locked(&state);
						let color = {
							let mut c = ctx.color_index.lock().map(|g| *g).unwrap_or(0);
							let current = c;
							c = c.wrapping_add(1);
							if let Ok(mut g) = ctx.color_index.lock() {
								*g = c;
							}
							current
						};
						(task, color)
					};
					let (task, color) = next;
					ctx.display.system(&format!("task: {task}"));
					if let Err(err) = gitops::check_base_branch(&ctx.paths.root, &ctx.base_branch) {
						fatal = Some(err);
						ctx.stop.cancel(Some("fatal error; stopping".into()));
						break;
					}
					let task_for_thread = task.clone();
					let handle = scope.spawn(move || run_job(ctx_ref, &task_for_thread, color));
					running.push((task, handle));
				}
			}

			if fatal.is_some() {
				break;
			}

			let mut finished_index = None;
			for (idx, (_, handle)) in running.iter().enumerate() {
				if handle.is_finished() {
					finished_index = Some(idx);
					break;
				}
			}
			if let Some(idx) = finished_index {
				let (task, handle) = running.remove(idx);
				let result = match handle.join() {
					Ok(res) => res,
					Err(_) => Err(Error::Task("worker thread panicked".into())),
				};
				match result {
					Ok(outcome) => handle_outcome(&ctx, &task, outcome),
					Err(err) => {
						if let Err(fatal_err) = recover_error(&ctx, &task, err) {
							fatal = Some(fatal_err);
							ctx.stop.cancel(Some("fatal error; stopping".into()));
						}
					}
				}
				if ctx.stop.is_requested() && running.is_empty() {
					// keep loop to handle remaining state; will break below
				}
				continue;
			}

			if !running.is_empty() {
				thread::sleep(Duration::from_millis(50));
				continue;
			}

			if ctx.stop.is_requested() {
				break;
			}

			// idle scan
			match idle_tasks(&ctx) {
				Ok(found) => {
					let added = ctx.enqueue(&found, false);
					if added.is_empty() {
						ctx.display.system("no tasks remaining");
						break;
					}
					for task in added {
						ctx.display.system(&format!("queued: {task}"));
					}
				}
				Err(Error::Connection(msg)) => {
					ctx.display
						.system(&format!("connection issue: {msg}; exit requested"));
					ctx.stop.request(Some(format!(
						"connection issue: {msg}; exit requested; stopping"
					)));
					break;
				}
				Err(Error::Stopped) => break,
				Err(err) => {
					if is_connection_error(&err.to_string()) {
						ctx.stop.request(Some(format!(
							"connection issue: {err}; exit requested; stopping"
						)));
						break;
					}
					ctx.display
						.system(&format!("idle task scan failed, retrying: {err}"));
					if ctx.stop.is_requested() {
						break;
					}
					thread::sleep(Duration::from_millis(500));
				}
			}
		}

		// Drain workers. If a fatal error stopped us, request stop so workers
		// unwind promptly, then join them all.
		if fatal.is_some() {
			ctx.stop.cancel(Some("fatal error; stopping".into()));
		}
		while let Some((task, handle)) = running.pop() {
			let result = match handle.join() {
				Ok(res) => res,
				Err(_) => Err(Error::Task("worker thread panicked".into())),
			};
			match result {
				Ok(outcome) => handle_outcome(&ctx, &task, outcome),
				Err(err) => {
					if matches!(err, Error::Stopped) {
						requeue_stopped(&ctx, &task);
					} else if fatal.is_none() {
						if let Err(fatal_err) = recover_error(&ctx, &task, err) {
							fatal = Some(fatal_err);
						}
					}
				}
			}
		}
	});

	done_flag.store(true, Ordering::SeqCst);
	if let Some(ticker) = ticker {
		let _ = ticker.join();
	}
	if ctx.display.headless_tty() {
		ctx.display.print_final_status();
	}
	if let Some(err) = fatal {
		return Err(err);
	}
	Ok(if ctx.spec_fix_hit.load(Ordering::SeqCst) {
		2
	} else {
		0
	})
}

fn handle_outcome(ctx: &Context, task: &str, outcome: JobOutcome) {
	match outcome {
		JobOutcome::Completed => {
			ctx.display.record_completed();
			ctx.display.system(&format!("completed: {task}"));
		}
		JobOutcome::Split => {}
	}
}

fn requeue_stopped(ctx: &Context, task: &str) {
	if let Ok(mut state) = ctx.state.lock() {
		state.in_progress.retain(|t| t != task);
		if !state.todo.iter().any(|t| t == task) {
			state.todo.push_front(task.to_string());
		}
		ctx.save_state_locked(&state);
	}
}

fn recover_error(ctx: &Context, task: &str, error: Error) -> Result<(), Error> {
	match error {
		Error::SpecFix {
			task,
			detail,
			label,
			worktree,
		} => {
			let wt = worktree
				.map(|p| p.display().to_string())
				.unwrap_or_else(|| "(no worktree)".into());
			let content = format!(
				"# Spec fix needed\n\nA human needs to update the Agda spec before this task can continue.\n\n- Task: {}\n- Stage: {}\n- Worktree: {}\n- Time: {}\n\n## Agent explanation\n\n{}\n",
				task,
				label,
				wt,
				timestamp(),
				detail
			);
			if let Err(err) = atomic_write(&ctx.paths.spec_fix, &content) {
				ctx.display
					.system(&format!("could not write SPEC_FIX.md: {err}"));
			}
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != &task);
				state.todo.push_front(task.clone());
				ctx.save_state_locked(&state);
			}
			ctx.spec_fix_hit.store(true, Ordering::SeqCst);
			let message = format!(
				"SPEC_FIX needed for task '{task}' during {label}; human must update the spec. Worktree preserved at {wt}; details in SPEC_FIX.md; stopping loop"
			);
			ctx.display.system(&message);
			ctx.stop.request(Some(message));
			Ok(())
		}
		Error::Stopped => {
			requeue_stopped(ctx, task);
			Ok(())
		}
		Error::Rejected(msg) => {
			ctx.display.system(&format!("task rejected: {msg}"));
			let _ = gitops::revert_task_worktree(
				&ctx.paths.root,
				&ctx.paths.worktrees,
				task,
				&ctx.base_branch,
			);
			let split_task = tasks::mark_for_split(task);
			let children = match triage_task(ctx, &split_task, true) {
				Ok(TriageOutcome::Children(children)) => children,
				Ok(_) => Vec::new(),
				Err(err) if matches!(err, Error::Stopped) => {
					requeue_stopped(ctx, task);
					return Ok(());
				}
				Err(err) => {
					ctx.display.system(&format!("could not split task: {err}"));
					Vec::new()
				}
			};
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != task);
				let mut seen = ctx
					.seen
					.lock()
					.map_err(|_| Error::Fatal("seen lock".into()))?;
				let added = tasks::enqueue_tasks(&children, &mut state.todo, &mut seen, true);
				if added.is_empty() {
					if !state.todo.iter().any(|t| t == &split_task) {
						state.todo.push_back(split_task.clone());
					}
					ctx.display
						.system("could not split task; moving to back of queue");
				} else {
					ctx.display
						.system(&format!("split into {} subtasks", added.len()));
				}
				ctx.save_state_locked(&state);
			}
			Ok(())
		}
		Error::Connection(msg) => {
			ctx.display.system(&format!("task failed: {msg}"));
			ctx.display.record_reject(false);
			let _ = gitops::revert_task_worktree(
				&ctx.paths.root,
				&ctx.paths.worktrees,
				task,
				&ctx.base_branch,
			);
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != task);
				state.todo.push_back(task.to_string());
				ctx.save_state_locked(&state);
			}
			let message =
				format!("connection issue: {msg}; exit requested; stopping after current tasks");
			ctx.display.system(&message);
			ctx.stop.request(Some(message));
			Ok(())
		}
		Error::Task(msg) => {
			if ctx.stop.is_requested() {
				requeue_stopped(ctx, task);
				return Ok(());
			}
			ctx.display.system(&format!("task failed: {msg}"));
			let key = task_key(task);
			let count = {
				let mut failures = ctx
					.task_failures
					.lock()
					.map_err(|_| Error::Fatal("failure lock".into()))?;
				let c = failures.entry(key).or_insert(0);
				*c += 1;
				*c
			};
			let _ = gitops::revert_task_worktree(
				&ctx.paths.root,
				&ctx.paths.worktrees,
				task,
				&ctx.base_branch,
			);
			if count >= MAX_TASK_FAILURES {
				ctx.display.system(&format!(
					"task failed {count} times; moving to blocked: {task}"
				));
				if let Ok(mut state) = ctx.state.lock() {
					state.in_progress.retain(|t| t != task);
					if !state.blocked.iter().any(|t| t == task) {
						state.blocked.push(task.to_string());
					}
					ctx.save_state_locked(&state);
				}
			} else {
				ctx.display.system("reverting worktree and requeueing task");
				ctx.display.record_reject(false);
				if let Ok(mut state) = ctx.state.lock() {
					state.in_progress.retain(|t| t != task);
					state.todo.push_back(task.to_string());
					ctx.save_state_locked(&state);
				}
			}
			Ok(())
		}
		Error::Fatal(msg) => {
			ctx.display.system(&format!("fatal: {msg}"));
			let _ = gitops::revert_task_worktree(
				&ctx.paths.root,
				&ctx.paths.worktrees,
				task,
				&ctx.base_branch,
			);
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != task);
				state.todo.push_front(task.to_string());
				ctx.save_state_locked(&state);
			}
			Err(Error::Fatal(msg))
		}
		Error::Io(err) => {
			let msg = err.to_string();
			ctx.display.system(&format!("fatal io error: {msg}"));
			Err(Error::Fatal(msg))
		}
	}
}

fn run_job(ctx: &Context, task: &str, color: usize) -> Result<JobOutcome, Error> {
	let _running = ctx.display.started_task();
	let label: String = task.chars().take(50).collect();
	let logger = TaskLogger::new(&ctx.display, &label, color);
	let result = run_task(ctx, task, &logger);
	logger.close();
	result
}

fn run_task(ctx: &Context, task: &str, logger: &TaskLogger) -> Result<JobOutcome, Error> {
	let triage = {
		let _stage = ctx.display.stage("triage");
		triage_task(ctx, task, false)?
	};
	if ctx.stop.is_cancelled() {
		return Err(Error::Stopped);
	}
	match triage {
		TriageOutcome::Pointless => {
			logger.line(&format!("skipping pointless task: {task}"));
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != task);
				if !state.done.iter().any(|t| t == task) {
					state.done.push(task.to_string());
				}
				ctx.save_state_locked(&state);
			}
			return Ok(JobOutcome::Completed);
		}
		TriageOutcome::Reasonable => {}
		TriageOutcome::Children(children) => {
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != task);
				let mut seen = ctx
					.seen
					.lock()
					.map_err(|_| Error::Fatal("seen lock".into()))?;
				let added = tasks::enqueue_tasks(&children, &mut state.todo, &mut seen, true);
				if added.is_empty() {
					ctx.display
						.system("triage returned no usable subtasks; moving to back of queue");
					state.todo.push_back(task.to_string());
				} else {
					ctx.display
						.system(&format!("split into {} subtasks", added.len()));
				}
				ctx.save_state_locked(&state);
			}
			return Ok(JobOutcome::Split);
		}
		TriageOutcome::Unusable => {
			let key = task_key(task);
			let count = {
				let mut failures = ctx
					.triage_failures
					.lock()
					.map_err(|_| Error::Fatal("triage failure lock".into()))?;
				let c = failures.entry(key).or_insert(0);
				*c += 1;
				*c
			};
			if count >= MAX_TRIAGE_FAILURES {
				logger.line(&format!(
					"triage failed {count} times for task; moving to blocked"
				));
				if let Ok(mut state) = ctx.state.lock() {
					state.in_progress.retain(|t| t != task);
					if !state.blocked.iter().any(|t| t == task) {
						state.blocked.push(task.to_string());
					}
					ctx.save_state_locked(&state);
				}
				return Ok(JobOutcome::Split);
			}
			if let Ok(mut state) = ctx.state.lock() {
				state.in_progress.retain(|t| t != task);
				if !state.todo.iter().any(|t| t == task) {
					state.todo.push_back(task.to_string());
				}
				ctx.save_state_locked(&state);
			}
			return Ok(JobOutcome::Split);
		}
	}

	let (worktree, branch, exploration_id) = {
		let _stage = ctx.display.stage("explore");
		let (worktree, branch) = {
			let _lock = ctx
				.state
				.lock()
				.map_err(|_| Error::Fatal("state lock".into()))?;
			gitops::ensure_worktree(
				&ctx.paths.root,
				&ctx.paths.worktrees,
				task,
				&ctx.base_branch,
				Some(logger),
			)?
		};
		let exploration_id = crate::util::uuid_v4();
		let docs_handle = {
			let worktree_clone = worktree.clone();
			let logger_clone = logger.clone();
			let stop = ctx.stop.clone();
			thread::spawn(move || {
				gitops::cargo_docs(&worktree_clone, &logger_clone, &stop);
			})
		};
		let explore_result = maki::plan(
			&ctx.runtime,
			CallOptions {
				prompt: &ctx.prompts.render("EXPLORE", &[("task", task)]),
				cwd: &worktree,
				thinking: None,
				session_id: Some(&exploration_id),
				resume: false,
				fork_id: None,
				role: None,
				logger: Some(logger),
			},
			&ctx.display,
			&ctx.stop,
		);
		let _ = docs_handle.join();
		explore_result?;
		(worktree, branch, exploration_id)
	};

	let plan = {
		let _stage = ctx.display.stage("plan");
		plan_task(ctx, task, &worktree, Some(&exploration_id), logger)?
	};
	let fork_id = if ctx.runtime.same_backend("plan", "exec") {
		Some(exploration_id.clone())
	} else {
		logger.line(
			"plan and implementation use different backends; not forking exploration session",
		);
		None
	};

	let tests_result = {
		let _stage = ctx.display.stage("tests/proofs");
		let execute_prompt = ctx.prompts.render(
			"TESTS_EXECUTE",
			&[
				("task", task),
				("plan", &plan),
				("spec", ctx.prompts.get("SPEC_RULE")),
			],
		);
		let review_prompt = ctx.prompts.render(
			"TESTS_REVIEW",
			&[
				("task", task),
				("plan", &plan),
				("review_rule", ctx.prompts.get("REVIEW_RULE")),
				("spec", ctx.prompts.get("SPEC_RULE")),
			],
		);
		execute_and_review(
			ctx,
			ExecuteRequest {
				task,
				plan: &plan,
				worktree: &worktree,
				label: "tests/proofs",
				execute_prompt: &execute_prompt,
				review_prompt: &review_prompt,
				accept_question: ctx.prompts.get("TESTS_ACCEPT"),
				check_proofs: true,
				expect_failing_tests: true,
				first_attempt_thinking: None,
				exploration_id: fork_id.as_deref(),
				pinned: None,
			},
			logger,
		)?
	};

	let pinned = if tests_result.already_implemented {
		logger.line("functionality already implemented; skipping implementation stage");
		None
	} else {
		Some(PinnedFiles::capture(&worktree)?)
	};
	if let Some(pinned) = &pinned {
		let execute_prompt = ctx.prompts.render(
			"IMPL_EXECUTE",
			&[
				("task", task),
				("plan", &plan),
				("spec", ctx.prompts.get("SPEC_RULE")),
			],
		);
		let review_prompt = ctx.prompts.render(
			"IMPL_REVIEW",
			&[
				("task", task),
				("plan", &plan),
				("review_rule", ctx.prompts.get("REVIEW_RULE")),
			],
		);
		let default_low = ctx.options.impl_thinking.is_none();
		let _stage = ctx.display.stage("implementation");
		execute_and_review(
			ctx,
			ExecuteRequest {
				task,
				plan: &plan,
				worktree: &worktree,
				label: "implementation",
				execute_prompt: &execute_prompt,
				review_prompt: &review_prompt,
				accept_question: ctx.prompts.get("IMPL_ACCEPT"),
				check_proofs: true,
				expect_failing_tests: false,
				first_attempt_thinking: if default_low { Some("low") } else { None },
				exploration_id: fork_id.as_deref(),
				pinned: Some(pinned),
			},
			logger,
		)?;
	}

	{
		let _stage = ctx.display.stage("finalize");
		finalize(ctx, task, &worktree, &branch, logger)?;
	}
	Ok(JobOutcome::Completed)
}

struct ExecuteRequest<'a> {
	task: &'a str,
	plan: &'a str,
	worktree: &'a Path,
	label: &'a str,
	execute_prompt: &'a str,
	review_prompt: &'a str,
	accept_question: &'a str,
	check_proofs: bool,
	expect_failing_tests: bool,
	first_attempt_thinking: Option<&'a str>,
	exploration_id: Option<&'a str>,
	pinned: Option<&'a PinnedFiles>,
}

struct ReviewResult {
	already_implemented: bool,
}

fn execute_and_review(
	ctx: &Context,
	req: ExecuteRequest<'_>,
	logger: &TaskLogger,
) -> Result<ReviewResult, Error> {
	let stage_session = crate::util::uuid_v4();
	let mut feedback = String::new();
	let mut limit = MAX_ATTEMPTS;
	let mut extra_granted = false;
	let mut already_logged = false;
	let mut attempt = 0usize;
	while attempt < limit {
		attempt += 1;
		if ctx.stop.is_cancelled() {
			return Err(Error::Stopped);
		}
		logger.line(&format!("{}: attempt {attempt}/{limit}", req.label));
		let prompt = if attempt == 1 {
			req.execute_prompt.to_string()
		} else {
			feedback.clone()
		};
		let (session_id, resume, fork_id) = if attempt == 1 {
			if let Some(exploration) = req.exploration_id {
				(exploration.to_string(), false, Some(stage_session.clone()))
			} else {
				(stage_session.clone(), false, None)
			}
		} else {
			(stage_session.clone(), true, None)
		};
		let thinking = if attempt == 1 {
			req.first_attempt_thinking
		} else {
			None
		};
		let output = maki::execute(
			&ctx.runtime,
			CallOptions {
				prompt: &prompt,
				cwd: req.worktree,
				thinking,
				session_id: Some(&session_id),
				resume,
				fork_id: fork_id.as_deref(),
				role: None,
				logger: Some(logger),
			},
			&ctx.display,
			&ctx.stop,
		)?;
		if ctx.stop.is_cancelled() {
			return Err(Error::Stopped);
		}
		if spec_fix_marker(&output) {
			return Err(Error::SpecFix {
				task: req.task.to_string(),
				detail: output,
				label: req.label.to_string(),
				worktree: Some(req.worktree.to_path_buf()),
			});
		}
		let already = req.expect_failing_tests && already_implemented_marker(&output);
		if already && !already_logged {
			logger.line("functionality already implemented; skipping implementation");
			already_logged = true;
		}
		let mut rejected = false;
		let base_sha = gitops::merge_base(req.worktree, &ctx.base_branch)?;
		let spec_changed = gitops::spec_changes(req.worktree, &base_sha)?;
		if !spec_changed.is_empty() {
			feedback = ctx.prompts.render(
				"STATIC_CHECK_FAILED",
				&[(
					"violations",
					&format!(
						"spec files must not be modified: {}",
						spec_changed.join(", ")
					),
				)],
			);
			logger.line(&format!("{}: rejected by spec check", req.label));
			rejected = true;
		}
		if !rejected {
			if let Some(pinned) = req.pinned {
				if let Some(message) = pinned.verify_and_restore(req.worktree)? {
					feedback = ctx.prompts.render(
						"STATIC_CHECK_FAILED",
						&[(
							"violations",
							&format!(
								"tests/proofs must not be changed during implementation ({message})"
							),
						)],
					);
					logger.line(&format!("{}: rejected by test/proof check", req.label));
					rejected = true;
				}
			}
		}
		if !rejected && req.check_proofs {
			let changed = crate::agda::changed_agda_files(req.worktree, &base_sha)?;
			let violations = crate::agda::proof_spec_violations(req.worktree, &changed)?;
			if !violations.is_empty() {
				feedback = ctx.prompts.render(
					"PROOF_CHECK_FAILED",
					&[(
						"violations",
						&violations
							.iter()
							.map(|v| format!("- {v}"))
							.collect::<Vec<_>>()
							.join("\n"),
					)],
				);
				logger.line(&format!("{}: rejected by proof check", req.label));
				rejected = true;
			}
		}
		if !rejected {
			let check = crate::checks::CheckRequest {
				worktree: req.worktree,
				base_sha: &base_sha,
				expect_failing_tests: req.expect_failing_tests && !already,
				check_proofs: false,
			};
			let violations = crate::checks::static_check_violations(&check, logger, &ctx.stop)?;
			if !violations.is_empty() {
				feedback = ctx.prompts.render(
					"STATIC_CHECK_FAILED",
					&[(
						"violations",
						&violations
							.iter()
							.map(|v| format!("- {v}"))
							.collect::<Vec<_>>()
							.join("\n"),
					)],
				);
				logger.line(&format!("{}: rejected by static checks", req.label));
				rejected = true;
			}
		}
		if !rejected {
			let copy = review_copy(req.worktree)?;
			let mut review_input = req.review_prompt.to_string();
			if already {
				review_input.push_str(ctx.prompts.get("ALREADY_IMPLEMENTED_REVIEW"));
			}
			let review = maki::check(
				&ctx.runtime,
				CallOptions {
					prompt: &review_input,
					cwd: copy.path(),
					thinking: None,
					session_id: None,
					resume: false,
					fork_id: None,
					role: None,
					logger: Some(logger),
				},
				&ctx.display,
				&ctx.stop,
			)?;
			let state_prompt = ctx.prompts.render(
				"REVIEW_STATE",
				&[
					("task", req.task),
					("plan", req.plan),
					("review", &review),
					("accept_question", req.accept_question),
				],
			);
			let mut ask = |question: &str| {
				maki::check(
					&ctx.runtime,
					CallOptions {
						prompt: question,
						cwd: copy.path(),
						thinking: None,
						session_id: None,
						resume: false,
						fork_id: None,
						role: None,
						logger: Some(logger),
					},
					&ctx.display,
					&ctx.stop,
				)
			};
			let verdict = ask_decision(ctx, &state_prompt, "accept", "reject", &mut ask)?;
			if ctx.stop.is_cancelled() {
				return Err(Error::Stopped);
			}
			if verdict.as_deref() == Some("accept") {
				ctx.display.record_submission_ok();
				return Ok(ReviewResult {
					already_implemented: already,
				});
			}
			feedback = ctx
				.prompts
				.render("REVIEW_FEEDBACK", &[("review", &review)]);
			logger.line(&format!("{}: rejected", req.label));
		}
		let mut retry = attempt < limit;
		if !retry && !extra_granted {
			let retry_prompt = ctx.prompts.render(
				"RETRY_STATE",
				&[
					("task", req.task),
					("plan", req.plan),
					("label", req.label),
					("attempts", &attempt.to_string()),
					("feedback", &feedback),
				],
			);
			let copy = review_copy(req.worktree)?;
			let mut ask = |question: &str| {
				maki::check(
					&ctx.runtime,
					CallOptions {
						prompt: question,
						cwd: copy.path(),
						thinking: None,
						session_id: None,
						resume: false,
						fork_id: None,
						role: None,
						logger: Some(logger),
					},
					&ctx.display,
					&ctx.stop,
				)
			};
			if ask_for_extra_attempts(ctx, &retry_prompt, req.label, &mut ask)? {
				extra_granted = true;
				limit += EXTRA_ATTEMPTS;
				retry = true;
			}
		}
		ctx.display.record_reject(retry);
		if !retry {
			return Err(Error::Rejected(format!(
				"{} not accepted for task: {}",
				req.label, req.task
			)));
		}
	}
	Err(Error::Rejected(format!(
		"{} not accepted for task: {}",
		req.label, req.task
	)))
}

fn plan_task(
	ctx: &Context,
	task: &str,
	worktree: &Path,
	exploration_id: Option<&str>,
	logger: &TaskLogger,
) -> Result<String, Error> {
	let mut previous = String::new();
	let mut limit = MAX_ATTEMPTS;
	let mut extra_granted = false;
	let mut attempt = 0usize;
	let plan_session = crate::util::uuid_v4();
	while attempt < limit {
		attempt += 1;
		if ctx.stop.is_cancelled() {
			return Err(Error::Stopped);
		}
		let mut prompt = ctx.prompts.render("PLAN", &[("task", task)]);
		if !previous.is_empty() {
			prompt.push_str(
				&ctx.prompts
					.render("PLAN_REVISE", &[("previous", &previous)]),
			);
		}
		let candidate = if attempt == 1 {
			if let Some(exploration) = exploration_id {
				maki::plan(
					&ctx.runtime,
					CallOptions {
						prompt: &prompt,
						cwd: worktree,
						thinking: None,
						session_id: Some(exploration),
						resume: false,
						fork_id: Some(&plan_session),
						role: None,
						logger: Some(logger),
					},
					&ctx.display,
					&ctx.stop,
				)?
			} else {
				maki::plan(
					&ctx.runtime,
					CallOptions {
						prompt: &prompt,
						cwd: worktree,
						thinking: None,
						session_id: Some(&plan_session),
						resume: false,
						fork_id: None,
						role: None,
						logger: Some(logger),
					},
					&ctx.display,
					&ctx.stop,
				)?
			}
		} else {
			maki::plan(
				&ctx.runtime,
				CallOptions {
					prompt: &prompt,
					cwd: worktree,
					thinking: None,
					session_id: Some(&plan_session),
					resume: true,
					fork_id: None,
					role: None,
					logger: Some(logger),
				},
				&ctx.display,
				&ctx.stop,
			)?
		};
		let state_prompt = ctx
			.prompts
			.render("PLAN_ACCEPT_STATE", &[("plan", &candidate), ("task", task)]);
		let mut ask = |question: &str| {
			maki::plan(
				&ctx.runtime,
				CallOptions {
					prompt: question,
					cwd: worktree,
					thinking: None,
					session_id: None,
					resume: false,
					fork_id: None,
					role: Some("review"),
					logger: Some(logger),
				},
				&ctx.display,
				&ctx.stop,
			)
		};
		let ok = ask_decision(ctx, &state_prompt, "yes", "no", &mut ask)?;
		if ok.as_deref() == Some("yes") {
			ctx.display.record_submission_ok();
			return Ok(candidate);
		}
		logger.line(&format!("plan rejected ({attempt}/{limit})"));
		let mut retry = attempt < limit;
		if !retry && !extra_granted {
			let retry_prompt = ctx.prompts.render(
				"PLAN_RETRY_STATE",
				&[
					("previous", &candidate),
					("attempts", &attempt.to_string()),
					("task", task),
				],
			);
			if ask_for_extra_attempts(ctx, &retry_prompt, "plan", &mut ask)? {
				extra_granted = true;
				limit += EXTRA_ATTEMPTS;
				retry = true;
			}
		}
		ctx.display.record_reject(retry);
		if !retry {
			return Err(Error::Rejected(format!(
				"no plan accepted for task: {task}"
			)));
		}
		previous = candidate;
	}
	Err(Error::Rejected(format!(
		"no plan accepted for task: {task}"
	)))
}

fn triage_task(ctx: &Context, task: &str, split_required: bool) -> Result<TriageOutcome, Error> {
	let mut previous = String::new();
	for attempt in 1..=MAX_ATTEMPTS {
		if ctx.stop.is_cancelled() {
			return Err(Error::Stopped);
		}
		let mut prompt = if split_required {
			ctx.prompts.render("TRIAGE_SPLIT", &[("task", task)])
		} else {
			ctx.prompts.render("TRIAGE", &[("task", task)])
		};
		if !previous.is_empty() {
			let key = if split_required {
				"TRIAGE_SPLIT_REVISE"
			} else {
				"TRIAGE_REVISE"
			};
			prompt.push_str(&ctx.prompts.render(key, &[("previous", &previous)]));
		}
		let answer = maki::plan(
			&ctx.runtime,
			CallOptions {
				prompt: &prompt,
				cwd: &ctx.paths.root,
				thinking: None,
				session_id: None,
				resume: false,
				fork_id: None,
				role: Some("review"),
				logger: None,
			},
			&ctx.display,
			&ctx.stop,
		)?;
		let answer = answer.trim().to_string();
		if !split_required {
			if verdict(&answer, "yes") {
				return Ok(TriageOutcome::Reasonable);
			}
			if pointless(&answer) {
				return Ok(TriageOutcome::Pointless);
			}
		}
		let children = tasks::parse_task_lines(&answer);
		if !children.is_empty() {
			return Ok(TriageOutcome::Children(children));
		}
		previous = answer;
		ctx.display.system(&format!(
			"triage returned no usable subtasks ({attempt}/{MAX_ATTEMPTS}) for: {task}"
		));
	}
	Ok(TriageOutcome::Unusable)
}

fn ask_decision(
	ctx: &Context,
	prompt: &str,
	accept: &str,
	reject: &str,
	ask: &mut dyn FnMut(&str) -> Result<String, Error>,
) -> Result<Option<String>, Error> {
	let mut previous = String::new();
	for attempt in 1..=MAX_ATTEMPTS {
		if ctx.stop.is_cancelled() {
			return Err(Error::Stopped);
		}
		let mut question = prompt.to_string();
		if !previous.is_empty() {
			question.push_str(&ctx.prompts.render(
				"DECISION_REVISE",
				&[
					("previous", &previous),
					("accept", accept),
					("reject", reject),
				],
			));
		}
		let answer = ask(&question)?.trim().to_string();
		if verdict(&answer, accept) {
			return Ok(Some(accept.to_string()));
		}
		if verdict(&answer, reject) {
			return Ok(Some(reject.to_string()));
		}
		previous = answer;
		ctx.display.system(&format!(
			"decision response unclear ({attempt}/{MAX_ATTEMPTS})"
		));
	}
	Ok(None)
}

fn ask_for_extra_attempts(
	ctx: &Context,
	prompt: &str,
	label: &str,
	ask: &mut dyn FnMut(&str) -> Result<String, Error>,
) -> Result<bool, Error> {
	let answer = ask_decision(ctx, prompt, "yes", "no", ask)?;
	if answer.as_deref() == Some("yes") {
		ctx.display.system(&format!(
			"{label}: giving it {EXTRA_ATTEMPTS} more attempts"
		));
		Ok(true)
	} else {
		Ok(false)
	}
}

fn finalize(
	ctx: &Context,
	task: &str,
	worktree: &Path,
	branch: &str,
	logger: &TaskLogger,
) -> Result<(), Error> {
	{
		let _state = ctx
			.state
			.lock()
			.map_err(|_| Error::Fatal("state lock".into()))?;
		gitops::check_base_branch(&ctx.paths.root, &ctx.base_branch)?;
	}
	let base_sha = gitops::merge_base(worktree, &ctx.base_branch)?;
	let changed = gitops::spec_changes(worktree, &base_sha)?;
	if !changed.is_empty() {
		return Err(Error::Task(format!(
			"spec files must not be modified: {}",
			changed.join(", ")
		)));
	}
	let Some(manifest) = gitops::cargo_manifest(worktree) else {
		return Err(Error::Task(format!(
			"no Cargo.toml found in {}",
			worktree.display()
		)));
	};
	let rel = manifest
		.strip_prefix(worktree)
		.unwrap_or(&manifest)
		.to_string_lossy()
		.replace('\\', "/");
	let mut spec = crate::process::RunSpec::new(
		"cargo",
		vec!["fmt".into(), "--manifest-path".into(), rel],
		worktree,
	);
	spec.timeout = Some(Duration::from_secs(30 * 60));
	let fmt = crate::process::run_command(spec, &ctx.display, Some(logger), &ctx.stop)?;
	if fmt.stopped {
		return Err(Error::Stopped);
	}
	if !fmt.success() {
		return Err(Error::Task(format!(
			"cargo fmt failed:\n{}",
			tail_text(&fmt.combined(), 4000)
		)));
	}
	let trailers = gitops::co_author_trailers(&ctx.runtime.all_models());
	gitops::commit_if_staged(worktree, &[], &["-A"], &format!("task: {task}"), &trailers)?;
	let state_guard = ctx
		.state
		.lock()
		.map_err(|_| Error::Fatal("state lock".into()))?;
	if !gitops::check_base_ancestor(worktree, &ctx.base_branch)? {
		gitops::rebase_onto(worktree, &ctx.base_branch)?;
	}
	gitops::ensure_commit_trailers(worktree, &ctx.base_branch, &trailers)?;
	gitops::check_base_branch(&ctx.paths.root, &ctx.base_branch)?;
	gitops::merge_ff_only(&ctx.paths.root, branch)?;
	let mut state = state_guard;
	state.in_progress.retain(|t| t != task);
	if !state.done.iter().any(|t| t == task) {
		state.done.push(task.to_string());
	}
	ctx.save_state_locked(&state);
	gitops::remove_worktree(&ctx.paths.root, worktree)?;
	gitops::delete_branch(&ctx.paths.root, branch)?;
	Ok(())
}

fn idle_tasks(ctx: &Context) -> Result<Vec<String>, Error> {
	if ctx.stop.is_cancelled() {
		return Err(Error::Stopped);
	}
	let copy = idle_copy(&ctx.paths.root)?;
	let _stage = ctx.display.stage("explore");
	ctx.display.system("idle: looking for tasks");
	let benchmark = maki::check(
		&ctx.runtime,
		CallOptions {
			prompt: ctx.prompts.get("IDLE_BENCHMARK"),
			cwd: copy.path(),
			thinking: None,
			session_id: None,
			resume: false,
			fork_id: None,
			role: None,
			logger: None,
		},
		&ctx.display,
		&ctx.stop,
	)?;
	let mut tasks = tasks::parse_task_lines(&benchmark);
	if ctx.stop.is_cancelled() {
		return Err(Error::Stopped);
	}
	let spec_prompt = ctx.prompts.render(
		"IDLE_SPEC",
		&[
			(
				"root_spec_twitter",
				&ctx.paths
					.root
					.join("spec")
					.join("Twitter.agda")
					.to_string_lossy(),
			),
			(
				"root_spec_interface",
				&ctx.paths
					.root
					.join("spec")
					.join("Interface.agda")
					.to_string_lossy(),
			),
		],
	);
	let spec = maki::plan(
		&ctx.runtime,
		CallOptions {
			prompt: &spec_prompt,
			cwd: copy.path(),
			thinking: None,
			session_id: None,
			resume: false,
			fork_id: None,
			role: None,
			logger: None,
		},
		&ctx.display,
		&ctx.stop,
	)?;
	tasks.extend(tasks::parse_task_lines(&spec));
	Ok(tasks)
}

// ---------------------------------------------------------------------------
// Verdict / marker parsing
// ---------------------------------------------------------------------------

fn is_noise(ch: char) -> bool {
	ch.is_whitespace() || "`*_>#-".contains(ch)
}

fn clean_decision_line(line: &str) -> String {
	let mut text = line.trim_matches(is_noise).to_string();
	while text.ends_with('.') {
		text.pop();
		text = text.trim_end_matches(is_noise).to_string();
	}
	text
}

pub fn verdict(answer: &str, word: &str) -> bool {
	let trimmed = answer.trim();
	let cleaned = clean_decision_line(trimmed);
	if cleaned.eq_ignore_ascii_case(word) {
		return true;
	}
	let lines: Vec<&str> = answer.lines().filter(|l| !l.trim().is_empty()).collect();
	if let Some(first) = lines.first() {
		if clean_decision_line(first).eq_ignore_ascii_case(word) {
			return true;
		}
	}
	if let Some(last) = lines.last() {
		if clean_decision_line(last).eq_ignore_ascii_case(word) {
			return true;
		}
	}
	// Tail verdict after a sentence boundary, e.g. "Looks good. accept"
	let without_noise = trimmed.trim_end_matches(|c| is_noise(c) || c == '.');
	if without_noise.len() >= word.len() {
		let split_at = without_noise.len() - word.len();
		if without_noise.is_char_boundary(split_at)
			&& without_noise[split_at..].eq_ignore_ascii_case(word)
		{
			let prefix = without_noise[..split_at].trim_end_matches(is_noise);
			if let Some(prev) = prefix.chars().last() {
				if matches!(prev, '.' | '!' | '?' | '\n' | ':' | ';') {
					return true;
				}
			}
		}
	}
	false
}

pub fn pointless(answer: &str) -> bool {
	let trimmed = answer.trim();
	if clean_decision_line(trimmed).eq_ignore_ascii_case("pointless") {
		return true;
	}
	let lines: Vec<&str> = answer.lines().filter(|l| !l.trim().is_empty()).collect();
	if let Some(first) = lines.first() {
		if clean_decision_line(first).eq_ignore_ascii_case("pointless") {
			return true;
		}
	}
	// A reply that starts with the word "pointless" counts, like the original
	// first-token rule.
	let stripped = trimmed.trim_matches(|c| is_noise(c));
	let first_token = stripped
		.split(|c: char| c.is_whitespace() || "`*_>.:,-".contains(c))
		.next()
		.unwrap_or("");
	if first_token.eq_ignore_ascii_case("pointless") {
		return true;
	}
	if let Some(last) = lines.last() {
		let cleaned = clean_decision_line(last);
		if cleaned.eq_ignore_ascii_case("pointless") {
			return true;
		}
		// "This task is pointless." must NOT count: only standalone tail token
		// at sentence start (or whole/line). So only exact clean match above.
		let _ = cleaned;
	}
	false
}

fn already_implemented_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| Regex::new(r"(?i)ALREADY[\s_-]+IMPLEMENTED\b").expect("valid marker regex"))
}

pub fn already_implemented_marker(answer: &str) -> bool {
	let re = already_implemented_re();
	for m in re.find_iter(answer) {
		let prefix = &answer[..m.start()];
		let trimmed = prefix.trim_end_matches(is_noise);
		if trimmed.is_empty() {
			return true;
		}
		if let Some(prev) = trimmed.chars().last() {
			if matches!(prev, '.' | '!' | '?' | '\n') {
				return true;
			}
		}
		// line start (ignoring leading noise on that line)
		if let Some(last_line) = prefix.rsplit('\n').next() {
			if last_line.trim_matches(is_noise).is_empty() {
				return true;
			}
		}
	}
	false
}

fn spec_fix_re_any() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| Regex::new(r"(?i)(?:^|[^\w])SPEC_FIX\b").expect("valid SPEC_FIX regex"))
}

fn spec_fix_re_line() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(r"(?mi)^\s*[\s`*_>#\-]*SPEC[- ]FIX\b").expect("valid SPEC FIX regex")
	})
}

pub fn spec_fix_marker(answer: &str) -> bool {
	spec_fix_re_any().is_match(answer) || spec_fix_re_line().is_match(answer)
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn verdicts_tolerate_narration_and_markdown() {
		assert!(verdict("accept", "accept"));
		assert!(verdict("Accept.", "accept"));
		assert!(verdict("**accept**", "accept"));
		assert!(verdict("Looks good.\naccept", "accept"));
		assert!(verdict("I think it is fine. accept", "accept"));
		assert!(!verdict("reject", "accept"));
		assert!(!verdict("not accept", "accept"));
	}

	#[test]
	fn pointless_rules() {
		assert!(pointless("pointless"));
		assert!(pointless("**Pointless**"));
		assert!(pointless("Pointless task that only reads"));
		assert!(!pointless("This task is pointless."));
		assert!(!pointless("not pointless"));
	}

	#[test]
	fn markers_match_expected_positions() {
		assert!(already_implemented_marker("ALREADY_IMPLEMENTED"));
		assert!(already_implemented_marker("Done. ALREADY IMPLEMENTED now"));
		assert!(!already_implemented_marker(
			"Not ALREADY_IMPLEMENTED (routes absent), no SPEC_FIX needed"
		));
		assert!(spec_fix_marker("SPEC_FIX: the property is unprovable"));
		assert!(spec_fix_marker("Done. SPEC_FIX: the spec needs a change"));
		assert!(spec_fix_marker(
			"- **SPEC_FIX**: the property is unprovable"
		));
		assert!(!spec_fix_marker("no spec fix needed"));
		assert!(spec_fix_marker(
			"Not ALREADY_IMPLEMENTED, no SPEC_FIX needed"
		));
	}

	#[test]
	fn marker_regression_cases() {
		// "no SPEC_FIX needed" uses the space form and is not at line start.
		assert!(!spec_fix_marker("routes absent), no spec fix needed"));
		assert!(spec_fix_marker("SPEC_FIX: broken"));
	}
}

#[cfg(test)]
mod e2e_tests {
	use super::*;
	use std::fs;
	use std::os::unix::fs::PermissionsExt;
	use std::path::PathBuf;
	use std::process::Command;
	use std::sync::Mutex;

	use crate::config::Paths;
	use crate::util::TempDir;

	static ENV_LOCK: Mutex<()> = Mutex::new(());

	fn write_executable(path: &Path, content: &str) {
		fs::write(path, content).unwrap();
		let mut perms = fs::metadata(path).unwrap().permissions();
		perms.set_mode(0o755);
		fs::set_permissions(path, perms).unwrap();
	}

	fn git(cwd: &Path, args: &[&str]) -> String {
		let output = Command::new("git")
			.args(args)
			.current_dir(cwd)
			.env("GIT_CONFIG_NOSYSTEM", "1")
			.output()
			.expect("git runs");
		assert!(
			output.status.success(),
			"git {:?} failed: {}",
			args,
			String::from_utf8_lossy(&output.stderr)
		);
		String::from_utf8_lossy(&output.stdout).to_string()
	}

	const FAKE_MAKI: &str = r#"#!/bin/sh
prompt=""
for arg in "$@"; do prompt="$arg"; done
printf '%s\n---\n' "$prompt" >> "$FAKE_MAKI_LOG"
has() { printf '%s' "$prompt" | grep -qF "$1"; }
if [ "$FAKE_MODE" = "connection" ]; then
  echo "API error (503): service unavailable" >&2
  exit 1
fi
if [ "$FAKE_MODE" = "specfix" ] && has "Write basic unit tests and mostly QuickCheck"; then
  echo "SPEC_FIX: the widget property needs a new spec axiom"
  exit 0
fi
if has "Write a plan for how to implement"; then
  echo "1. do the thing"
elif has "Does this plan answer every question"; then
  if [ "$FAKE_MODE" = "reject_split" ]; then echo "no"; else echo "yes"; fi
elif has "Is it worth giving it one more go"; then
  echo "no"
elif has "Explore this repository"; then
  echo "Explored."
elif has "First quickly check whether this is a pointless task"; then
  if [ "$FAKE_MODE" = "split" ] && has "Add widget"; then
    printf '%s\n' "- [ ] part one" "- [ ] part two"
    exit 0
  fi
  if [ "$FAKE_MODE" = "split" ]; then echo "pointless"; exit 0; fi
  if [ "$FAKE_MODE" = "reject_split" ] && has "smaller part"; then echo "pointless"; exit 0; fi
  echo "yes"
elif has "This task has failed repeatedly"; then
  echo "- [ ] smaller part"
elif has "Write basic unit tests and mostly QuickCheck"; then
  mkdir -p backend/tests backend/src
  echo "// test" > backend/tests/new_test.rs
  printf 'module ImplProofs where\nproof : Set\nproof = specThing helper\nhelper : Set\nhelper = Set\n' > backend/ImplProofs.agda
  echo "// stub" > backend/src/lib.rs
  if [ "$FAKE_MODE" = "slowstop" ]; then : > "$FAKE_STAGE_MARKER"; sleep 0.4; fi
  if [ "$FAKE_MODE" = "already" ]; then
    : > "$FAKE_IMPL_MARKER"
    echo "ALREADY_IMPLEMENTED"
  else
    echo "done"
  fi
elif has "Implement this task in Rust"; then
  echo "// implemented" > backend/src/lib.rs
  : > "$FAKE_IMPL_MARKER"
  echo "done"
elif has "You are only reviewing"; then
  echo "dirty from reviewer" > review_dirty.txt
  echo "Looks fine."
elif has "Should these tests and proofs be accepted?"; then
  echo "accept"
elif has "Should this implementation be accepted?"; then
  echo "accept"
elif has "Run benchmarks/performance analysis"; then
  :
elif has "Review "; then
  :
else
  echo "yes"
fi
"#;

	const FAKE_CARGO: &str = r#"#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_CARGO_LOG"
for arg in "$@"; do
  case "$arg" in
    fmt|clippy|doc) exit 0 ;;
    --no-run) exit 0 ;;
  esac
done
if [ -f "$FAKE_IMPL_MARKER" ]; then
  echo "test result: ok. 1 passed; 0 failed"
  exit 0
fi
echo "test result: FAILED. 1 passed; 1 failed"
exit 101
"#;

	const FAKE_AGDA: &str = r#"#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_AGDA_LOG"
exit 0
"#;

	struct EnvGuard {
		saved: Vec<(String, Option<String>)>,
	}

	impl EnvGuard {
		fn set(vars: &[(&str, String)]) -> Self {
			let mut saved = Vec::new();
			for (key, value) in vars {
				saved.push((key.to_string(), std::env::var(key).ok()));
				// SAFETY: tests serialize environment mutation through ENV_LOCK.
				unsafe { std::env::set_var(key, value) };
			}
			Self { saved }
		}
	}

	impl Drop for EnvGuard {
		fn drop(&mut self) {
			for (key, old) in &self.saved {
				match old {
					Some(value) => unsafe { std::env::set_var(key, value) },
					None => unsafe { std::env::remove_var(key) },
				}
			}
		}
	}

	struct Fixture {
		_tmp: TempDir,
		root: PathBuf,
		home: PathBuf,
		bin: PathBuf,
		fake_marker: PathBuf,
		maki_log: PathBuf,
	}

	fn setup_fixture() -> Fixture {
		let tmp = TempDir::new("fmloop-e2e").unwrap();
		let root = tmp.path().join("repo");
		let home = tmp.path().join("home");
		let bin = tmp.path().join("bin");
		fs::create_dir_all(root.join("spec")).unwrap();
		fs::create_dir_all(root.join("backend").join("src")).unwrap();
		fs::create_dir_all(root.join("backend").join("tests")).unwrap();
		fs::create_dir_all(&home).unwrap();
		fs::create_dir_all(&bin).unwrap();
		fs::write(
			root.join("spec").join("Twitter.agda"),
			"module Twitter where\nspecThing : Set\nspecThing = Set\n",
		)
		.unwrap();
		fs::write(
			root.join("spec").join("Interface.agda"),
			"module Interface where\n",
		)
		.unwrap();
		fs::write(
			root.join("backend").join("Cargo.toml"),
			"[package]\nname = \"app\"\nversion = \"0.1.0\"\n",
		)
		.unwrap();
		fs::write(
			root.join("backend").join("src").join("lib.rs"),
			"// initial\n",
		)
		.unwrap();
		fs::write(
			root.join("backend").join("tests").join("existing.rs"),
			"// existing\n",
		)
		.unwrap();
		git(&root, &["init", "-b", "master"]);
		git(&root, &["config", "user.email", "test@example.com"]);
		git(&root, &["config", "user.name", "Test"]);
		git(&root, &["add", "."]);
		git(&root, &["commit", "-m", "initial"]);
		fs::write(root.join("todo.md"), "# Tasks\n\n- [ ] Add widget\n").unwrap();
		write_executable(&bin.join("maki"), FAKE_MAKI);
		write_executable(&bin.join("cargo"), FAKE_CARGO);
		write_executable(&bin.join("agda"), FAKE_AGDA);
		let fake_marker = root.join(".fake-impl-marker");
		let maki_log = root.join(".fake-maki.log");
		Fixture {
			_tmp: tmp,
			root,
			home,
			bin,
			fake_marker,
			maki_log,
		}
	}

	fn with_env(fixture: &Fixture, mode: &str) -> EnvGuard {
		let path = format!(
			"{}:{}",
			fixture.bin.display(),
			std::env::var("PATH").unwrap_or_default()
		);
		EnvGuard::set(&[
			("PATH", path),
			("FAKE_MAKI_LOG", fixture.maki_log.display().to_string()),
			(
				"FAKE_CARGO_LOG",
				fixture.root.join(".fake-cargo.log").display().to_string(),
			),
			(
				"FAKE_AGDA_LOG",
				fixture.root.join(".fake-agda.log").display().to_string(),
			),
			(
				"FAKE_IMPL_MARKER",
				fixture.fake_marker.display().to_string(),
			),
			("FAKE_MODE", mode.to_string()),
			(
				"FAKE_STAGE_MARKER",
				fixture.root.join(".fake-stage").display().to_string(),
			),
			("HOME", fixture.home.display().to_string()),
			("OPENROUTER_API_KEY", "test-key".to_string()),
			("NO_COLOR", "1".to_string()),
		])
	}

	fn make_context(fixture: &Fixture) -> (Context, Arc<StopState>) {
		let options = Options {
			jobs: 1,
			..Default::default()
		};
		let prompts = Prompts::load(None).unwrap();
		let runtime = MakiRuntime::enter(&options).unwrap();
		let display = Display::new(Some(&fixture.root));
		let stop = Arc::new(StopState::new());
		let ctx = Context::new(
			Paths::new(fixture.root.clone()),
			options,
			prompts,
			runtime,
			display,
			stop.clone(),
		)
		.unwrap();
		preflight(&ctx).unwrap();
		(ctx, stop)
	}

	fn run_with_fixture(fixture: &Fixture, mode: &str) -> (Result<i32, Error>, Arc<StopState>) {
		let _env = with_env(fixture, mode);
		let (ctx, stop) = make_context(fixture);
		(run_loop(ctx), stop)
	}

	#[test]
	fn graceful_stop_waits_for_current_task_to_finish() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let _env = with_env(&fixture, "slowstop");
		let (ctx, stop) = make_context(&fixture);
		let stop_clone = stop.clone();
		let handle = thread::spawn(move || run_loop(ctx));
		let marker = fixture.root.join(".fake-stage");
		let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
		while !marker.exists() && std::time::Instant::now() < deadline {
			thread::sleep(std::time::Duration::from_millis(20));
		}
		assert!(marker.exists(), "slow stage did not start");
		// This is what Ctrl-D does: stop dispatching new tasks, but let the
		// currently running task finish.
		stop_clone.request(None);
		let code = handle
			.join()
			.unwrap()
			.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 0);
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(
			todo.contains("- [x] Add widget"),
			"current task must finish and merge: {todo}"
		);
		assert!(
			fixture.fake_marker.exists(),
			"implementation stage must run"
		);
		let lib =
			fs::read_to_string(fixture.root.join("backend").join("src").join("lib.rs")).unwrap();
		assert!(lib.contains("// implemented"));
	}

	#[test]
	fn full_pipeline_commits_merged_task_and_isolates_reviewer() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let (result, stop) = run_with_fixture(&fixture, "normal");
		let code = result.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 0, "stop message: {:?}", stop.message());
		assert!(fixture.fake_marker.exists(), "implementation stage ran");
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(todo.contains("- [x] Add widget"), "todo: {todo}");
		let lib =
			fs::read_to_string(fixture.root.join("backend").join("src").join("lib.rs")).unwrap();
		assert!(lib.contains("// implemented"));
		assert!(
			!fixture.root.join(".worktrees").exists()
				|| fs::read_dir(fixture.root.join(".worktrees"))
					.unwrap()
					.next()
					.is_none(),
			"worktrees should be cleaned after merge"
		);
		assert!(
			!fixture.root.join("review_dirty.txt").exists(),
			"reviewer wrote into the real worktree"
		);
		assert!(
			fixture
				.root
				.join("backend")
				.join("tests")
				.join("new_test.rs")
				.exists()
		);
		assert!(
			fixture
				.root
				.join("backend")
				.join("ImplProofs.agda")
				.exists()
		);
		let log = git(&fixture.root, &["log", "--format=%B%x00"]);
		assert!(log.contains("task: Add widget"));
		assert!(log.contains("Co-authored-by: maki@default <maki@default>"));
		assert!(fixture.maki_log.exists());
	}

	#[test]
	fn split_task_replaces_task_with_pointless_children() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let (result, _stop) = run_with_fixture(&fixture, "split");
		let code = result.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 0);
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(todo.contains("- [x] part one"), "todo: {todo}");
		assert!(todo.contains("- [x] part two"), "todo: {todo}");
		assert!(!todo.contains("- [ ] Add widget"), "todo: {todo}");
	}

	#[test]
	fn rejected_plan_is_split_after_retry_attempts() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let (result, _stop) = run_with_fixture(&fixture, "reject_split");
		let code = result.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 0);
		let maki_log = fs::read_to_string(&fixture.maki_log).unwrap();
		assert!(maki_log.contains("must be split into smaller tasks"));
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(todo.contains("- [x] smaller part"), "todo: {todo}");
		assert!(!todo.contains("- [x] Add widget"), "todo: {todo}");
	}

	#[test]
	fn connection_error_stops_loop_and_requeues_task() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let (result, stop) = run_with_fixture(&fixture, "connection");
		let code = result.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 0);
		assert!(
			stop.message()
				.unwrap_or_default()
				.contains("connection issue"),
			"stop message: {:?}",
			stop.message()
		);
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(todo.contains("- [ ] Add widget"), "todo: {todo}");
		assert!(
			!fixture.root.join(".worktrees").exists()
				|| fs::read_dir(fixture.root.join(".worktrees"))
					.unwrap()
					.next()
					.is_none()
		);
	}

	#[test]
	fn already_implemented_reply_skips_implementation_stage() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let (result, _stop) = run_with_fixture(&fixture, "already");
		let code = result.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 0);
		let maki_log = fs::read_to_string(&fixture.maki_log).unwrap();
		assert!(
			!maki_log.contains("Implement this task in Rust"),
			"implementation stage should be skipped"
		);
		assert!(fixture.fake_marker.exists());
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(todo.contains("- [x] Add widget"), "todo: {todo}");
	}

	#[test]
	fn pinned_files_restore_modifications_and_remove_added_files() {
		let tmp = TempDir::new("pinned-test").unwrap();
		let root = tmp.path();
		fs::create_dir_all(root.join("backend").join("tests")).unwrap();
		fs::write(
			root.join("backend").join("tests").join("new_test.rs"),
			"// original",
		)
		.unwrap();
		fs::write(
			root.join("backend").join("ImplProofs.agda"),
			"module ImplProofs where\n",
		)
		.unwrap();
		fs::create_dir_all(root.join("spec")).unwrap();
		fs::write(
			root.join("spec").join("Twitter.agda"),
			"module Twitter where\n",
		)
		.unwrap();
		let pinned = PinnedFiles::capture(root).unwrap();
		fs::write(
			root.join("backend").join("tests").join("new_test.rs"),
			"// weakened",
		)
		.unwrap();
		fs::write(
			root.join("backend").join("tests").join("extra.rs"),
			"// added",
		)
		.unwrap();
		fs::remove_file(root.join("backend").join("ImplProofs.agda")).unwrap();
		let message = pinned.verify_and_restore(root).unwrap().unwrap();
		assert!(message.contains("new_test.rs"));
		assert!(message.contains("ImplProofs.agda"));
		assert_eq!(
			fs::read_to_string(root.join("backend").join("tests").join("new_test.rs")).unwrap(),
			"// original"
		);
		assert!(!root.join("backend").join("tests").join("extra.rs").exists());
		assert!(root.join("backend").join("ImplProofs.agda").exists());
	}

	#[test]
	fn specfix_stops_loop_preserves_worktree_and_writes_markdown() {
		let _lock = ENV_LOCK.lock().unwrap();
		let fixture = setup_fixture();
		let (result, _stop) = run_with_fixture(&fixture, "specfix");
		let code = result.unwrap_or_else(|err| panic!("workflow failed: {err}"));
		assert_eq!(code, 2);
		let report = fs::read_to_string(fixture.root.join("SPEC_FIX.md")).unwrap();
		assert!(report.contains("Spec fix needed"));
		assert!(report.contains("new spec axiom"));
		assert!(report.contains("Worktree:"));
		let worktrees: Vec<_> = fs::read_dir(fixture.root.join(".worktrees"))
			.unwrap()
			.filter_map(|entry| entry.ok())
			.collect();
		assert_eq!(worktrees.len(), 1, "SpecFix must preserve the worktree");
		let todo = fs::read_to_string(fixture.root.join("todo.md")).unwrap();
		assert!(
			todo.contains("- [ ] Add widget"),
			"task should stay pending: {todo}"
		);
		let log = git(&fixture.root, &["log", "--oneline"]);
		assert_eq!(
			log.lines().count(),
			1,
			"nothing should be merged on SpecFix"
		);
	}
}
