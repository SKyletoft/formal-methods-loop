import asyncio
import re
import sys
import threading
import traceback
import uuid
from contextlib import asynccontextmanager, suppress
from functools import partial

import maki
import prompts
from agda import changed_agda_files, proof_spec_violations
from checks import static_check_violations
from config import DEFAULT_JOBS, EXTRA_ATTEMPTS, MAX_ATTEMPTS, MAX_TRIAGE_FAILURES, ROOT
from display import (
    log,
    log_session_status,
    print_session_status,
    record_completed_task,
    record_reject,
    record_submission_ok,
    reset_session_stats,
    running_task,
    stdout_is_tty,
    task_output,
    task_stage,
    timestamp,
)
from errors import SpecFix, TaskFailure, TaskRejected, is_connection_error
from gitops import (
    cargo_docs,
    cargo_manifest,
    check_base_branch,
    co_author_trailers,
    commit_if_staged,
    current_branch,
    ensure_commit_trailers,
    ensure_worktree,
    ensure_worktree_unchanged,
    git,
    revert_task_worktree,
    run,
    snapshot_worktree,
    spec_changes,
)
from maki import maki_check, maki_execute, maki_plan
from tasks import (
    enqueue_tasks,
    load_todo,
    mark_for_split,
    needs_split,
    note_network_error,
    parse_task_lines,
    reset_network_error,
    save_todo_safe,
    task_key,
)

_STOP_REQUESTED = False
_STOP_MESSAGE = None
_STOP_NOTIFY = None
_TRIAGE_FAILURES = {}
STATUS_INTERVAL = 1.0
POINTLESS = "pointless"
ALREADY_IMPLEMENTED = "already_implemented"
_MARKER_NOISE = r"[\W_]*"
_MARKER_START = r"(?:^|(?<=[.!?]))"
ALREADY_IMPLEMENTED_RE = re.compile(
    rf"(?:\A{_MARKER_NOISE}ALREADY IMPLEMENTED\b"
    rf"|{_MARKER_START}{_MARKER_NOISE}ALREADY[_-]IMPLEMENTED\b)",
    re.IGNORECASE | re.MULTILINE,
)
_DECISION_NOISE = r"[\s`*_>#\-]*"
_DECISION_BOUNDARY = r"(?:^|(?<=[\s`*_>])|(?<=[.!?])|(?<=[\n]))"
POINTLESS_RE = re.compile(r"(?<![\w])pointless\b", re.IGNORECASE)
SPEC_FIX_RE = re.compile(
    rf"{_MARKER_START}{_MARKER_NOISE}SPEC[-_ ]FIX\b",
    re.IGNORECASE | re.MULTILINE,
)


def _verdict(answer, word):
    """True if the reply's verdict is `word`, ignoring narration and markdown."""
    token = re.escape(word)
    whole = rf"{_DECISION_NOISE}{token}{_DECISION_NOISE}[.]?"
    if re.fullmatch(whole, answer.strip(), re.IGNORECASE):
        return True
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    if lines and re.fullmatch(whole, lines[0], re.IGNORECASE):
        return True
    return bool(
        re.search(
            rf"{_DECISION_BOUNDARY}{token}{_DECISION_NOISE}[.]?$",
            answer.rstrip(),
            re.IGNORECASE,
        )
    )


def _pointless(answer):
    """True if the reply's verdict is `pointless`, ignoring narration."""
    text = answer.strip()
    if re.fullmatch(
        rf"{_DECISION_NOISE}pointless{_DECISION_NOISE}[.]?", text, re.IGNORECASE
    ):
        return True
    first = re.split(r"[\s`*_>.:,-]+", text.strip("`*_ ").strip(), maxsplit=1)[0]
    if first.lower() == "pointless":
        return True
    return bool(
        re.search(
            rf"(?:^|(?<=[.!?:])|(?<=[\n]))\s*{_DECISION_NOISE}pointless{_DECISION_NOISE}[.]?$",
            text,
            re.IGNORECASE,
        )
    )


@asynccontextmanager
async def _locked(lock):
    if lock is None:
        yield
    else:
        async with lock:
            yield


def reset_stop():
    global _STOP_REQUESTED, _STOP_MESSAGE
    _STOP_REQUESTED = False
    _STOP_MESSAGE = None


def reset_triage_failures():
    _TRIAGE_FAILURES.clear()


def request_stop(message=None):
    global _STOP_REQUESTED, _STOP_MESSAGE
    _STOP_REQUESTED = True
    if message and _STOP_MESSAGE is None:
        _STOP_MESSAGE = message


def stop_requested():
    return _STOP_REQUESTED


def stop_message():
    return _STOP_MESSAGE


def close_reason(error=None):
    if error is not None:
        return "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        ).rstrip()
    message = stop_message()
    if message:
        return message
    if stop_requested():
        return None
    return "no tasks remaining"


def notify_stop():
    callback = _STOP_NOTIFY
    if callback is not None:
        callback()


def start_stdin_watcher(stream=None, on_eof=None):
    stream = stream or sys.stdin
    try:
        if not stream.isatty():
            return None
    except (AttributeError, OSError):
        return None

    def watch():
        while not stop_requested():
            try:
                char = stream.read(1)
            except (OSError, ValueError):
                return
            if char in ("", b""):
                request_stop()
                if on_eof is not None:
                    on_eof()
                return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


async def ask_decision(prompt, ask, cwd, accept, reject):
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        question = prompt
        if previous:
            question += prompts.DECISION_REVISE.format(
                previous=previous, accept=accept, reject=reject
            )
        answer = (await ask(question, cwd)).strip()
        if _verdict(answer, accept):
            return accept
        if _verdict(answer, reject):
            return reject
        previous = answer
        log(f"decision response unclear ({attempt}/{MAX_ATTEMPTS})")
    return None


async def ask_for_extra_attempts(prompt, ask, cwd, label):
    answer = await ask_decision(prompt, ask, cwd, "yes", "no")
    if answer == "yes":
        log(f"{label}: giving it {EXTRA_ATTEMPTS} more attempts")
        return True
    return False


async def plan_task(task, worktree, exploration_id=None):
    previous = ""
    limit = MAX_ATTEMPTS
    extra_granted = False
    attempt = 0
    plan_session = str(uuid.uuid4())
    review_plan = partial(maki_plan, role="review")
    while attempt < limit:
        attempt += 1
        prompt = prompts.PLAN.format(task=task)
        if previous:
            prompt += prompts.PLAN_REVISE.format(previous=previous)
        if attempt == 1:
            if exploration_id:
                candidate = await maki_plan(
                    prompt, cwd=worktree,
                    session_id=exploration_id, fork_id=plan_session,
                )
            else:
                candidate = await maki_plan(
                    prompt, cwd=worktree, session_id=plan_session
                )
        else:
            candidate = await maki_plan(
                prompt, cwd=worktree, session_id=plan_session, resume=True
            )
        ok = await ask_decision(
            prompts.PLAN_ACCEPT_STATE.format(plan=candidate, task=task),
            review_plan,
            worktree,
            "yes",
            "no",
        )
        if ok == "yes":
            record_submission_ok()
            return candidate
        log(f"plan rejected ({attempt}/{limit})")
        retry = attempt < limit
        if not retry and not extra_granted:
            if await ask_for_extra_attempts(
                prompts.PLAN_RETRY_STATE.format(
                    previous=candidate, attempts=attempt, task=task
                ),
                review_plan,
                worktree,
                "plan",
            ):
                extra_granted = True
                limit += EXTRA_ATTEMPTS
                retry = True
        record_reject(retry=retry)
        if not retry:
            raise TaskRejected(f"no plan accepted for task: {task}")
        previous = candidate
    raise TaskRejected(f"no plan accepted for task: {task}")


async def triage_task(task):
    split_required = needs_split(task)
    previous = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if split_required:
            prompt = prompts.TRIAGE_SPLIT.format(task=task)
        else:
            prompt = prompts.TRIAGE.format(task=task)
        if previous:
            if split_required:
                prompt += prompts.TRIAGE_SPLIT_REVISE.format(previous=previous)
            else:
                prompt += prompts.TRIAGE_REVISE.format(previous=previous)
        answer = (await maki_plan(prompt, role="review")).strip()
        if not split_required:
            if _verdict(answer, "yes"):
                return None
            if _pointless(answer):
                log(f"pointless task filtered out: {task}")
                return POINTLESS
        children = parse_task_lines(answer)
        if children:
            return children
        previous = answer
        log(f"triage returned no usable subtasks ({attempt}/{MAX_ATTEMPTS}) for: {task}")
    return []


async def execute_and_review(
    task,
    plan,
    worktree,
    label,
    execute_prompt,
    review_prompt,
    accept_question,
    check_proofs=False,
    expect_failing_tests=False,
    first_attempt_thinking=None,
    exploration_id=None,
):
    session_id = str(uuid.uuid4())
    feedback = ""
    limit = MAX_ATTEMPTS
    extra_granted = False
    already_implemented = False
    attempt = 0
    while attempt < limit:
        attempt += 1
        log(f"{label}: attempt {attempt}/{limit}")
        prompt = execute_prompt if attempt == 1 else feedback
        if attempt == 1:
            if exploration_id:
                session = {"session_id": exploration_id, "fork_id": session_id}
            else:
                session = {"session_id": session_id}
        else:
            session = {"session_id": session_id, "resume": True}
        if attempt == 1 and first_attempt_thinking is not None:
            output = await maki_execute(
                prompt, worktree, thinking=first_attempt_thinking, **session
            )
        else:
            output = await maki_execute(prompt, worktree, **session)
        if SPEC_FIX_RE.search(output):
            raise SpecFix(output)
        if expect_failing_tests and ALREADY_IMPLEMENTED_RE.search(output):
            if not already_implemented:
                log(f"{label}: functionality already implemented; skipping implementation")
            already_implemented = True
        rejected = False
        if check_proofs:
            changed = await asyncio.to_thread(changed_agda_files, worktree)
            violations = await asyncio.to_thread(
                proof_spec_violations, worktree, changed
            )
            if violations:
                feedback = prompts.PROOF_CHECK_FAILED.format(
                    violations="\n".join(f"- {violation}" for violation in violations)
                )
                log(f"{label}: rejected by proof check")
                rejected = True
        if not rejected:
            violations = await asyncio.to_thread(
                static_check_violations,
                worktree,
                expect_failing_tests and not already_implemented,
            )
            if violations:
                feedback = prompts.STATIC_CHECK_FAILED.format(
                    violations="\n".join(f"- {violation}" for violation in violations)
                )
                log(f"{label}: rejected by static checks")
                rejected = True
        if not rejected:
            before = await asyncio.to_thread(snapshot_worktree, worktree)
            review_input = review_prompt + feedback
            if already_implemented:
                review_input += prompts.ALREADY_IMPLEMENTED_REVIEW
            review = await maki_check(review_input, worktree)
            verdict = await ask_decision(
                prompts.REVIEW_STATE.format(
                    task=task, plan=plan, review=review, accept_question=accept_question
                ),
                maki_check,
                worktree,
                "accept",
                "reject",
            )
            await asyncio.to_thread(ensure_worktree_unchanged, worktree, before, label)
            if verdict == "accept":
                record_submission_ok()
                return ALREADY_IMPLEMENTED if already_implemented else None
            feedback = prompts.REVIEW_FEEDBACK.format(review=review)
            log(f"{label}: rejected")
        retry = attempt < limit
        if not retry and not extra_granted:
            if await ask_for_extra_attempts(
                prompts.RETRY_STATE.format(
                    task=task,
                    plan=plan,
                    label=label,
                    attempts=attempt,
                    feedback=feedback,
                ),
                maki_check,
                worktree,
                label,
            ):
                extra_granted = True
                limit += EXTRA_ATTEMPTS
                retry = True
        record_reject(retry=retry)
        if not retry:
            raise TaskRejected(f"{label} not accepted for task: {task}")
    raise TaskRejected(f"{label} not accepted for task: {task}")


async def idle_tasks():
    benchmark = await maki_check(prompts.IDLE_BENCHMARK)
    spec = await maki_plan(
        prompts.IDLE_SPEC.format(
            root_spec_twitter=ROOT / "spec" / "Twitter.agda",
            root_spec_interface=ROOT / "spec" / "Interface.agda",
        )
    )
    return parse_task_lines(benchmark) + parse_task_lines(spec)


async def finalize(task, worktree, branch, base_branch, todo, done, lock=None):
    async with _locked(lock):
        await asyncio.to_thread(check_base_branch, base_branch)
    changed = await asyncio.to_thread(spec_changes, worktree, base_branch)
    if changed:
        raise TaskFailure("spec files must not be modified: " + ", ".join(changed))
    manifest = cargo_manifest(worktree)
    if manifest is None:
        raise TaskFailure(f"no Cargo.toml found in {worktree}")
    result = await asyncio.to_thread(
        run,
        [
            "nix", "develop", "--command", "cargo", "fmt",
            "--manifest-path", str(manifest.relative_to(worktree)),
        ],
        cwd=worktree,
        check=False,
    )
    if result.returncode != 0:
        raise TaskFailure(f"cargo fmt failed:\n{result.stderr or result.stdout}")
    trailers = co_author_trailers()
    await asyncio.to_thread(
        commit_if_staged, (), ["-A"], f"task: {task}", trailers, cwd=worktree
    )
    async with _locked(lock):
        based = await asyncio.to_thread(
            git, "merge-base", "--is-ancestor", base_branch, "HEAD",
            cwd=worktree, check=False,
        )
        if based.returncode != 0:
            await asyncio.to_thread(git, "rebase", base_branch, cwd=worktree)
        await asyncio.to_thread(
            ensure_commit_trailers, worktree, base_branch, trailers
        )
        await asyncio.to_thread(check_base_branch, base_branch)
        merged = await asyncio.to_thread(
            git, "merge", "--ff-only", branch, cwd=ROOT, check=False
        )
        if merged.returncode != 0:
            raise TaskFailure(
                f"could not fast-forward {base_branch} to {branch}:\n"
                f"{merged.stderr or merged.stdout}"
            )
        done.append(task)
        await asyncio.to_thread(save_todo_safe, todo, done)
        removed = await asyncio.to_thread(
            git, "worktree", "remove", "--force", str(worktree), cwd=ROOT, check=False
        )
        if removed.returncode != 0:
            log(f"could not remove worktree {worktree}:\n{removed.stderr or removed.stdout}")
        deleted = await asyncio.to_thread(
            git, "branch", "-d", branch, cwd=ROOT, check=False
        )
        if deleted.returncode != 0:
            log(f"could not delete branch {branch}:\n{deleted.stderr or deleted.stdout}")


async def run_task(task, base_branch, todo, seen, done, lock=None):
    with task_stage("triage"):
        children = await triage_task(task)
        if children == POINTLESS:
            log(f"skipping pointless task: {task}")
            async with _locked(lock):
                done.append(task)
                await asyncio.to_thread(save_todo_safe, todo, done)
            return True
        if children is not None:
            if children == []:
                key = task_key(task)
                _TRIAGE_FAILURES[key] = _TRIAGE_FAILURES.get(key, 0) + 1
                if _TRIAGE_FAILURES[key] >= MAX_TRIAGE_FAILURES:
                    log(
                        f"triage failed {_TRIAGE_FAILURES[key]} times for: {task}; "
                        "dropping task"
                    )
                    async with _locked(lock):
                        done.append(task)
                        await asyncio.to_thread(save_todo_safe, todo, done)
                    return True
            async with _locked(lock):
                added = enqueue_tasks(children, todo, seen, front=True)
                if not added:
                    log(f"triage returned no usable subtasks for: {task}; moving to back of queue")
                    todo.append(task)
                else:
                    log(f"split into {len(added)} subtasks")
                await asyncio.to_thread(save_todo_safe, todo, done)
            return False
    exploration_id = str(uuid.uuid4())
    with task_stage("explore"):
        async with _locked(lock):
            worktree, branch = await asyncio.to_thread(ensure_worktree, task, base_branch)
        docs = asyncio.create_task(asyncio.to_thread(cargo_docs, worktree))
        try:
            await maki_plan(
                prompts.EXPLORE.format(task=task),
                cwd=worktree,
                session_id=exploration_id,
            )
        finally:
            await docs
    with task_stage("plan"):
        plan = await plan_task(task, worktree, exploration_id)
    fork_id = exploration_id
    runtime = maki.MAKI
    if (
        fork_id
        and runtime is not None
        and hasattr(runtime, "same_backend")
        and not runtime.same_backend("plan", "exec")
    ):
        log("plan and implementation use different backends; not forking exploration session")
        fork_id = None
    with task_stage("tests/proofs"):
        tests_result = await execute_and_review(
            task,
            plan,
            worktree,
            "tests/proofs",
            prompts.TESTS_EXECUTE.format(task=task, plan=plan, spec=prompts.SPEC_RULE),
            prompts.TESTS_REVIEW.format(
                task=task, plan=plan, spec=prompts.SPEC_RULE, review_rule=prompts.REVIEW_RULE
            ),
            prompts.TESTS_ACCEPT,
            check_proofs=True,
            expect_failing_tests=True,
            exploration_id=fork_id,
        )
    if tests_result == ALREADY_IMPLEMENTED:
        log("functionality already implemented; skipping implementation stage")
    else:
        with task_stage("implementation"):
            await execute_and_review(
                task,
                plan,
                worktree,
                "implementation",
                prompts.IMPL_EXECUTE.format(task=task, plan=plan, spec=prompts.SPEC_RULE),
                prompts.IMPL_REVIEW.format(
                    task=task, plan=plan, review_rule=prompts.REVIEW_RULE
                ),
                prompts.IMPL_ACCEPT,
                first_attempt_thinking="low",
                exploration_id=fork_id,
            )
    with task_stage("finalize"):
        await finalize(task, worktree, branch, base_branch, todo, done, lock)
    return True


async def _run_job(task, base_branch, todo, seen, done, state_lock, color_index):
    with task_output(task, color_index), running_task():
        try:
            completed = await run_task(task, base_branch, todo, seen, done, state_lock)
        except (TaskFailure, ConnectionError) as error:
            log(f"task failed: {error}")
            if is_connection_error(error):
                note_network_error()
                request_stop(
                    f"connection issue: {error}; "
                    "exit requested; stopping after current tasks"
                )
            rejected = isinstance(error, TaskRejected)
            if rejected:
                log("reverting worktree and splitting task into smaller tasks")
            else:
                log("reverting worktree and requeueing task")
                record_reject(retry=False)
            with task_stage("recovery"):
                async with state_lock:
                    await asyncio.to_thread(revert_task_worktree, task, base_branch)
                if rejected:
                    try:
                        children = await triage_task(mark_for_split(task))
                    except (TaskFailure, ConnectionError) as split_error:
                        if is_connection_error(split_error):
                            note_network_error()
                            request_stop(
                                f"connection issue: {split_error}; "
                                "exit requested; stopping after current tasks"
                            )
                        log(f"could not split task: {split_error}")
                        children = []
                    async with state_lock:
                        added = enqueue_tasks(children, todo, seen, front=True)
                        if added:
                            log(f"split into {len(added)} subtasks")
                        else:
                            log(f"could not split task; moving to back of queue: {task}")
                            todo.append(mark_for_split(task))
                        await asyncio.to_thread(save_todo_safe, todo, done)
                    return "rejected"
                async with state_lock:
                    todo.append(task)
                    await asyncio.to_thread(save_todo_safe, todo, done)
                return "failed"
        if completed:
            record_completed_task()
            return "completed"
        return "split"


async def _status_ticker():
    while True:
        log_session_status()
        await asyncio.sleep(STATUS_INTERVAL)


def _stdout_is_tty():
    return stdout_is_tty()


async def run_loop_async(watch_input=False, max_parallel=DEFAULT_JOBS):
    global _STOP_NOTIFY
    if max_parallel < 1:
        raise ValueError("max_parallel must be at least 1")
    reset_session_stats()
    reset_stop()
    reset_network_error()
    reset_triage_failures()
    state_lock = asyncio.Lock()
    running = {}
    stopping = False
    color_index = 0
    loop = asyncio.get_running_loop()

    def mark_stopping(message=None):
        nonlocal stopping
        if not stopping:
            stopping = True
            text = message or stop_message() or "exit requested; stopping"
            log(f"time={timestamp()} {text}")

    _STOP_NOTIFY = mark_stopping

    def notify_eof():
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(mark_stopping)

    if watch_input:
        start_stdin_watcher(on_eof=notify_eof)
    base_branch = await asyncio.to_thread(current_branch)
    todo, done = load_todo()
    await asyncio.to_thread(save_todo_safe, todo, done)
    seen = {task_key(task) for task in todo} | {task_key(task) for task in done}

    ticker = asyncio.create_task(_status_ticker()) if _stdout_is_tty() else None
    try:
        while True:
            if stop_requested():
                mark_stopping()
            while not stopping:
                async with state_lock:
                    if not todo or len(running) >= max_parallel:
                        break
                    task = todo.popleft()
                    log(f"task: {task}")
                    await asyncio.to_thread(check_base_branch, base_branch)
                color = color_index
                color_index += 1
                worker = asyncio.create_task(
                    _run_job(task, base_branch, todo, seen, done, state_lock, color)
                )
                running[worker] = task
            if not running:
                if stopping:
                    return
                if stop_requested():
                    mark_stopping()
                    return
                log("idle: looking for tasks")
                with task_output("idle", 0):
                    while True:
                        try:
                            found = await idle_tasks()
                            break
                        except (TaskFailure, ConnectionError) as error:
                            if is_connection_error(error):
                                note_network_error()
                                request_stop(
                                    f"connection issue: {error}; exit requested; stopping"
                                )
                                mark_stopping()
                                return
                            log(f"idle task scan failed, retrying: {error}")
                            if stop_requested():
                                mark_stopping()
                                return
                if stop_requested():
                    mark_stopping()
                    return
                async with state_lock:
                    added = enqueue_tasks(found, todo, seen)
                    if added:
                        await asyncio.to_thread(save_todo_safe, todo, done)
                if not added:
                    log("no tasks remaining")
                    return
                for task in added:
                    log(f"queued: {task}")
                continue
            done_workers, _ = await asyncio.wait(
                tuple(running), return_when=asyncio.FIRST_COMPLETED
            )
            for worker in done_workers:
                task = running.pop(worker)
                outcome = worker.result()
                if outcome == "completed":
                    log(f"completed: {task}")
                    if stop_requested():
                        mark_stopping("exit requested; stopping after completed task")
                elif outcome == "rejected" and stop_requested():
                    mark_stopping("exit requested; stopping after rejection")
    finally:
        if _STOP_NOTIFY is mark_stopping:
            _STOP_NOTIFY = None
        if ticker is not None:
            ticker.cancel()
            with suppress(asyncio.CancelledError):
                await ticker
        if _stdout_is_tty():
            print_session_status()


def run_loop(watch_input=False, max_parallel=DEFAULT_JOBS):
    asyncio.run(run_loop_async(watch_input, max_parallel))
