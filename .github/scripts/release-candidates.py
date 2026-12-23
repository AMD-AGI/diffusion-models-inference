#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Rank the runs with benchmark results since the latest release as candidates for the next one, and
validate the build of a release candidate made from one.

Every completed run of a benchmarking workflow since the latest release was published, on any branch
but a release branch, is compared with the newest benchmarked run of that release's branch, per
architecture and experiment. Runs that tested the same pins (TheRock wheel or commit, xDiT commit,
Torch) on the same branch are one candidate, with each experiment's median latency over its runs.
A candidate's score is its geometric mean latency change over the experiments both measured plus the
slowdown of its slowest experiment, so one slower experiment costs as much as the same speedup across
the board; an experiment NO_GO_PERCENT or more slower than the release makes it a no-go. Candidates
rank by score, those that measured fewer than half as many experiments as the widest-measured
candidate after the others, and no-go candidates last.

--validate compares a release candidate's build and benchmarks with the release and with the
prediction of the candidate it was made from; --gate makes only the checks that withhold its pull
request.
"""

import argparse
import importlib.util
import json
import math
import os
import re
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from urllib.parse import quote

spec = importlib.util.spec_from_file_location(
    "daily_benchmark_report", Path(__file__).with_name("daily-benchmark-report.py")
)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

# Workflows whose runs, or the Build and Benchmark runs they call, benchmark images.
WORKFLOWS = (
    "build-and-benchmark.yml",
    "nightly-rocm.yml",
    "xdit-hardware-compat.yml",
    "nightly-rocm-auto-repair.lock.yml",
    "nightly-xdit-auto-repair.lock.yml",
    "remote-benchmark.yml",
    "benchmark-itt.yml",
)
REPAIR_WORKFLOWS = {"nightly-rocm-auto-repair.lock.yml", "nightly-xdit-auto-repair.lock.yml"}
# The versions an image is built with; a run's docker_build_args override the Dockerfile's.
PIN_NAMES = ("ROCM_WHEEL_VERSION", "THEROCK_COMMIT", "XDIT_COMMIT", "TORCH_VERSION")
PINS = re.compile(r"^ARG (" + "|".join(PIN_NAMES) + r')="([^"]+)"', re.MULTILINE)
DOCKERFILE = "docker/Dockerfile.ci"
# Build and Benchmark's image build lists its inputs, docker_build_args among them, in its job log.
BUILD_ARGS = re.compile(r"^\S+\s+docker_build_args: (.+?)\s*$", re.MULTILINE)
BUILD_ARG = re.compile(r"\b([A-Z][A-Z0-9_]*)=(\S+)")
# Each GitHub API call takes about two seconds however small, so runs are read in parallel.
PARALLEL_RUNS = 8
TOP_CANDIDATES = 10
SUMMARY_ROWS = 15
NOTABLE_EXPERIMENTS = 5
# An experiment this much slower than the release makes a candidate a no-go.
NO_GO_PERCENT = 3.0
# A candidate build this many percentage points slower than predicted is reported, not refused.
TOLERANCE_PP = 1.0
# The pins a release candidate may set in the default branch's Dockerfile, and their forms.
SETTABLE = {
    "ROCM_WHEEL_VERSION": re.compile(r"\d+\.\d+\.\d+(?:(?:a|rc)\d+)?"),
    "TORCH_VERSION": re.compile(r"\d+\.\d+\.\d+(?:(?:a|rc)\d+)?"),
    "XDIT_COMMIT": re.compile(r"[0-9a-f]{40}"),
}
XDIT_REPO = "xdit-project/xDiT"
CANDIDATE_BRANCH = re.compile(r"release/v(\d+)\.(\d+)-rc(\d+)")
CANDIDATE_LABEL = "release-candidate"
# push_release_candidate ends each candidate's issue with this record of what it pushed.
RECORD = re.compile(r"^<!-- release-candidate (\{.*\}) -->$", re.MULTILINE)
# release-candidate-test.yml runs in the Release Candidates run, under the job that calls it.
SELF = "release-candidates.lock.yml"
CANDIDATE_TEST_JOB = "call-release-candidate-test"


@cache
def branch_names(repo):
    return tuple(branch["name"] for page in report.api_pages(f"repos/{repo}/branches?per_page=100") for branch in page)


@cache
def candidate_issues(repo):
    """The release candidate issues, newest first, with the record push_release_candidate wrote in each."""
    issues = []
    for page in report.api_pages(f"repos/{repo}/issues?labels={CANDIDATE_LABEL}&state=all&per_page=100"):
        for issue in page:
            match = RECORD.search(issue.get("body") or "")
            if issue.get("pull_request") is None and match:
                try:
                    issues.append((issue, json.loads(match[1])))
                except json.JSONDecodeError:
                    continue
    return issues


def next_candidate(repo, today=None):
    """The next release's version, the current month's unless a release branch has it or a later one, and
    its next candidate branch, numbered after those that exist or have an issue."""
    today = today or datetime.now(timezone.utc).date()
    names = branch_names(repo)
    version = (today.year % 100, today.month)
    latest = max(filter(None, map(report.release_version, names)), default=None)
    if latest and version <= latest:
        version = (latest[0] + latest[1] // 12, latest[1] % 12 + 1)
    recorded = [record.get("branch", "") for _, record in candidate_issues(repo)]
    taken = [
        int(match[3])
        for name in (*names, *recorded)
        if (match := CANDIDATE_BRANCH.fullmatch(name)) and (int(match[1]), int(match[2])) == version
    ]
    name = f"v{version[0]}.{version[1]}"
    number = max(taken, default=0) + 1
    return {"version": name, "branch": f"release/{name}-rc{number}", "image_tag": f"{name}-rc{number}"}


def release_window(repo):
    """The latest published release, its branch and the newest release branch name."""
    branches = sorted(filter(report.release_version, branch_names(repo)), key=report.release_version, reverse=True)
    try:
        release = report.api(f"repos/{repo}/releases/latest")
    except subprocess.CalledProcessError:
        return None
    match = re.match(r"v(\d+)\.(\d+)", release["tag_name"])
    branch = f"release/v{match[1]}.{match[2]}" if match else None
    return {
        "tag": release["tag_name"],
        "url": release["html_url"],
        "published_at": release["published_at"],
        "branch": branch if branch in branches else (branches[0] if branches else None),
        "release_branches": branches,
    }


@cache
def pins_at(repo, ref):
    try:
        text = report.gh(
            "api",
            f"repos/{repo}/contents/{DOCKERFILE}?ref={quote(ref, safe='')}",
            "-H",
            "Accept: application/vnd.github.raw",
        )
    except subprocess.CalledProcessError:
        return {}
    return dict(PINS.findall(text))


def run_benchmarks(repo, jobs):
    # Only the benchmark jobs' logs, prefixed as a run log is, so the daily report's parser reads them.
    lines = []
    for job in jobs:
        if report.ARCH.search(job["name"]) and job["conclusion"] in ("success", "failure"):
            lines += [f"{job['name']}\t\t{line}" for line in report.job_log(repo, job["id"]).splitlines()]
    return report.parse_benchmarks("\n".join(lines))


def hardware(jobs, data):
    """Each benchmarked architecture's GPU models and runner, as the daily report's run_hardware gives them."""
    runners = {
        arch.group(1): job["runner_name"]
        for job in jobs
        if (arch := report.ARCH.search(job["name"])) and job.get("runner_name")
    }
    archs = set(runners) | set(data.gpus)
    return {arch: {"gpus": sorted(data.gpus.get(arch, ())), "runner": runners.get(arch)} for arch in sorted(archs)}


def build_args(repo, jobs):
    """The image build's docker_build_args, {} when it had none, or None when the run built no image."""
    job = next((job for job in jobs if job["name"].endswith("Build images") and job["conclusion"] == "success"), None)
    if job is None:
        return None
    match = BUILD_ARGS.search(report.job_log(repo, job["id"]))
    return dict(BUILD_ARG.findall(match.group(1))) if match else {}


def describe(repo, run, jobs, default_branch):
    workflow = Path(run["path"]).name
    nightly = report.nightly_for(run)
    if workflow in REPAIR_WORKFLOWS:
        kind = "repair test"
    elif nightly and report.is_nightly_run(repo, nightly, jobs):
        kind = nightly["name"]
    elif workflow == "xdit-hardware-compat.yml":
        kind = "xDiT compat"
    else:
        kind = "Build and Benchmark"
    if nightly:
        # A nightly's workflow passes the version its version job resolved, so its large build log is not read.
        version = report.dependency_version(repo, jobs, nightly)
        args = {nightly["build_arg"]: version} if version else build_args(repo, jobs)
    else:
        args = build_args(repo, jobs)
    pins = dict(pins_at(repo, run["head_sha"]))
    pins.update({name: value for name, value in (args or {}).items() if name in PIN_NAMES})
    notes = []
    if args is None:
        notes.append(
            "This run built no image, so its pins are the Dockerfile's at its commit, not necessarily the image's."
        )
    if kind == "repair test":
        notes.append("A repair test builds its repair branch, whose Dockerfile can differ from this commit's.")
    return {
        "run_id": run["id"],
        "number": run["run_number"],
        "url": run["html_url"],
        "workflow": workflow,
        "kind": kind,
        "framework": report.framework(run, "xdit"),
        "branch": run["head_branch"],
        "head_sha": run["head_sha"][:12],
        "created_at": run["created_at"],
        "conclusion": run["conclusion"],
        "build_args": args,
        "pins": pins,
        "notes": notes,
        "on_default_branch": run["head_branch"] == default_branch,
    }


def geomean(values):
    return math.exp(sum(math.log(value) for value in values) / len(values))


def percent(ratio):
    return round((ratio - 1) * 100, 1)


def compare(latencies, failed, gpus, baseline):
    """Latency changes against the release, per architecture and overall, and the score; negative is faster."""
    common = sorted(key for key in latencies if key in baseline.latencies)
    ratios = {key: latencies[key] / baseline.latencies[key] for key in common}
    archs = sorted({arch for arch, _ in common} | {arch for arch, _ in baseline.latencies})
    per_arch = {}
    for arch in archs:
        keys = [key for key in common if key[0] == arch]
        base = [key for key in baseline.latencies if key[0] == arch]
        entry = {
            "experiments": len(keys),
            "release_experiments": len(base),
            "failed": sorted(name for each, name in failed if each == arch),
            "missing": sorted(
                name
                for each, name in base
                if each == arch and (each, name) not in latencies and (each, name) not in failed
            ),
            "gpus": sorted(gpus.get(arch, ())),
            "release_gpus": sorted(baseline.gpus.get(arch, ())),
        }
        if keys:
            ordered = sorted(keys, key=lambda key: ratios[key])
            entry.update(
                {
                    "latency_change_percent": percent(geomean([ratios[key] for key in keys])),
                    "faster": sum(percent(ratios[key]) <= -report.HIGHLIGHT_PERCENT for key in keys),
                    "slower": sum(percent(ratios[key]) >= report.HIGHLIGHT_PERCENT for key in keys),
                    "best": [
                        {"experiment": key[1], "change_percent": percent(ratios[key])}
                        for key in ordered[:NOTABLE_EXPERIMENTS]
                    ],
                    "worst": [
                        {"experiment": key[1], "change_percent": percent(ratios[key])}
                        for key in ordered[::-1][:NOTABLE_EXPERIMENTS]
                    ],
                }
            )
        entry["same_gpus"] = entry["gpus"] == entry["release_gpus"] if entry["gpus"] and entry["release_gpus"] else None
        per_arch[arch] = entry
    overall = percent(geomean(list(ratios.values()))) if ratios else None
    slowest = max(common, key=lambda key: ratios[key], default=None)
    worst = percent(ratios[slowest]) if slowest else None
    no_go = [
        {"arch": key[0], "experiment": key[1], "change_percent": percent(ratios[key])}
        for key in sorted(common, key=lambda key: ratios[key], reverse=True)
        if percent(ratios[key]) >= NO_GO_PERCENT
    ]
    return {
        "latency_change_percent": overall,
        "worst_experiment": slowest and {"arch": slowest[0], "experiment": slowest[1], "change_percent": worst},
        # A slower experiment costs its slowdown; a faster one does not offset the overall change.
        "score": round(overall + max(worst, 0.0), 1) if overall is not None else None,
        "no_go": bool(no_go),
        "no_go_experiments": no_go,
        "experiments": len(common),
        "release_experiments": len(baseline.latencies),
        "failed": len(failed),
        "per_arch": per_arch,
    }


def group_key(entry):
    branch = "" if entry["on_default_branch"] else entry["branch"]
    return entry["framework"], tuple(sorted(entry["pins"].items())), branch


def aggregate(runs):
    """Each experiment's median latency over the runs, the experiments that failed in every run measuring
    them, and the GPU models they logged."""
    samples, failed, gpus = {}, set(), {}
    for _, data in runs:
        for key, value in data.latencies.items():
            samples.setdefault(key, []).append(value)
        failed |= data.failed
        for arch, models in data.gpus.items():
            gpus.setdefault(arch, set()).update(models)
    latencies = {key: statistics.median(values) for key, values in samples.items()}
    return latencies, failed - set(latencies), gpus


def label(group):
    first = group[0][0]
    pins = first["pins"]
    parts = [f"{name}={value}" for name, value in sorted(pins.items())]
    if not first["on_default_branch"]:
        parts.insert(0, f"branch {first['branch']}")
    return "; ".join(parts) or "unknown pins"


def collect(repo):
    window = release_window(repo)
    if not window or not window["branch"]:
        raise SystemExit("No published release with a release branch to compare with.")
    default_branch = report.api(f"repos/{repo}")["default_branch"]
    published = report.timestamp(window["published_at"])
    since = (published - timedelta(days=1)).date().isoformat()
    existing = report.workflow_files(repo)
    selected = [
        run
        for workflow in WORKFLOWS
        if workflow in existing
        for run in report.recent_runs(repo, workflow, since)
        if run["status"] == "completed"
        and report.timestamp(run["created_at"]) >= published
        and run["head_branch"] not in window["release_branches"]
    ]

    def inspect(run):
        jobs = report.jobs_for(repo, run["id"])
        if not any(report.ARCH.search(job["name"]) and job["conclusion"] in ("success", "failure") for job in jobs):
            return None
        data = run_benchmarks(repo, jobs)
        if not data.latencies:
            return None
        return {**describe(repo, run, jobs, default_branch), "hardware": hardware(jobs, data)}, data

    with ThreadPoolExecutor(max_workers=PARALLEL_RUNS) as pool:
        runs = [result for result in pool.map(inspect, selected) if result]
    scanned = len(selected)

    baselines = {}
    groups = {}
    for entry, data in runs:
        groups.setdefault(group_key(entry), []).append((entry, data))
    candidates = []
    # Each candidate's median latencies, by its change, for comparing a candidate's build with its prediction.
    medians = {}
    for (framework, _, _), group in groups.items():
        if framework not in baselines:
            baselines[framework] = report.benchmarked_baseline(repo, window["branch"], window["branch"], framework)
        baseline = baselines[framework]
        latencies, failed, gpus = aggregate([(None, data) for _, data in group])
        candidate = {
            "change": label(group),
            "framework": framework,
            "pins": group[0][0]["pins"],
            "branch": group[0][0]["branch"],
            "kinds": sorted({entry["kind"] for entry, _ in group}),
            "runs": [entry for entry, _ in sorted(group, key=lambda item: item[0]["created_at"])],
        }
        medians[candidate["change"]] = latencies
        if baseline.run:
            candidate["comparison"] = compare(latencies, failed, gpus, baseline.data)
            candidate["run_changes_percent"] = [
                compare(data.latencies, data.failed - set(data.latencies), data.gpus, baseline.data)[
                    "latency_change_percent"
                ]
                for _, data in group
            ]
        else:
            candidate["comparison"] = None
            candidate["no_baseline"] = baseline.error
        candidates.append(candidate)

    # A few experiments are weak evidence of a speedup across the board, so narrow candidates rank after the others.
    widest = max((c["comparison"]["experiments"] for c in candidates if c["comparison"]), default=0)
    default_pins = pins_at(repo, default_branch)
    for candidate in candidates:
        if candidate["comparison"]:
            candidate["comparison"]["narrow"] = candidate["comparison"]["experiments"] * 2 < widest
        candidate.update(candidate_changes(candidate, default_pins, default_branch))

    def rank(candidate):
        comparison = candidate["comparison"]
        if not comparison or comparison["score"] is None:
            return (3, 0.0)
        return (2 if comparison["no_go"] else int(comparison["narrow"]), comparison["score"])

    candidates.sort(key=rank)
    return (
        {
            "release": {key: window[key] for key in ("tag", "url", "published_at", "branch")},
            "release_pins": pins_at(repo, window["branch"]),
            "default_branch": default_branch,
            "default_branch_pins": default_pins,
            "baselines": {
                framework: {
                    "run": baseline.run
                    and {
                        "url": baseline.run["html_url"],
                        "number": baseline.run["run_number"],
                        "head_sha": baseline.run["head_sha"][:12],
                    },
                    "experiments": len(baseline.data.latencies) if baseline.data else 0,
                    "hardware": baseline.hardware,
                    "error": baseline.error,
                }
                for framework, baseline in baselines.items()
            },
            "runs_scanned": scanned,
            "runs_with_benchmarks": len(runs),
            "candidates": candidates[:TOP_CANDIDATES],
            "candidates_total": len(candidates),
        },
        candidates,
        medians,
    )


def candidate_changes(candidate, default_pins, default_branch):
    """The pins a release candidate made from the candidate would change in the default branch's Dockerfile,
    and whether one can be made: only by changing those pins on the default branch, without a no-go."""
    changes = {name: value for name, value in sorted(candidate["pins"].items()) if default_pins.get(name) != value}
    comparison = candidate["comparison"]
    if candidate["framework"] != "xdit":
        reason = f"Release candidates build xDiT images, not {candidate['framework']}."
    elif candidate["branch"] != default_branch:
        reason = f"It was tested on `{candidate['branch']}`, whose changes are not on `{default_branch}`."
    elif unsettable := sorted(set(changes) - set(SETTABLE)):
        reason = f"`{default_branch}`'s Dockerfile cannot pin {', '.join(unsettable)}."
    elif not comparison or comparison["score"] is None:
        reason = "It has no comparison with the release."
    elif comparison["no_go"]:
        reason = f"An experiment is {NO_GO_PERCENT:g}% or more slower than the release."
    else:
        reason = None
    return {"pin_changes": changes, "buildable": reason is None, "not_buildable": reason}


def summary(context, candidates):
    release = context["release"]
    lines = [
        f"# Release candidates since {report.md(release['tag'])}",
        f"Runs with benchmark results since [{report.md(release['tag'])}]({release['url']}) was published "
        f"({release['published_at'][:10]}), against the newest benchmarked run of `{report.md(release['branch'])}`. "
        f"{context['runs_with_benchmarks']} of {context['runs_scanned']} completed run(s) had benchmark results; "
        f"runs that tested the same pins on the same branch are one candidate.",
    ]
    for framework, baseline in context["baselines"].items():
        if baseline["run"]:
            lines.append(
                f"- `{framework}` baseline: [run #{baseline['run']['number']}]({baseline['run']['url']}), "
                f"{baseline['experiments']} experiments; {report.hardware_text(baseline['hardware'])}."
            )
        else:
            lines.append(f"- `{framework}`: {report.md(baseline['error'])}")
    lines += [
        "",
        "Latency change is the geometric mean over the experiments both measured; negative is faster. The score adds "
        f"the slowest experiment's slowdown to it, and an experiment {NO_GO_PERCENT:g}% or more slower than the release "
        "makes a candidate a *no-go*. Candidates rank by score; those that measured fewer than half as many experiments "
        "as the widest-measured one rank after the others, marked *narrow*, and no-go candidates last.",
        "",
        "| # | Change | Runs | Score | Overall | Slowest experiment | Per architecture | Coverage | Failed |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for index, candidate in enumerate(candidates[:SUMMARY_ROWS], 1):
        comparison = candidate["comparison"]
        runs = ", ".join(f"[#{run['number']}]({run['url']})" for run in candidate["runs"][:4])
        if len(candidate["runs"]) > 4:
            runs += f" +{len(candidate['runs']) - 4}"
        runs = f"{', '.join(candidate['kinds'])}: {runs}"
        if comparison and comparison["latency_change_percent"] is not None:
            arch_cells = "; ".join(
                f"{report.md(arch)} {report.change_cell(each['latency_change_percent'])}"
                + (" (different GPU)" if each["same_gpus"] is False else "")
                for arch, each in comparison["per_arch"].items()
                if "latency_change_percent" in each
            )
            worst = comparison["worst_experiment"]
            slowest = f"{report.md(worst['arch'])} {report.md(worst['experiment'])} {worst['change_percent']:+.1f}%"
            if comparison["no_go"]:
                slowest += " *no-go*"
            lines.append(
                f"| {index} | {report.md(candidate['change'])} | {runs} | {comparison['score']:+.1f} | "
                f"{report.change_cell(comparison['latency_change_percent'])} | {slowest} | {arch_cells} | "
                f"{comparison['experiments']}/{comparison['release_experiments']}"
                f"{' *narrow*' if comparison['narrow'] else ''} | {comparison['failed']} |"
            )
        else:
            reason = candidate.get("no_baseline") or "no experiment in common with the release"
            lines.append(
                f"| {index} | {report.md(candidate['change'])} | {runs} | – | – | – | {report.md(reason)} | – | – |"
            )
    if not candidates:
        lines.append("| – | No run with benchmark results since the release. | | | | | | | |")
    return "\n".join(lines) + "\n"


def check_xdit_commit(sha):
    # The Dockerfile fetches XDIT_COMMIT from xDiT by hash, which also reaches unmerged pull requests' commits.
    default = report.api(f"repos/{XDIT_REPO}")["default_branch"]
    try:
        status = report.api(f"repos/{XDIT_REPO}/compare/{sha}...{quote(default, safe='')}")["status"]
    except subprocess.CalledProcessError:
        raise SystemExit(f"XDIT_COMMIT {sha} is not a commit of {XDIT_REPO}.") from None
    if status not in ("ahead", "identical"):
        raise SystemExit(f"XDIT_COMMIT {sha} is not on {XDIT_REPO}'s {default} branch.")


def set_pins(text, path=DOCKERFILE):
    """Set the pins, one NAME=value per line, in the Dockerfile, and return those that changed as
    {name: [old, new]}."""
    pins = {}
    for line in filter(None, map(str.strip, text.splitlines())):
        name, _, value = line.partition("=")
        if name not in SETTABLE:
            raise SystemExit(f"Not a pin a release candidate sets: {line!r}; only {', '.join(SETTABLE)}.")
        if name in pins:
            raise SystemExit(f"{name} is set twice.")
        if not SETTABLE[name].fullmatch(value):
            raise SystemExit(f"Not a {name} value: {value!r}.")
        pins[name] = value
    dockerfile = Path(path)
    content = dockerfile.read_text()
    changes = {}
    for name, value in pins.items():
        pattern = re.compile(rf'^ARG {name}="([^"]*)"$', re.MULTILINE)
        found = pattern.findall(content)
        if len(found) != 1:
            raise SystemExit(f"{path} sets a default {name} {len(found)} times, not once.")
        if found[0] == value:
            continue
        if name == "XDIT_COMMIT":
            check_xdit_commit(value)
        content = pattern.sub(f'ARG {name}="{value}"', content)
        changes[name] = [found[0], value]
    dockerfile.write_text(content)
    return changes


def listing(keys, limit=10):
    names = [f"{arch} {name}" for arch, name in keys]
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if len(names) > limit else "")


def validate(repo, run_id, branch, predict=True):
    """The checks of a release candidate's build and benchmarks in a Release Candidates run: hard failures,
    which withhold its pull request, and notices, which do not."""
    if not run_id.isdigit():
        raise SystemExit(f"Not a run ID: {run_id!r}.")
    if not CANDIDATE_BRANCH.fullmatch(branch):
        raise SystemExit(f"Not a release candidate branch: {branch!r}.")
    window = release_window(repo)
    if not window or not window["branch"]:
        raise SystemExit("No published release with a release branch to compare with.")
    run = report.completed_run(repo, run_id)
    if Path(run["path"]).name != SELF:
        raise SystemExit(f"Run {run_id} is not a Release Candidates run.")
    default_branch = report.api(f"repos/{repo}")["default_branch"]
    jobs = [job for job in report.jobs_for(repo, run_id) if job["name"].startswith(f"{CANDIDATE_TEST_JOB} / ")]
    issue, record = next(((i, r) for i, r in candidate_issues(repo) if r.get("branch") == branch), (None, None))
    try:
        head = report.api(f"repos/{repo}/branches/{quote(branch, safe='')}")["commit"]["sha"]
    except subprocess.CalledProcessError:
        head = None
    data = run_benchmarks(repo, jobs)
    baseline = report.benchmarked_baseline(repo, window["branch"], window["branch"], "xdit")

    hard = []
    if record is None:
        hard.append(f"No release candidate issue records `{branch}`.")
    elif str(record.get("run_id")) != run_id:
        hard.append(f"`{branch}` was proposed by run {record.get('run_id')}, not by run {run_id}.")
    elif head != record.get("sha"):
        hard.append(f"`{branch}` is at {head or 'nothing'}, not at the tested commit {record.get('sha')}.")
    if not jobs:
        hard.append("The run has no candidate build and benchmark jobs.")
    unsuccessful = [
        f"{job['name'].removeprefix(CANDIDATE_TEST_JOB + ' / ')} ({job['conclusion'] or job['status']})"
        for job in jobs
        if job["conclusion"] not in ("success", "skipped") and not report.is_trivy_review(job)
    ]
    if unsuccessful:
        hard.append("Jobs that did not succeed: " + "; ".join(unsuccessful) + ".")
    failed = sorted(data.failed - set(data.latencies))
    if failed:
        hard.append(f"{len(failed)} experiment(s) failed: {listing(failed)}.")
    if not baseline.run:
        hard.append(f"No release baseline to compare with: {baseline.error}")
    elif missing := sorted(set(baseline.data.latencies) - set(data.latencies) - set(failed)):
        hard.append(f"{len(missing)} release experiment(s) were not measured: {listing(missing)}.")

    result = {
        "mode": "validate",
        "release": {key: window[key] for key in ("tag", "url", "published_at", "branch")},
        "default_branch": default_branch,
        "candidate_branch": branch,
        "issue": issue and {"number": issue["number"], "url": issue["html_url"], "state": issue["state"]},
        "record": record,
        "branch_head": head,
        "run": {"id": run["id"], "number": run["run_number"], "url": run["html_url"]},
        "jobs": [{"name": job["name"], "conclusion": job["conclusion"]} for job in jobs],
        "hard_failures": hard,
    }
    if not predict:
        return result

    notices = []
    comparison = compare(data.latencies, set(failed), data.gpus, baseline.data) if baseline.run else None
    if comparison and comparison["no_go_experiments"]:
        notices.append(
            f"{len(comparison['no_go_experiments'])} experiment(s) are {NO_GO_PERCENT:g}% or more slower than the "
            "release: "
            + ", ".join(
                f"{each['arch']} {each['experiment']} {each['change_percent']:+.1f}%"
                for each in comparison["no_go_experiments"]
            )
            + "."
        )
    if comparison and comparison["latency_change_percent"] is not None and comparison["latency_change_percent"] >= 0:
        notices.append(f"It is not faster than the release overall ({comparison['latency_change_percent']:+.1f}%).")
    prediction = None
    if record and baseline.run:
        _, candidates, medians = collect(repo)
        chosen = next((c for c in candidates if c["change"] == record.get("candidate")), None)
        if chosen is None:
            notices.append(
                f"The candidate it was made from, {record.get('candidate')}, is no longer ranked, so it has no prediction."
            )
        else:
            predicted = medians[chosen["change"]]
            keys = sorted(set(predicted) & set(baseline.data.latencies) & set(data.latencies))
            prediction = {
                "candidate": chosen["change"],
                "experiments": len(keys),
                "runs": [
                    {key: run[key] for key in ("url", "number", "kind", "created_at", "hardware")}
                    for run in chosen["runs"]
                ],
                "per_arch": {},
            }
            for arch in sorted({arch for arch, _ in keys}):
                each = [key for key in keys if key[0] == arch]
                prediction["per_arch"][arch] = {
                    "experiments": len(each),
                    "predicted_percent": percent(geomean([predicted[k] / baseline.data.latencies[k] for k in each])),
                    "actual_percent": percent(geomean([data.latencies[k] / baseline.data.latencies[k] for k in each])),
                }
            if keys:
                expected = percent(geomean([predicted[k] / baseline.data.latencies[k] for k in keys]))
                actual = percent(geomean([data.latencies[k] / baseline.data.latencies[k] for k in keys]))
                prediction.update(
                    {
                        "predicted_percent": expected,
                        "actual_percent": actual,
                        "slower_than_predicted_pp": round(actual - expected, 1),
                        "within_tolerance": actual - expected <= TOLERANCE_PP,
                    }
                )
                if actual - expected > TOLERANCE_PP:
                    notices.append(
                        f"Over the {len(keys)} experiment(s) its prediction measured, it is {actual:+.1f}% against the "
                        f"release, {actual - expected:.1f} points slower than the predicted {expected:+.1f}%."
                    )
            else:
                notices.append("It measured none of the experiments its prediction measured.")
    candidate_hardware = hardware(jobs, data)
    result.update(
        {
            "notices": notices,
            "tolerance_pp": TOLERANCE_PP,
            "no_go_percent": NO_GO_PERCENT,
            "baseline": baseline.run
            and {
                "url": baseline.run["html_url"],
                "number": baseline.run["run_number"],
                "experiments": len(baseline.data.latencies),
            },
            "comparison": comparison,
            "prediction": prediction,
            "hardware": {
                "candidate": candidate_hardware,
                "release": baseline.hardware,
                "same_gpus": report.same_gpus(candidate_hardware, baseline.hardware or {}),
                "same_runner": {
                    arch: each["runner"] == (baseline.hardware or {}).get(arch, {}).get("runner")
                    for arch, each in candidate_hardware.items()
                },
            },
        }
    )
    return result


def validation_summary(result):
    branch, run = result["candidate_branch"], result["run"]
    release = result["release"]
    lines = [
        f"# Release candidate `{report.md(branch)}`",
        f"Its build and benchmarks in [run #{run['number']}]({run['url']}), against the newest benchmarked run of "
        f"`{report.md(release['branch'])}`"
        + (f" ([run #{result['baseline']['number']}]({result['baseline']['url']}))." if result["baseline"] else "."),
        "",
    ]
    if result["hard_failures"]:
        lines.append("**Not validated; its pull request is withheld:**")
        lines += [f"- {report.md(failure)}" for failure in result["hard_failures"]]
    else:
        lines.append("**Validated:** every job succeeded, and every release experiment was measured without a failure.")
    lines.append("")
    if result["notices"]:
        lines.append("**Notices** (these do not withhold the pull request):")
        lines += [f"- {report.md(notice)}" for notice in result["notices"]]
        lines.append("")
    comparison, prediction = result["comparison"], result["prediction"]
    if comparison and comparison["latency_change_percent"] is not None:
        worst = comparison["worst_experiment"]
        lines.append(
            f"- **Against the release:** {report.change_cell(comparison['latency_change_percent'])} over "
            f"{comparison['experiments']}/{comparison['release_experiments']} experiments; slowest "
            f"{report.md(worst['arch'])} {report.md(worst['experiment'])} {worst['change_percent']:+.1f}%."
        )
    if prediction and "predicted_percent" in prediction:
        lines.append(
            f"- **Against the prediction** ({report.md(prediction['candidate'])}): "
            f"{prediction['actual_percent']:+.1f}% against the predicted {prediction['predicted_percent']:+.1f}% "
            f"over {prediction['experiments']} experiments."
        )
    if result["hardware"]["release"]:
        lines.append(
            f"- **Hardware:** candidate {report.hardware_text(result['hardware']['candidate'], result['hardware']['release'])}"
            f"; release {report.hardware_text(result['hardware']['release'])}."
        )
    return "\n".join(lines) + "\n"


def write_summary(text):
    if summary_file := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_file, "a") as file:
            file.write(text)
    else:
        sys.stdout.write(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--create", action="store_true", help="rank, and name the next release candidate's branch")
    mode.add_argument(
        "--validate", metavar="RUN_ID", help="validate the candidate built in this Release Candidates run"
    )
    mode.add_argument(
        "--gate", metavar="RUN_ID", help="print only the checks that withhold the candidate's pull request"
    )
    mode.add_argument("--next-candidate", action="store_true", help="print the next release candidate's branch")
    mode.add_argument("--set-pins", action="store_true", help=f"set the pins in PINS in {DOCKERFILE}")
    parser.add_argument("--branch", help="the candidate branch, with --validate or --gate")
    args = parser.parse_args()
    if args.set_pins:
        print(json.dumps(set_pins(os.environ.get("PINS", ""))))
        return
    repo = os.environ["GITHUB_REPOSITORY"]
    if args.next_candidate:
        print(json.dumps(next_candidate(repo)))
        return
    if args.gate:
        print(json.dumps(validate(repo, args.gate, args.branch or "", predict=False)))
        return
    output = Path(os.environ.get("RELEASE_CANDIDATES_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    if args.validate:
        result = validate(repo, args.validate, args.branch or "")
        (output / "release-candidate-validation.json").write_text(json.dumps(result, indent=2))
        write_summary(validation_summary(result))
        for failure in result["hard_failures"]:
            print(f"::error::{failure}")
        for notice in result["notices"]:
            print(f"::warning::{notice}")
        return
    context, candidates, _ = collect(repo)
    context["mode"] = "create" if args.create else "recommend"
    if args.create:
        context["next_candidate"] = next_candidate(repo)
    (output / "release-candidates.json").write_text(json.dumps(context, indent=2))
    write_summary(summary(context, candidates))
    print(f"{context['candidates_total']} candidate(s) from {context['runs_with_benchmarks']} run(s) written.")


if __name__ == "__main__":
    main()
