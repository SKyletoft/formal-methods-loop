import asyncio
import codecs
import hashlib
import os
import shlex
import subprocess
import threading

from config import ROOT, TODO, WORKTREES
from display import command_line, emit, fail, log
from errors import TaskFailure


def _emit_result(result):
    for output in (result.stdout, result.stderr):
        if output:
            emit(output)
            if not output.endswith("\n"):
                emit("\n")


def _failed(cmd, cwd, result):
    output = result.stderr or result.stdout
    error = TaskFailure(f"{' '.join(cmd)} failed in {cwd}:\n{output}")
    error.output = output
    return error


def _pump_sync(stream, output, echo=True):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    parts = []
    while True:
        chunk = os.read(stream.fileno(), 4096)
        if not chunk:
            break
        text = decoder.decode(chunk)
        if text:
            parts.append(text)
            if echo:
                emit(text)
    tail = decoder.decode(b"", final=True)
    if tail:
        parts.append(tail)
        if echo:
            emit(tail)
    text = "".join(parts)
    if echo and text and not text.endswith("\n"):
        emit("\n")
    output.append(text)


def run(cmd, cwd=ROOT, check=True, env=None, log_cmd=True, echo=True):
    if log_cmd:
        log(command_line(cmd))
    process = subprocess.Popen(
        [str(part) for part in cmd],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout = []
    stderr = []
    pumps = [
        threading.Thread(target=_pump_sync, args=(process.stdout, stdout, echo)),
        threading.Thread(target=_pump_sync, args=(process.stderr, stderr, echo)),
    ]
    for pump in pumps:
        pump.start()
    returncode = process.wait()
    for pump in pumps:
        pump.join()
    process.stdout.close()
    process.stderr.close()
    result = subprocess.CompletedProcess(
        cmd,
        returncode,
        stdout[0] if stdout else "",
        stderr[0] if stderr else "",
    )
    if check and result.returncode != 0:
        raise _failed(cmd, cwd, result)
    return result


async def _pump_async(stream, echo=True):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    parts = []
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        text = decoder.decode(chunk)
        if text:
            parts.append(text)
            if echo:
                emit(text)
    tail = decoder.decode(b"", final=True)
    if tail:
        parts.append(tail)
        if echo:
            emit(tail)
    text = "".join(parts)
    if echo and text and not text.endswith("\n"):
        emit("\n")
    return text


async def run_async(cmd, cwd=ROOT, check=True, env=None, log_cmd=True, echo=True):
    if log_cmd:
        log(command_line(cmd))
    process = await asyncio.create_subprocess_exec(
        *[str(part) for part in cmd],
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_task = asyncio.create_task(_pump_async(process.stdout, echo))
    stderr_task = asyncio.create_task(_pump_async(process.stderr, echo))
    try:
        stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise
    returncode = await process.wait()
    result = subprocess.CompletedProcess(cmd, returncode, stdout, stderr)
    if check and result.returncode != 0:
        raise _failed(cmd, cwd, result)
    return result


def git(*args, cwd=ROOT, check=True):
    return run(["git", *args], cwd=cwd, check=check)


def list_paths(worktree, pathspec, base="HEAD", untracked=True, label=None):
    what = label or pathspec
    changed = git("diff", "--name-only", base, "--", pathspec, cwd=worktree, check=False)
    if changed.returncode != 0:
        raise TaskFailure(f"could not inspect {what} files in {worktree}")
    paths = [path for path in changed.stdout.splitlines() if path]
    if untracked:
        others = git(
            "ls-files", "--others", "--exclude-standard", "--", pathspec,
            cwd=worktree, check=False,
        )
        if others.returncode != 0:
            raise TaskFailure(f"could not inspect {what} files in {worktree}")
        paths += [path for path in others.stdout.splitlines() if path]
    return paths


def commit_if_staged(paths, add_args, message, trailer, cwd=ROOT):
    trailers = [trailer] if isinstance(trailer, str) else list(trailer)
    git("add", *add_args, cwd=cwd)
    diff_args = ["diff", "--cached", "--quiet"]
    commit_args = ["commit", "-m", message]
    for item in trailers:
        commit_args += ["--trailer", item]
    if paths:
        diff_args += ["--", *paths]
        commit_args += ["--", *paths]
    staged = git(*diff_args, cwd=cwd, check=False)
    if staged.returncode == 1:
        git(*commit_args, cwd=cwd)
    elif staged.returncode != 0:
        raise TaskFailure(f"git diff failed:\n{staged.stderr}")


def current_branch(cwd=ROOT):
    result = git("branch", "--show-current", cwd=cwd, check=False)
    if result.returncode != 0:
        fail(f"could not determine current branch:\n{result.stderr or result.stdout}")
    branch = result.stdout.strip()
    if not branch:
        fail("repository is in detached HEAD state")
    return branch


def ensure_clean_root():
    result = git("status", "--porcelain=v1", "--untracked-files=no", check=False)
    if result.returncode != 0:
        fail(f"could not inspect working tree:\n{result.stderr or result.stdout}")
    dirty = []
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip().strip('"')
        if path == TODO.name:
            continue
        dirty.append(line)
    if dirty:
        fail("main working tree has uncommitted changes:\n" + "\n".join(dirty))


def check_base_branch(branch):
    actual = current_branch()
    if actual != branch:
        fail(f"expected branch {branch}, but {ROOT} is on {actual}")
    ensure_clean_root()


def ensure_worktree(task, base_branch):
    from tasks import task_slug

    slug = task_slug(task)
    worktree, branch = WORKTREES / slug, f"task/{slug}"
    if worktree.exists():
        current = git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree, check=False)
        if current.returncode != 0 or current.stdout.strip() != branch:
            raise TaskFailure(f"worktree {worktree} exists but is not checked out on {branch}")
        log(f"reusing worktree {worktree}")
        return worktree, branch
    WORKTREES.mkdir(parents=True, exist_ok=True)
    branch_exists = git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False
    ).returncode == 0
    if branch_exists:
        result = git("worktree", "add", str(worktree), branch, check=False)
    else:
        result = git(
            "worktree", "add", "-b", branch, str(worktree), base_branch, check=False
        )
    if result.returncode != 0:
        raise TaskFailure(
            f"could not create worktree {worktree}:\n{result.stderr or result.stdout}"
        )
    return worktree, branch


def revert_task_worktree(task, base_branch):
    from tasks import task_slug

    slug = task_slug(task)
    worktree = WORKTREES / slug
    branch = f"task/{slug}"
    if worktree.exists():
        removed = git("worktree", "remove", "--force", str(worktree), check=False)
        if removed.returncode != 0:
            log(f"could not remove worktree {worktree}; resetting it in place")
            git("reset", "--hard", base_branch, cwd=worktree, check=False)
            git("clean", "-fd", cwd=worktree, check=False)
    branch_exists = git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False
    ).returncode == 0
    if branch_exists:
        deleted = git("branch", "-D", branch, check=False)
        if deleted.returncode != 0:
            log(f"could not delete branch {branch}: {deleted.stderr or deleted.stdout}")


def spec_changes(worktree, base_branch):
    return list_paths(worktree, "spec", base=base_branch)


def snapshot_worktree(worktree):
    tracked = git("diff", "--binary", "HEAD", cwd=worktree, check=False)
    if tracked.returncode != 0:
        raise TaskFailure(
            f"could not inspect {worktree}:\n{tracked.stderr or tracked.stdout}"
        )
    listed = git(
        "ls-files", "--others", "--exclude-standard", "-z",
        cwd=worktree, check=False,
    )
    if listed.returncode != 0:
        raise TaskFailure(
            f"could not list untracked files in {worktree}:\n"
            f"{listed.stderr or listed.stdout}"
        )
    paths = [path for path in listed.stdout.split("\0") if path]
    hashes = {}
    for rel in paths:
        path = worktree / rel
        try:
            if path.is_symlink():
                hashes[rel] = "link:" + os.readlink(path)
            elif path.is_file():
                hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                hashes[rel] = None
        except OSError as error:
            raise TaskFailure(f"could not read {path}: {error}")
    return tracked.stdout, hashes


def ensure_worktree_unchanged(worktree, before, label):
    if snapshot_worktree(worktree) != before:
        raise TaskFailure(
            f"{label} review modified files in {worktree}; reviews must be read-only"
        )


def ensure_commit_trailers(worktree, base_branch, trailer):
    trailers = [trailer] if isinstance(trailer, str) else list(trailer)
    logged = git("log", "--format=%B%x00", f"{base_branch}..HEAD", cwd=worktree)
    bodies = [body.strip("\n") for body in logged.stdout.split("\0") if body.strip("\n")]
    if all(
        all(item in body.splitlines() for item in trailers)
        for body in bodies
    ):
        return
    checks = []
    for item in trailers:
        quoted = shlex.quote(item)
        checks.append(
            f"(git log -1 --format=%B | grep -Fqx {quoted}"
            f" || git commit --amend --no-edit --trailer {quoted})"
        )
    command = " && ".join(checks)
    git("rebase", base_branch, "--exec", command, cwd=worktree)


def cargo_manifest(worktree):
    for candidate in (worktree / "Cargo.toml", worktree / "backend" / "Cargo.toml"):
        if candidate.is_file():
            return candidate
    candidates = sorted(
        path for path in worktree.glob("*/Cargo.toml")
        if path.is_file() and path.parent.name not in {"target", ".git", "result", ".maki"}
    )
    return candidates[0] if candidates else None


RUSTDOCFLAGS = "-D warnings"


def rustdoc_env():
    return {**os.environ, "RUSTDOCFLAGS": RUSTDOCFLAGS}


def cargo_docs(worktree):
    manifest = cargo_manifest(worktree)
    if manifest is None:
        log(f"no Cargo.toml in {worktree}; skipping cargo doc")
        return
    rel = manifest.relative_to(worktree).as_posix()
    result = run(
        ["nix", "develop", "--command", "cargo", "doc", "--manifest-path", rel],
        cwd=worktree,
        check=False,
        env=rustdoc_env(),
        echo=False,
    )
    if result.returncode != 0:
        log(f"cargo doc failed in {worktree}; continuing without generated docs")


def model_trailer(model):
    name = model.rsplit("/", 1)[-1] if model else "default"
    email = f"maki@{name}"
    return f"Co-authored-by: {email} <{email}>"


def co_author_trailers():
    import maki

    runtime = maki.MAKI
    if runtime is None:
        models = [None]
    else:
        all_models = getattr(runtime, "all_models", None)
        models = all_models() if all_models is not None else [runtime.model]
    trailers = []
    for model in models:
        trailer = model_trailer(model)
        if trailer not in trailers:
            trailers.append(trailer)
    return trailers or [model_trailer(None)]


def co_author_trailer():
    return co_author_trailers()[0]


def loop_trailer():
    return "Co-authored-by: formal-methods-loop <formal-methods-loop@example.com>"