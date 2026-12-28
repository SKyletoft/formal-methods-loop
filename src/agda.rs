use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::sync::OnceLock;

use regex::Regex;

use crate::errors::Error;
use crate::gitops;

fn agda_name_pattern() -> &'static str {
	r"[^\W\d_][\w'\-]*"
}

fn def_sig_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(&format!(r"(?m)^\s*({})\s*[:=]", agda_name_pattern()))
			.expect("valid Agda signature regex")
	})
}

fn def_block_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(&format!(
			r"(?m)^\s*(?:record|data|postulate|field|constructor|instance)\s+({})",
			agda_name_pattern()
		))
		.expect("valid Agda block regex")
	})
}

fn def_clause_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(&format!(
			r"(?m)^\s*({})\s+[^\s:=]+\s*=",
			agda_name_pattern()
		))
		.expect("valid Agda clause regex")
	})
}

fn identifier_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(&format!(r"({})", agda_name_pattern())).expect("valid identifier regex")
	})
}

fn postulate_re() -> &'static Regex {
	static RE: OnceLock<Regex> = OnceLock::new();
	RE.get_or_init(|| {
		Regex::new(r"^\s*(?:(?:private|public)\s+)?postulate(?:\s|$)")
			.expect("valid postulate regex")
	})
}

const BLOCK_KEYWORDS: [&str; 3] = ["record", "data", "postulate"];
const PASS_THROUGH_KEYWORDS: [&str; 4] = ["open", "import", "private", "public"];
const UNSAFE_AGDA_MARKERS: [&str; 10] = [
	"--allow-unsolved-metas",
	"--no-termination-check",
	"--no-positivity-check",
	"--type-in-type",
	"NON_TERMINATING",
	"TERMINATING",
	"NO_POSITIVITY_CHECK",
	"ALLOW_UNSOLVED_METAS",
	"UNSAFE",
	"OPTIONS --type-in-type",
];

pub fn strip_agda_comments(text: &str) -> String {
	let bytes = text.as_bytes();
	let mut out = String::with_capacity(text.len());
	let mut i = 0;
	let mut depth = 0usize;
	while i < bytes.len() {
		if depth > 0 {
			if text[i..].starts_with("{-") {
				depth += 1;
				i += 2;
			} else if text[i..].starts_with("-}") {
				depth -= 1;
				i += 2;
			} else {
				let ch = text[i..].chars().next().unwrap_or(' ');
				out.push(if ch == '\n' { '\n' } else { ' ' });
				i += ch.len_utf8();
			}
		} else if text[i..].starts_with("{-") {
			depth = 1;
			i += 2;
		} else if text[i..].starts_with("--") {
			while i < bytes.len() && bytes[i] != b'\n' {
				i += 1;
			}
		} else {
			let ch = text[i..].chars().next().unwrap_or(' ');
			out.push(ch);
			i += ch.len_utf8();
		}
	}
	out
}

pub fn agda_definition_names(text: &str) -> HashSet<String> {
	let stripped = strip_agda_comments(text);
	let mut names: HashSet<String> = def_sig_re()
		.captures_iter(&stripped)
		.filter_map(|c| c.get(1).map(|m| m.as_str().to_string()))
		.collect();
	for c in def_block_re().captures_iter(&stripped) {
		if let Some(m) = c.get(1) {
			names.insert(m.as_str().to_string());
		}
	}
	for c in def_clause_re().captures_iter(&stripped) {
		if let Some(m) = c.get(1) {
			names.insert(m.as_str().to_string());
		}
	}
	names
}

pub struct AgdaItem {
	pub name: Option<String>,
	pub definition: bool,
	pub lines: Vec<String>,
}

pub fn agda_items(text: &str) -> Vec<AgdaItem> {
	let mut items: Vec<AgdaItem> = Vec::new();
	let mut current: Option<AgdaItem> = None;
	for line in strip_agda_comments(text).lines() {
		if line.trim().is_empty() {
			continue;
		}
		if line.starts_with([' ', '\t']) {
			if let Some(item) = current.as_mut() {
				item.lines.push(line.to_string());
			}
			continue;
		}
		let parts: Vec<&str> = line.split_whitespace().collect();
		let token = parts.first().copied().unwrap_or("");
		let is_name = |s: &str| {
			identifier_re()
				.find(s)
				.map(|m| m.as_str() == s)
				.unwrap_or(false)
		};
		let (name, definition) = if BLOCK_KEYWORDS.contains(&token) {
			let name = parts.get(1).filter(|p| is_name(p)).map(|p| p.to_string());
			(name, true)
		} else if token == "module" {
			let name = parts.get(1).filter(|p| is_name(p)).map(|p| p.to_string());
			(name, false)
		} else if PASS_THROUGH_KEYWORDS.contains(&token) || !is_name(token) {
			(None, false)
		} else {
			(Some(token.to_string()), true)
		};
		let merge = current
			.as_ref()
			.map(|c| definition && c.definition && c.name.is_some() && c.name == name);
		if let Some(true) = merge {
			if let Some(item) = current.as_mut() {
				item.lines.push(line.to_string());
			}
			continue;
		}
		if let Some(item) = current.take() {
			items.push(item);
		}
		current = Some(AgdaItem {
			name,
			definition,
			lines: vec![line.to_string()],
		});
	}
	if let Some(item) = current {
		items.push(item);
	}
	items
}

pub fn changed_agda_files(worktree: &Path, base_sha: &str) -> Result<Vec<String>, Error> {
	let mut paths: Vec<String> =
		gitops::list_paths(worktree, "*.agda", base_sha, true, Some("agda"))?
			.into_iter()
			.filter(|p| !p.starts_with("spec/"))
			.collect();
	paths.sort();
	paths.dedup();
	Ok(paths)
}

pub fn postulate_violations(worktree: &Path, files: &[String]) -> Result<Vec<String>, Error> {
	let mut violations = Vec::new();
	for rel in files {
		if rel.starts_with("spec/") {
			continue;
		}
		let path = worktree.join(rel);
		if !path.is_file() {
			continue;
		}
		let text = fs::read_to_string(&path)
			.map_err(|err| Error::Task(format!("could not read {}: {err}", path.display())))?;
		for (lineno, line) in strip_agda_comments(&text).lines().enumerate() {
			if postulate_re().is_match(line) {
				violations.push(format!("{rel}:{}: postulate is not allowed", lineno + 1));
			}
		}
	}
	Ok(violations)
}

/// Reject dangerous Agda pragmas/OPTIONS that would let a "proof" cheat.
pub fn unsafe_pragma_violations(worktree: &Path, files: &[String]) -> Result<Vec<String>, Error> {
	let mut violations = Vec::new();
	for rel in files {
		if rel.starts_with("spec/") {
			continue;
		}
		let path = worktree.join(rel);
		if !path.is_file() {
			continue;
		}
		let text = fs::read_to_string(&path)
			.map_err(|err| Error::Task(format!("could not read {}: {err}", path.display())))?;
		for (lineno, line) in text.lines().enumerate() {
			if !line.contains("{-#") {
				continue;
			}
			let upper = line.to_uppercase();
			if let Some(marker) = UNSAFE_AGDA_MARKERS
				.iter()
				.find(|marker| upper.contains(&marker.to_uppercase()))
			{
				violations.push(format!(
					"{rel}:{}: unsafe Agda pragma/option ({marker}) is not allowed",
					lineno + 1
				));
			}
		}
	}
	Ok(violations)
}

fn agda_files(worktree: &Path) -> Vec<std::path::PathBuf> {
	let mut results = Vec::new();
	let mut stack = vec![worktree.to_path_buf()];
	while let Some(dir) = stack.pop() {
		let Ok(entries) = fs::read_dir(&dir) else {
			continue;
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
			} else if file_type.is_file() && name.ends_with(".agda") {
				results.push(entry.path());
			}
		}
	}
	results.sort();
	results
}

pub fn proof_spec_violations(worktree: &Path, changed: &[String]) -> Result<Vec<String>, Error> {
	if changed.is_empty() {
		return Ok(Vec::new());
	}
	let changed_set: HashSet<&str> = changed.iter().map(|s| s.as_str()).collect();
	let mut spec_names: HashSet<String> = HashSet::new();
	let spec_dir = worktree.join("spec");
	if spec_dir.is_dir() {
		for path in agda_files(&spec_dir) {
			if path.extension().and_then(|e| e.to_str()) != Some("agda") {
				continue;
			}
			let text = fs::read_to_string(&path)
				.map_err(|err| Error::Task(format!("could not read {}: {err}", path.display())))?;
			spec_names.extend(agda_definition_names(&text));
		}
	}
	struct Def {
		rel: String,
		name: String,
		text: String,
	}
	let mut definitions: Vec<Def> = Vec::new();
	let mut name_to_indices: HashMap<String, Vec<usize>> = HashMap::new();
	for path in agda_files(worktree) {
		let rel = path
			.strip_prefix(worktree)
			.unwrap_or(&path)
			.to_string_lossy()
			.replace('\\', "/");
		if rel.starts_with("spec/") {
			continue;
		}
		let text = fs::read_to_string(&path)
			.map_err(|err| Error::Task(format!("could not read {}: {err}", path.display())))?;
		for item in agda_items(&text) {
			if !item.definition {
				continue;
			}
			let Some(name) = item.name else {
				continue;
			};
			let idx = definitions.len();
			name_to_indices.entry(name.clone()).or_default().push(idx);
			definitions.push(Def {
				rel: rel.clone(),
				name,
				text: item.lines.join("\n"),
			});
		}
	}
	let mut covered: HashSet<usize> = HashSet::new();
	for (index, def) in definitions.iter().enumerate() {
		let tokens: HashSet<&str> = identifier_re()
			.find_iter(&def.text)
			.map(|m| m.as_str())
			.collect();
		if tokens.iter().any(|t| spec_names.contains(*t)) {
			covered.insert(index);
		}
	}
	let mut queue: Vec<usize> = covered.iter().copied().collect();
	while let Some(index) = queue.pop() {
		let tokens: HashSet<String> = identifier_re()
			.find_iter(&definitions[index].text)
			.map(|m| m.as_str().to_string())
			.collect();
		for (name, indices) in &name_to_indices {
			if tokens.contains(name) {
				for &other in indices {
					if covered.insert(other) {
						queue.push(other);
					}
				}
			}
		}
	}
	let mut violations: Vec<String> = definitions
		.iter()
		.enumerate()
		.filter(|(idx, def)| changed_set.contains(def.rel.as_str()) && !covered.contains(idx))
		.map(|(_, def)| {
			format!(
				"{}: '{}' does not prove anything against the spec",
				def.rel, def.name
			)
		})
		.collect();
	violations.sort();
	Ok(violations)
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn strips_nested_comments_and_line_comments() {
		let text = "module X where\n{- outer {- inner -} still -}\nfoo : Set -- comment\n";
		let stripped = strip_agda_comments(text);
		assert!(stripped.contains("foo : Set"));
		assert!(!stripped.contains("comment"));
		assert!(!stripped.contains("inner"));
	}

	#[test]
	fn finds_definitions_and_transitive_helpers() {
		let dir = crate::util::TempDir::new("agda-proofs").unwrap();
		let root = dir.path();
		fs::create_dir_all(root.join("spec")).unwrap();
		fs::create_dir_all(root.join("backend")).unwrap();
		fs::write(
			root.join("spec").join("S.agda"),
			"module S where\nspecThing : Set\nspecThing = Set\n",
		)
		.unwrap();
		fs::write(
			root.join("backend").join("ImplProofs.agda"),
			"module ImplProofs where\nhelper : Set\nhelper = Set\nproof : Set\nproof = specThing helper\n",
		)
		.unwrap();
		let changed = vec!["backend/ImplProofs.agda".to_string()];
		let violations = proof_spec_violations(root, &changed).unwrap();
		assert!(
			violations.is_empty(),
			"unexpected violations: {violations:?}"
		);
	}

	#[test]
	fn flags_unrelated_proofs_and_unsafe_pragmas() {
		let dir = crate::util::TempDir::new("agda-proofs-bad").unwrap();
		let root = dir.path();
		fs::create_dir_all(root.join("spec")).unwrap();
		fs::write(
			root.join("spec").join("S.agda"),
			"module S where\nspecThing : Set\n",
		)
		.unwrap();
		fs::write(
			root.join("src.agda"),
			"{-# OPTIONS --allow-unsolved-metas #-}\nmodule X where\nuseless : Set\nuseless = Set\n",
		)
		.unwrap();
		let files = vec!["src.agda".to_string()];
		let proof = proof_spec_violations(root, &files).unwrap();
		assert_eq!(proof.len(), 1);
		assert!(proof[0].contains("useless"));
		let pragmas = unsafe_pragma_violations(root, &files).unwrap();
		assert_eq!(pragmas.len(), 1);
		assert!(pragmas[0].contains("allow-unsolved-metas"));
	}

	#[test]
	fn postulates_are_flagged_but_spec_is_exempt() {
		let dir = crate::util::TempDir::new("agda-postulates").unwrap();
		let root = dir.path();
		fs::create_dir_all(root.join("spec")).unwrap();
		fs::write(
			root.join("spec").join("S.agda"),
			"module S where\npostulate specThing : Set\n",
		)
		.unwrap();
		fs::write(
			root.join("Bad.agda"),
			"module Bad where\nprivate postulate bad : Set\n-- postulate commented out\n",
		)
		.unwrap();
		let violations =
			postulate_violations(root, &["spec/S.agda".to_string(), "Bad.agda".to_string()])
				.unwrap();
		assert_eq!(violations.len(), 1);
		assert!(violations[0].starts_with("Bad.agda:2:"));
	}

	#[test]
	fn more_unsafe_pragmas_and_plain_mentions() {
		let dir = crate::util::TempDir::new("agda-pragmas").unwrap();
		let root = dir.path();
		fs::write(
			root.join("A.agda"),
			"{-# NON_TERMINATING #-}\nmodule A where\n",
		)
		.unwrap();
		fs::write(
			root.join("B.agda"),
			"-- NON_TERMINATING mentioned in a comment only\nmodule B where\n",
		)
		.unwrap();
		let violations =
			unsafe_pragma_violations(root, &["A.agda".to_string(), "B.agda".to_string()]).unwrap();
		assert_eq!(violations.len(), 1);
		assert!(violations[0].contains("A.agda:1"));
	}
}

#[cfg(test)]
mod more_tests {
	use super::*;

	#[test]
	fn agda_items_skip_module_private_and_collect_blocks() {
		let text = "module M where\nrecord R : Set where\n  field x : Set\ndata D : Set where\n  c : D\nopen import X\nfoo : Set\nfoo = Set\n";
		let items = agda_items(text);
		let record = items
			.iter()
			.find(|i| i.name.as_deref() == Some("R"))
			.unwrap();
		assert!(record.definition);
		assert!(record.lines.iter().any(|l| l.contains("field x")));
		assert!(
			items
				.iter()
				.any(|i| i.name.as_deref() == Some("D") && i.definition)
		);
		let foo = items
			.iter()
			.find(|i| i.name.as_deref() == Some("foo"))
			.unwrap();
		assert_eq!(foo.lines.len(), 2);
	}

	#[test]
	fn deleted_proof_files_are_not_in_proof_violations() {
		let dir = crate::util::TempDir::new("agda-deleted").unwrap();
		let root = dir.path();
		fs::create_dir_all(root.join("spec")).unwrap();
		fs::write(
			root.join("spec").join("S.agda"),
			"module S where\nspecThing : Set\n",
		)
		.unwrap();
		// Backend proof file is absent from disk: no definitions are reported.
		let violations = proof_spec_violations(root, &["backend/Gone.agda".to_string()]).unwrap();
		assert!(violations.is_empty());
	}
}
