use std::io::{BufRead, BufReader, Read};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crate::display::{Display, TaskLogger};
use crate::errors::{Error, StopState};
use crate::util::command_line;

const MAX_CAPTURE: usize = 32 * 1024 * 1024;
const SIGTERM: i32 = 15;
const SIGKILL: i32 = 9;

unsafe extern "C" {
	fn setsid() -> i32;
	fn kill(pid: i32, sig: i32) -> i32;
}

#[derive(Debug)]
pub struct ProcessOutput {
	pub status: ExitStatus,
	pub stdout: String,
	pub stderr: String,
	pub timed_out: bool,
	pub stopped: bool,
}

impl ProcessOutput {
	pub fn success(&self) -> bool {
		self.status.success()
	}

	pub fn combined(&self) -> String {
		let mut out = String::new();
		if !self.stderr.trim().is_empty() {
			out.push_str(&self.stderr);
		}
		if !self.stdout.trim().is_empty() {
			if !out.is_empty() {
				out.push('\n');
			}
			out.push_str(&self.stdout);
		}
		out
	}
}

pub struct RunSpec<'a> {
	pub program: &'a str,
	pub args: Vec<String>,
	pub cwd: &'a Path,
	pub env_set: Vec<(String, String)>,
	pub env_remove: Vec<String>,
	pub timeout: Option<Duration>,
	pub echo: bool,
	pub log_cmd: bool,
}

impl<'a> RunSpec<'a> {
	pub fn new(program: &'a str, args: Vec<String>, cwd: &'a Path) -> Self {
		Self {
			program,
			args,
			cwd,
			env_set: Vec::new(),
			env_remove: Vec::new(),
			timeout: None,
			echo: true,
			log_cmd: true,
		}
	}
}

fn push_capped(buf: &mut String, text: &str, limit: usize) {
	buf.push_str(text);
	if buf.len() > limit {
		let keep = limit / 2;
		let mut start = buf.len() - keep;
		while start < buf.len() && !buf.is_char_boundary(start) {
			start += 1;
		}
		*buf = buf[start..].to_string();
	}
}

fn read_stream<R: Read + Send + 'static>(
	stream: R,
	echo_handle: Option<(Display, Option<(String, usize)>)>,
) -> thread::JoinHandle<String> {
	thread::spawn(move || {
		let mut reader = BufReader::new(stream);
		let mut collected = String::new();
		let mut pending_utf8: Vec<u8> = Vec::new();
		let mut pending_line = String::new();
		let tui = echo_handle
			.as_ref()
			.map(|(display, _)| display.tui_active())
			.unwrap_or(false);

		let mut emit_text = |text: &str, collected: &mut String| {
			push_capped(collected, text, MAX_CAPTURE);
			let Some((display, target)) = &echo_handle else {
				return;
			};
			if tui {
				// Send chunks immediately; the TUI reassembles partial lines.
				match target {
					Some((label, color)) => display.stream_chunk(label, *color, text),
					None => display.system_chunk(text),
				}
			} else {
				pending_line.push_str(text);
				while let Some(pos) = pending_line.find('\n') {
					let line: String = pending_line.drain(..=pos).collect();
					let line = line.trim_end_matches(['\r', '\n']).to_string();
					match target {
						Some((label, color)) => display.task_line(label, *color, &line),
						None => display.system_raw(&line),
					}
				}
			}
		};

		let mut buf = [0u8; 8192];
		loop {
			match reader.read(&mut buf) {
				Ok(0) => break,
				Ok(n) => {
					pending_utf8.extend_from_slice(&buf[..n]);
					loop {
						let (valid, invalid) = match std::str::from_utf8(&pending_utf8) {
							Ok(s) => (s.len(), 0),
							Err(err) => match err.error_len() {
								Some(len) => (err.valid_up_to(), len),
								None => (err.valid_up_to(), usize::MAX),
							},
						};
						if valid > 0 {
							let text = std::str::from_utf8(&pending_utf8[..valid]).unwrap_or("");
							emit_text(text, &mut collected);
						}
						if invalid == usize::MAX {
							// Incomplete UTF-8 sequence at the end; wait for more bytes.
							if valid > 0 {
								pending_utf8.drain(..valid);
							}
							break;
						}
						if invalid > 0 {
							emit_text("\u{FFFD}", &mut collected);
							pending_utf8.drain(..valid + invalid);
							continue;
						}
						pending_utf8.drain(..valid);
						break;
					}
				}
				Err(_) => break,
			}
		}
		if !pending_utf8.is_empty() {
			let text = String::from_utf8_lossy(&pending_utf8).to_string();
			emit_text(&text, &mut collected);
		}
		if !tui && !pending_line.is_empty() {
			let line = pending_line.trim_end_matches(['\r', '\n']).to_string();
			if let Some((display, target)) = &echo_handle {
				match target {
					Some((label, color)) => display.task_line(label, *color, &line),
					None => display.system_raw(&line),
				}
			}
		}
		collected
	})
}

fn kill_group(pid: u32, sig: i32) {
	#[cfg(unix)]
	unsafe {
		kill(-(pid as i32), sig);
		kill(pid as i32, sig);
	}
}

/// Run a command with streaming output, timeout, and process-group cleanup.
pub fn run_command(
	spec: RunSpec<'_>,
	display: &Display,
	logger: Option<&TaskLogger>,
	stop: &Arc<StopState>,
) -> Result<ProcessOutput, Error> {
	let command = command_line(spec.program, &spec.args);
	if spec.log_cmd {
		match logger {
			Some(log) => log.line(&command),
			None => display.system(&command[2..]),
		}
	}
	let mut cmd = Command::new(spec.program);
	cmd.args(&spec.args);
	cmd.current_dir(spec.cwd);
	cmd.stdin(Stdio::null());
	cmd.stdout(Stdio::piped());
	cmd.stderr(Stdio::piped());
	for (key, value) in &spec.env_set {
		cmd.env(key, value);
	}
	for key in &spec.env_remove {
		cmd.env_remove(key);
	}
	#[cfg(unix)]
	{
		// Put the child in its own session/process group so we can kill
		// grandchildren (cargo, nix, shells) on timeout or stop.
		unsafe {
			cmd.pre_exec(|| {
				setsid();
				Ok(())
			});
		}
	}
	let mut child = cmd.spawn().map_err(|err| {
		if err.kind() == std::io::ErrorKind::NotFound {
			Error::Fatal(format!("could not run {}: {err}", spec.program))
		} else {
			Error::Io(err)
		}
	})?;
	let pid = child.id();
	let echo_handle = if spec.echo {
		Some((display.clone(), logger.map(|l| (l.label.clone(), l.color))))
	} else {
		None
	};
	let stdout_reader = child
		.stdout
		.take()
		.map(|stream| read_stream(stream, echo_handle.clone().filter(|_| true)));
	let stderr_reader = child
		.stderr
		.take()
		.map(|stream| read_stream(stream, echo_handle));

	let started = Instant::now();
	let mut timed_out = false;
	let mut stopped = false;
	let status = loop {
		match child.try_wait() {
			Ok(Some(status)) => break status,
			Ok(None) => {}
			Err(err) => return Err(Error::Io(err)),
		}
		if stop.is_cancelled() {
			stopped = true;
			kill_group(pid, SIGTERM);
			thread::sleep(Duration::from_millis(100));
			kill_group(pid, SIGKILL);
			break child.wait().map_err(Error::Io)?;
		}
		if let Some(timeout) = spec.timeout {
			if started.elapsed() > timeout {
				timed_out = true;
				kill_group(pid, SIGTERM);
				thread::sleep(Duration::from_millis(200));
				kill_group(pid, SIGKILL);
				break child.wait().map_err(Error::Io)?;
			}
		}
		thread::sleep(Duration::from_millis(50));
	};
	let stdout = stdout_reader
		.and_then(|h| h.join().ok())
		.unwrap_or_default();
	let stderr = stderr_reader
		.and_then(|h| h.join().ok())
		.unwrap_or_default();
	Ok(ProcessOutput {
		status,
		stdout,
		stderr,
		timed_out,
		stopped,
	})
}

/// Convenience wrapper for commands whose output is not echoed.
pub fn capture(
	program: &str,
	args: &[impl AsRef<str>],
	cwd: &Path,
) -> Result<ProcessOutput, Error> {
	let args: Vec<String> = args.iter().map(|a| a.as_ref().to_string()).collect();
	let mut spec = RunSpec::new(program, args, cwd);
	spec.echo = false;
	spec.log_cmd = false;
	let display = Display::new(None);
	let stop = Arc::new(StopState::new());
	run_command(spec, &display, None, &stop)
}

pub fn find_program(program: &str) -> Option<PathBuf> {
	if program.contains('/') {
		let path = PathBuf::from(program);
		return path.is_file().then_some(path);
	}
	let paths = std::env::var_os("PATH")?;
	for dir in std::env::split_paths(&paths) {
		let candidate = dir.join(program);
		if candidate.is_file() {
			return Some(candidate);
		}
	}
	None
}

#[cfg(test)]
mod tests {
	use super::*;
	use std::time::Instant;

	#[test]
	fn timeout_kills_the_process_group() {
		let dir = crate::util::TempDir::new("proc-timeout").unwrap();
		let mut spec = RunSpec::new("sh", vec!["-c".into(), "sleep 30".into()], dir.path());
		spec.timeout = Some(Duration::from_millis(300));
		spec.log_cmd = false;
		spec.echo = false;
		let display = Display::new(None);
		let stop = Arc::new(StopState::new());
		let started = Instant::now();
		let output = run_command(spec, &display, None, &stop).unwrap();
		assert!(output.timed_out);
		assert!(!output.success());
		assert!(started.elapsed() < Duration::from_secs(5));
	}

	#[test]
	fn cancel_interrupts_running_command() {
		let dir = crate::util::TempDir::new("proc-stop").unwrap();
		let stop = Arc::new(StopState::new());
		let stop_thread = stop.clone();
		thread::spawn(move || {
			thread::sleep(Duration::from_millis(150));
			stop_thread.cancel(None);
		});
		let mut spec = RunSpec::new("sh", vec!["-c".into(), "sleep 30".into()], dir.path());
		spec.timeout = None;
		spec.log_cmd = false;
		spec.echo = false;
		let display = Display::new(None);
		let started = Instant::now();
		let output = run_command(spec, &display, None, &stop).unwrap();
		assert!(output.stopped);
		assert!(started.elapsed() < Duration::from_secs(5));
	}
}

#[cfg(test)]
mod more_tests {
	use super::*;

	#[test]
	fn missing_program_is_fatal() {
		let dir = crate::util::TempDir::new("proc-missing").unwrap();
		let mut spec = RunSpec::new("definitely-not-a-real-binary-xyz", vec![], dir.path());
		spec.log_cmd = false;
		spec.echo = false;
		let display = Display::new(None);
		let stop = Arc::new(StopState::new());
		let err = run_command(spec, &display, None, &stop).unwrap_err();
		assert!(matches!(err, Error::Fatal(_)), "got: {err}");
	}

	#[test]
	fn captures_stdout_and_stderr_without_echo() {
		let dir = crate::util::TempDir::new("proc-capture").unwrap();
		let mut spec = RunSpec::new(
			"sh",
			vec!["-c".into(), "echo out; echo err >&2; echo more".into()],
			dir.path(),
		);
		spec.log_cmd = false;
		spec.echo = false;
		let display = Display::new(None);
		let stop = Arc::new(StopState::new());
		let output = run_command(spec, &display, None, &stop).unwrap();
		assert!(output.success());
		assert!(output.stdout.contains("out"));
		assert!(output.stdout.contains("more"));
		assert!(output.stderr.contains("err"));
		assert!(!output.timed_out);
		assert!(!output.stopped);
	}
}

#[cfg(test)]
mod streaming_tests {
	use super::*;
	use crate::display::UiEvent;
	use std::sync::mpsc;
	use std::time::Instant;

	#[test]
	fn tui_gets_partial_output_before_command_finishes() {
		let (tx, rx) = mpsc::channel();
		let display = Display::new(None);
		display.set_tui(Some(tx));
		let logger = TaskLogger::new(&display, "task", 0);
		let dir = crate::util::TempDir::new("proc-live").unwrap();
		let stop = Arc::new(StopState::new());
		let work = dir.path().to_path_buf();
		let display_thread = display.clone();
		let logger_thread = logger.clone();
		let stop_thread = stop.clone();
		let handle = thread::spawn(move || {
			let mut spec = RunSpec::new(
				"sh",
				vec![
					"-c".into(),
					"printf partial; sleep 0.8; printf ' done\\n'".into(),
				],
				&work,
			);
			spec.echo = true;
			spec.log_cmd = false;
			run_command(spec, &display_thread, Some(&logger_thread), &stop_thread).unwrap()
		});
		let started = Instant::now();
		let mut saw_partial = false;
		while started.elapsed() < Duration::from_millis(600) {
			match rx.recv_timeout(Duration::from_millis(150)) {
				Ok(UiEvent::Output { text, .. }) | Ok(UiEvent::Line { text, .. }) => {
					if text.contains("partial") {
						saw_partial = true;
						break;
					}
				}
				Ok(_) => {}
				Err(_) => {}
			}
		}
		assert!(
			saw_partial,
			"partial output must reach the TUI before the command exits"
		);
		assert!(
			started.elapsed() < Duration::from_millis(700),
			"output arrived too late: {:?}",
			started.elapsed()
		);
		let _ = handle.join();
	}
}

#[cfg(test)]
mod graceful_stop_tests {
	use super::*;
	use std::time::Instant;

	#[test]
	fn graceful_stop_lets_running_command_finish() {
		let dir = crate::util::TempDir::new("proc-graceful").unwrap();
		let stop = Arc::new(StopState::new());
		let stop_thread = stop.clone();
		thread::spawn(move || {
			thread::sleep(Duration::from_millis(50));
			stop_thread.request(None);
		});
		let mut spec = RunSpec::new(
			"sh",
			vec!["-c".into(), "sleep 0.2; echo finished".into()],
			dir.path(),
		);
		spec.log_cmd = false;
		spec.echo = false;
		let display = Display::new(None);
		let started = Instant::now();
		let output = run_command(spec, &display, None, &stop).unwrap();
		assert!(output.success());
		assert!(output.stdout.contains("finished"));
		assert!(!output.stopped);
		assert!(started.elapsed() >= Duration::from_millis(150));
	}
}
