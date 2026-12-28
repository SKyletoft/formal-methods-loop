use std::collections::HashMap;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use crate::config::Options;
use crate::display::{Display, TaskLogger};
use crate::errors::{Error, StopState, api_error_issue, is_connection_error};
use crate::gitops;
use crate::process::{RunSpec, run_command};
use crate::util::{TempDir, command_line, tail_text, uuid_v4};

const ALL_TOOLS: [&str; 22] = [
	"index",
	"webfetch",
	"websearch",
	"bash",
	"batch",
	"grep",
	"glob",
	"skill",
	"question",
	"todo_write",
	"read",
	"write",
	"edit",
	"multiedit",
	"edit_lines",
	"memory",
	"task_stop",
	"task_message",
	"task",
	"code_execution",
	"view_image",
	"list",
];

const PLAN_TOOLS: [&str; 7] = ["index", "read", "grep", "glob", "list", "task", "skill"];
const EXEC_TOOLS: [&str; 13] = [
	"index",
	"read",
	"write",
	"edit",
	"multiedit",
	"edit_lines",
	"bash",
	"grep",
	"glob",
	"list",
	"task",
	"skill",
	"code_execution",
];
const CHECK_TOOLS: [&str; 8] = [
	"index", "read", "bash", "grep", "glob", "list", "task", "skill",
];

const CLAUDE_PLAN_TOOLS: [&str; 5] = ["Read", "Grep", "Glob", "Agent", "Skill"];
const CLAUDE_EXEC_TOOLS: [&str; 8] = [
	"Read", "Write", "Edit", "Bash", "Grep", "Glob", "Agent", "Skill",
];
const CLAUDE_CHECK_TOOLS: [&str; 6] = ["Read", "Bash", "Grep", "Glob", "Agent", "Skill"];

const CALL_TIMEOUT: Duration = Duration::from_secs(60 * 60);

pub fn claude_model_spec(model: Option<&str>) -> Option<&str> {
	model.and_then(|m| m.strip_prefix("claude/"))
}

pub fn model_backend(model: Option<&str>) -> &'static str {
	if claude_model_spec(model).is_some() {
		"claude"
	} else {
		"maki"
	}
}

pub fn maki_state_dir() -> PathBuf {
	let xdg = std::env::var_os("XDG_STATE_HOME")
		.map(PathBuf::from)
		.unwrap_or_else(|| {
			std::env::var_os("HOME")
				.map(|h| PathBuf::from(h).join(".local").join("state"))
				.unwrap_or_else(|| PathBuf::from("/tmp"))
		});
	let candidate = xdg.join("maki");
	if candidate.exists() {
		return candidate;
	}
	if let Some(home) = std::env::var_os("HOME") {
		let legacy = PathBuf::from(home).join(".maki");
		if legacy.exists() {
			return legacy;
		}
	}
	candidate
}

fn profile_tools(profile: &str) -> &'static [&'static str] {
	match profile {
		"plan" => &PLAN_TOOLS,
		"exec" => &EXEC_TOOLS,
		"check" => &CHECK_TOOLS,
		_ => &PLAN_TOOLS,
	}
}

fn claude_profile_tools(profile: &str) -> &'static [&'static str] {
	match profile {
		"plan" => &CLAUDE_PLAN_TOOLS,
		"exec" => &CLAUDE_EXEC_TOOLS,
		"check" => &CLAUDE_CHECK_TOOLS,
		_ => &CLAUDE_PLAN_TOOLS,
	}
}

fn default_role(profile: &str) -> &'static str {
	match profile {
		"plan" => "plan",
		"exec" => "impl",
		_ => "review",
	}
}

fn stage_index(role: &str) -> usize {
	match role {
		"plan" => 0,
		"impl" => 1,
		_ => 2,
	}
}

fn session_args(session_id: Option<&str>, resume: bool, fork_id: Option<&str>) -> Vec<String> {
	if let Some(fork) = fork_id {
		if let Some(parent) = session_id {
			return vec![
				"--resume".into(),
				parent.into(),
				"--fork-session".into(),
				"--session-id".into(),
				fork.into(),
			];
		}
	}
	if resume {
		if let Some(id) = session_id {
			return vec!["--resume".into(), id.into()];
		}
	}
	if let Some(id) = session_id {
		return vec!["--session-id".into(), id.into()];
	}
	Vec::new()
}

fn maki_args(
	prompt: &str,
	profile: &str,
	session_id: Option<&str>,
	resume: bool,
	fork_id: Option<&str>,
	model: Option<&str>,
) -> Vec<String> {
	let allowed: std::collections::HashSet<&str> = profile_tools(profile).iter().copied().collect();
	let allowed_list: Vec<&str> = ALL_TOOLS
		.iter()
		.copied()
		.filter(|t| allowed.contains(t))
		.collect();
	let disallowed_list: Vec<&str> = ALL_TOOLS
		.iter()
		.copied()
		.filter(|t| !allowed.contains(t))
		.collect();
	let mut args = vec![
		"--print".to_string(),
		"--trust".to_string(),
		"--no-plugins".to_string(),
		"--exit-on-done".to_string(),
	];
	let session = session_args(session_id, resume, fork_id);
	if session.is_empty() {
		args.push("--session-id".into());
		args.push(uuid_v4());
	} else {
		args.extend(session);
	}
	args.push("--allowed-tools".into());
	args.push(allowed_list.join(","));
	args.push("--disallowed-tools".into());
	args.push(disallowed_list.join(","));
	if let Some(model) = model {
		args.push("--model".into());
		args.push(model.to_string());
	}
	args.push("--".into());
	args.push(prompt.to_string());
	args
}

fn claude_args(
	prompt: &str,
	profile: &str,
	thinking: Option<&str>,
	session_id: Option<&str>,
	resume: bool,
	fork_id: Option<&str>,
	model: Option<&str>,
) -> (Vec<String>, Vec<(String, String)>) {
	let spec = claude_model_spec(model).unwrap_or("");
	let tools = claude_profile_tools(profile);
	let mut args = vec!["-p".to_string(), "--output-format".into(), "text".into()];
	let session = session_args(session_id, resume, fork_id);
	if session.is_empty() {
		args.push("--no-session-persistence".into());
	} else {
		args.extend(session);
	}
	if !spec.is_empty() {
		args.push("--model".into());
		args.push(spec.to_string());
	}
	args.push("--tools".into());
	args.push(tools.join(","));
	args.push("--allowedTools".into());
	args.extend(tools.iter().map(|t| t.to_string()));
	args.push("--disallowedTools".into());
	args.push("mcp__*".into());
	let mut env = Vec::new();
	match thinking {
		Some(level) if ["low", "medium", "high", "xhigh", "max"].contains(&level) => {
			args.push("--effort".into());
			args.push(level.to_string());
		}
		Some("minimal") => {
			args.push("--effort".into());
			args.push("low".into());
		}
		Some("off") => env.push(("MAX_THINKING_TOKENS".into(), "0".into())),
		Some(level)
			if !level.is_empty() && level.chars().all(|c| c.is_ascii_digit()) && level != "0" =>
		{
			env.push(("MAX_THINKING_TOKENS".into(), level.to_string()));
		}
		_ => {}
	}
	args.push("--".into());
	args.push(prompt.to_string());
	(args, env)
}

pub fn trailer_lines(models: &[String]) -> Vec<String> {
	gitops::co_author_trailers(models)
}

fn build_hook(models: &[String], hooks_dir: &Path) -> Result<PathBuf, Error> {
	fs::create_dir_all(hooks_dir)?;
	let hook_path = hooks_dir.join("prepare-commit-msg");
	let mut lines = vec!["#!/bin/sh".to_string(), "message=\"$1\"".to_string()];
	for trailer in trailer_lines(models) {
		let quoted = crate::util::shell_quote(&trailer);
		lines.push(format!("trailer={quoted}"));
		lines.push("if ! grep -Fqx \"$trailer\" \"$message\"; then".to_string());
		lines.push(
			"    git interpret-trailers --in-place --trailer \"$trailer\" \"$message\"".to_string(),
		);
		lines.push("fi".to_string());
	}
	fs::write(&hook_path, lines.join("\n") + "\n")?;
	let mut perms = fs::metadata(&hook_path)?.permissions();
	perms.set_mode(0o755);
	fs::set_permissions(&hook_path, perms)?;
	Ok(hook_path)
}

fn git_config_env(hooks_dir: &Path) -> (Vec<(String, String)>, Vec<String>) {
	let count: usize = std::env::var("GIT_CONFIG_COUNT")
		.ok()
		.and_then(|v| v.parse().ok())
		.unwrap_or(0);
	(
		vec![
			("GIT_CONFIG_COUNT".into(), (count + 1).to_string()),
			(format!("GIT_CONFIG_KEY_{count}"), "core.hooksPath".into()),
			(
				format!("GIT_CONFIG_VALUE_{count}"),
				hooks_dir.to_string_lossy().to_string(),
			),
		],
		Vec::new(),
	)
}

pub struct MakiRuntime {
	pub thinking: Option<String>,
	stage_models: [Option<String>; 3],
	stage_thinkings: [Option<String>; 3],
	tmp: TempDir,
	state_root: PathBuf,
	claude_env: (Vec<(String, String)>, Vec<String>),
	maki_env: (Vec<(String, String)>, Vec<String>),
	auth_template: Option<PathBuf>,
	thinking_envs: Mutex<HashMap<String, (Vec<(String, String)>, Vec<String>)>>,
}

impl MakiRuntime {
	pub fn enter(options: &Options) -> Result<Self, Error> {
		let source = maki_state_dir();
		let mut model = options.model.clone();
		if model.is_none() {
			if let Ok(text) = fs::read_to_string(source.join("model")) {
				let trimmed = text.trim();
				if !trimmed.is_empty() {
					model = Some(trimmed.to_string());
				}
			}
		}
		let mut thinking = options.thinking.clone();
		let explicit_thinking = thinking.is_some();
		if thinking.is_none() {
			if let Ok(text) = fs::read_to_string(source.join("thinking")) {
				let trimmed = text.trim();
				if !trimmed.is_empty() {
					thinking = Some(trimmed.to_string());
				}
			}
		}
		let stage_models = [
			options.plan_model.clone().or_else(|| model.clone()),
			options.impl_model.clone().or_else(|| model.clone()),
			options.review_model.clone().or_else(|| model.clone()),
		];
		let stage_thinkings = |override_thinking: &Option<String>| {
			override_thinking.clone().or_else(|| thinking.clone())
		};
		let stage_thinkings = [
			stage_thinkings(&options.plan_thinking),
			stage_thinkings(&options.impl_thinking),
			stage_thinkings(&options.review_thinking),
		];
		let uses_maki = stage_models
			.iter()
			.any(|m| model_backend(m.as_deref()) == "maki");

		let tmp = TempDir::new("fmloop-maki")?;
		let hooks_dir = tmp.path().join("hooks");
		let models: Vec<String> = stage_models.iter().filter_map(|m| m.clone()).collect();
		build_hook(&models, &hooks_dir)?;
		let base_env = git_config_env(&hooks_dir);
		let claude_env = base_env.clone();
		let mut maki_env = base_env;
		let mut auth_template = None;

		if uses_maki {
			let auth_source = source.join("auth").join("openrouter.json");
			let auth_file = if auth_source.is_file() {
				Some(auth_source)
			} else if std::env::var_os("OPENROUTER_API_KEY")
				.map(|v| !v.is_empty())
				.unwrap_or(false)
			{
				None
			} else {
				return Err(Error::Fatal(format!(
					"maki OpenRouter credentials not found at {} and OPENROUTER_API_KEY is not set; run `maki auth login openrouter` or set the environment variable",
					auth_source.display()
				)));
			};
			let state_root = tmp.path().join("state");
			let state_dir = state_root.join("maki");
			let auth_dir = state_dir.join("auth");
			fs::create_dir_all(&auth_dir)?;
			fs::create_dir_all(state_dir.join("sessions"))?;
			let auth_target = auth_dir.join("openrouter.json");
			if let Some(source_file) = &auth_file {
				fs::copy(source_file, &auth_target)?;
			} else {
				let key = std::env::var("OPENROUTER_API_KEY").unwrap_or_default();
				let escaped = key.replace('\\', "\\\\").replace('"', "\\\"");
				fs::write(&auth_target, format!("{{\"api_key\": \"{escaped}\"}}"))?;
			}
			let mut perms = fs::metadata(&auth_target)?.permissions();
			perms.set_mode(0o600);
			fs::set_permissions(&auth_target, perms)?;
			auth_template = Some(auth_target.clone());
			if explicit_thinking {
				if let Some(level) = &thinking {
					fs::write(state_dir.join("thinking"), level)?;
				}
			} else {
				let source_thinking = source.join("thinking");
				if source_thinking.is_file() {
					fs::copy(source_thinking, state_dir.join("thinking"))?;
				}
			}
			let mut env_set = maki_env.0;
			env_set.push((
				"XDG_STATE_HOME".into(),
				state_root.to_string_lossy().to_string(),
			));
			maki_env.0 = env_set;
			maki_env.1.push("OPENROUTER_API_KEY".into());
		}
		let state_root = tmp.path().join("state");
		Ok(Self {
			thinking,
			stage_models,
			stage_thinkings,
			tmp,
			state_root,
			claude_env,
			maki_env,
			auth_template,
			thinking_envs: Mutex::new(HashMap::new()),
		})
	}

	pub fn all_models(&self) -> Vec<String> {
		let mut models = Vec::new();
		for model in &self.stage_models {
			let value = model.clone().unwrap_or_default();
			if !models.contains(&value) {
				models.push(value);
			}
		}
		models
	}

	pub fn model_for(&self, profile: &str, role: Option<&str>) -> Option<String> {
		let role = role.unwrap_or_else(|| default_role(profile));
		self.stage_models[stage_index(role)].clone()
	}

	pub fn thinking_for(&self, profile: &str, role: Option<&str>) -> Option<String> {
		let role = role.unwrap_or_else(|| default_role(profile));
		self.stage_thinkings[stage_index(role)].clone()
	}

	pub fn same_backend(&self, profile_a: &str, profile_b: &str) -> bool {
		model_backend(self.model_for(profile_a, None).as_deref())
			== model_backend(self.model_for(profile_b, None).as_deref())
	}

	pub fn log_models(&self, display: &Display) {
		let models: Vec<String> = self
			.stage_models
			.iter()
			.map(|m| m.clone().unwrap_or_else(|| "default".into()))
			.collect();
		let thinkings: Vec<String> = self
			.stage_thinkings
			.iter()
			.map(|t| t.clone().unwrap_or_else(|| "default".into()))
			.collect();
		let unique_models: std::collections::HashSet<&String> = models.iter().collect();
		let unique_thinkings: std::collections::HashSet<&String> = thinkings.iter().collect();
		if unique_models.len() == 1 && unique_thinkings.len() == 1 {
			let backend = model_backend(self.stage_models[0].as_deref());
			display.system(&format!(
				"{backend}: model={}, thinking={}",
				models[0], thinkings[0]
			));
		} else {
			let parts: Vec<String> = ["plan", "impl", "review"]
				.iter()
				.enumerate()
				.map(|(i, role)| {
					let backend = model_backend(self.stage_models[i].as_deref());
					format!(
						"{role}={} ({backend}, thinking={})",
						models[i], thinkings[i]
					)
				})
				.collect();
			display.system(&format!("stages: {}", parts.join(", ")));
		}
	}

	fn env_for_thinking(
		&self,
		thinking: Option<&str>,
	) -> Result<(Vec<(String, String)>, Vec<String>), Error> {
		if thinking.is_none() || thinking == self.thinking.as_deref() {
			return Ok(self.maki_env.clone());
		}
		let level = thinking.unwrap().to_string();
		if let Ok(cache) = self.thinking_envs.lock() {
			if let Some(env) = cache.get(&level) {
				return Ok(env.clone());
			}
		}
		let Some(auth_template) = &self.auth_template else {
			return Ok(self.maki_env.clone());
		};
		let index = self.thinking_envs.lock().map(|c| c.len()).unwrap_or(0);
		let state_root = self.tmp.path().join(format!("thinking-{index}"));
		let state_dir = state_root.join("maki");
		let auth_dir = state_dir.join("auth");
		fs::create_dir_all(&auth_dir)?;
		fs::copy(auth_template, auth_dir.join("openrouter.json"))?;
		fs::write(state_dir.join("thinking"), &level)?;
		let sessions_link = state_dir.join("sessions");
		let main_sessions = self.state_root.join("maki").join("sessions");
		if main_sessions.exists() && !sessions_link.exists() {
			symlink(&main_sessions, &sessions_link)?;
		}
		let mut env = self.maki_env.clone();
		env.0.retain(|(k, _)| k != "XDG_STATE_HOME");
		env.0.push((
			"XDG_STATE_HOME".into(),
			state_root.to_string_lossy().to_string(),
		));
		if let Ok(mut cache) = self.thinking_envs.lock() {
			cache.insert(level, env.clone());
		}
		Ok(env)
	}

	fn maki_invocation(
		&self,
		prompt: &str,
		profile: &str,
		session_id: Option<&str>,
		resume: bool,
		fork_id: Option<&str>,
		model: Option<&str>,
	) -> Vec<String> {
		maki_args(prompt, profile, session_id, resume, fork_id, model)
	}

	fn claude_invocation(
		&self,
		prompt: &str,
		profile: &str,
		thinking: Option<&str>,
		session_id: Option<&str>,
		resume: bool,
		fork_id: Option<&str>,
		model: Option<&str>,
	) -> (Vec<String>, (Vec<(String, String)>, Vec<String>)) {
		let (args, extra_env) = claude_args(
			prompt,
			profile,
			thinking.or(self.thinking.as_deref()),
			session_id,
			resume,
			fork_id,
			model,
		);
		let mut env = self.claude_env.clone();
		env.0.extend(extra_env);
		(args, env)
	}

	#[allow(clippy::too_many_arguments)]
	pub fn call(
		&self,
		profile: &str,
		role: Option<&str>,
		prompt: &str,
		cwd: &Path,
		thinking_override: Option<&str>,
		session_id: Option<&str>,
		resume: bool,
		fork_id: Option<&str>,
		logger: Option<&TaskLogger>,
		display: &Display,
		stop: &Arc<StopState>,
	) -> Result<String, Error> {
		let model = self.model_for(profile, role);
		let thinking = thinking_override
			.map(|s| s.to_string())
			.or_else(|| self.thinking_for(profile, role));
		let backend = model_backend(model.as_deref());
		let (program, args, env) = if backend == "claude" {
			let (args, env) = self.claude_invocation(
				prompt,
				profile,
				thinking.as_deref(),
				session_id,
				resume,
				fork_id,
				model.as_deref(),
			);
			("claude", args, env)
		} else {
			let args = self.maki_invocation(
				prompt,
				profile,
				session_id,
				resume,
				fork_id,
				model.as_deref(),
			);
			("maki", args, self.env_for_thinking(thinking.as_deref())?)
		};
		let sanitized = command_line(program, &args[..args.len().saturating_sub(1)]);
		let shown = format!("{sanitized} -- <{profile} prompt>");
		match logger {
			Some(logger) => {
				logger.line(&shown);
				logger.prompt(profile, prompt);
			}
			None => {
				display.system(&shown);
				display.system_raw(&format!("--- {profile} prompt ---\n{prompt}"));
			}
		}
		let mut spec = RunSpec::new(program, args, cwd);
		spec.log_cmd = false;
		spec.echo = true;
		spec.timeout = Some(CALL_TIMEOUT);
		spec.env_set = env.0;
		spec.env_remove = env.1;
		let output = run_command(spec, display, logger, stop)?;
		if output.stopped {
			return Err(Error::Stopped);
		}
		if output.timed_out {
			return Err(Error::Task(format!("{backend} call timed out")));
		}
		if !output.success() {
			let combined = output.combined();
			let detail = tail_text(&combined, 4000);
			if is_connection_error(&combined) {
				return Err(Error::Connection(format!(
					"{backend} reported a connection issue: {detail}"
				)));
			}
			return Err(Error::Task(format!(
				"{backend} failed (exit code {:?}):\n{detail}",
				output.status.code()
			)));
		}
		let stdout = output.stdout.trim().to_string();
		if api_error_issue(&stdout) {
			return Err(Error::Connection(format!(
				"{backend} reported a connection issue: {}",
				tail_text(&stdout, 2000)
			)));
		}
		Ok(stdout)
	}
}

pub struct CallOptions<'a> {
	pub prompt: &'a str,
	pub cwd: &'a Path,
	pub thinking: Option<&'a str>,
	pub session_id: Option<&'a str>,
	pub resume: bool,
	pub fork_id: Option<&'a str>,
	pub role: Option<&'a str>,
	pub logger: Option<&'a TaskLogger>,
}

pub fn plan(
	runtime: &MakiRuntime,
	opts: CallOptions<'_>,
	display: &Display,
	stop: &Arc<StopState>,
) -> Result<String, Error> {
	runtime.call(
		"plan",
		opts.role.or(Some("plan")),
		opts.prompt,
		opts.cwd,
		opts.thinking,
		opts.session_id,
		opts.resume,
		opts.fork_id,
		opts.logger,
		display,
		stop,
	)
}

pub fn execute(
	runtime: &MakiRuntime,
	opts: CallOptions<'_>,
	display: &Display,
	stop: &Arc<StopState>,
) -> Result<String, Error> {
	runtime.call(
		"exec",
		None,
		opts.prompt,
		opts.cwd,
		opts.thinking,
		opts.session_id,
		opts.resume,
		opts.fork_id,
		opts.logger,
		display,
		stop,
	)
}

pub fn check(
	runtime: &MakiRuntime,
	opts: CallOptions<'_>,
	display: &Display,
	stop: &Arc<StopState>,
) -> Result<String, Error> {
	runtime.call(
		"check",
		None,
		opts.prompt,
		opts.cwd,
		opts.thinking,
		opts.session_id,
		opts.resume,
		opts.fork_id,
		opts.logger,
		display,
		stop,
	)
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn backend_detection() {
		assert_eq!(model_backend(Some("claude/opus")), "claude");
		assert_eq!(model_backend(Some("claude/")), "claude");
		assert_eq!(model_backend(Some("openrouter/x")), "maki");
		assert_eq!(model_backend(None), "maki");
	}

	#[test]
	fn session_args_variants() {
		assert_eq!(
			session_args(Some("parent"), false, Some("fork")),
			vec![
				"--resume",
				"parent",
				"--fork-session",
				"--session-id",
				"fork"
			]
		);
		assert_eq!(session_args(Some("id"), true, None), vec!["--resume", "id"]);
		assert_eq!(
			session_args(Some("id"), false, None),
			vec!["--session-id", "id"]
		);
		assert!(session_args(None, false, None).is_empty());
	}

	#[test]
	fn trailer_uses_bare_model_name() {
		assert_eq!(
			gitops::model_trailer(Some("llama-cpp/qwen4-35b")),
			"Co-authored-by: maki@qwen4-35b <maki@qwen4-35b>"
		);
		assert_eq!(
			gitops::model_trailer(None),
			"Co-authored-by: maki@default <maki@default>"
		);
	}

	#[test]
	fn maki_profile_tool_sets() {
		fn tool_set(args: &[String], flag: &str) -> std::collections::HashSet<String> {
			let pos = args.iter().position(|a| a == flag).unwrap();
			args[pos + 1].split(',').map(|s| s.to_string()).collect()
		}
		let plan = maki_args("p", "plan", None, false, None, None);
		let allowed = tool_set(&plan, "--allowed-tools");
		let expected_plan: std::collections::HashSet<String> =
			["index", "read", "grep", "glob", "list", "task", "skill"]
				.iter()
				.map(|s| s.to_string())
				.collect();
		assert_eq!(allowed, expected_plan);
		let disallowed = tool_set(&plan, "--disallowed-tools");
		for expected_disallowed in ["bash", "write", "edit", "code_execution"] {
			assert!(disallowed.contains(expected_disallowed));
		}
		let exec = maki_args("p", "exec", None, false, None, None);
		assert!(tool_set(&exec, "--allowed-tools").contains("write"));
		assert!(tool_set(&exec, "--allowed-tools").contains("code_execution"));
		let check = maki_args("p", "check", None, false, None, None);
		let allowed_check = tool_set(&check, "--allowed-tools");
		let expected_check: std::collections::HashSet<String> = [
			"index", "read", "bash", "grep", "glob", "list", "task", "skill",
		]
		.iter()
		.map(|s| s.to_string())
		.collect();
		assert_eq!(allowed_check, expected_check);
	}

	#[test]
	fn maki_args_include_trust_model_and_prompt() {
		let args = maki_args(
			"do it",
			"exec",
			Some("sess"),
			false,
			None,
			Some("openrouter/m"),
		);
		assert!(args.contains(&"--trust".into()));
		assert!(args.contains(&"--no-plugins".into()));
		assert!(args.contains(&"--exit-on-done".into()));
		assert_eq!(args[args.len() - 2], "--");
		assert_eq!(args[args.len() - 1], "do it");
		let model_pos = args.iter().position(|a| a == "--model").unwrap();
		assert_eq!(args[model_pos + 1], "openrouter/m");
		let session_pos = args.iter().position(|a| a == "--session-id").unwrap();
		assert_eq!(args[session_pos + 1], "sess");
	}

	#[test]
	fn claude_args_handle_models_sessions_and_thinking() {
		let (args, env) = claude_args(
			"hello",
			"exec",
			Some("high"),
			None,
			false,
			None,
			Some("claude/opus"),
		);
		assert!(env.is_empty());
		assert!(args.contains(&"--no-session-persistence".into()));
		let model_pos = args.iter().position(|a| a == "--model").unwrap();
		assert_eq!(args[model_pos + 1], "opus");
		let effort_pos = args.iter().position(|a| a == "--effort").unwrap();
		assert_eq!(args[effort_pos + 1], "high");
		assert!(args.contains(&"--tools".into()));
		assert!(args.contains(&"--allowedTools".into()));
		assert_eq!(args.last().unwrap(), "hello");

		let (args_empty_model, _) =
			claude_args("p", "plan", None, Some("abc"), false, None, Some("claude/"));
		assert!(!args_empty_model.contains(&"--model".into()));
		let session_pos = args_empty_model
			.iter()
			.position(|a| a == "--session-id")
			.unwrap();
		assert_eq!(args_empty_model[session_pos + 1], "abc");

		let (_, env_off) = claude_args("p", "check", Some("off"), None, false, None, None);
		assert!(env_off.contains(&("MAX_THINKING_TOKENS".into(), "0".into())));
		let (_, env_num) = claude_args("p", "check", Some("4096"), None, false, None, None);
		assert!(env_num.contains(&("MAX_THINKING_TOKENS".into(), "4096".into())));
		let (args_min, _) = claude_args("p", "check", Some("minimal"), None, false, None, None);
		let pos = args_min.iter().position(|a| a == "--effort").unwrap();
		assert_eq!(args_min[pos + 1], "low");
	}

	#[test]
	fn claude_profile_tool_lists() {
		let (plan, _) = claude_args("p", "plan", None, None, false, None, None);
		let tools_pos = plan.iter().position(|a| a == "--tools").unwrap();
		assert_eq!(plan[tools_pos + 1], "Read,Grep,Glob,Agent,Skill");
		let (exec, _) = claude_args("p", "exec", None, None, false, None, None);
		let tools_pos = exec.iter().position(|a| a == "--tools").unwrap();
		assert_eq!(
			exec[tools_pos + 1],
			"Read,Write,Edit,Bash,Grep,Glob,Agent,Skill"
		);
		let (check, _) = claude_args("p", "check", None, None, false, None, None);
		let tools_pos = check.iter().position(|a| a == "--tools").unwrap();
		assert_eq!(check[tools_pos + 1], "Read,Bash,Grep,Glob,Agent,Skill");
	}

	#[test]
	fn hook_adds_all_model_trailers() {
		let dir = crate::util::TempDir::new("hook-test").unwrap();
		let hooks = dir.path().join("hooks");
		let hook_path = build_hook(
			&[
				"openrouter/plan-model".to_string(),
				"claude/impl-model".to_string(),
			],
			&hooks,
		)
		.unwrap();
		let content = std::fs::read_to_string(&hook_path).unwrap();
		assert!(content.contains("Co-authored-by: maki@plan-model <maki@plan-model>"));
		assert!(content.contains("Co-authored-by: maki@impl-model <maki@impl-model>"));
		let mode = std::fs::metadata(&hook_path).unwrap().permissions().mode();
		assert!(mode & 0o111 != 0);
	}

	#[test]
	fn git_config_env_extends_existing_count() {
		let (env, removed) = git_config_env(Path::new("/tmp/hooks"));
		assert!(removed.is_empty());
		assert!(
			env.iter()
				.any(|(key, value)| key == "GIT_CONFIG_VALUE_0" && value == "/tmp/hooks")
		);
		assert!(env.iter().any(|(key, _)| key == "GIT_CONFIG_COUNT"));
	}

	#[test]
	fn trailer_lines_deduplicate_models() {
		let trailers = trailer_lines(&[
			"openrouter/a/b".to_string(),
			"openrouter/a/b".to_string(),
			"claude/c".to_string(),
		]);
		assert_eq!(
			trailers,
			vec![
				"Co-authored-by: maki@b <maki@b>",
				"Co-authored-by: maki@c <maki@c>"
			]
		);
	}
}
