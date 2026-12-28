use std::collections::VecDeque;
use std::io::{self, IsTerminal};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crossterm::event::{self, Event, KeyCode, KeyEventKind, KeyModifiers};
use crossterm::execute;
use crossterm::terminal::{
	EnterAlternateScreen, LeaveAlternateScreen, disable_raw_mode, enable_raw_mode,
};
use ratatui::Frame;
use ratatui::Terminal;
use ratatui::backend::CrosstermBackend;
use ratatui::layout::{Constraint, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Paragraph};

use crate::display::{TASK_COLOR_NAMES, UiEvent};
use crate::errors::{Error, StopState, close_reason};
use crate::workflow::{self, Context};

pub fn grid_dimensions(count: usize) -> (usize, usize) {
	if count == 0 {
		return (1, 1);
	}
	if count <= 3 {
		return (count, 1);
	}
	let columns = (count as f64).sqrt().ceil() as usize;
	let rows = (count + columns - 1) / columns;
	(columns, rows)
}

struct Pane {
	label: String,
	color: usize,
	lines: VecDeque<String>,
	partial: String,
	done: bool,
}

fn push_into_pane(pane: &mut Pane, text: &str) {
	for ch in text.chars() {
		match ch {
			'\n' | '\r' => {
				if !pane.partial.is_empty() {
					let line = std::mem::take(&mut pane.partial);
					pane.lines.push_back(line);
				}
			}
			_ => pane.partial.push(ch),
		}
	}
	while pane.lines.len() > 2000 {
		pane.lines.pop_front();
	}
}

struct TermRestore;

impl Drop for TermRestore {
	fn drop(&mut self) {
		let _ = disable_raw_mode();
		let _ = execute!(io::stdout(), LeaveAlternateScreen);
	}
}

fn color_for(index: usize) -> Color {
	match TASK_COLOR_NAMES[index % TASK_COLOR_NAMES.len()] {
		"cyan" => Color::Cyan,
		"magenta" => Color::Magenta,
		"yellow" => Color::Yellow,
		"green" => Color::Green,
		"blue" => Color::Blue,
		"red" => Color::Red,
		_ => Color::Cyan,
	}
}

fn truncate_chars(text: &str, width: usize) -> String {
	if width == 0 {
		return String::new();
	}
	text.chars().take(width).collect()
}

fn draw_pane(frame: &mut Frame, area: Rect, pane: &Pane) {
	let border_color = if pane.done {
		Color::DarkGray
	} else {
		color_for(pane.color)
	};
	let title_width = area.width.saturating_sub(2) as usize;
	let title = truncate_chars(&pane.label, title_width);
	let block = Block::default()
		.borders(Borders::ALL)
		.border_style(Style::default().fg(border_color))
		.title(title);
	let inner_height = area.height.saturating_sub(2) as usize;
	let inner_width = area.width.saturating_sub(2) as usize;
	let mut all_lines: Vec<&str> = pane.lines.iter().map(|s| s.as_str()).collect();
	if !pane.partial.is_empty() {
		all_lines.push(&pane.partial);
	}
	let start = all_lines.len().saturating_sub(inner_height);
	let visible: Vec<String> = all_lines
		.into_iter()
		.skip(start)
		.map(|line| truncate_chars(line, inner_width))
		.collect();
	let paragraph = Paragraph::new(visible.join("\n")).block(block);
	frame.render_widget(paragraph, area);
}

fn draw(frame: &mut Frame, panes: &[Pane], status: &str, notice: &str) {
	let chunks = Layout::vertical([
		Constraint::Min(1),
		Constraint::Length(1),
		Constraint::Length(1),
	])
	.split(frame.area());
	if panes.is_empty() {
		let waiting =
			Paragraph::new("waiting for tasks...").block(Block::default().borders(Borders::ALL));
		frame.render_widget(waiting, chunks[0]);
	} else {
		let (cols, rows) = grid_dimensions(panes.len());
		let row_rects =
			Layout::vertical(vec![Constraint::Ratio(1, rows as u32); rows]).split(chunks[0]);
		for r in 0..rows {
			let col_rects = Layout::horizontal(vec![Constraint::Ratio(1, cols as u32); cols])
				.split(row_rects[r]);
			for c in 0..cols {
				let idx = r * cols + c;
				if idx >= panes.len() {
					break;
				}
				draw_pane(frame, col_rects[c], &panes[idx]);
			}
		}
	}
	let notice_paragraph =
		Paragraph::new(notice.to_string()).style(Style::default().fg(Color::Yellow));
	frame.render_widget(notice_paragraph, chunks[1]);
	let mut spans: Vec<Span> = Vec::new();
	for (idx, part) in status.split(' ').enumerate() {
		if idx > 0 {
			spans.push(Span::raw(" "));
		}
		let color = if part.starts_with("completed=") {
			Some(Color::Green)
		} else if part.starts_with("aborted=") {
			Some(Color::Red)
		} else {
			None
		};
		let style = color.map(|c| Style::default().fg(c)).unwrap_or_default();
		spans.push(Span::styled(part.to_string(), style));
	}
	frame.render_widget(
		Paragraph::new(Line::from(spans)).style(Style::default().add_modifier(Modifier::BOLD)),
		chunks[2],
	);
}

fn handle_event(panes: &mut Vec<Pane>, notice: &mut String, max_parallel: usize, event: UiEvent) {
	match event {
		UiEvent::Open { label, color } => {
			if !panes.iter().any(|p| p.label == label) {
				panes.push(Pane {
					label,
					color,
					lines: VecDeque::new(),
					partial: String::new(),
					done: false,
				});
			}
		}
		UiEvent::Line { label, color, text } => {
			if let Some(pane) = panes.iter_mut().find(|p| p.label == label) {
				push_into_pane(pane, &text);
				push_into_pane(pane, "\n");
			} else {
				let mut pane = Pane {
					label,
					color,
					lines: VecDeque::new(),
					partial: String::new(),
					done: false,
				};
				push_into_pane(&mut pane, &text);
				push_into_pane(&mut pane, "\n");
				panes.push(pane);
			}
		}
		UiEvent::Output { label, color, text } => {
			if let Some(pane) = panes.iter_mut().find(|p| p.label == label) {
				push_into_pane(pane, &text);
			} else {
				let mut pane = Pane {
					label,
					color,
					lines: VecDeque::new(),
					partial: String::new(),
					done: false,
				};
				push_into_pane(&mut pane, &text);
				panes.push(pane);
			}
		}
		UiEvent::Close { label } => {
			if let Some(pane) = panes.iter_mut().find(|p| p.label == label) {
				if !pane.partial.is_empty() {
					let line = std::mem::take(&mut pane.partial);
					pane.lines.push_back(line);
				}
				pane.done = true;
			}
			let limit = (max_parallel * 2).max(6);
			while panes.len() > limit {
				if let Some(pos) = panes.iter().position(|p| p.done) {
					panes.remove(pos);
				} else {
					break;
				}
			}
		}
		UiEvent::System(text) => {
			if let Some(line) = text.lines().rev().find(|l| !l.trim().is_empty()) {
				*notice = line.trim().to_string();
			}
		}
	}
}

/// Ctrl-D waits for the current task; Ctrl-C and Ctrl-Q cancel immediately.
fn handle_control_key(stop: &StopState, code: KeyCode, modifiers: KeyModifiers) -> Option<String> {
	if !modifiers.contains(KeyModifiers::CONTROL) {
		return None;
	}
	match code {
		KeyCode::Char('d') => {
			stop.request(None);
			Some("exit requested; stopping after current task".to_string())
		}
		KeyCode::Char('c') | KeyCode::Char('q') => {
			let message = "exit requested; cancelling immediately".to_string();
			stop.cancel(Some(message.clone()));
			Some(message)
		}
		_ => None,
	}
}

fn drain_events(
	rx: &Receiver<UiEvent>,
	panes: &mut Vec<Pane>,
	notice: &mut String,
	max_parallel: usize,
) {
	while let Ok(event) = rx.try_recv() {
		handle_event(panes, notice, max_parallel, event);
	}
}

pub fn run(ctx: Context) -> Result<i32, Error> {
	let (tx, rx) = std::sync::mpsc::channel::<UiEvent>();
	let display = ctx.display.clone();
	let stop = ctx.stop.clone();
	let max_parallel = ctx.options.jobs.max(1);
	display.set_tui(Some(tx));

	let result_slot: Arc<Mutex<Option<Result<i32, Error>>>> = Arc::new(Mutex::new(None));
	let finished = Arc::new(AtomicBool::new(false));
	let result_thread = result_slot.clone();
	let finished_thread = finished.clone();

	let worker = thread::spawn(move || {
		let result = workflow::run_loop(ctx);
		if let Ok(mut slot) = result_thread.lock() {
			*slot = Some(result);
		}
		finished_thread.store(true, Ordering::SeqCst);
	});

	let ui_result: Result<(), Error> = (|| {
		enable_raw_mode()?;
		let mut stdout = io::stdout();
		execute!(stdout, EnterAlternateScreen)?;
		let _restore = TermRestore;
		let backend = CrosstermBackend::new(stdout);
		let mut terminal = Terminal::new(backend)?;
		terminal.clear()?;

		let mut panes: Vec<Pane> = Vec::new();
		let mut notice = String::new();
		let mut status = display.session_status();
		let mut last_refresh = Instant::now() - Duration::from_secs(1);
		let mut finished_seen = false;

		loop {
			drain_events(&rx, &mut panes, &mut notice, max_parallel);
			if last_refresh.elapsed() >= Duration::from_millis(100) {
				status = display.session_status();
				last_refresh = Instant::now();
			}
			terminal.draw(|frame| draw(frame, &panes, &status, &notice))?;
			if finished.load(Ordering::SeqCst) {
				if finished_seen {
					drain_events(&rx, &mut panes, &mut notice, max_parallel);
					break;
				}
				finished_seen = true;
			}
			if event::poll(Duration::from_millis(16))? {
				if let Event::Key(key) = event::read()? {
					if key.kind == KeyEventKind::Press {
						if let Some(message) = handle_control_key(&stop, key.code, key.modifiers) {
							notice = message;
						}
					}
				}
			}
		}
		Ok(())
	})();

	display.set_tui(None);
	let _ = worker.join();
	let result = result_slot
		.lock()
		.ok()
		.and_then(|mut slot| slot.take())
		.unwrap_or_else(|| Err(Error::Fatal("workflow thread panicked".into())));

	if let Err(err) = ui_result {
		if result.is_ok() {
			return Err(err);
		}
	}
	if let Some(reason) = close_reason(&stop, result.as_ref().err()) {
		println!("{reason}");
	}
	if io::stdout().is_terminal() {
		println!("{}", display.session_status());
	}
	result
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn grid_dimensions_match_layout() {
		assert_eq!(grid_dimensions(0), (1, 1));
		assert_eq!(grid_dimensions(1), (1, 1));
		assert_eq!(grid_dimensions(3), (3, 1));
		assert_eq!(grid_dimensions(4), (2, 2));
		assert_eq!(grid_dimensions(5), (3, 2));
	}
}

#[cfg(test)]
mod more_tests {
	use super::*;

	#[test]
	fn events_open_fill_and_retain_closed_panes() {
		let mut panes = Vec::new();
		let mut notice = String::new();
		for i in 0..8 {
			handle_event(
				&mut panes,
				&mut notice,
				2,
				UiEvent::Open {
					label: format!("task-{i}"),
					color: i,
				},
			);
			handle_event(
				&mut panes,
				&mut notice,
				2,
				UiEvent::Line {
					label: format!("task-{i}"),
					color: i,
					text: format!("line-{i}"),
				},
			);
			handle_event(
				&mut panes,
				&mut notice,
				2,
				UiEvent::Close {
					label: format!("task-{i}"),
				},
			);
		}
		// Closed panes are retained for inspection, but old ones are evicted
		// once the limit (max(6, 2 * max_parallel)) is exceeded.
		assert_eq!(panes.len(), 6);
		assert!(panes.iter().all(|p| p.done));
		handle_event(
			&mut panes,
			&mut notice,
			2,
			UiEvent::System("first line\nlast line\n".into()),
		);
		assert_eq!(notice, "last line");
		assert_eq!(truncate_chars("abcdef", 3), "abc");
	}
}

#[cfg(test)]
mod key_tests {
	use super::*;

	#[test]
	fn ctrl_d_waits_and_ctrl_c_q_cancel_immediately() {
		let stop = StopState::new();
		let msg = handle_control_key(&stop, KeyCode::Char('d'), KeyModifiers::CONTROL).unwrap();
		assert!(msg.contains("stopping after current task"));
		assert!(stop.is_requested());
		assert!(!stop.is_cancelled());

		let stop = StopState::new();
		let msg = handle_control_key(&stop, KeyCode::Char('c'), KeyModifiers::CONTROL).unwrap();
		assert!(msg.contains("cancelling immediately"));
		assert!(stop.is_requested());
		assert!(stop.is_cancelled());

		let stop = StopState::new();
		let msg = handle_control_key(&stop, KeyCode::Char('q'), KeyModifiers::CONTROL).unwrap();
		assert!(msg.contains("cancelling immediately"));
		assert!(stop.is_cancelled());

		let stop = StopState::new();
		assert!(handle_control_key(&stop, KeyCode::Char('q'), KeyModifiers::NONE).is_none());
		assert!(!stop.is_requested());
	}
}
