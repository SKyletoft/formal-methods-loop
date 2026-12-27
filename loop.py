#!/usr/bin/env python3
import argparse
import sys

import maki
import workflow
from config import DEFAULT_JOBS, THINKING_LEVELS
from display import fail


def thinking_level(value):
    if value in THINKING_LEVELS or (value.isdigit() and int(value) > 0):
        return value
    raise argparse.ArgumentTypeError(
        "expected one of " + ", ".join(THINKING_LEVELS) + " or a positive token budget"
    )


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer")
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Run the formal-methods task loop with maki.")
    parser.add_argument(
        "--model",
        help=(
            "model spec passed to maki as provider/model-id, or claude/* to use "
            "Claude Code (claude -p) (defaults to maki's last model)"
        ),
    )
    parser.add_argument(
        "--plan-model",
        metavar="MODEL",
        help="model spec for planning stages (overrides --model)",
    )
    parser.add_argument(
        "--impl-model",
        metavar="MODEL",
        help="model spec for implementation stages (overrides --model)",
    )
    parser.add_argument(
        "--review-model",
        metavar="MODEL",
        help="model spec for review and triage stages (overrides --model)",
    )
    parser.add_argument(
        "--thinking",
        type=thinking_level,
        metavar="LEVEL",
        help="thinking level for maki: " + ", ".join(THINKING_LEVELS) + ", or a token budget",
    )
    parser.add_argument(
        "--plan-thinking",
        type=thinking_level,
        metavar="LEVEL",
        help="thinking level for planning stages (overrides --thinking)",
    )
    parser.add_argument(
        "--impl-thinking",
        type=thinking_level,
        metavar="LEVEL",
        help="thinking level for implementation stages (overrides --thinking)",
    )
    parser.add_argument(
        "--review-thinking",
        type=thinking_level,
        metavar="LEVEL",
        help="thinking level for review and triage stages (overrides --thinking)",
    )
    parser.add_argument(
        "-j", "--jobs", "--parallel",
        dest="jobs",
        type=positive_int,
        default=DEFAULT_JOBS,
        metavar="N",
        help=f"maximum number of tasks to run in parallel (default: {DEFAULT_JOBS})",
    )
    parser.add_argument(
        "--no-tui",
        action="store_true",
        help=(
            "run without the interactive TUI (also used automatically when "
            "stdin or stdout is not a terminal)"
        ),
    )
    return parser.parse_args(argv)


def use_tui(no_tui=False):
    if no_tui:
        return False
    try:
        return sys.stdout.isatty() and sys.stdin.isatty()
    except (AttributeError, OSError, ValueError):
        return False


def main(options=None):
    if options is None:
        options = parse_args()
    max_parallel = getattr(options, "jobs", DEFAULT_JOBS)
    try:
        with maki.Maki(
            options.model,
            options.thinking,
            plan_model=getattr(options, "plan_model", None),
            impl_model=getattr(options, "impl_model", None),
            review_model=getattr(options, "review_model", None),
            plan_thinking=getattr(options, "plan_thinking", None),
            impl_thinking=getattr(options, "impl_thinking", None),
            review_thinking=getattr(options, "review_thinking", None),
        ) as runtime:
            maki.MAKI = runtime
            if use_tui(getattr(options, "no_tui", False)):
                import tui

                tui.run(max_parallel=max_parallel)
            else:
                workflow.run_loop(watch_input=True, max_parallel=max_parallel)
    except OSError as error:
        fail(f"could not initialize or run the loop: {error}")


if __name__ == "__main__":
    main(parse_args())