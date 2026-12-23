#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Rank the runs with benchmark results since the latest release as candidates for the next one.

Every completed run of a benchmarking workflow since the latest release was published, on any branch
but a release branch, is compared with the newest benchmarked run of that release's branch, per
architecture and experiment. Runs that tested the same pins (TheRock wheel or commit, xDiT commit,
Torch) on the same branch are one candidate, with each experiment's median latency over its runs.
Candidates are ranked by the geometric mean latency change over the experiments both measured, those
that measured fewer than half as many experiments as the widest-measured candidate after the others.
"""

import importlib.util
import json
import math
import os
import re
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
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


def release_window(repo):
    """The latest published release, its branch and the newest release branch name."""
    branches = report.release_branches(
        [branch for page in report.api_pages(f"repos/{repo}/branches?per_page=100") for branch in page]
    )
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
    """Latency changes against the release, per architecture and overall; negative is faster."""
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
    return {
        "latency_change_percent": percent(geomean(list(ratios.values()))) if ratios else None,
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
        return (describe(repo, run, jobs, default_branch), data) if data.latencies else None

    with ThreadPoolExecutor(max_workers=PARALLEL_RUNS) as pool:
        runs = [result for result in pool.map(inspect, selected) if result]
    scanned = len(selected)

    baselines = {}
    groups = {}
    for entry, data in runs:
        groups.setdefault(group_key(entry), []).append((entry, data))
    candidates = []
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
    for candidate in candidates:
        if candidate["comparison"]:
            candidate["comparison"]["narrow"] = candidate["comparison"]["experiments"] * 2 < widest

    def rank(candidate):
        comparison = candidate["comparison"]
        if not comparison or comparison["latency_change_percent"] is None:
            return (2, 0.0)
        return (int(comparison["narrow"]), comparison["latency_change_percent"])

    candidates.sort(key=rank)
    return {
        "release": {key: window[key] for key in ("tag", "url", "published_at", "branch")},
        "release_pins": pins_at(repo, window["branch"]),
        "default_branch": default_branch,
        "default_branch_pins": pins_at(repo, default_branch),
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
    }, candidates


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
        "Latency change is the geometric mean over the experiments both measured; negative is faster. "
        "Candidates that measured fewer than half as many experiments as the widest-measured one rank after the "
        "others, marked *narrow*.",
        "",
        "| # | Change | Runs | Overall | Per architecture | Coverage | Failed |",
        "| --- | --- | --- | --- | --- | --- | --- |",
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
            lines.append(
                f"| {index} | {report.md(candidate['change'])} | {runs} | "
                f"{report.change_cell(comparison['latency_change_percent'])} | {arch_cells} | "
                f"{comparison['experiments']}/{comparison['release_experiments']}"
                f"{' *narrow*' if comparison['narrow'] else ''} | {comparison['failed']} |"
            )
        else:
            reason = candidate.get("no_baseline") or "no experiment in common with the release"
            lines.append(f"| {index} | {report.md(candidate['change'])} | {runs} | – | {report.md(reason)} | – | – |")
    if not candidates:
        lines.append("| – | No run with benchmark results since the release. | | | | | |")
    return "\n".join(lines) + "\n"


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    output = Path(os.environ.get("RELEASE_CANDIDATES_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    context, candidates = collect(repo)
    (output / "release-candidates.json").write_text(json.dumps(context, indent=2))
    text = summary(context, candidates)
    if summary_file := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_file, "a") as file:
            file.write(text)
    else:
        sys.stdout.write(text)
    print(f"{context['candidates_total']} candidate(s) from {context['runs_with_benchmarks']} run(s) written.")


if __name__ == "__main__":
    main()
