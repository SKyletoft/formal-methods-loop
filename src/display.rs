use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::sync::mpsc::Sender;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const TASK_COLOR_NAMES: [&str; 6] = ["cyan", "magenta", "yellow", "green", "blue", "red"];
pub const TASK_ANSI: [&str; 6] = ["36", "35", "33", "32", "34", "31"];
pub const STAGE_ORDER: [&str; 7] = [
	"triage",
	"explore",
	"plan",
	"tests/proofs",
	"implementation",
	"finalize",
	"recovery",
];

#[derive(Debug, Clone)]
pub enum UiEvent {
	Open {
		label: String,
		color: usize,
	},
	Line {
		label: String,
		color: usize,
		text: String,
	},
	/// Raw output chunk (possibly a partial line), streamed immediately.
	Output {
		label: String,
		color: usize,
		text: String,
	},
	Close {
		label: String,
	},
	System(String),
}

#[derive(Debug)]
struct Stats {
	started: Instant,
	running: usize,
	completed: usize,
	aborted: usize,
	retries: usize,
	submissions_ok: usize,
	stages: [usize; 7],
}

impl Default for Stats {
	fn default() -> Self {
		Self {
			started: Instant::now(),
			running: 0,
			completed: 0,
			aborted: 0,
			retries: 0,
			submissions_ok: 0,
			stages: [0; 7],
		}
	}
}

#[derive(Clone)]
pub struct Display {
	inner: Arc<DisplayInner>,
}

struct DisplayInner {
	tui: Mutex<Option<Sender<UiEvent>>>,
	headless_tty: bool,
	color: bool,
	logs_dir: Option<PathBuf>,
	stats: Mutex<Stats>,
	/// Serializes stdout writes. The value is the currently printed width of
	/// the transient status line (0 when no status line is on screen).
	stdout_lock: Mutex<usize>,
	task_files: Mutex<HashMap<String, Arc<Mutex<File>>>>,
}

impl Display {
	pub fn new(root: Option<&Path>) -> Self {
		let headless_tty = std::io::stdout().is_terminal();
		let color = headless_tty && std::env::var_os("NO_COLOR").is_none();
		let logs_dir = root.map(|r| r.join(".fmloop").join("logs"));
		Self {
			inner: Arc::new(DisplayInner {
				tui: Mutex::new(None),
				headless_tty,
				color,
				logs_dir,
				stats: Mutex::new(Stats::default()),
				stdout_lock: Mutex::new(0),
				task_files: Mutex::new(HashMap::new()),
			}),
		}
	}

	pub fn headless_tty(&self) -> bool {
		self.inner.headless_tty && !self.tui_active()
	}

	pub fn tui_active(&self) -> bool {
		self.inner.tui.lock().map(|g| g.is_some()).unwrap_or(false)
	}

	pub fn set_tui(&self, sender: Option<Sender<UiEvent>>) {
		if let Ok(mut guard) = self.inner.tui.lock() {
			*guard = sender;
		}
	}

	pub fn reset_stats(&self) {
		if let Ok(mut stats) = self.inner.stats.lock() {
			*stats = Stats::default();
		}
	}

	pub fn record_submission_ok(&self) {
		if let Ok(mut s) = self.inner.stats.lock() {
			s.submissions_ok += 1;
		}
	}

	pub fn record_completed(&self) {
		if let Ok(mut s) = self.inner.stats.lock() {
			s.completed += 1;
		}
	}

	pub fn record_reject(&self, retry: bool) {
		if let Ok(mut s) = self.inner.stats.lock() {
			if retry {
				s.retries += 1;
			} else {
				s.aborted += 1;
			}
		}
	}

	pub fn started_task(&self) -> RunningGuard {
		if let Ok(mut s) = self.inner.stats.lock() {
			s.running += 1;
		}
		RunningGuard {
			display: self.clone(),
		}
	}

	pub fn stage(&self, name: &'static str) -> StageGuard {
		let index = STAGE_ORDER.iter().position(|s| *s == name);
		if let Some(index) = index {
			if let Ok(mut s) = self.inner.stats.lock() {
				s.stages[index] += 1;
			}
		}
		StageGuard {
			display: self.clone(),
			index,
		}
	}

	pub fn session_status(&self) -> String {
		let s = match self.inner.stats.lock() {
			Ok(s) => s,
			Err(_) => return String::new(),
		};
		let elapsed = s.started.elapsed().as_secs();
		let (hours, minutes, seconds) = (elapsed / 3600, (elapsed % 3600) / 60, elapsed % 60);
		let mut parts = vec![
			format!("{hours}:{minutes:02}:{seconds:02}"),
			"::".to_string(),
			format!("completed={}", s.completed),
			format!("aborted={}", s.aborted),
			format!("running={}", s.running),
		];
		for (idx, stage) in STAGE_ORDER.iter().enumerate() {
			if s.stages[idx] > 0 {
				parts.push(format!("{stage}={}", s.stages[idx]));
			}
		}
		parts.push(format!("ok={}", s.submissions_ok));
		parts.push(format!("retry={}", s.retries));
		parts.join(" ")
	}

	fn clear_status_locked(width: &mut usize) {
		if *width > 0 {
			let mut stdout = std::io::stdout();
			let _ = write!(stdout, "\r{}\r", " ".repeat(*width));
			let _ = stdout.flush();
			*width = 0;
		}
	}

	pub fn system(&self, message: &str) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					let _ = tx.send(UiEvent::System(message.to_string()));
				}
			}
			return;
		}
		let mut lock = self
			.inner
			.stdout_lock
			.lock()
			.unwrap_or_else(|e| e.into_inner());
		Self::clear_status_locked(&mut lock);
		println!("[loop] {message}");
	}

	pub fn system_raw(&self, text: &str) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					let _ = tx.send(UiEvent::System(text.to_string()));
				}
			}
			return;
		}
		let mut lock = self
			.inner
			.stdout_lock
			.lock()
			.unwrap_or_else(|e| e.into_inner());
		Self::clear_status_locked(&mut lock);
		println!("{text}");
	}

	pub fn task_line(&self, label: &str, color: usize, text: &str) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					for line in text.split('\n') {
						let _ = tx.send(UiEvent::Line {
							label: label.to_string(),
							color,
							text: line.to_string(),
						});
					}
				}
			}
			return;
		}
		let mut lock = self
			.inner
			.stdout_lock
			.lock()
			.unwrap_or_else(|e| e.into_inner());
		Self::clear_status_locked(&mut lock);
		for line in text.split('\n') {
			println!("{}", format_task_line(label, color, line, self.inner.color));
		}
	}

	/// Print the transient session status line in place (headless TTY mode).
	pub fn print_status_line(&self) {
		if self.tui_active() || !self.inner.headless_tty {
			return;
		}
		let status = self.session_status();
		let rendered = format_status_line(&status, self.inner.color);
		let mut lock = self
			.inner
			.stdout_lock
			.lock()
			.unwrap_or_else(|e| e.into_inner());
		Self::clear_status_locked(&mut lock);
		let mut stdout = std::io::stdout();
		let _ = write!(stdout, "{rendered}");
		let _ = stdout.flush();
		*lock = status.chars().count();
	}

	/// Clear the transient status and print a final newline-terminated status.
	pub fn print_final_status(&self) {
		if self.tui_active() || !self.inner.headless_tty {
			return;
		}
		let status = self.session_status();
		let rendered = format_status_line(&status, self.inner.color);
		let mut lock = self
			.inner
			.stdout_lock
			.lock()
			.unwrap_or_else(|e| e.into_inner());
		Self::clear_status_locked(&mut lock);
		println!("{rendered}");
	}

	/// Stream a raw output chunk to the TUI immediately without waiting for a
	/// newline. In headless mode this falls back to line printing.
	pub fn stream_chunk(&self, label: &str, color: usize, text: &str) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					let _ = tx.send(UiEvent::Output {
						label: label.to_string(),
						color,
						text: text.to_string(),
					});
				}
			}
			return;
		}
		self.task_line(label, color, text.trim_end_matches(['\r', '\n']));
	}

	pub fn system_chunk(&self, text: &str) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					let _ = tx.send(UiEvent::System(text.to_string()));
				}
			}
			return;
		}
		self.system_raw(text.trim_end_matches(['\r', '\n']));
	}

	pub fn task_open(&self, label: &str, color: usize) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					let _ = tx.send(UiEvent::Open {
						label: label.to_string(),
						color,
					});
				}
			}
		}
	}

	pub fn task_close(&self, label: &str) {
		if self.tui_active() {
			if let Ok(guard) = self.inner.tui.lock() {
				if let Some(tx) = guard.as_ref() {
					let _ = tx.send(UiEvent::Close {
						label: label.to_string(),
					});
				}
			}
		}
	}

	fn task_file(&self, label: &str) -> Option<Arc<Mutex<File>>> {
		let dir = self.inner.logs_dir.as_ref()?;
		if let Ok(mut files) = self.inner.task_files.lock() {
			if let Some(file) = files.get(label) {
				return Some(file.clone());
			}
			if fs::create_dir_all(dir).is_err() {
				return None;
			}
			let safe: String = label
				.chars()
				.map(|c| {
					if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
						c
					} else {
						'-'
					}
				})
				.collect();
			let digest = crate::sha256::hex(label.as_bytes());
			let path = dir.join(format!("{safe}-{}.log", &digest[..8]));
			let file = OpenOptions::new()
				.create(true)
				.write(true)
				.truncate(true)
				.open(path)
				.ok()?;
			let file = Arc::new(Mutex::new(file));
			files.insert(label.to_string(), file.clone());
			return Some(file);
		}
		None
	}
}

fn format_status_line(status: &str, color: bool) -> String {
	status
		.split(' ')
		.map(|part| {
			if color && part.starts_with("completed=") {
				format!("\x1b[32m{part}\x1b[0m")
			} else if color && part.starts_with("aborted=") {
				format!("\x1b[31m{part}\x1b[0m")
			} else {
				part.to_string()
			}
		})
		.collect::<Vec<_>>()
		.join(" ")
}

fn format_task_line(label: &str, color: usize, text: &str, color_enabled: bool) -> String {
	if color_enabled {
		let code = TASK_ANSI[color % TASK_ANSI.len()];
		format!("\x1b[{code}m[{label}] {text}\x1b[0m")
	} else {
		format!("[{label}] {text}")
	}
}

pub struct RunningGuard {
	display: Display,
}

impl Drop for RunningGuard {
	fn drop(&mut self) {
		if let Ok(mut s) = self.display.inner.stats.lock() {
			s.running = s.running.saturating_sub(1);
		}
	}
}

pub struct StageGuard {
	display: Display,
	index: Option<usize>,
}

impl Drop for StageGuard {
	fn drop(&mut self) {
		if let Some(index) = self.index {
			if let Ok(mut s) = self.display.inner.stats.lock() {
				s.stages[index] = s.stages[index].saturating_sub(1);
			}
		}
	}
}

/// Per-task output sink: writes tagged lines to the terminal/TUI and also
/// mirrors them into `.fmloop/logs/<task>.log`.
#[derive(Clone)]
pub struct TaskLogger {
	pub display: Display,
	pub label: String,
	pub color: usize,
	file: Option<Arc<Mutex<File>>>,
}

impl TaskLogger {
	pub fn new(display: &Display, label: &str, color: usize) -> Self {
		let file = display.task_file(label);
		display.task_open(label, color);
		Self {
			display: display.clone(),
			label: label.to_string(),
			color,
			file,
		}
	}

	pub fn line(&self, text: &str) {
		self.display.task_line(&self.label, self.color, text);
		if let Some(file) = &self.file {
			if let Ok(mut f) = file.lock() {
				for line in text.split('\n') {
					let _ = writeln!(f, "[{}] {line}", self.label);
				}
			}
		}
	}

	pub fn prompt(&self, profile: &str, prompt: &str) {
		self.line(&format!("--- {profile} prompt ---"));
		self.line(prompt);
	}

	pub fn close(&self) {
		self.display.task_close(&self.label);
	}
}

pub fn timestamp() -> String {
	let secs = SystemTime::now()
		.duration_since(UNIX_EPOCH)
		.unwrap_or(Duration::ZERO)
		.as_secs();
	let (h, m, s) = ((secs / 3600) % 24, (secs / 60) % 60, secs % 60);
	format!("{h:02}:{m:02}:{s:02}")
}

#[cfg(test)]
mod tests {
	use super::*;
	use crate::util::TempDir;

	#[test]
	fn session_status_counts_running_stages_and_results() {
		let display = Display::new(None);
		display.reset_stats();
		{
			let _stage = display.stage("plan");
			let _running = display.started_task();
			let status = display.session_status();
			assert!(status.contains("running=1"), "status: {status}");
			assert!(status.contains("plan=1"), "status: {status}");
			assert!(status.contains("completed=0"), "status: {status}");
		}
		display.record_submission_ok();
		display.record_completed();
		display.record_reject(true);
		display.record_reject(false);
		let status = display.session_status();
		assert!(status.contains("running=0"), "status: {status}");
		assert!(status.contains("completed=1"), "status: {status}");
		assert!(status.contains("aborted=1"), "status: {status}");
		assert!(status.contains("ok=1"), "status: {status}");
		assert!(status.contains("retry=1"), "status: {status}");
		assert!(
			!status.contains("plan=1"),
			"stage count should drop: {status}"
		);
	}

	#[test]
	fn status_and_task_lines_include_expected_colours() {
		let status = "0:00:01 :: completed=2 aborted=1 running=3 ok=4 retry=1";
		let coloured = format_status_line(status, true);
		assert!(coloured.contains("\x1b[32mcompleted=2\x1b[0m"));
		assert!(coloured.contains("\x1b[31maborted=1\x1b[0m"));
		assert!(coloured.contains(" running=3 ok=4"));
		let plain = format_status_line(status, false);
		assert_eq!(plain, status);
		assert!(!plain.contains('\x1b'));

		let task = format_task_line("my task", 1, "output", true);
		assert_eq!(task, "\x1b[35m[my task] output\x1b[0m");
		let task_plain = format_task_line("my task", 1, "output", false);
		assert_eq!(task_plain, "[my task] output");
	}

	#[test]
	fn task_logger_writes_a_log_file() {
		let tmp = TempDir::new("display-log").unwrap();
		let display = Display::new(Some(tmp.path()));
		let logger = TaskLogger::new(&display, "my task", 1);
		logger.line("hello\nworld");
		logger.close();
		let logs_dir = tmp.path().join(".fmloop").join("logs");
		let entries: Vec<_> = fs::read_dir(&logs_dir)
			.unwrap()
			.filter_map(|e| e.ok())
			.collect();
		assert_eq!(entries.len(), 1);
		let content = fs::read_to_string(entries[0].path()).unwrap();
		assert!(content.contains("[my task] hello"));
		assert!(content.contains("[my task] world"));
	}
}
