use std::fmt;
use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};

use regex::Regex;

#[derive(Debug)]
pub enum Error {
	Io(io::Error),
	/// Ordinary task/agent/build failure; the task can be retried.
	Task(String),
	/// The model backend clearly reported an API/connection failure.
	Connection(String),
	/// The plan/tests/implementation was rejected by a reviewer.
	Rejected(String),
	/// An agent says the spec itself has to change. Human only.
	SpecFix {
		task: String,
		detail: String,
		label: String,
		worktree: Option<PathBuf>,
	},
	/// A stop was requested while this task was running.
	Stopped,
	/// Unrecoverable startup/configuration problem.
	Fatal(String),
}

impl fmt::Display for Error {
	fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
		match self {
			Error::Io(err) => write!(f, "{err}"),
			Error::Task(msg)
			| Error::Connection(msg)
			| Error::Rejected(msg)
			| Error::Fatal(msg) => write!(f, "{msg}"),
			Error::SpecFix { label, detail, .. } => {
				write!(f, "spec fix needed during {label}: {detail}")
			}
			Error::Stopped => write!(f, "stopped"),
		}
	}
}

impl std::error::Error for Error {}

impl From<io::Error> for Error {
	fn from(err: io::Error) -> Self {
		Error::Io(err)
	}
}

fn api_error_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| Regex::new(r"(?i)API error \([^)\n]+\):").expect("valid API error regex"))
}

/// True only when a line clearly starts with a backend API error header
/// (with at most a short single-line prefix, e.g. "warning: Ollama: ").
pub fn is_connection_error(text: &str) -> bool {
	let re = api_error_re();
	for line in text.lines() {
		if let Some(m) = re.find(line) {
			if line[..m.start()].chars().count() <= 120 {
				return true;
			}
		}
	}
	false
}

/// True when an exit-0 model reply starts with a clear API error header.
/// Model prose that merely quotes an API error in the middle is not an error.
pub fn api_error_issue(text: &str) -> bool {
	let trimmed = text.trim();
	let re = api_error_re();
	if let Some(m) = re.find(trimmed) {
		let prefix = &trimmed[..m.start()];
		return !prefix.contains('\n') && prefix.chars().count() <= 120;
	}
	false
}

#[derive(Debug, Default)]
pub struct StopState {
	requested: AtomicBool,
	cancelled: AtomicBool,
	message: Mutex<Option<String>>,
}

impl StopState {
	pub fn new() -> Self {
		Self::default()
	}

	/// Request a graceful stop: finish the current task, do not start new ones.
	pub fn request(&self, message: Option<String>) {
		let first = !self.requested.swap(true, Ordering::SeqCst);
		if first {
			self.set_message(message);
		}
	}

	/// Request an immediate cancellation: also interrupt running commands.
	pub fn cancel(&self, message: Option<String>) {
		self.cancelled.store(true, Ordering::SeqCst);
		self.requested.store(true, Ordering::SeqCst);
		self.set_message(message);
	}

	fn set_message(&self, message: Option<String>) {
		if let Some(message) = message {
			if let Ok(mut guard) = self.message.lock() {
				*guard = Some(message);
			}
		}
	}

	/// True when stopping gracefully or immediately.
	pub fn is_requested(&self) -> bool {
		self.requested.load(Ordering::SeqCst) || SIGNAL_CANCEL.load(Ordering::SeqCst)
	}

	/// True only for immediate cancellation (fatal error / Ctrl-C / Ctrl-Q).
	pub fn is_cancelled(&self) -> bool {
		self.cancelled.load(Ordering::SeqCst) || SIGNAL_CANCEL.load(Ordering::SeqCst)
	}

	pub fn message(&self) -> Option<String> {
		self.message.lock().ok().and_then(|guard| guard.clone())
	}
}

static SIGNAL_CANCEL: AtomicBool = AtomicBool::new(false);

#[cfg(unix)]
unsafe extern "C" {
	fn signal(sig: i32, handler: extern "C" fn(i32)) -> usize;
}

extern "C" fn signal_handler(_sig: i32) {
	SIGNAL_CANCEL.store(true, Ordering::SeqCst);
}

/// Install SIGINT/SIGTERM handlers that immediately cancel running commands.
/// Ctrl-D in headless mode is handled separately as a graceful stop.
pub fn install_signal_handlers() {
	#[cfg(unix)]
	unsafe {
		// SIGINT = 2, SIGTERM = 15
		signal(2, signal_handler);
		signal(15, signal_handler);
	}
}

pub fn close_reason(stop: &StopState, error: Option<&Error>) -> Option<String> {
	if let Some(error) = error {
		return Some(error.to_string());
	}
	if let Some(message) = stop.message() {
		return Some(message);
	}
	if stop.is_requested() {
		return None;
	}
	Some("no tasks remaining".to_string())
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn graceful_stop_does_not_cancel_but_cancel_does() {
		let stop = StopState::new();
		assert!(!stop.is_requested());
		assert!(!stop.is_cancelled());
		stop.request(Some("bye".into()));
		assert!(stop.is_requested());
		assert!(!stop.is_cancelled());
		assert_eq!(stop.message().as_deref(), Some("bye"));
		stop.cancel(Some("fatal".into()));
		assert!(stop.is_cancelled());
		assert!(stop.is_requested());
	}
}
