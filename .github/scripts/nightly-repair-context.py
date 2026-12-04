#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Collect the context for an automatic repair attempt on a failed nightly run."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
# .ci/run.py logs a failed benchmark experiment as "<date> <time> - ERROR: ...".
DIAGNOSTIC = re.compile(r"(?:^|[\s:])(?:fatal )?error:|^(?:#\d+ [\d.]+ )?(?:ERROR|Error):? | - ERROR: |Traceback ")
SHELL_ECHO = "\x1b[36;1m"
LINES_BEFORE_ERROR = 30
LINES_AFTER_ERROR = 120
# Each benchmark job uploads <run number>-benchmarks-<arch>, a directory per experiment; only the
# failed experiments' text logs are kept, not the images and videos.
MAX_ARTIFACT_BYTES = 4 << 30
LOG_SUFFIXES = (".txt", ".json", ".log", ".csv")
MAX_LOG_BYTES = 64 << 20
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class RepairRefused(Exception):
    pass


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
        if report.nightly_for(run) is not nightly or not report.is_nightly_run(
            repo, nightly, report.jobs_for(repo, run["id"])
        ):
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
        runs = (run for run in report.api(endpoint)["workflow_runs"] if run["status"] == "completed")
        run = next(
            (run for run in runs if report.is_nightly_run(repo, nightly, report.jobs_for(repo, run["id"]))), None
        )
        if not run:
            raise RepairRefused(
                f"{nightly['name']} has no completed run {where} among the latest {LATEST_RUNS} "
                f"{nightly['workflow']} runs."
            )
    if run["status"] != "completed" or run["conclusion"] != "failure":
        raise RepairRefused(f"{nightly['name']} run {run['html_url']} is {run['status']}, {run['conclusion']}.")
    return run


def attempt_number(value):
    value = value or "1"
    # The same form as the push-repair-branch and nightly-repair-test.yml checks.
    if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > MAX_ATTEMPTS:
        raise RepairRefused(f"ATTEMPT must be 1 to {MAX_ATTEMPTS}, got {value!r}.")
    return int(value)


def previous_test(repo, name, run_id, logs_dir):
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
        "benchmark_logs": benchmark_logs(repo, run, failed_experiments(repo, failed), logs_dir),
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


def benchmark_logs(repo, run, failed, logs_dir):
    """Copy the failed experiments' logs out of the run's benchmark artifacts.

    Returns {"<experiment> (<arch>)": [paths] or "<why there are none>"}, or None without failed experiments.
    """
    if not failed or logs_dir is None:
        return None
    try:
        artifacts = report.api(f"repos/{repo}/actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
    except subprocess.CalledProcessError:
        artifacts = None
    found = {}
    for arch in sorted({arch for arch, _ in failed}):
        names = sorted(name for each, name in failed if each == arch)
        artifact_name = f"{run['run_number']}-benchmarks-{arch}"
        artifact = next((each for each in artifacts or () if each["name"] == artifact_name), None)
        if artifacts is None:
            problem = "The run's artifacts could not be listed."
        elif not artifact:
            problem = f"The run has no {artifact_name} artifact."
        elif artifact["expired"]:
            problem = f"{artifact_name} has expired."
        elif artifact["size_in_bytes"] > MAX_ARTIFACT_BYTES:
            problem = f"{artifact_name} is too large to download ({artifact['size_in_bytes']} bytes)."
        else:
            problem = None
        if problem:
            found.update({f"{name} ({arch})": problem for name in names})
            continue
        with tempfile.TemporaryDirectory() as download:
            try:
                report.gh("run", "download", str(run["id"]), "--repo", repo, "--name", artifact_name, "--dir", download)
            except subprocess.CalledProcessError:
                found.update({f"{name} ({arch})": f"{artifact_name} could not be downloaded." for name in names})
                continue
            for name in names:
                source = Path(download, name)
                logs = (
                    sorted(
                        entry
                        for entry in source.iterdir()
                        if entry.is_file()
                        and not entry.is_symlink()
                        and entry.name.endswith(LOG_SUFFIXES)
                        and entry.stat().st_size <= MAX_LOG_BYTES
                    )
                    if SAFE_NAME.fullmatch(name) and source.is_dir() and not source.is_symlink()
                    else []
                )
                target = logs_dir / f"run-{run['id']}" / arch / name
                for log in logs:
                    target.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(log, target / log.name)
                found[f"{name} ({arch})"] = [str(target / log.name) for log in logs] or (
                    f"{artifact_name} has no logs for this experiment."
                )
    return found


def failed_experiments(repo, jobs):
    # The (arch, experiment) pairs that failed in these benchmark jobs, as parse_benchmarks finds them in a run log.
    failed = set()
    for job in jobs:
        if arch := report.ARCH.search(job["name"]):
            for line in report.job_log(repo, job["id"]).splitlines():
                if match := report.FAILED.search(line):
                    failed.add((arch.group(1), match.group(1)))
    return failed


def cached_models(host_path):
    # GPU jobs mount the runner's HuggingFace cache read-only at /hf_cache, as the benchmark jobs do.
    if not host_path or not Path(host_path).is_dir():
        return None
    hub = Path(host_path) / "hub"
    models = sorted(
        entry.name.removeprefix("models--").replace("--", "/")
        for entry in (hub.iterdir() if hub.is_dir() else ())
        if entry.name.startswith("models--")
    )
    return {"path": "/hf_cache", "models": models}


def collect(
    repo, name, run_id="", gpu_check="", attempt="", previous_run="", any_branch=False, workflow_sha="", logs_dir=None
):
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
    failure["benchmark_logs"] = benchmark_logs(repo, run, current.failed if current else set(), logs_dir)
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
        "previous_test": previous_test(repo, name, previous_run, logs_dir) if attempt > 1 else None,
        "repair_issue": repair_issue(repo, branch) if attempt > 1 else None,
        "gpu_check": gpu_check or "skipped",
        # The image the failed run benchmarked, when known; GPU jobs can run it.
        "benchmark_image": report.benchmark_image(repo, jobs, nightly),
        "hf_cache": cached_models(os.environ.get("HF_CACHE_HOST_PATH")),
        # Inputs for nightly-repair-test; without the dependency version a test would not reproduce the nightly.
        "test": {"git_branch": branch, "docker_build_args": f"{nightly['build_arg']}={version}"} if version else None,
    }


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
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
            os.environ["NIGHTLY"],
            os.environ.get("RUN_ID", "").strip(),
            os.environ.get("GPU_CHECK", ""),
            os.environ.get("ATTEMPT", ""),
            os.environ.get("PREVIOUS_RUN", "").strip(),
            os.environ.get("ANY_BRANCH") == "true",
            os.environ.get("GITHUB_SHA", ""),
            logs_dir,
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
