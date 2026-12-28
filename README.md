# fmloop

An LLM-driven task loop for the Formal-Twitter repository. It reads tasks from
`todo.md`, works in isolated git worktrees, enforces Agda spec compliance and
TDD red tests, and fast-forwards accepted results back onto the current branch.

## Editing prompts

All model prompts live in [`prompts.md`](prompts.md). Each prompt is a plain
Markdown section (`## NAME`); placeholders like `{task}` are filled by the loop.
The file is embedded into the binary at build time, so rebuilding applies edits.
You can also try edits without rebuilding by pointing at a copy:

```sh
fmloop --prompts path/to/prompts.md
```

## Requirements (host tools)

The following tools are deliberately taken from `PATH`; they are not wrapped by
Nix:

- `git` (worktrees, branches, merging)
- `cargo` (fmt, clippy, doc, test; the target repo must be a Cargo project under
  `Cargo.toml` or `backend/Cargo.toml`)
- `agda` (typechecking changed non-spec `.agda` files)
- `maki` and/or `claude` (model backend; chosen per stage via model flags)
- `maki` auth via `openrouter.json` in maki's state dir or `OPENROUTER_API_KEY`

Run `fmloop` from inside the target git checkout. The repo root is resolved with
`git rev-parse --show-toplevel`.

## Usage

```sh
fmloop [OPTIONS]
```

Common options:

```
--model MODEL             base model (provider/model, or claude/*)
--plan-model MODEL        model for planning stages
--impl-model MODEL        model for implementation stages
--review-model MODEL      model for review and triage stages
--thinking LEVEL          off|adaptive|minimal|low|medium|high|xhigh|max or token budget
--plan-thinking LEVEL     per-stage thinking override
--impl-thinking LEVEL     per-stage thinking override
--review-thinking LEVEL   per-stage thinking override
-j, --jobs N              max parallel tasks (default 3)
--no-tui                  disable the ratatui dashboard
--prompts PATH            use prompts from PATH
```

## Workflow

Each task in `todo.md` goes through:

1. **Triage** – the review model decides whether the task is pointless, fits,
   or should be split into smaller tasks.
2. **Explore** – a fresh worktree is created and the agent explores the repo;
   `cargo doc` runs in the background.
3. **Plan** – the planning model writes a plan, then the review model accepts
   or rejects it.
4. **Tests/proofs** – the executor writes red tests and matching Agda proofs.
   Mechanical gates require tests that compile and fail, forbid postulates,
   reject unsafe Agda pragmas, and check that proofs relate to the spec.
5. **Implementation** – the executor implements the task. Test and proof files
   are pinned after the tests stage and restored/rejected if touched.
   Reviewers run in a disposable copy, separate from the task worktree.
6. **Finalize** – checks spec files are untouched, formats, commits with model
   co-author trailers, rebases if needed, fast-forwards the base branch, and
   cleans up the worktree.

`todo.md` keeps pending tasks as `- [ ]`, completed as `- [x]`, and tasks needing
attention as `- [!]`. Tasks are retried a bounded number of times before being
marked blocked.

### Spec fixes are human-only

If an agent replies with `SPEC_FIX`, the loop stops, keeps the failing worktree
intact (no revert), writes `SPEC_FIX.md` with the task, stage, worktree path and
the agent's explanation, and exits with code `2`. Update the Agda spec by hand,
then rerun `fmloop`.

### Stopping

- Headless: Ctrl-D stops after the current task; Ctrl-C cancels immediately.
- TUI: Ctrl-D waits for the current task to finish (`exit requested; stopping after current task`).
- TUI: Ctrl-C or Ctrl-Q cancels immediately, killing running commands.

## Development

```sh
nix develop -c cargo test
nix build .
nix build .#checks.tests
```

Dependencies are resolved from `Cargo.lock` by Cargo/Nix like a normal Rust
project. The flake uses rust-overlay toolchain `1.99.0`.
