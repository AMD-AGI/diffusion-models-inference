#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Collect the context for the agentic triage of a failed CI run.

Without arguments, writes the context of RUN_ID for the agent. With --select, only checks that
RUN_ID is a failed run that CI triage handles, as the select_run job does before the agent's job.
With --rerun, re-runs the failed jobs of RUN_ID, which must be the run this triage is about, after
the same checks and only once.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

spec = importlib.util.spec_from_file_location(
    "nightly_repair_context", Path(__file__).with_name("nightly-repair-context.py")
)
context = importlib.util.module_from_spec(spec)
spec.loader.exec_module(context)
report = context.report

# Keep in sync with the workflow_run trigger in ci-failure-triage.md, which names the workflows.
WATCHED = {
    "benchmark-itt.yml",
    "build-and-benchmark.yml",
    "build-core-image.yml",
    "build-nv-image.yml",
    "cleanup-build-cache.yml",
    "miopen-contracts.yml",
    "remote-benchmark.yml",
    "xdit-poller.yml",
    "auto-repair-housekeeping.lock.yml",
    "daily-benchmark-report.lock.yml",
    "nightly-rocm-auto-repair.lock.yml",
    "nightly-xdit-auto-repair.lock.yml",
    "release-candidates.lock.yml",
}
# The nightly auto-repair workflows handle these.
REPAIRED = {nightly["workflow"] for nightly in report.NIGHTLIES}
# A Release Candidates run that builds a candidate starts the run that validates it, which reports
# a failed build on the candidate's issue. The prefix is release-candidates.py's CANDIDATE_TEST_JOB.
RELEASE_CANDIDATES = "release-candidates.lock.yml"
CANDIDATE_TEST_JOBS = "call-release-candidate-test / "
SELF = "ci-failure-triage.lock.yml"
LABEL = "ci-triage"
HISTORY_RUNS = 10


def workflow_file(run):
    return Path(run.get("path") or "").name


def is_agentic(run):
    return workflow_file(run).endswith(".lock.yml")


def target_run(repo, run_id):
    if not run_id.isdigit():
        raise context.RepairRefused(f"RUN_ID must be a workflow run ID, got {run_id!r}.")
    try:
        run = report.api(f"repos/{repo}/actions/runs/{run_id}")
    except subprocess.CalledProcessError:
        raise context.RepairRefused(f"Run {run_id} does not exist in {repo}.") from None
    name = workflow_file(run)
    if name == SELF:
        raise context.NothingToRepair(f"Run {run['html_url']} is CI triage itself, which does not triage itself.")
    if name in REPAIRED:
        raise context.NothingToRepair(
            f"Run {run['html_url']} of {name} is left to the nightly auto-repair workflows and is not triaged."
        )
    if name not in WATCHED:
        raise context.RepairRefused(f"Run {run['html_url']} of {name} is not of a workflow that CI triage handles.")
    if run["status"] != "completed":
        raise context.NothingToRepair(f"Run {run['html_url']} is still {run['status']}; only a failed run is triaged.")
    if run["conclusion"] != "failure":
        raise context.NothingToRepair(
            f"Run {run['html_url']} concluded {run['conclusion']}; only a failed run is triaged."
        )
    failed = [
        job for job in report.jobs_for(repo, run["id"]) if job["conclusion"] in ("failure", "timed_out", "cancelled")
    ]
    if failed and all(report.is_trivy_review(job) for job in failed):
        raise context.NothingToRepair(
            f"Only the Trivy review failed in run {run['html_url']}; that is the review's failure, not the build's."
        )
    if name == RELEASE_CANDIDATES:
        failed = [job["name"] for job in failed]
        if failed and all(job.startswith(CANDIDATE_TEST_JOBS) for job in failed):
            raise context.NothingToRepair(
                f"Only the release candidate's build and benchmarks failed in run {run['html_url']}; "
                "the run validating the candidate reports that on its issue."
            )
    return run


def rerun_problem(run):
    """Why the agent may not have this run re-run, or None if it may."""
    if is_agentic(run):
        return "Agentic workflow runs are not re-run automatically: they spend AI credits and rarely fail transiently."
    return context.rerun_problem(run)


def history(repo, run):
    """The latest completed runs of the run's workflow on its branch, newest first, and the last success before it.

    Later runs show whether the failure persists; each run says whether it started after this one.
    """
    endpoint = (
        f"repos/{repo}/actions/workflows/{run['workflow_id']}/runs"
        f"?branch={quote(run['head_branch'] or '', safe='')}&per_page={HISTORY_RUNS * 3}"
    )
    # The API's status filter can miss completed runs, so completed runs are picked here.
    runs = [
        other
        for other in report.api(endpoint)["workflow_runs"]
        if other["id"] != run["id"] and other["status"] == "completed"
    ]
    earlier = [other for other in runs if report.timestamp(other["created_at"]) <= report.timestamp(run["created_at"])]
    last_success = next((other for other in earlier if other["conclusion"] == "success"), None)
    return [
        {
            "run_id": other["id"],
            "number": other["run_number"],
            "url": other["html_url"],
            "event": other["event"],
            "conclusion": other["conclusion"],
            "created_at": other["created_at"],
            "head_sha": other["head_sha"][:12],
            "after_this_run": report.timestamp(other["created_at"]) > report.timestamp(run["created_at"]),
        }
        for other in runs[:HISTORY_RUNS]
    ], last_success


def collect(repo, run_id, logs_dir):
    run = target_run(repo, run_id)
    jobs = report.jobs_for(repo, run["id"])
    workflow = report.api(f"repos/{repo}/actions/workflows/{run['workflow_id']}")["name"]
    current, error = report.benchmarks_for(repo, run["id"])
    failure = report.failure_entry(
        repo,
        run,
        jobs,
        "ci",
        workflow,
        report.framework(run),
        current or report.Benchmarks(),
        {
            "workflow": workflow,
            "title": run.get("display_title"),
            "workflow_file": workflow_file(run),
            "agentic": is_agentic(run),
            "event": run["event"],
            "actor": (run.get("triggering_actor") or run.get("actor") or {}).get("login"),
            "head_sha": run["head_sha"],
            "run_id": run["id"],
            "run_attempt": run.get("run_attempt") or 1,
            "created_at": run["created_at"],
        },
    )
    if error:
        failure["benchmark_log_error"] = error
    failed = current.failed if current else set()
    failure["benchmark_logs"] = report.experiment_logs(repo, run, failed, logs_dir) if failed else None
    log, _ = report.log_for(repo, run["id"], failed=True)
    failure["first_error_excerpt"] = context.first_error_excerpt(log)
    problem = rerun_problem(run)
    failure["rerun"] = {"allowed": problem is None, "reason": problem}
    recent, last_success = history(repo, run)
    return {
        "failure": failure,
        "recent_runs": recent,
        "last_success": {"url": last_success["html_url"], "head_sha": last_success["head_sha"]}
        if last_success
        else None,
        "changes_since_last_success": context.repository_changes(
            repo, last_success and last_success["head_sha"], run["head_sha"]
        ),
        "tracked_issues": context.tracked_issues(repo, label=LABEL),
        "auto_repair_issues": context.tracked_issues(repo),
    }


def summary(refusal):
    if isinstance(refusal, context.NothingToRepair):
        outcome, result = "nothing to triage", "The agent did not start; nothing went wrong."
    else:
        outcome, result = "not started", "The request was refused, so the agent did not start. Check the run's inputs."
    return f"## CI triage — {outcome}\n\n- **Why:** {refusal}\n- **Result:** {result}\n"


def append(variable, text):
    with open(os.environ[variable], "a") as file:
        file.write(text)


def select_main(repo, run_id):
    try:
        run = target_run(repo, run_id)
    except context.RepairRefused as refusal:
        append("GITHUB_STEP_SUMMARY", summary(refusal))
        if not isinstance(refusal, context.NothingToRepair):
            print(f"::error::Triage not attempted: {refusal}", file=sys.stderr)
            sys.exit(1)
        print(f"::notice::Nothing to triage: {refusal}")
        append("GITHUB_OUTPUT", "triage=false\n")
        return
    append("GITHUB_OUTPUT", f"triage=true\nrun_id={run['id']}\n")
    print(f"Triaging {run['html_url']} of {workflow_file(run)}.")


def rerun_main(repo, run_id):
    try:
        run = target_run(repo, run_id)
        if problem := rerun_problem(run):
            raise context.RepairRefused(problem)
        report.gh("api", "--method", "POST", f"repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs")
    except context.RepairRefused as refusal:
        print(f"::error::Not re-run: {refusal}", file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as error:
        print(f"::error::GitHub refused to re-run the run (gh exited {error.returncode}).", file=sys.stderr)
        sys.exit(1)
    append("GITHUB_OUTPUT", f"url={run['html_url']}\n")
    print(f"Re-running the failed jobs of {run['html_url']}, attempt {(run.get('run_attempt') or 1) + 1}.")


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ.get("RUN_ID", "").strip()
    if sys.argv[1:] == ["--select"]:
        select_main(repo, run_id)
        return
    if sys.argv[1:] == ["--rerun"]:
        rerun_main(repo, run_id)
        return
    output = Path(os.environ.get("TRIAGE_CONTEXT_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    logs_dir = output / "benchmark-logs"
    if logs_dir.is_symlink() or logs_dir.is_file():
        logs_dir.unlink()
    elif logs_dir.exists():
        shutil.rmtree(logs_dir)
    try:
        triage = collect(repo, run_id, logs_dir)
    except context.RepairRefused as refusal:
        (output / "run-summary.md").write_text(summary(refusal))
        print(f"::error::Triage not attempted: {refusal}", file=sys.stderr)
        sys.exit(1)
    (output / "ci-triage-context.json").write_text(json.dumps(triage, indent=2))
    print(f"Triage context for {triage['failure']['url']} written.")


if __name__ == "__main__":
    main()
