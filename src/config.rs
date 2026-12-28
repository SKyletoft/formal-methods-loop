use std::path::PathBuf;

pub const MAX_ATTEMPTS: usize = 5;
pub const EXTRA_ATTEMPTS: usize = 3;
pub const MAX_TRIAGE_FAILURES: usize = 2;
pub const MAX_TASK_FAILURES: usize = 3;
pub const DEFAULT_JOBS: usize = 3;
pub const THINKING_LEVELS: [&str; 8] = [
	"off", "adaptive", "minimal", "low", "medium", "high", "xhigh", "max",
];

#[derive(Debug, Clone)]
pub struct Paths {
	pub root: PathBuf,
	pub todo: PathBuf,
	pub worktrees: PathBuf,
	pub spec_fix: PathBuf,
}

impl Paths {
	pub fn new(root: PathBuf) -> Self {
		Self {
			todo: root.join("todo.md"),
			worktrees: root.join(".worktrees"),
			spec_fix: root.join("SPEC_FIX.md"),
			root,
		}
	}
}

#[derive(Debug, Clone, Default)]
pub struct Options {
	pub model: Option<String>,
	pub plan_model: Option<String>,
	pub impl_model: Option<String>,
	pub review_model: Option<String>,
	pub thinking: Option<String>,
	pub plan_thinking: Option<String>,
	pub impl_thinking: Option<String>,
	pub review_thinking: Option<String>,
	pub jobs: usize,
	pub no_tui: bool,
	pub prompts: Option<PathBuf>,
}

pub enum ParseResult {
	Options(Options),
	Help,
	Version,
}

pub fn is_valid_thinking(value: &str) -> bool {
	THINKING_LEVELS.contains(&value)
		|| (!value.is_empty() && value.chars().all(|c| c.is_ascii_digit()) && value != "0")
}

pub fn parse_args<I: IntoIterator<Item = String>>(args: I) -> Result<ParseResult, String> {
	let mut options = Options {
		jobs: DEFAULT_JOBS,
		..Default::default()
	};
	let mut iter = args.into_iter();
	let take_value =
		|flag: &str, inline: Option<String>, iter: &mut I::IntoIter| -> Result<String, String> {
			if let Some(value) = inline {
				return Ok(value);
			}
			iter.next()
				.ok_or_else(|| format!("missing value for {flag}"))
		};
	while let Some(arg) = iter.next() {
		let (flag, inline) = match arg.split_once('=') {
			Some((f, v)) if f.starts_with("--") => (f.to_string(), Some(v.to_string())),
			_ => (arg.clone(), None),
		};
		match flag.as_str() {
			"-h" | "--help" => return Ok(ParseResult::Help),
			"-V" | "--version" => return Ok(ParseResult::Version),
			"--no-tui" => options.no_tui = true,
			"--model" => options.model = Some(take_value("--model", inline, &mut iter)?),
			"--plan-model" => {
				options.plan_model = Some(take_value("--plan-model", inline, &mut iter)?)
			}
			"--impl-model" => {
				options.impl_model = Some(take_value("--impl-model", inline, &mut iter)?)
			}
			"--review-model" => {
				options.review_model = Some(take_value("--review-model", inline, &mut iter)?)
			}
			"--thinking" => {
				let v = take_value("--thinking", inline, &mut iter)?;
				if !is_valid_thinking(&v) {
					return Err(format!("invalid thinking level: {v}"));
				}
				options.thinking = Some(v);
			}
			"--plan-thinking" => {
				let v = take_value("--plan-thinking", inline, &mut iter)?;
				if !is_valid_thinking(&v) {
					return Err(format!("invalid thinking level: {v}"));
				}
				options.plan_thinking = Some(v);
			}
			"--impl-thinking" => {
				let v = take_value("--impl-thinking", inline, &mut iter)?;
				if !is_valid_thinking(&v) {
					return Err(format!("invalid thinking level: {v}"));
				}
				options.impl_thinking = Some(v);
			}
			"--review-thinking" => {
				let v = take_value("--review-thinking", inline, &mut iter)?;
				if !is_valid_thinking(&v) {
					return Err(format!("invalid thinking level: {v}"));
				}
				options.review_thinking = Some(v);
			}
			"-j" | "--jobs" | "--parallel" => {
				let v = take_value(&flag, inline, &mut iter)?;
				let n: usize = v
					.parse()
					.map_err(|_| format!("expected a positive integer for {flag}: {v}"))?;
				if n == 0 {
					return Err(format!("expected a positive integer for {flag}: {v}"));
				}
				options.jobs = n;
			}
			"--prompts" => {
				let v = take_value("--prompts", inline, &mut iter)?;
				options.prompts = Some(PathBuf::from(v));
			}
			other => return Err(format!("unknown argument: {other}")),
		}
	}
	Ok(ParseResult::Options(options))
}

pub fn help_text() -> &'static str {
	"fmloop - run an AI agent loop over a Formal-Twitter checkout

USAGE:
    fmloop [OPTIONS]

OPTIONS:
    --model MODEL              base model spec (provider/model-id, or claude/*)
    --plan-model MODEL         model for planning stages
    --impl-model MODEL         model for implementation stages
    --review-model MODEL       model for review and triage stages
    --thinking LEVEL           thinking level or positive token budget
    --plan-thinking LEVEL      thinking level for planning stages
    --impl-thinking LEVEL      thinking level for implementation stages
    --review-thinking LEVEL    thinking level for review and triage stages
    -j, --jobs N               maximum tasks to run in parallel (default: 3)
    --no-tui                   disable the interactive terminal UI
    --prompts PATH             use prompts from PATH instead of the embedded prompts.md
    -h, --help                 show this help
    -V, --version              show version

Prompts live in prompts.md at the repository root (see that file to edit them).
"
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn parses_flags_and_overrides() {
		let parsed = parse_args([
			"--model".to_string(),
			"openrouter/base".to_string(),
			"--plan-model".to_string(),
			"claude/opus".to_string(),
			"--thinking=high".to_string(),
			"-j".to_string(),
			"5".to_string(),
			"--no-tui".to_string(),
		])
		.unwrap();
		let ParseResult::Options(opts) = parsed else {
			panic!("expected options");
		};
		assert_eq!(opts.model.as_deref(), Some("openrouter/base"));
		assert_eq!(opts.plan_model.as_deref(), Some("claude/opus"));
		assert_eq!(opts.thinking.as_deref(), Some("high"));
		assert_eq!(opts.jobs, 5);
		assert!(opts.no_tui);
	}

	#[test]
	fn rejects_bad_jobs_and_thinking() {
		assert!(parse_args(["--jobs".to_string(), "0".to_string()]).is_err());
		assert!(parse_args(["--plan-thinking".to_string(), "lots".to_string()]).is_err());
		assert!(parse_args(["--unknown".to_string()]).is_err());
	}

	#[test]
	fn defaults_help_version_prompts_and_numeric_thinking() {
		let ParseResult::Options(opts) = parse_args(Vec::<String>::new()).unwrap() else {
			panic!("expected options");
		};
		assert_eq!(opts.jobs, DEFAULT_JOBS);
		assert!(!opts.no_tui);
		assert!(opts.prompts.is_none());

		assert!(matches!(
			parse_args(["--help".to_string()]).unwrap(),
			ParseResult::Help
		));
		assert!(matches!(
			parse_args(["-V".to_string()]).unwrap(),
			ParseResult::Version
		));

		let parsed = parse_args([
			"--thinking".to_string(),
			"4096".to_string(),
			"--prompts".to_string(),
			"/tmp/prompts.md".to_string(),
			"--jobs=2".to_string(),
		])
		.unwrap();
		let ParseResult::Options(opts) = parsed else {
			panic!("expected options");
		};
		assert_eq!(opts.thinking.as_deref(), Some("4096"));
		assert_eq!(
			opts.prompts.as_deref(),
			Some(std::path::Path::new("/tmp/prompts.md"))
		);
		assert_eq!(opts.jobs, 2);
	}
}
