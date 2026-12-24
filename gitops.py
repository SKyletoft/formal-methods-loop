import subprocess

from config import ROOT
from display import command_line, log
from errors import TaskFailure


def run(cmd, cwd=ROOT, check=True, env=None, log_cmd=True):
    if log_cmd:
        log(command_line(cmd))
    result = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    for output in (result.stdout, result.stderr):
        if output:
            print(output, end="", flush=True)
            if not output.endswith("\n"):
                print(flush=True)
    if check and result.returncode != 0:
        raise TaskFailure(f"{' '.join(cmd)} failed in {cwd}:\n{result.stderr or result.stdout}")
    return result


def git(*args, cwd=ROOT, check=True):
    return run(["git", *args], cwd=cwd, check=check)