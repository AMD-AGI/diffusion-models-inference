#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Re-run the failed jobs of a nightly run that the auto-repair agent found failed transiently.

The rerun-nightly safe-output job runs this with the agent's run ID. It re-runs only a failed
run of the auto-repair's nightly, as the collector selects them, that was not re-run before.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "nightly_repair_context", Path(__file__).with_name("nightly-repair-context.py")
)
context = importlib.util.module_from_spec(spec)
spec.loader.exec_module(context)
report = context.report


def rerun(repo, name, run_id):
    nightly = context.nightly_named(name)
    default_branch = report.api(f"repos/{repo}")["default_branch"]
    run = context.target_run(repo, nightly, run_id, default_branch)
    if problem := context.rerun_problem(run):
        raise context.RepairRefused(problem)
    report.gh("api", "--method", "POST", f"repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs")
    return run


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        run = rerun(repo, os.environ["NIGHTLY"], os.environ["RERUN_ID"].strip())
    except context.RepairRefused as refusal:
        print(f"::error::Not re-run: {refusal}", file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as error:
        print(f"::error::GitHub refused to re-run the run (gh exited {error.returncode}).", file=sys.stderr)
        sys.exit(1)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as file:
            file.write(f"url={run['html_url']}\n")
    print(f"Re-running the failed jobs of {run['html_url']}, attempt {(run.get('run_attempt') or 1) + 1}.")


if __name__ == "__main__":
    main()
