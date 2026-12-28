mod agda;
mod checks;
mod config;
mod display;
mod errors;
mod gitops;
mod maki;
mod process;
mod prompts;
mod sha256;
mod tasks;
mod tui;
mod util;
mod workflow;

use std::io::IsTerminal;
use std::sync::Arc;
use std::thread;

use config::{Options, ParseResult, Paths, parse_args};
use display::Display;
use errors::{Error, StopState, install_signal_handlers};
use maki::MakiRuntime;
use prompts::Prompts;
use workflow::Context;

fn start_stdin_watcher(stop: Arc<StopState>, display: Display) {
	if !std::io::stdin().is_terminal() {
		return;
	}
	thread::spawn(move || {
		use std::io::Read;
		let mut stdin = std::io::stdin();
		let mut buf = [0u8; 1];
		loop {
			match stdin.read(&mut buf) {
				Ok(0) => {
					stop.request(None);
					display.system("exit requested; stopping after current tasks");
					return;
				}
				Ok(_) => {
					if stop.is_requested() {
						return;
					}
				}
				Err(_) => return,
			}
		}
	});
}

fn run_headless(ctx: Context) -> Result<i32, Error> {
	start_stdin_watcher(ctx.stop.clone(), ctx.display.clone());
	let result = workflow::run_loop(ctx);
	Ok(result?)
}

fn run(options: Options) -> Result<i32, Error> {
	let cwd = std::env::current_dir()?;
	let paths = Paths::new(gitops::find_root(&cwd).map_err(|err| Error::Fatal(err.to_string()))?);
	let prompts = Prompts::load(options.prompts.as_deref())?;
	let runtime = MakiRuntime::enter(&options)?;
	let display = Display::new(Some(&paths.root));
	runtime.log_models(&display);
	let stop = Arc::new(StopState::new());
	install_signal_handlers();

	let use_tui =
		!options.no_tui && std::io::stdout().is_terminal() && std::io::stdin().is_terminal();

	let ctx = Context::new(paths, options, prompts, runtime, display, stop)?;
	workflow::preflight(&ctx)?;
	if use_tui {
		tui::run(ctx)
	} else {
		run_headless(ctx)
	}
}

fn main() {
	let args: Vec<String> = std::env::args().skip(1).collect();
	match parse_args(args) {
		Ok(ParseResult::Help) => {
			print!("{}", config::help_text());
		}
		Ok(ParseResult::Version) => {
			println!("fmloop {}", env!("CARGO_PKG_VERSION"));
		}
		Ok(ParseResult::Options(options)) => match run(options) {
			Ok(code) => std::process::exit(code),
			Err(err) => {
				eprintln!("error: {err}");
				std::process::exit(1);
			}
		},
		Err(message) => {
			eprintln!("error: {message}");
			eprintln!("\n{}", config::help_text());
			std::process::exit(2);
		}
	}
}
