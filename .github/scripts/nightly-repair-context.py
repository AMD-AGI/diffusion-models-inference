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
# Without a RUN_ID, the newest completed run among the nightly's latest runs is repaired.
LATEST_RUNS = 20
# nightly-repair-test.yml starts no attempt beyond this; keep its MAX_ATTEMPTS equal.
MAX_ATTEMPTS = 3
# The name of nightly-repair-test.yml's build-and-benchmark job.
TEST_JOB = "Build and benchmark repair"
FAILED = ("failure", "timed_out", "action_required", "startup_failure")
# The log tail of a failed image build is mostly fallout, so the context also carries the first error with surroundings.
# `gh run view --log-failed` prefixes each line with the job and step; the job log API does not.
LOG_PREFIX = re.compile(r"^(?:[^\t]*\t[^\t]*\t)?\ufeff?\d{4}-\d{2}-\d{2}T\S+Z ")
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


def target_run(repo, nightly, run_id, default_branch, any_branch=False):
    if run_id:
        if not run_id.isdigit():
            raise RepairRefused(f"RUN_ID must be a workflow run ID, got {run_id!r}.")
        run = report.api(f"repos/{repo}/actions/runs/{run_id}")
        if report.nightly_for(run) is not nightly:
            raise RepairRefused(f"Run {run_id} ({run['html_url']}) is not a {nightly['name']} run.")
    else:
        if nightly["workflow"] not in report.workflow_files(repo):
            raise RepairRefused(f"{nightly['workflow']} does not exist yet.")
        endpoint = f"repos/{repo}/actions/workflows/{nightly['workflow']}/runs?per_page={LATEST_RUNS}"
        where = "on any branch"
        if not any_branch:
            endpoint += f"&branch={quote(default_branch, safe='')}"
            where = f"on {default_branch}"
        # The API's status filter can miss completed runs, so the newest completed run is picked here.
        runs = [run for run in report.api(endpoint)["workflow_runs"] if run["status"] == "completed"]
        if not runs:
            raise RepairRefused(f"{nightly['name']} has no completed run {where} among its latest {LATEST_RUNS}.")
        run = runs[0]
    if run["status"] != "completed" or run["conclusion"] != "failure":
        raise RepairRefused(f"{nightly['name']} run {run['html_url']} is {run['status']}, {run['conclusion']}.")
    return run


def attempt_number(value):
    value = value or "1"
    # The same form as the push-repair-branch and nightly-repair-test.yml checks.
    if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > MAX_ATTEMPTS:
        raise RepairRefused(f"ATTEMPT must be 1 to {MAX_ATTEMPTS}, got {value!r}.")
    return int(value)


def job_log(repo, job):
    try:
        return report.gh("api", f"repos/{repo}/actions/jobs/{job['id']}/logs", "--allow-escape-sequences")
    except subprocess.CalledProcessError:
        return ""


def previous_test(repo, name, run_id):
    if not re.fullmatch(r"[0-9]+", run_id):
        raise RepairRefused(f"PREVIOUS_RUN must be a workflow run ID, got {run_id!r}.")
    run = report.api(f"repos/{repo}/actions/runs/{run_id}")
    workflow = f".github/workflows/nightly-{name}-auto-repair.lock.yml"
    if run["path"] != workflow:
        raise RepairRefused(f"Run {run_id} ({run['html_url']}) is not a {workflow} run.")
    failed = [
        job
        for job in report.jobs_for(repo, run["id"])
        if f" / {TEST_JOB} / " in job["name"] and job["conclusion"] in FAILED
    ]
    if not failed:
        raise RepairRefused(f"Run {run['html_url']} has no failed repair test.")
    # Only the test's own logs: the run's other jobs can fail too, for example its report.
    log = "\n".join(job_log(repo, job) for job in failed)
    return {
        "url": run["html_url"],
        "jobs": [
            {
                "name": job["name"],
                "conclusion": job["conclusion"],
                "steps": [step["name"] for step in job.get("steps", []) if step["conclusion"] == "failure"],
            }
            for job in failed
        ],
        "first_error_excerpt": first_error_excerpt(log),
        "log_excerpt": log[-report.LOG_EXCERPT_CHARS :],
    }


def repair_issue(repo, branch):
    # push-repair-branch ends every repair issue with this branch link.
    needle = f"Branch [`{branch}`]("
    issues = report.api(f"repos/{repo}/issues?labels=auto-repair&state=all&per_page=100")
    for issue in issues:
        if (
            "pull_request" not in issue
            and issue["title"].startswith("[auto-repair] ")
            and needle in (issue["body"] or "")
        ):
            return {"number": issue["number"], "url": issue["html_url"]}
    return None


def collect(repo, name, run_id="", gpu_check="", attempt="", previous_run="", any_branch=False, workflow_sha=""):
    nightly = nightly_named(name)
    attempt = attempt_number(attempt)
    if attempt > 1 and not run_id:
        raise RepairRefused(f"Attempt {attempt} needs the RUN_ID of the nightly run it repairs.")
    default_branch = report.api(f"repos/{repo}")["default_branch"]
    run = target_run(repo, nightly, run_id, default_branch, any_branch)
    branch = branch_name(name, run)
    taken = branch_taken(repo, branch)
    if attempt == 1 and taken:
        raise RepairRefused(f"Run {run['id']} already has a repair attempt on {branch}; delete it to retry.")
    if attempt > 1 and not taken:
        raise RepairRefused(f"Attempt {attempt} continues {branch}, which does not exist.")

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
    base_commit = None
    if attempt == 1:
        # GitHub refused to let the workflow token push a branch started from an older commit of another branch,
        # treating its .github/workflows/ differences from that branch as workflow changes. So a run from any branch
        # is repaired on the default branch's tip; push-repair-branch uses the same commit: this workflow's, or the
        # default branch's tip at that time.
        base_commit = (
            report.api(f"repos/{repo}/branches/{quote(default_branch, safe='')}")["commit"]["sha"]
            if any_branch
            else workflow_sha or None
        )
    log, _ = report.log_for(repo, run["id"], failed=True)
    failure["first_error_excerpt"] = first_error_excerpt(log)
    return {
        "failure": failure,
        "changes_since_last_success": repository_changes(repo, previous and previous["head_sha"], run["head_sha"]),
        "branch": branch,
        "base_commit": base_commit,
        "attempt": attempt,
        "max_attempts": MAX_ATTEMPTS,
        "previous_test": previous_test(repo, name, previous_run) if attempt > 1 else None,
        "repair_issue": repair_issue(repo, branch) if attempt > 1 else None,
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
            os.environ.get("ATTEMPT", ""),
            os.environ.get("PREVIOUS_RUN", "").strip(),
            os.environ.get("ANY_BRANCH") == "true",
            os.environ.get("GITHUB_SHA", ""),
        )
    except RepairRefused as refusal:
        print(f"::error::Repair not attempted: {refusal}", file=sys.stderr)
        sys.exit(1)
    (output / "repair-context.json").write_text(json.dumps(context, indent=2))
    print(
        f"Repair context for {context['failure']['url']} written; "
        f"attempt {context['attempt']} of {MAX_ATTEMPTS} on {context['branch']}."
    )


if __name__ == "__main__":
    main()
