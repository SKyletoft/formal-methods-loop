use std::collections::HashMap;
use std::fs;

use crate::errors::Error;

const EMBEDDED_PROMPTS: &str = include_str!("../prompts.md");

pub const REQUIRED_PROMPTS: &[&str] = &[
	"SPEC_RULE",
	"EXPLORE",
	"PLAN",
	"PLAN_REVISE",
	"PLAN_ACCEPT_STATE",
	"PLAN_RETRY_STATE",
	"TRIAGE",
	"TRIAGE_REVISE",
	"TRIAGE_SPLIT",
	"TRIAGE_SPLIT_REVISE",
	"PROOF_CHECK_FAILED",
	"STATIC_CHECK_FAILED",
	"REVIEW_RULE",
	"REVIEW_FEEDBACK",
	"DECISION_REVISE",
	"REVIEW_STATE",
	"ALREADY_IMPLEMENTED_REVIEW",
	"RETRY_STATE",
	"IDLE_BENCHMARK",
	"IDLE_SPEC",
	"TESTS_EXECUTE",
	"TESTS_REVIEW",
	"TESTS_ACCEPT",
	"IMPL_EXECUTE",
	"IMPL_REVIEW",
	"IMPL_ACCEPT",
];

#[derive(Debug, Clone)]
pub struct Prompts {
	sections: HashMap<String, String>,
}

impl Prompts {
	pub fn load(path: Option<&std::path::Path>) -> Result<Self, Error> {
		let text = match path {
			Some(path) => fs::read_to_string(path).map_err(|err| {
				Error::Fatal(format!(
					"could not read prompts file {}: {err}",
					path.display()
				))
			})?,
			None => EMBEDDED_PROMPTS.to_string(),
		};
		Self::parse(&text)
	}

	pub fn parse(text: &str) -> Result<Self, Error> {
		let mut sections: HashMap<String, String> = HashMap::new();
		let mut current: Option<String> = None;
		let mut body = String::new();
		for line in text.lines() {
			if let Some(rest) = line.strip_prefix("## ") {
				if let Some(name) = current.take() {
					sections.insert(name, body.trim().to_string());
				}
				body.clear();
				let name = rest.split_whitespace().next().unwrap_or("").trim();
				if !name.is_empty() {
					current = Some(name.to_string());
				}
				continue;
			}
			if current.is_some() {
				body.push_str(line);
				body.push('\n');
			}
		}
		if let Some(name) = current.take() {
			sections.insert(name, body.trim().to_string());
		}
		let missing: Vec<&str> = REQUIRED_PROMPTS
			.iter()
			.copied()
			.filter(|name| !sections.contains_key(*name))
			.collect();
		if !missing.is_empty() {
			return Err(Error::Fatal(format!(
				"prompts file is missing sections: {}",
				missing.join(", ")
			)));
		}
		Ok(Self { sections })
	}

	pub fn get(&self, name: &str) -> &str {
		self.sections
			.get(name)
			.unwrap_or_else(|| panic!("unknown prompt section: {name}"))
	}

	/// Fill `{name}` placeholders in a single pass. Placeholders inside the
	/// substituted values are never expanded again.
	pub fn render(&self, name: &str, vars: &[(&str, &str)]) -> String {
		let template = self.get(name);
		let map: HashMap<&str, &str> = vars.iter().copied().collect();
		let mut out = String::with_capacity(template.len());
		let mut chars = template.chars().peekable();
		while let Some(ch) = chars.next() {
			if ch == '{' {
				let mut key = String::new();
				let mut closed = false;
				while let Some(&next) = chars.peek() {
					chars.next();
					if next == '}' {
						closed = true;
						break;
					}
					if next == '{' {
						out.push('{');
						out.push('{');
						key.clear();
						break;
					}
					key.push(next);
				}
				if closed {
					if let Some(value) = map.get(key.as_str()) {
						out.push_str(value);
					} else {
						out.push('{');
						out.push_str(&key);
						out.push('}');
					}
				} else if !key.is_empty() {
					out.push('{');
					out.push_str(&key);
				}
			} else {
				out.push(ch);
			}
		}
		out
	}
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn embedded_prompts_parse() {
		let prompts = Prompts::parse(EMBEDDED_PROMPTS).expect("embedded prompts parse");
		assert!(prompts.get("SPEC_RULE").contains("spec/Twitter.agda"));
	}

	#[test]
	fn render_does_not_expand_placeholders_in_values() {
		let prompts = Prompts::parse(EMBEDDED_PROMPTS).expect("embedded prompts parse");
		let rendered = prompts.render("PLAN", &[("task", "{task}")]);
		assert_eq!(
			rendered,
			"Write a plan for how to implement the following task:\n{task}"
		);
	}

	#[test]
	fn missing_sections_are_reported() {
		assert!(Prompts::parse("## SPEC_RULE\nx\n").is_err());
	}

	#[test]
	fn custom_prompts_file_can_override_embedded_copy() {
		let dir = crate::util::TempDir::new("prompts-test").unwrap();
		let path = dir.path().join("custom.md");
		let mut content = String::from("# title\n\nIgnored intro.\n\n");
		for name in REQUIRED_PROMPTS {
			content.push_str(&format!("## {name}\nbody-{name}\n\n"));
		}
		std::fs::write(&path, content).unwrap();
		let prompts = Prompts::load(Some(&path)).unwrap();
		assert_eq!(prompts.get("SPEC_RULE"), "body-SPEC_RULE");
		assert!(Prompts::load(Some(&dir.path().join("missing.md"))).is_err());
	}
}
