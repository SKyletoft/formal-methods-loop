use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

pub fn random_bytes<const N: usize>() -> [u8; N] {
	let mut buf = [0u8; N];
	if let Ok(mut file) = File::open("/dev/urandom") {
		if file.read_exact(&mut buf).is_ok() {
			return buf;
		}
	}
	// Fallback, good enough for unique session/temp names.
	let now = std::time::SystemTime::now()
		.duration_since(std::time::UNIX_EPOCH)
		.map(|d| d.as_nanos() as u64)
		.unwrap_or(0);
	let pid = std::process::id() as u64;
	let mut state = now ^ (pid << 32) ^ TEMP_COUNTER.fetch_add(1, Ordering::SeqCst);
	for byte in &mut buf {
		state ^= state << 13;
		state ^= state >> 7;
		state ^= state << 17;
		*byte = state as u8;
	}
	buf
}

pub fn uuid_v4() -> String {
	let mut bytes = random_bytes::<16>();
	bytes[6] = (bytes[6] & 0x0F) | 0x40;
	bytes[8] = (bytes[8] & 0x3F) | 0x80;
	format!(
		"{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
		bytes[0],
		bytes[1],
		bytes[2],
		bytes[3],
		bytes[4],
		bytes[5],
		bytes[6],
		bytes[7],
		bytes[8],
		bytes[9],
		bytes[10],
		bytes[11],
		bytes[12],
		bytes[13],
		bytes[14],
		bytes[15],
	)
}

pub fn atomic_write(path: &Path, content: &str) -> io::Result<()> {
	let parent = path.parent().unwrap_or_else(|| Path::new("."));
	fs::create_dir_all(parent)?;
	let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("file");
	let tmp = parent.join(format!(
		".{name}.{}.{}.tmp",
		std::process::id(),
		TEMP_COUNTER.fetch_add(1, Ordering::SeqCst)
	));
	let result = (|| -> io::Result<()> {
		let mut file = File::create(&tmp)?;
		file.write_all(content.as_bytes())?;
		file.flush()?;
		fs::rename(&tmp, path)
	})();
	if result.is_err() {
		let _ = fs::remove_file(&tmp);
	}
	result
}

pub struct TempDir {
	path: PathBuf,
}

impl TempDir {
	pub fn new(prefix: &str) -> io::Result<Self> {
		let base = std::env::temp_dir();
		for _ in 0..100 {
			let suffix = random_bytes::<6>();
			let name = format!(
				"{prefix}-{}-{}",
				std::process::id(),
				suffix
					.iter()
					.map(|b| format!("{b:02x}"))
					.collect::<String>()
			);
			let path = base.join(name);
			match fs::create_dir(&path) {
				Ok(()) => return Ok(Self { path }),
				Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
				Err(err) => return Err(err),
			}
		}
		Err(io::Error::new(
			io::ErrorKind::AlreadyExists,
			"could not allocate temp directory",
		))
	}

	pub fn path(&self) -> &Path {
		&self.path
	}
}

impl Drop for TempDir {
	fn drop(&mut self) {
		let _ = fs::remove_dir_all(&self.path);
	}
}

pub fn shell_quote(arg: &str) -> String {
	if !arg.is_empty()
		&& arg
			.chars()
			.all(|c| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c))
	{
		return arg.to_string();
	}
	let mut out = String::from("'");
	for ch in arg.chars() {
		if ch == '\'' {
			out.push_str("'\\''");
		} else {
			out.push(ch);
		}
	}
	out.push('\'');
	out
}

pub fn command_line(program: &str, args: &[String]) -> String {
	let mut parts = vec![shell_quote(program)];
	parts.extend(args.iter().map(|a| shell_quote(a)));
	format!("$ {}", parts.join(" "))
}

pub fn tail_text(text: &str, limit: usize) -> String {
	let trimmed = text.trim();
	if trimmed.chars().count() <= limit {
		return trimmed.to_string();
	}
	let skip = trimmed.chars().count() - limit;
	let tail: String = trimmed.chars().skip(skip).collect();
	format!("...\n{tail}")
}
/// Copy a source tree to `dst`, skipping VCS and build directories so agents
/// can inspect (and accidentally modify) a disposable copy instead of the task
/// worktree.
pub fn copy_tree_excluding(src: &Path, dst: &Path, skip_top: &[&str]) -> io::Result<()> {
	fs::create_dir_all(dst)?;
	for entry in fs::read_dir(src)? {
		let entry = entry?;
		let name = entry.file_name();
		let name_str = name.to_string_lossy();
		let file_type = entry.file_type()?;
		let src_path = entry.path();
		let dst_path = dst.join(&name);
		if name_str == ".git" || (file_type.is_dir() && skip_top.contains(&name_str.as_ref())) {
			continue;
		}
		if file_type.is_dir() {
			copy_tree_excluding(&src_path, &dst_path, skip_top)?;
		} else if file_type.is_symlink() {
			let target = fs::read_link(&src_path)?;
			#[cfg(unix)]
			std::os::unix::fs::symlink(&target, &dst_path)?;
			#[cfg(not(unix))]
			{
				if src_path.is_file() {
					fs::copy(&src_path, &dst_path)?;
				}
			}
		} else if file_type.is_file() {
			fs::copy(&src_path, &dst_path)?;
		}
	}
	Ok(())
}

#[cfg(test)]
mod tests {
	use super::*;

	#[test]
	fn uuid_has_v4_shape() {
		let id = uuid_v4();
		assert_eq!(id.len(), 36);
		assert_eq!(&id[14..15], "4");
		assert!(matches!(&id[19..20], "8" | "9" | "a" | "b"));
		assert_ne!(id, uuid_v4());
	}

	#[test]
	fn quotes_shell_arguments() {
		assert_eq!(shell_quote("simple"), "simple");
		assert_eq!(shell_quote("a b"), "'a b'");
		assert_eq!(shell_quote("it's"), "'it'\\''s'");
	}

	#[test]
	fn tail_text_keeps_end() {
		assert_eq!(tail_text("hello world", 5), "...\nworld");
		assert_eq!(tail_text("hi", 5), "hi");
	}
}

#[cfg(test)]
mod more_tests {
	use super::*;

	#[test]
	fn atomic_write_replaces_content_and_creates_parent() {
		let dir = TempDir::new("atomic-test").unwrap();
		let path = dir.path().join("nested").join("file.txt");
		atomic_write(&path, "one").unwrap();
		atomic_write(&path, "two").unwrap();
		assert_eq!(fs::read_to_string(&path).unwrap(), "two");
		let leftovers: Vec<_> = fs::read_dir(path.parent().unwrap())
			.unwrap()
			.filter_map(|e| e.ok())
			.filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
			.collect();
		assert!(leftovers.is_empty());
	}

	#[test]
	fn copy_tree_excluding_skips_git_target_and_copies_source() {
		let dir = TempDir::new("copy-test").unwrap();
		let src = dir.path().join("src");
		let dst = dir.path().join("dst");
		fs::create_dir_all(src.join("sub")).unwrap();
		fs::create_dir_all(src.join(".git")).unwrap();
		fs::create_dir_all(src.join("target")).unwrap();
		fs::write(src.join("a.txt"), "a").unwrap();
		fs::write(src.join("sub").join("b.txt"), "b").unwrap();
		fs::write(src.join(".git").join("HEAD"), "x").unwrap();
		fs::write(src.join("target").join("out"), "x").unwrap();
		copy_tree_excluding(&src, &dst, &["target", ".git"]).unwrap();
		assert!(dst.join("a.txt").exists());
		assert!(dst.join("sub").join("b.txt").exists());
		assert!(!dst.join(".git").exists());
		assert!(!dst.join("target").exists());
	}
}
