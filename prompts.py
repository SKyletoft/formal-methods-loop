# Prompt templates for the formal-methods loop, grouped by workflow stage.
# Templates use {named} placeholders filled via .format().

# Shared rule referenced by most prompts.
SPEC_RULE = (
    "The spec is the source of truth; read only spec/Twitter.agda and "
    "spec/Interface.agda under spec/, and never modify spec files."
)

# Exploration stage (run_task): one read-only pass per task, forked by later stages.
EXPLORE = (
    "Explore this repository in preparation for the following task:\n\n"
    "{task}\n\n"
    "Read the spec, the code, the tests, and the build configuration so you "
    "know where everything lives."
)

# Planning stage (plan_task).
PLAN = "Write a plan for how to implement the following task:\n{task}"
PLAN_REVISE = (
    "\n\nThe previous plan was rejected because it did not cover every "
    "question needed to implement the task. Write a revised plan.\n\n"
    "Previous plan:\n{previous}"
)
PLAN_ACCEPT_STATE = (
    "{plan}\n\nDoes this plan answer every question needed to implement "
    "the following task?\n\n{task}\n\nReply only with 'yes' or 'no'."
)
PLAN_RETRY_STATE = (
    "{previous}\n\nThis plan was rejected {attempts} times because it did "
    "not answer every question needed to implement the following task:\n\n"
    "{task}\n\nIs it worth giving it one more go? Reply only with 'yes' or 'no'."
)

# Triage stage (triage_task).
_SPLIT_RULE = (
    " Subtasks must be independent and context-free: each must be fully "
    "understandable and doable on its own, without relying on the original "
    "task or on any other subtask."
)
TRIAGE = (
    "Task: {task}\nFirst quickly check whether this is a pointless task that "
    "only asks to read anything and needs no code, test, or doc changes. "
    "If so, reply only 'pointless'. Otherwise, is this task reasonable in "
    "size? Reply only 'yes' or divide it into smaller subtasks, one per "
    "line, formatted as '- [ ] <title>'." + _SPLIT_RULE
)
TRIAGE_REVISE = (
    "\n\nYour previous response was not usable. Reply only with "
    "'pointless', 'yes', or '- [ ] <title>' lines."
    + _SPLIT_RULE + "\n\nPrevious response:\n{previous}"
)
TRIAGE_SPLIT = (
    "Task: {task}\nThis task has failed repeatedly and must be split into "
    "smaller tasks. Reply only with smaller subtasks, one per line, "
    "formatted as '- [ ] <title>'." + _SPLIT_RULE
)
TRIAGE_SPLIT_REVISE = (
    "\n\nYour previous response was not usable. Reply only with "
    "'- [ ] <title>' lines." + _SPLIT_RULE + "\n\nPrevious response:\n{previous}"
)

# Execute/review loop (execute_and_review).
PROOF_CHECK_FAILED = (
    "Proof check failed: every proof must prove something against the "
    "spec; definitions that mention nothing from the spec are only allowed "
    "as helpers used by such proofs. Fix or remove:\n{violations}"
)
STATIC_CHECK_FAILED = (
    "Static checks failed; fix these failures before replying done:\n"
    "{violations}"
)
REVIEW_RULE = (
    "You are only reviewing the outputs produced from the plan above; you "
    "are NOT executing or following the plan. Do not implement, edit, fix, "
    "or continue any work the plan describes. Read the existing worktree "
    "as-is and report your review only."
)
REVIEW_FEEDBACK = (
    "The reviewer rejected your previous attempt. Address this review "
    "feedback before replying done:\n{review}"
)
DECISION_REVISE = (
    "\n\nYour previous response was not clear: {previous}\nReply only with "
    "'{accept}' or '{reject}'."
)
REVIEW_STATE = (
    "Task:\n{task}\n\nPlan:\n{plan}\n\nReview:\n{review}\n\n{accept_question} "
    "Reply only with 'accept' or 'reject'."
)
ALREADY_IMPLEMENTED_REVIEW = (
    "\n\nThe executor reported that the functionality was already implemented, "
    "so the tests are expected to pass and the implementation stage will be "
    "skipped. Do not take that claim on trust: check the diff and reject if "
    "it is false or if any production code was changed. Only tests and proofs "
    "may have been added; reject if production code was modified or if tests "
    "or proofs were weakened to pass."
)
RETRY_STATE = (
    "Task:\n{task}\n\nPlan:\n{plan}\n\n"
    "The {label} was rejected {attempts} times. Latest feedback:\n{feedback}\n\n"
    "Is it worth giving it one more go? Reply only with 'yes' or 'no'."
)

# Idle task scan (idle_tasks).
IDLE_BENCHMARK = (
    "Run benchmarks/performance analysis in the repo using the Nix devShell. "
    "Do not modify files. Do not repeat tasks already in todo.md. Reply only "
    "with new pending tasks as '- [ ] <title>' lines for performance issues, "
    "or nothing."
)
IDLE_SPEC = (
    "Review {root_spec_twitter} and {root_spec_interface} against the repo "
    "and todo.md. Do not modify files. Ignore tasks already marked done. "
    "Reply only with new pending tasks as '- [ ] <title>' lines for "
    "unhandled spec changes or requirements; if there are no pending tasks, "
    "break the spec into an initial task list."
)

# Per-stage prompts for run_task.
TESTS_EXECUTE = (
    "Task: {task}\nPlan:\n{plan}\n\n"
    "Write basic unit tests and mostly QuickCheck property tests, plus "
    "matching Agda proofs in `backend/ImplProofs.agda`. Every property must "
    "have a proof there, and proofs and property tests must check the same "
    "thing; remove any proof unrelated to the spec: every proof must state "
    "something about the spec, and definitions that mention nothing from the "
    "spec are only allowed as helpers used by such proofs. Do not implement "
    "production code: stub any new production functions or types so the "
    "tests compile, but leave their behaviour unimplemented and the tests "
    "failing for the implementation stage. If the functionality is already "
    "implemented and the tests already pass, leave production code unchanged "
    "and start your reply with ALREADY_IMPLEMENTED. Use the Nix devShell for "
    "commands. {spec} If a required property cannot be proved, start your "
    "reply with SPEC_FIX and explain the problem and the spec fix needed. "
    "Reply done when complete."
)
TESTS_REVIEW = (
    "Task: {task}\nPlan:\n{plan}\n\n{review_rule}\n\n"
    "The tests have been mechanically accepted as the red phase of "
    "TDD. Focus on spec fidelity and alignment: reject if the tests "
    "and proofs do not align with the task goal or spec, if proofs and "
    "property tests do not check the same thing, if any proof is "
    "unrelated or useless, or if a required property is unproved. "
    "Do not modify files. {spec}"
)
TESTS_ACCEPT = "Should these tests and proofs be accepted?"
IMPL_EXECUTE = (
    "Task: {task}\nPlan:\n{plan}\n\n"
    "Implement this task in Rust following the spec and plan. "
    "Do not add any additional tests. "
    "Do not commit or merge. {spec} Reply done when complete, or "
    "start with SPEC_FIX if the spec makes it impossible."
)
IMPL_REVIEW = (
    "Task: {task}\nPlan:\n{plan}\n\n"
    "{review_rule}\n"
    "Review this diff for anything really stupid or ugly "
    "(performance issues, unidiomatic code...). "
    "Reject if it has changed the tests or proofs. "
    "Reject if it has diverged from the plan. Code snippets don't have to match."
    "Do not modify files."
)
IMPL_ACCEPT = "Should this implementation be accepted?"
