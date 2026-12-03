#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Collect the context for an automatic repair attempt on a failed nightly run."""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

spec = importlib.util.spec_from_file_location(
    "daily_benchmark_report", Path(__file__).with_name("daily-benchmark-report.py")
)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

MAX_COMMITS = 50
MAX_FILES = 200
# The log tail of a failed image build is mostly fallout, so the context also carries the first error with surroundings.
LOG_PREFIX = re.compile(r"^[^\t]*\t[^\t]*\t\S+Z ")
BUILDKIT_FAILURE = re.compile(r"^(#\d+) ERROR: ")
DIAGNOSTIC = re.compile(r"(?:^|[\s:])(?:fatal )?error:|^(?:#\d+ [\d.]+ )?(?:ERROR|Error):? |Traceback ")
SHELL_ECHO = "\x1b[36;1m"
LINES_BEFORE_ERROR = 30
LINES_AFTER_ERROR = 120


class RepairRefused(Exception):
    pass


def nightly_named(name):
    workflow = f"nightly-{name}.yml"
    nightly = next((nightly for nightly in report.NIGHTLIES if nightly["workflow"] == workflow), None)
    if not nightly:
        raise RepairRefused(f"Unknown nightly {name!r}.")
    return nightly


def branch_name(name, run):
    # nightly-repair-test.yml and the push-repair-branch safe output accept only this form.
    return f"auto-repair/{name}-run-{run['id']}"


def branch_taken(repo, branch):
    try:
        report.gh("api", f"repos/{repo}/branches/{quote(branch, safe='')}", "--silent")
        return True
    except subprocess.CalledProcessError:
        return False


def first_error_excerpt(log):
    lines = [LOG_PREFIX.sub("", line) for line in log.splitlines() if SHELL_ECHO not in line]
    step = next((match.group(1) for line in lines if (match := BUILDKIT_FAILURE.match(line))), None)
    if step:
        lines = [line for line in lines if line.startswith(f"{step} ")]
    first = next((index for index, line in enumerate(lines) if DIAGNOSTIC.search(line)), None)
    if first is None:
        return ""
    return "\n".join(lines[max(0, first - LINES_BEFORE_ERROR) : first + LINES_AFTER_ERROR])


def repository_changes(repo, base, head):
    if not base or base == head:
        return {"commits": [], "files": [], "note": "The failing run used the same commit as the last success."}
    compare = report.api(f"repos/{repo}/compare/{base}...{head}")
    return {
        "commits": [
            {"sha": commit["sha"][:12], "message": commit["commit"]["message"].splitlines()[0]}
            for commit in compare["commits"][-MAX_COMMITS:]
        ],
        "files": [changed["filename"] for changed in compare.get("files", [])[:MAX_FILES]],
        "note": f"{compare['total_commits']} commit(s) between the last success and the failing run.",
    }


def target_run(repo, nightly, run_id):
    if run_id:
        if not run_id.isdigit():
            raise RepairRefused(f"RUN_ID must be a workflow run ID, got {run_id!r}.")
        run = report.api(f"repos/{repo}/actions/runs/{run_id}")
        if report.nightly_for(run) is not nightly:
            raise RepairRefused(f"Run {run_id} ({run['html_url']}) is not a {nightly['name']} run.")
    else:
        if nightly["workflow"] not in report.workflow_files(repo):
            raise RepairRefused(f"{nightly['workflow']} does not exist yet.")
        default_branch = report.api(f"repos/{repo}")["default_branch"]
        endpoint = (
            f"repos/{repo}/actions/workflows/{nightly['workflow']}/runs"
            f"?per_page=1&status=completed&branch={quote(default_branch, safe='')}"
        )
        runs = report.api(endpoint)["workflow_runs"]
        if not runs:
            raise RepairRefused(f"{nightly['name']} has no completed run on {default_branch}.")
        run = runs[0]
    if run["status"] != "completed" or run["conclusion"] != "failure":
        raise RepairRefused(f"{nightly['name']} run {run['html_url']} is {run['status']}, {run['conclusion']}.")
    return run


def collect(repo, name, run_id="", gpu_check=""):
    nightly = nightly_named(name)
    run = target_run(repo, nightly, run_id)
    branch = branch_name(name, run)
    if branch_taken(repo, branch):
        raise RepairRefused(f"Run {run['id']} already has a repair attempt on {branch}; delete it to retry.")

    jobs = report.jobs_for(repo, run["id"])
    current, error = report.benchmarks_for(repo, run["id"])
    version = report.dependency_version(repo, jobs, nightly)
    previous = report.last_nightly_success(repo, nightly, run)
    failure = report.failure_entry(
        repo,
        run,
        jobs,
        "nightly",
        nightly["name"],
        nightly["framework"],
        current or report.Benchmarks(),
        {"dependency": {"label": nightly["version_label"], "version": version}, "last_success": previous},
    )
    if error:
        failure["benchmark_log_error"] = error
    log, _ = report.log_for(repo, run["id"], failed=True)
    failure["first_error_excerpt"] = first_error_excerpt(log)
    return {
        "failure": failure,
        "changes_since_last_success": repository_changes(repo, previous and previous["head_sha"], run["head_sha"]),
        "branch": branch,
        "gpu_check": gpu_check or "skipped",
        # Inputs for nightly-repair-test; without the dependency version a test would not reproduce the nightly.
        "test": {"git_branch": branch, "docker_build_args": f"{nightly['build_arg']}={version}"} if version else None,
    }


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    output = Path(os.environ.get("REPAIR_CONTEXT_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    try:
        context = collect(
            repo,
            os.environ["NIGHTLY"],
            os.environ.get("RUN_ID", "").strip(),
            os.environ.get("GPU_CHECK", ""),
        )
    except RepairRefused as refusal:
        print(f"::error::Repair not attempted: {refusal}", file=sys.stderr)
        sys.exit(1)
    (output / "repair-context.json").write_text(json.dumps(context, indent=2))
    print(f"Repair context for {context['failure']['url']} written; fix branch {context['branch']}.")


if __name__ == "__main__":
    main()
