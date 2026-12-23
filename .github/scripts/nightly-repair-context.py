#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Collect the context for an automatic repair attempt on a failed nightly run.

With --select, only choose and check the run to repair, as the select_run job does before the agent's job.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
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
# Auto-repair issues closed this recently are still offered to the agent as possible duplicates.
ISSUE_LOOKBACK_DAYS = 60
# A nightly that failed transiently is re-run once: only its first attempt can be re-run.
MAX_RUN_ATTEMPTS = 2
# GitHub re-runs a run up to 30 days after it started; a day is left for the queue.
RERUN_DAYS = 29
# The name of nightly-repair-test.yml's build-and-benchmark job.
TEST_JOB = "Build and benchmark repair"
FAILED = ("failure", "timed_out", "action_required", "startup_failure")
# xdit-hardware-compat.yml builds xDiT's changes only after their review passed or a person approved them.
UPSTREAM_APPROVAL_JOB = "Approve xDiT changes"
# The log tail of a failed image build is mostly fallout, so the context also carries the first error with surroundings.
# `gh run view --log-failed` prefixes each line with the job and step; the job log API does not.
LOG_PREFIX = re.compile(r"^(?:[^\t]*\t[^\t]*\t)?\ufeff?\d{4}-\d{2}-\d{2}T\S+Z ")
BUILDKIT_FAILURE = re.compile(r"^(#\d+) ERROR: ")
# .ci/run.py logs a failed benchmark experiment as "<date> <time> - ERROR: ...".
DIAGNOSTIC = re.compile(r"(?:^|[\s:])(?:fatal )?error:|^(?:#\d+ [\d.]+ )?(?:ERROR|Error):? | - ERROR: |Traceback ")
SHELL_ECHO = "\x1b[36;1m"
LINES_BEFORE_ERROR = 30
LINES_AFTER_ERROR = 120
# .ci/run.py names each model before running its experiments, in every container of a sweep split by brr.
MODEL_LINE = re.compile(r" - INFO: Running experiments for model: (\S+)")
HF_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")


class RepairRefused(Exception):
    """The repair request is invalid, so the auto-repair run fails."""


class NothingToRepair(RepairRefused):
    """No failed run needs a repair, so the auto-repair run ends without its agent."""


class Selection(NamedTuple):
    nightly: dict
    attempt: int
    default_branch: str
    run: dict
    branch: str


def nightly_named(name):
    nightly = next((nightly for nightly in report.NIGHTLIES if nightly["id"] == name), None)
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
    if not base:
        return {"commits": [], "files": [], "note": "No earlier successful nightly run to compare with."}
    if base == head:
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
            raise RepairRefused(f"Run {run_id} ({run['html_url']}) is not a run of {nightly['workflow']}.")
        # A workflow_run trigger sees every failed run of the workflow, and only some of them are nightlies.
        if not report.is_nightly_run(repo, nightly, report.jobs_for(repo, run["id"])):
            raise NothingToRepair(f"Run {run['html_url']} of {nightly['workflow']} is not a {nightly['name']} run.")
    else:
        if nightly["workflow"] not in report.workflow_files(repo):
            raise NothingToRepair(f"{nightly['workflow']} does not exist yet.")
        endpoint = f"repos/{repo}/actions/workflows/{nightly['workflow']}/runs?per_page={LATEST_RUNS}"
        where = "on any branch"
        if not any_branch:
            endpoint += f"&branch={quote(default_branch, safe='')}"
            where = f"on {default_branch}"
        # The API's status filter can miss completed runs, so the newest completed run is picked here.
        runs = (run for run in report.api(endpoint)["workflow_runs"] if run["status"] == "completed")
        run = next(
            (run for run in runs if report.is_nightly_run(repo, nightly, report.jobs_for(repo, run["id"]))), None
        )
        if not run:
            raise NothingToRepair(
                f"{nightly['name']} has no completed run {where} among the latest {LATEST_RUNS} "
                f"{nightly['workflow']} runs."
            )
    if run["status"] != "completed":
        raise NothingToRepair(
            f"{nightly['name']} run {run['html_url']} is still {run['status']}; only a failed run is repaired."
        )
    if run["conclusion"] != "failure":
        raise NothingToRepair(
            f"{nightly['name']} run {run['html_url']} concluded {run['conclusion']}; only a failed run is repaired."
        )
    jobs = report.jobs_for(repo, run["id"])
    failed = [job for job in jobs if job["conclusion"] in (*FAILED, "cancelled")]
    if failed and all(report.is_trivy_review(job) for job in failed):
        raise NothingToRepair(
            f"Only the Trivy review failed in {nightly['name']} run {run['html_url']}; that is the review's "
            "failure, not the nightly's, so nothing is repaired."
        )
    approval = next((job for job in jobs if job["name"] == UPSTREAM_APPROVAL_JOB), None)
    if approval and approval["conclusion"] in (*FAILED, "cancelled"):
        raise NothingToRepair(
            f"{nightly['name']} run {run['html_url']} did not build: its review of xDiT's changes did not pass and "
            "they were not approved. A person decides about those changes; nothing is repaired."
        )
    return run


def rerun_problem(run, now=None):
    """Why the agent may not have this failed nightly run re-run, or None if it may."""
    attempt = run.get("run_attempt") or 1
    if attempt >= MAX_RUN_ATTEMPTS:
        return f"Run {run['id']} is on attempt {attempt}; it was re-run already."
    started = report.timestamp(run.get("run_started_at") or run["created_at"])
    if (now or datetime.now(timezone.utc)) - started > timedelta(days=RERUN_DAYS):
        return f"Run {run['id']} started more than {RERUN_DAYS} days ago; GitHub re-runs only newer runs."
    return None


def attempt_number(value):
    value = value or "1"
    # The same form as the push-repair-branch and nightly-repair-test.yml checks.
    if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > MAX_ATTEMPTS:
        raise RepairRefused(f"ATTEMPT must be 1 to {MAX_ATTEMPTS}, got {value!r}.")
    return int(value)


def failed_test_jobs(repo, name, run_id):
    if not re.fullmatch(r"[0-9]+", run_id):
        raise RepairRefused(f"PREVIOUS_RUN must be a workflow run ID, got {run_id!r}.")
    run = report.api(f"repos/{repo}/actions/runs/{run_id}")
    workflow = f".github/workflows/nightly-{name}-auto-repair.lock.yml"
    if run["path"] != workflow:
        raise RepairRefused(f"Run {run_id} ({run['html_url']}) is not a {workflow} run.")
    failed = [
        job
        for job in report.jobs_for(repo, run["id"])
        if f" / {TEST_JOB} / " in job["name"] and job["conclusion"] in FAILED and not report.is_trivy_review(job)
    ]
    if not failed:
        raise RepairRefused(f"Run {run['html_url']} has no failed repair test.")
    return run, failed


def previous_test(repo, name, run_id, logs_dir):
    run, failed = failed_test_jobs(repo, name, run_id)
    # Only the test's own logs: the run's other jobs can fail too, for example its report.
    log = "\n".join(report.job_log(repo, job["id"]) for job in failed)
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
        "benchmark_logs": report.experiment_logs(repo, run, failed_experiments(repo, failed), logs_dir),
        "failed_models": sorted(failed_models(repo, failed)),
    }


def repair_issue(repo, branch):
    # push-repair-branch ends every repair issue with this branch link.
    needle = f"Branch [`{branch}`]("
    issues = report.api_pages(f"repos/{repo}/issues?labels=auto-repair&state=all&per_page=100")
    for issue in (issue for page in issues for issue in page):
        if (
            "pull_request" not in issue
            and issue["title"].startswith("[auto-repair] ")
            and needle in (issue["body"] or "")
        ):
            return {"number": issue["number"], "url": issue["html_url"]}
    return None


def tracked_issues(repo, now=None, label="auto-repair"):
    """This repository's open issues with the label and those closed in the last ISSUE_LOOKBACK_DAYS, newest first.

    The agent checks them for the same failure before opening another issue; None if they could not be listed.
    """
    since = (now or datetime.now(timezone.utc)) - timedelta(days=ISSUE_LOOKBACK_DAYS)
    try:
        pages = report.api_pages(
            f"repos/{repo}/issues?labels={quote(label)}&state=all&sort=created&direction=desc&per_page=100"
        )
    except subprocess.CalledProcessError:
        return None
    return [
        {
            "number": issue["number"],
            "title": issue["title"],
            "state": issue["state"],
            "url": issue["html_url"],
            "created_at": issue["created_at"],
            "closed_at": issue["closed_at"],
        }
        for page in pages
        for issue in page
        if "pull_request" not in issue
        and (issue["state"] == "open" or report.timestamp(issue["closed_at"] or issue["created_at"]) >= since)
    ]


def failed_experiments(repo, jobs):
    # The (arch, experiment) pairs that failed in these benchmark jobs, as parse_benchmarks finds them in a run log.
    failed = set()
    for job in jobs:
        if arch := report.ARCH.search(job["name"]):
            for line in report.job_log(repo, job["id"]).splitlines():
                if match := report.FAILED.search(line):
                    failed.add((arch.group(1), match.group(1)))
    return failed


def failed_models(repo, jobs):
    # The models of the experiments that failed in these benchmark jobs. A sweep without brr repeats its failures
    # at the end, after other models, so an experiment keeps the model named before its first failure.
    models = {}
    for job in jobs:
        if not report.ARCH.search(job["name"]):
            continue
        model = None
        for line in report.job_log(repo, job["id"]).splitlines():
            if match := MODEL_LINE.search(line):
                model = match.group(1)
            elif (match := report.FAILED.search(line)) and model and HF_REPO.fullmatch(model):
                models.setdefault(match.group(1), model)
    return set(models.values())


def cached_models(host_path, listing="", error=""):
    # A pre-step lists the runner's HuggingFace cache from a container that mounts it
    # read-only at /hf_cache, as GPU jobs do, and exports the cache only if that works.
    if error:
        return {"path": None, "models": [], "error": error}
    if not host_path:
        return None
    models = sorted(
        name.removeprefix("models--").replace("--", "/") for name in listing.split() if name.startswith("models--")
    )
    return {"path": "/hf_cache", "models": models}


def select(repo, name, run_id="", attempt="", previous_run="", any_branch=False):
    """The run to repair, after the checks that need no logs."""
    nightly = nightly_named(name)
    attempt = attempt_number(attempt)
    if attempt > 1 and not run_id:
        raise RepairRefused(f"Attempt {attempt} needs the RUN_ID of the nightly run it repairs.")
    default_branch = report.api(f"repos/{repo}")["default_branch"]
    run = target_run(repo, nightly, run_id, default_branch, any_branch)
    branch = branch_name(name, run)
    taken = branch_taken(repo, branch)
    if attempt == 1 and taken:
        raise NothingToRepair(f"Run {run['html_url']} already has a repair attempt on {branch}; delete it to retry.")
    if attempt > 1 and not taken:
        raise RepairRefused(f"Attempt {attempt} continues {branch}, which does not exist.")
    if attempt > 1:
        failed_test_jobs(repo, name, previous_run)
    return Selection(nightly, attempt, default_branch, run, branch)


def collect(
    repo, name, run_id="", gpu_check="", attempt="", previous_run="", any_branch=False, workflow_sha="", logs_dir=None
):
    nightly, attempt, default_branch, run, branch = select(repo, name, run_id, attempt, previous_run, any_branch)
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
    failed = current.failed if current else set()
    failure["benchmark_logs"] = report.experiment_logs(repo, run, failed, logs_dir)
    # The same run's other experiments, mostly passed ones, to compare a failed experiment's logs with.
    failure["other_benchmark_logs"] = (
        report.experiment_logs(repo, run, current.keys() - failed, logs_dir) if failed else None
    )
    failure["failed_models"] = sorted(failed_models(repo, [job for job in jobs if job["conclusion"] in FAILED]))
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
    failure["run_id"] = run["id"]
    failure["run_attempt"] = run.get("run_attempt") or 1
    # Re-running is for the nightly's own failure; a later repair attempt re-runs its repair test instead.
    problem = rerun_problem(run) if attempt == 1 else "Only the first repair attempt re-runs the nightly."
    failure["rerun"] = {"allowed": problem is None, "reason": problem}
    last_test = previous_test(repo, name, previous_run, logs_dir) if attempt > 1 else None
    hf_cache = cached_models(
        os.environ.get("HF_CACHE_HOST_PATH"),
        os.environ.get("HF_CACHE_LISTING", ""),
        os.environ.get("HF_CACHE_ERROR", ""),
    )
    # gpu-download fetches only these: the failed experiments' models that GPU jobs do not have.
    downloadable = set(failure["failed_models"]).union(last_test["failed_models"] if last_test else ())
    downloadable -= set(hf_cache["models"] if hf_cache else ())
    return {
        "failure": failure,
        "changes_since_last_success": repository_changes(repo, previous and previous["head_sha"], run["head_sha"]),
        "branch": branch,
        "base_commit": base_commit,
        "attempt": attempt,
        "max_attempts": MAX_ATTEMPTS,
        "previous_test": last_test,
        "repair_issue": repair_issue(repo, branch) if attempt > 1 else None,
        "tracked_issues": tracked_issues(repo),
        "gpu_check": gpu_check or "skipped",
        # The image the failed run benchmarked, when known; GPU jobs can run it.
        "benchmark_image": report.benchmark_image(repo, jobs, nightly),
        "hf_cache": hf_cache,
        "downloadable_models": sorted(downloadable),
        # Inputs for nightly-repair-test; without the dependency version a test would not reproduce the nightly.
        "test": {"git_branch": branch, "docker_build_args": f"{nightly['build_arg']}={version}"} if version else None,
    }


def refusal_summary(name, refusal, selecting):
    label = next((nightly["name"] for nightly in report.NIGHTLIES if nightly["id"] == name), name)
    if not isinstance(refusal, NothingToRepair):
        outcome, result = "not started", "The request was refused, so the agent did not start. Check the run's inputs."
    elif selecting:
        outcome, result = "nothing to repair", "The agent did not start; nothing went wrong."
    else:
        outcome, result = (
            "not started",
            "The run to repair changed after select_run chose it, so the agent did not start.",
        )
    return f"## Auto-repair: {label} — {outcome}\n\n- **Why:** {refusal}\n- **Result:** {result}\n"


def select_main(repo, name):
    """select_run's step: choose the run before the agent's job, which is skipped when nothing needs a repair."""
    try:
        selection = select(
            repo,
            name,
            os.environ.get("RUN_ID", "").strip(),
            os.environ.get("ATTEMPT", ""),
            os.environ.get("PREVIOUS_RUN", "").strip(),
            os.environ.get("ANY_BRANCH") == "true",
        )
    except RepairRefused as refusal:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(refusal_summary(name, refusal, selecting=True))
        if not isinstance(refusal, NothingToRepair):
            print(f"::error::Repair not attempted: {refusal}", file=sys.stderr)
            sys.exit(1)
        print(f"::notice::Nothing to repair: {refusal}")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write("repair=false\n")
        return
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"repair=true\nrun_id={selection.run['id']}\n")
    print(
        f"Repairing {selection.run['html_url']}: attempt {selection.attempt} of {MAX_ATTEMPTS} on {selection.branch}."
    )


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    name = os.environ["NIGHTLY"]
    if sys.argv[1:] == ["--select"]:
        select_main(repo, name)
        return
    output = Path(os.environ.get("REPAIR_CONTEXT_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    # The runner can keep /tmp between jobs, so an earlier run's logs are removed.
    logs_dir = output / "benchmark-logs"
    if logs_dir.is_symlink() or logs_dir.is_file():
        logs_dir.unlink()
    elif logs_dir.exists():
        shutil.rmtree(logs_dir)
    try:
        context = collect(
            repo,
            name,
            os.environ.get("RUN_ID", "").strip(),
            os.environ.get("GPU_CHECK", ""),
            os.environ.get("ATTEMPT", ""),
            os.environ.get("PREVIOUS_RUN", "").strip(),
            os.environ.get("ANY_BRANCH") == "true",
            os.environ.get("GITHUB_SHA", ""),
            logs_dir,
        )
    except RepairRefused as refusal:
        # The agent does not run, so the run summary is this; the "Publish run summary" post-step publishes it.
        (output / "run-summary.md").write_text(refusal_summary(name, refusal, selecting=False))
        print(f"::error::Repair not attempted: {refusal}", file=sys.stderr)
        sys.exit(1)
    (output / "repair-context.json").write_text(json.dumps(context, indent=2))
    # The agent can edit its context file, so gpu-download reads its allowlist from the job's environment.
    if env_file := os.environ.get("GITHUB_ENV"):
        with open(env_file, "a") as env:
            env.write(f"DOWNLOADABLE_MODELS={' '.join(context['downloadable_models'])}\n")
    print(
        f"Repair context for {context['failure']['url']} written; "
        f"attempt {context['attempt']} of {MAX_ATTEMPTS} on {context['branch']}."
    )


if __name__ == "__main__":
    main()
