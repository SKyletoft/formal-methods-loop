use std::collections::{HashSet, VecDeque};
use std::fs;
use std::path::Path;
use std::sync::OnceLock;

use regex::Regex;

use crate::display::Display;
use crate::errors::Error;
use crate::gitops;
use crate::sha256;
use crate::util::atomic_write;

pub const SPLIT_FLAG: &str = "[needs to be split into smaller tasks]";

fn task_line_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(
			r"^\s*(?:>+\s*)*(?:[*_]+\s*)?(?:[-*]\s*\[[ xX]\]\s+|\[[ xX]\]\s+|[-*]\s+|\d+[.)]\s+)(.+?)\s*$",
		)
		.expect("valid task line regex")
	})
}

fn checkbox_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| Regex::new(r"^\[[ xX]\]\s*").expect("valid checkbox regex"))
}

fn task_key_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| Regex::new(r"[^a-z0-9]+").expect("valid slug regex"))
}

pub fn task_key(task: &str) -> String {
	task.split_whitespace()
		.collect::<Vec<_>>()
		.join(" ")
		.to_lowercase()
}

pub fn needs_split(task: &str) -> bool {
	task.contains(SPLIT_FLAG)
}

pub fn mark_for_split(task: &str) -> String {
	if needs_split(task) {
		task.to_string()
	} else {
		format!("{task} {SPLIT_FLAG}")
	}
}

pub fn task_slug(task: &str) -> String {
	let key = task_key(task);
	let slug_body: String = task_key_re()
		.replace_all(&key, "-")
		.trim_matches('-')
		.to_string();
	let mut slug: String = slug_body.chars().take(40).collect();
	slug = slug.trim_end_matches('-').to_string();
	if slug.is_empty() {
		slug = "task".to_string();
	}
	let digest = &sha256::hex(key.as_bytes())[..10];
	format!("{slug}-{digest}")
}

fn clean_task_title(text: &str) -> String {
	let mut current = text.trim().to_string();
	loop {
		let mut cleaned = checkbox_re().replace(&current, "").to_string();
		cleaned = cleaned
			.trim_start_matches(['*', '_', '`'])
			.trim()
			.to_string();
		cleaned = cleaned.trim_end_matches(['*', '_', '`']).trim().to_string();
		if cleaned == current {
			return cleaned;
		}
		current = cleaned;
	}
}

pub fn parse_task_lines(text: &str) -> Vec<String> {
	let mut tasks = Vec::new();
	for raw in text.lines() {
		if let Some(m) = task_line_re().captures(raw) {
			if let Some(title) = m.get(1) {
				let task = clean_task_title(title.as_str());
				if !task.is_empty() {
					tasks.push(task);
				}
			}
		}
	}
	tasks
}

#[derive(Debug, Default, Clone)]
pub struct TodoState {
	pub todo: VecDeque<String>,
	pub in_progress: Vec<String>,
	pub blocked: Vec<String>,
	pub done: Vec<String>,
	pub extra: Vec<String>,
}

impl TodoState {
	pub fn pending_count(&self) -> usize {
		self.todo.len() + self.in_progress.len()
	}

	pub fn render(&self) -> String {
		let mut lines = vec!["# Tasks".to_string(), String::new()];
		let mut seen = HashSet::new();
		for task in self.in_progress.iter().chain(self.todo.iter()) {
			if seen.insert(task_key(task)) {
				lines.push(format!("- [ ] {task}"));
			}
		}
		if !self.blocked.is_empty() {
			lines.push(String::new());
			for task in &self.blocked {
				lines.push(format!("- [!] {task}"));
			}
		}
		if !self.done.is_empty() {
			lines.push(String::new());
			for task in &self.done {
				lines.push(format!("- [x] {task}"));
			}
		}
		if !self.extra.is_empty() {
			lines.push(String::new());
			lines.extend(self.extra.iter().cloned());
		}
		lines.join("\n") + "\n"
	}
}

pub fn load_todo(path: &Path) -> TodoState {
	let mut state = TodoState::default();
	let Ok(text) = fs::read_to_string(path) else {
		return state;
	};
	let pending_re = Regex::new(r"^\s*-\s*\[ \]\s+(.+?)\s*$").expect("valid pending regex");
	let done_re = Regex::new(r"^\s*-\s*\[[xX]\]\s+(.+?)\s*$").expect("valid done regex");
	let blocked_re = Regex::new(r"^\s*-\s*\[!\]\s+(.+?)\s*$").expect("valid blocked regex");
	for line in text.lines() {
		if let Some(c) = pending_re.captures(line) {
			state.todo.push_back(c[1].trim().to_string());
		} else if let Some(c) = done_re.captures(line) {
			state.done.push(c[1].trim().to_string());
		} else if let Some(c) = blocked_re.captures(line) {
			state.blocked.push(c[1].trim().to_string());
		} else if !line.trim().is_empty() && line.trim() != "# Tasks" {
			state.extra.push(line.to_string());
		}
	}
	state
}

pub fn save_todo(path: &Path, state: &TodoState) -> Result<(), Error> {
	atomic_write(path, &state.render())?;
	Ok(())
}

pub fn save_todo_safe(root: &Path, path: &Path, state: &TodoState, display: &Display) {
	if let Err(err) = save_todo(path, state) {
		display.system(&format!(
			"could not save {}: {err}; continuing in memory",
			path.display()
		));
		return;
	}
	let message = format!(
		"todo: {} pending, {} done",
		state.pending_count(),
		state.done.len()
	);
	match gitops::commit_if_staged(
		root,
		&["todo.md"],
		&["--", "todo.md"],
		&message,
		&[gitops::loop_trailer()],
	) {
		Ok(_) => {}
		Err(err) => display.system(&format!("could not commit todo.md: {err}")),
	}
}

pub fn enqueue_tasks(
	tasks: &[String],
	todo: &mut VecDeque<String>,
	seen: &mut HashSet<String>,
	front: bool,
) -> Vec<String> {
	let mut added = Vec::new();
	for task in tasks {
		let key = task_key(task);
		if key.is_empty() || !seen.insert(key) {
			continue;
		}
		added.push(task.clone());
	}
	if front {
		for task in added.iter().rev() {
			todo.push_front(task.clone());
		}
	} else {
		for task in &added {
			todo.push_back(task.clone());
		}
	}
	added
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn parses_task_list_variants() {
		let tasks = parse_task_lines(
			"- [ ] first\n* [x] second\n1. third\n- **fourth**\n> - [ ] fifth\nnot a task\n",
		);
		assert_eq!(tasks, vec!["first", "second", "third", "fourth", "fifth"]);
	}

	#[test]
	fn slug_is_stable_and_collision_resistant() {
		let a = task_slug("Fix the bug");
		let b = task_slug("fix   the   bug");
		assert_eq!(a, b);
		assert!(a.starts_with("fix-the-bug-"));
		let digest = &crate::sha256::hex(task_key("Fix the bug").as_bytes())[..10];
		assert_eq!(a, format!("fix-the-bug-{digest}"));
		assert_ne!(a, task_slug("Fix another bug"));
	}

	#[test]
	fn todo_round_trips_with_notes() {
		let dir = crate::util::TempDir::new("todo-test").unwrap();
		let path = dir.path().join("todo.md");
		fs::write(
			&path,
			"# Tasks\n\n- [ ] one\n- [!] blocked\n- [x] done\n\nSome notes\n",
		)
		.unwrap();
		let mut state = load_todo(&path);
		assert_eq!(state.todo, VecDeque::from(vec!["one".to_string()]));
		assert_eq!(state.blocked, vec!["blocked"]);
		assert_eq!(state.done, vec!["done"]);
		assert_eq!(state.extra, vec!["Some notes"]);
		state.todo.push_back("two".into());
		save_todo(&path, &state).unwrap();
		let reloaded = load_todo(&path);
		assert_eq!(reloaded.todo.len(), 2);
		assert_eq!(reloaded.blocked, vec!["blocked"]);
		assert_eq!(reloaded.done, vec!["done"]);
		assert_eq!(reloaded.extra, vec!["Some notes"]);
	}

	#[test]
	fn parses_bare_checkbox_and_skips_empty() {
		let tasks = parse_task_lines("[ ] bare\n- [ ]\n- [x]   \n- normal bullet\n> [x] quoted\n");
		assert_eq!(tasks, vec!["bare", "normal bullet", "quoted"]);
	}

	#[test]
	fn dedup_and_front_enqueue() {
		let mut todo = VecDeque::from(vec!["existing".to_string()]);
		let mut seen = HashSet::from([task_key("existing")]);
		let added = enqueue_tasks(
			&["one".into(), "existing".into(), "two".into()],
			&mut todo,
			&mut seen,
			true,
		);
		assert_eq!(added, vec!["one", "two"]);
		assert_eq!(
			todo,
			VecDeque::from(vec![
				"one".to_string(),
				"two".to_string(),
				"existing".to_string()
			])
		);
	}
}
