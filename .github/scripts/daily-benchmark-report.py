#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

import ast
import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from functools import cache
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BUILD_WORKFLOW = "build-and-benchmark.yml"
# version_job/version_pattern identify the dependency under test, and build_arg pins it in a
# repair test. When a workflow also runs other requests, all selector patterns must match its
# version job's log for a run to count as the nightly. image_pattern finds the benchmarked
# image there. Nightlies whose workflow does not exist yet are left out of the daily report.
# Job log lines start with a timestamp, and the xDiT patterns match a step's env listing.
NIGHTLIES = (
    {
        "id": "rocm",
        "name": "Nightly ROCm",
        "workflow": "nightly-rocm.yml",
        "framework": "xdit",
        "version_label": "ROCm nightly",
        "version_job": "Resolve latest ROCm nightly",
        # A TheRock wheel build such as 10.4.0a20261210; runs from before the switch to wheels
        # logged a deb release such as 20261124-45293646167, which no build accepts any more.
        "version_pattern": re.compile(
            r"(?:Newest ROCm build: `|Resolved ROCm nightly release: )(\d+\.\d+\.\d+a\d{8}|\d{8}-\d+)"
        ),
        "build_arg": "ROCM_WHEEL_VERSION",
    },
    {
        # xDiT's CI requests these runs through the xDiT Poller; its nightly benchmarks --tag nightly.
        "id": "xdit",
        "name": "Nightly xDiT",
        "workflow": "xdit-hardware-compat.yml",
        "framework": "xdit",
        "version_label": "xDiT commit",
        "version_job": "Prepare xDiT image tag",
        "version_pattern": re.compile(r"^\S+ +XDIT_SHA: ([0-9a-fA-F]{40})[ \t\r]*$", re.M),
        "selector": (re.compile(r"^\S+ +BENCHMARK_FLAGS: --tag nightly[ \t\r]*$", re.M),),
        "image_pattern": re.compile(r"^\S+ +IMAGE: (\S+)[ \t\r]*$", re.M),
        # Build and Benchmark tunes and benchmarks the temporary image before the final build.
        "image_suffix": "-temp",
        "build_arg": "XDIT_COMMIT",
        # The repository whose commits the versions are, for comparing two nightlies.
        "upstream": "xdit-project/xDiT",
    },
)
HIGHLIGHT_PERCENT = 5.0
# A nightly's slowdown of this much against a baseline gets a root-cause analysis in the triage;
# daily-benchmark-report.md names the same percentage.
DEEP_DIVE_PERCENT = 15.0
LOOKBACK_DAYS = 3
LOG_EXCERPT_CHARS = 30000
# Successful runs may skip benchmarking, so baselines search this many recent runs for latency results.
BASELINE_CANDIDATES = 5
# A single-run report is requested by the run itself, shortly before it completes.
RUN_WAIT_SECONDS = 15 * 60
RUN_POLL_SECONDS = 30
# Each benchmark job uploads <run number>-benchmarks-<arch>, a directory per experiment, and
# <run number>-versions-<arch>; only text files are kept, not the images and videos.
MAX_ARTIFACT_BYTES = 4 << 30
LOG_SUFFIXES = (".txt", ".json", ".log", ".csv")
MAX_LOG_BYTES = 64 << 20
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_COMMITS = 50
# The daily report shows each experiment's output images and video frames to the agent as JPEG
# previews. A static FFmpeg build, pinned by digest, makes them and measures luma in a container
# without network; its mounts must be under RUNNER_TEMP, which Docker can see on these runners.
FFMPEG_IMAGE = "mwader/static-ffmpeg:9.1-1@sha256:52d9dd0ea1d6521e6205634f27bb187860b1c5a4bb8f7f1279aded27184ae138"
FFMPEG_TIMEOUT = 300
MEDIA_KINDS = {".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image"} | dict.fromkeys(
    (".mp4", ".webm", ".mov", ".mkv", ".gif"), "video"
)
PREVIEW_SIDE = 1024
# Without FFmpeg, output images up to this size are shown as they are.
MAX_RAW_PREVIEW_BYTES = 16 << 20
# Input images are fetched only from Hugging Face, which hosts the configs' URLs, or from
# assets/data, which the image has as /app/data.
INPUT_IMAGE_HOSTS = ("huggingface.co", "hf.co")
ASSET_DATA = Path(__file__).resolve().parents[2] / "assets" / "data"
MAX_INPUT_IMAGE_BYTES = 32 << 20
# Hints for the agent; it still looks at every preview. Luma is limited range (16-235). CI videos
# take 0.6-1.3 bits per pixel per frame and change luma by 5-15 between frames; a noise video took
# 3.3. A noise PNG compressed as well as CI images, so images get no noise hint.
DARK_LUMA = 40
FLAT_LUMA_RANGE = 12
NOISE_VIDEO_BITS_PER_PIXEL = 2.5
FROZEN_LUMA_CHANGE = 0.5
# .ci/run.py logs the experiment's arguments to stdout.txt, one per line.
EXPERIMENT_ARGUMENT = re.compile(
    r"\]\s+(model|prompt|negative_prompt|input_images|height|width|num_frames|task): (.*?)\s*$"
)
LUMA = re.compile(r"lavfi\.signalstats\.(YMIN|YAVG|YMAX|YDIF)=([0-9.]+(?:e[-+]?[0-9]+)?)")
VIDEO_SIZE = re.compile(r"Stream #0:\d+.*?: Video: .*?, (\d+)x(\d+)")

LATENCY = re.compile(r"Median latency for (\S+): ([0-9]+(?:\.[0-9]+)?) seconds")
PLANNED = re.compile(r"##\[group\]Experiment \d+/\d+: (\S+)")
FAILED = re.compile(r"\bExperiment (\S+?) (?:failed\b|asked for )")
# run-benchmarks.sh logs the GPU's marketing name, which tells SKUs of one architecture apart.
GPU_MODEL = re.compile(r"\bGPU model: (.*\S)")
ARCH = re.compile(r"(?:^| / )(\S+) tuning and benchmarking$")
RELEASE = re.compile(r"^release/v(\d+)\.(\d+)$")
# The image builds call Trivy Review (AWF) as a job of this name, also from reusable workflows. A
# failure of its jobs is the review's, not the build's.
# GitHub appends a matrix job's values to its name, as in "Review Trivy findings (-amd64)".
TRIVY_REVIEW = re.compile(r"(^| / )Review Trivy findings( \([^)]*\))?( / |$)")
TITLE = re.compile(r"^Build and Benchmark (\S+)$")


@dataclass
class Benchmarks:
    latencies: dict = field(default_factory=dict)
    failed: set = field(default_factory=set)
    planned: set = field(default_factory=set)
    ambiguous: set = field(default_factory=set)
    gpus: dict = field(default_factory=dict)

    def keys(self):
        return self.planned | self.failed | self.ambiguous | set(self.latencies)


@dataclass
class Baseline:
    label: str
    run: dict | None
    data: Benchmarks | None
    error: str | None = None
    version: str | None = None
    hardware: dict | None = None


def gh(*args):
    return subprocess.run(["gh", *args], check=True, text=True, stdout=subprocess.PIPE).stdout


def api_pages(endpoint):
    return json.loads(gh("api", "--paginate", "--slurp", endpoint))


def api(endpoint):
    return json.loads(gh("api", endpoint))


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def day_window(now, previous=False):
    """The Europe/Helsinki day to report and its UTC bounds: today so far, or the whole previous day."""
    zone = ZoneInfo("Europe/Helsinki")
    day = now.astimezone(zone).date()
    if previous:
        day -= timedelta(days=1)
        end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
    else:
        end = now.astimezone(timezone.utc)
    start = datetime.combine(day, time.min, zone)
    return day, start.astimezone(timezone.utc), end


def release_version(branch):
    match = RELEASE.fullmatch(branch or "")
    return tuple(map(int, match.groups())) if match else None


def release_branches(branches):
    names = [branch["name"] for branch in branches if release_version(branch["name"])]
    return sorted(names, key=release_version, reverse=True)


def framework(run, default=None):
    match = TITLE.fullmatch(run.get("display_title") or "")
    return match.group(1).lower() if match else default


def nightly_for(run):
    return next((nightly for nightly in NIGHTLIES if run.get("path", "").endswith(f"/{nightly['workflow']}")), None)


def workflow_files(repo):
    pages = api_pages(f"repos/{repo}/actions/workflows?per_page=100")
    return {Path(workflow["path"]).name for page in pages for workflow in page["workflows"]}


def completed_run(repo, run_id):
    deadline = monotonic() + RUN_WAIT_SECONDS
    while (run := api(f"repos/{repo}/actions/runs/{run_id}"))["status"] != "completed":
        if monotonic() >= deadline:
            raise TimeoutError(f"Run {run_id} did not complete within {RUN_WAIT_SECONDS // 60} minutes.")
        sleep(RUN_POLL_SECONDS)
    return run


def recent_runs(repo, workflow, since):
    endpoint = f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=100&created={quote('>=' + since)}"
    return [run for page in api_pages(endpoint) for run in page["workflow_runs"]]


@cache
def successful_runs(repo, branch):
    endpoint = f"repos/{repo}/actions/workflows/{BUILD_WORKFLOW}/runs?per_page=50&status=success&branch={quote(branch, safe='')}"
    return api(endpoint)["workflow_runs"]


def is_trivy_review(job):
    return bool(TRIVY_REVIEW.search(job["name"]))


def jobs_for(repo, run_id):
    endpoint = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    return [job for page in api_pages(endpoint) for job in page["jobs"]]


def run_finished_at(run, jobs):
    completed = [timestamp(job["completed_at"]) for job in jobs if job.get("completed_at")]
    return max(completed) if completed else timestamp(run["updated_at"])


def parse_benchmarks(log):
    data = Benchmarks()
    for line in log.splitlines():
        arch = ARCH.search(line.split("\t", 1)[0])
        if not arch:
            continue
        arch = arch.group(1)
        if match := PLANNED.search(line):
            data.planned.add((arch, match.group(1)))
        elif match := FAILED.search(line):
            data.failed.add((arch, match.group(1)))
        elif match := GPU_MODEL.search(line):
            if match.group(1) != "unknown":
                data.gpus.setdefault(arch, set()).add(match.group(1))
        elif match := LATENCY.search(line):
            key, value = (arch, match.group(1)), float(match.group(2))
            if data.latencies.get(key, value) != value:
                data.ambiguous.add(key)
            data.latencies[key] = value
    for key in data.ambiguous:
        data.latencies.pop(key, None)
    return data


def log_for(repo, run_id, failed=False):
    try:
        return gh("run", "view", str(run_id), "--repo", repo, "--log-failed" if failed else "--log"), None
    except subprocess.CalledProcessError as error:
        return "", f"Log retrieval failed (gh exited {error.returncode})."


@cache
def benchmarks_for(repo, run_id):
    log, error = log_for(repo, run_id)
    return (None, error) if error else (parse_benchmarks(log), None)


@cache
def job_log(repo, job_id):
    try:
        return gh("api", f"repos/{repo}/actions/jobs/{job_id}/logs", "--allow-escape-sequences")
    except subprocess.CalledProcessError:
        return ""


def version_job_log(repo, jobs, nightly):
    job = next((job for job in jobs if job["name"] == nightly["version_job"]), None)
    return job_log(repo, job["id"]) if job else ""


def is_nightly_run(repo, nightly, jobs):
    selector = nightly.get("selector", ())
    if not selector:
        return True
    log = version_job_log(repo, jobs, nightly)
    return all(pattern.search(log) for pattern in selector)


def dependency_version(repo, jobs, nightly):
    match = nightly["version_pattern"].search(version_job_log(repo, jobs, nightly))
    return match.group(1).lower() if match else None


def benchmark_image(repo, jobs, nightly):
    if "image_pattern" not in nightly:
        return None
    match = nightly["image_pattern"].search(version_job_log(repo, jobs, nightly))
    return match.group(1) + nightly.get("image_suffix", "") if match else None


def benchmarked_baseline(repo, label, branch, fw, before=None):
    runs = sorted(
        (
            run
            for run in successful_runs(repo, branch)
            if run["conclusion"] == "success"
            and framework(run, "xdit") == fw
            and (before is None or timestamp(run["run_started_at"]) < before)
        ),
        key=lambda run: timestamp(run["run_started_at"]),
        reverse=True,
    )
    failed_logs = 0
    for run in runs[:BASELINE_CANDIDATES]:
        data, error = benchmarks_for(repo, run["id"])
        failed_logs += bool(error)
        if data and data.latencies:
            return Baseline(label, run, data, hardware=run_hardware(repo, run["id"]))
    message = f"No successful {fw} run with benchmark results on {branch}."
    if failed_logs:
        message += f" Logs could not be downloaded for {failed_logs} candidate run(s)."
    return Baseline(label, None, None, message)


def earlier_nightly_runs(repo, nightly, run):
    """Earlier successful runs of the nightly on the run's branch, newest first, with their jobs."""
    endpoint = (
        f"repos/{repo}/actions/workflows/{nightly['workflow']}/runs"
        f"?per_page=20&status=success&branch={quote(run['head_branch'], safe='')}"
    )
    candidates = sorted(
        (
            candidate
            for candidate in api(endpoint)["workflow_runs"]
            if timestamp(candidate["run_started_at"]) < timestamp(run["run_started_at"])
        ),
        key=lambda candidate: timestamp(candidate["run_started_at"]),
        reverse=True,
    )
    for previous in candidates:
        jobs = jobs_for(repo, previous["id"])
        if is_nightly_run(repo, nightly, jobs):
            yield previous, jobs


def nightly_baseline(repo, nightly, run):
    # Against the previous nightly, mostly the dependency under test has changed.
    failed_logs = 0
    for checked, (previous, jobs) in enumerate(earlier_nightly_runs(repo, nightly, run)):
        if checked >= BASELINE_CANDIDATES:
            break
        data, error = benchmarks_for(repo, previous["id"])
        failed_logs += bool(error)
        if data and data.latencies:
            return Baseline(
                "previous nightly",
                previous,
                data,
                version=dependency_version(repo, jobs, nightly),
                hardware=run_hardware(repo, previous["id"]),
            )
    message = f"No earlier successful {nightly['name']} run with benchmark results."
    if failed_logs:
        message += f" Logs could not be downloaded for {failed_logs} candidate run(s)."
    return Baseline("previous nightly", None, None, message)


@cache
def run_hardware(repo, run_id):
    """Each benchmarked architecture's GPU models, as the run logged them, and the runner it used."""
    data, _ = benchmarks_for(repo, run_id)
    data = data or Benchmarks()
    runners = {
        arch.group(1): job["runner_name"]
        for job in jobs_for(repo, run_id)
        if (arch := ARCH.search(job["name"])) and job.get("runner_name")
    }
    archs = set(runners) | set(data.gpus) | {arch for arch, _ in data.keys()}
    return {arch: {"gpus": sorted(data.gpus.get(arch, ())), "runner": runners.get(arch)} for arch in sorted(archs)}


def same_gpus(current, baseline):
    # Per architecture: whether both runs logged the same GPU models, or None when either logged none.
    return {
        arch: hardware["gpus"] == baseline[arch]["gpus"] if hardware["gpus"] and baseline[arch]["gpus"] else None
        for arch, hardware in current.items()
        if arch in baseline
    }


def hardware_text(hardware, current=None):
    differs = same_gpus(current or {}, hardware)
    parts = []
    for arch, each in hardware.items():
        text = f"{md(arch)}: {md(', '.join(each['gpus']) or 'GPU model not logged')}"
        if each["runner"]:
            text += f" on {md(each['runner'])}"
        if differs.get(arch) is False:
            text += " **(different GPU)**"
        parts.append(text)
    return "; ".join(parts) or "no benchmark jobs"


def release_baselines(repo, run, fw, releases):
    branch = run["head_branch"]
    previous = [name for name in releases if release_version(name) < release_version(branch)]
    prior_release = Baseline("previous release", None, None, f"No previous release branch has {fw} benchmark results.")
    for name in previous[:3]:
        if (candidate := benchmarked_baseline(repo, name, name, fw)).run:
            prior_release = candidate
            break
    prior_run = benchmarked_baseline(repo, f"previous {branch} run", branch, fw, timestamp(run["run_started_at"]))
    return [prior_release, prior_run]


def md(value):
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def change(new, old):
    if new is None or old is None or old == 0:
        return None
    return round((new - old) / old * 100, 2)


def change_cell(pct):
    if pct is None:
        return "—"
    if pct <= -HIGHLIGHT_PERCENT:
        return f"**{pct:+.2f}% 🏆**"
    if pct >= HIGHLIGHT_PERCENT:
        return f"**{pct:+.2f}% ⚠️**"
    return f"{pct:+.2f}%"


def current_cell(data, key):
    if key in data.failed:
        return "**FAILED**"
    if key in data.ambiguous:
        return "Ambiguous duplicate"
    value = data.latencies.get(key)
    return f"{value:.4f}" if value is not None else "N/A"


def benchmark_table(current, baselines, keys):
    if not keys:
        return "No benchmark experiments found in the run logs."
    header = "| GPU | Benchmark | Current (s) |" + "".join(f" {md(b.label)} (s) | Change |" for b in baselines)
    lines = [header, "| --- | --- | ---: |" + " ---: | ---: |" * len(baselines)]
    for key in sorted(keys):
        row = f"| {md(key[0])} | {md(key[1])} | {current_cell(current, key)} |"
        for baseline in baselines:
            old = baseline.data.latencies.get(key) if baseline.data else None
            new = None if key in current.failed else current.latencies.get(key)
            row += f" {f'{old:.4f}' if old is not None else 'N/A'} | {change_cell(change(new, old))} |"
        lines.append(row)
    return "\n".join(lines)


def highlights(current, baselines):
    lines = []
    for baseline in baselines:
        if not baseline.data:
            continue
        wins, losses = [], []
        for key in sorted(set(current.latencies) - current.failed):
            pct = change(current.latencies[key], baseline.data.latencies.get(key))
            if pct is None:
                continue
            entry = f"{md(key[1])} on {md(key[0])} ({pct:+.2f}%)"
            if pct <= -HIGHLIGHT_PERCENT:
                wins.append(entry)
            elif pct >= HIGHLIGHT_PERCENT:
                losses.append(entry)
        if wins:
            lines.append(
                f"🏆 **Victories vs {md(baseline.label)}** (≥{HIGHLIGHT_PERCENT:g}% faster): " + ", ".join(wins)
            )
        if losses:
            lines.append(
                f"⚠️ **Regressions vs {md(baseline.label)}** (≥{HIGHLIGHT_PERCENT:g}% slower): " + ", ".join(losses)
            )
    return lines


def baseline_lines(baselines, current_hardware=None):
    lines = []
    if current_hardware is not None:
        lines.append(f"- This run: {hardware_text(current_hardware)}")
    for baseline in baselines:
        if baseline.run:
            run = baseline.run
            line = f"- Baseline {md(baseline.label)}: [{md(run['head_branch'])} run #{run['run_number']}]({run['html_url']})"
            if baseline.version:
                line += f" · `{md(baseline.version)}`"
            if baseline.hardware is not None:
                line += f" · {hardware_text(baseline.hardware, current_hardware)}"
            lines.append(line)
        else:
            lines.append(f"- Baseline {md(baseline.label)}: **unavailable:** {baseline.error}")
    return ["\n".join(lines)]


STATUS_ICON = {"success": "✅", "cancelled": "⏹️"}


def outcome(run):
    if run["conclusion"] == "success":
        return "succeeded"
    return "cancelled" if run["conclusion"] == "cancelled" else "failed"


def counts_table(groups):
    lines = ["| Category | Runs | Succeeded | Failed | Cancelled |", "| --- | ---: | ---: | ---: | ---: |"]
    totals = [0, 0, 0, 0]
    for name, runs in groups:
        row = [len(runs)] + [sum(outcome(run) == kind for run in runs) for kind in ("succeeded", "failed", "cancelled")]
        totals = [a + b for a, b in zip(totals, row)]
        lines.append(f"| {md(name)} | " + " | ".join(map(str, row)) + " |")
    lines.append("| **All** | " + " | ".join(f"**{value}**" for value in totals) + " |")
    total, ok, failed, cancelled = totals
    return f"**{total} runs: {ok} succeeded, {failed} failed, {cancelled} cancelled.**", "\n".join(lines)


def select_runs(repo, runs, start, end):
    selected, in_progress = [], 0
    for run in runs:
        if timestamp(run["created_at"]) >= end:
            continue
        if run["status"] != "completed":
            in_progress += 1
            continue
        if timestamp(run["updated_at"]) < start:
            continue
        jobs = jobs_for(repo, run["id"])
        if start <= run_finished_at(run, jobs) < end:
            selected.append((run, jobs))
    return selected, in_progress


def failure_entry(repo, run, jobs, category, section, fw, current, extra):
    log, error = log_for(repo, run["id"], failed=True)
    return {
        "category": category,
        "section": section,
        "number": run["run_number"],
        "url": run["html_url"],
        "branch": run["head_branch"],
        "framework": fw,
        "conclusion": run["conclusion"],
        "jobs": [
            {
                "name": job["name"],
                "conclusion": job["conclusion"],
                "steps": [step["name"] for step in job.get("steps", []) if step["conclusion"] == "failure"],
            }
            for job in jobs
            if job["conclusion"] in ("failure", "timed_out", "action_required", "startup_failure")
        ],
        "failed_benchmarks": [f"{name} ({arch})" for arch, name in sorted(current.failed)],
        "log_excerpt": log[-LOG_EXCERPT_CHARS:],
        "log_truncated": len(log) > LOG_EXCERPT_CHARS,
        "log_error": error,
        **extra,
    }


@cache
def artifact_list(repo, run_id):
    try:
        return api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
    except subprocess.CalledProcessError:
        return None


@cache
def artifact_root():
    # Under RUNNER_TEMP, which Docker can mount on the self-hosted runners, unlike /tmp.
    root = Path(tempfile.mkdtemp(prefix="benchmark-artifacts-", dir=os.environ.get("RUNNER_TEMP") or None))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return root


@cache
def downloaded_artifact(repo, run_id, name):
    """Download a run's artifact once per process: (directory, None), or (None, why it is unavailable)."""
    if not SAFE_NAME.fullmatch(name):
        return None, f"Unexpected artifact name {name!r}."
    if problem := artifact_problem(artifact_list(repo, run_id), name):
        return None, problem
    target = artifact_root() / str(run_id) / name
    try:
        gh("run", "download", str(run_id), "--repo", repo, "--name", name, "--dir", str(target))
    except subprocess.CalledProcessError:
        shutil.rmtree(target, ignore_errors=True)
        return None, f"{name} could not be downloaded."
    return target, None


def artifact_problem(artifacts, name):
    artifact = next((each for each in artifacts or () if each["name"] == name), None)
    if artifacts is None:
        return "The run's artifacts could not be listed."
    if not artifact:
        return f"The run has no {name} artifact."
    if artifact["expired"]:
        return f"{name} has expired."
    if artifact["size_in_bytes"] > MAX_ARTIFACT_BYTES:
        return f"{name} is too large to download ({artifact['size_in_bytes']} bytes)."
    return None


def text_files(source):
    if not source.is_dir() or source.is_symlink():
        return []
    return sorted(
        entry
        for entry in source.iterdir()
        if entry.is_file()
        and not entry.is_symlink()
        and entry.name.endswith(LOG_SUFFIXES)
        and entry.stat().st_size <= MAX_LOG_BYTES
    )


def copy_files(files, target):
    for each in files:
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(each, target / each.name)
    return [str(target / each.name) for each in files]


def experiment_logs(repo, run, experiments, logs_dir):
    """Copy the experiments' logs out of the run's benchmark artifacts.

    Returns {"<experiment> (<arch>)": [paths] or "<why there are none>"}, or None without experiments.
    """
    if not experiments or logs_dir is None:
        return None
    found = {}
    for arch in sorted({arch for arch, _ in experiments}):
        names = sorted(name for each, name in experiments if each == arch)
        artifact_name = f"{run['run_number']}-benchmarks-{arch}"
        download, problem = downloaded_artifact(repo, run["id"], artifact_name)
        if problem:
            found.update({f"{name} ({arch})": problem for name in names})
            continue
        for name in names:
            logs = text_files(download / name) if SAFE_NAME.fullmatch(name) else []
            found[f"{name} ({arch})"] = copy_files(logs, logs_dir / f"run-{run['id']}" / arch / name) or (
                f"{artifact_name} has no logs for this experiment."
            )
    return found


def version_files(repo, run, archs, logs_dir):
    # Each benchmark job records the image's repository commit and installed ROCm packages.
    found = {}
    for arch in sorted(archs):
        artifact_name = f"{run['run_number']}-versions-{arch}"
        download, problem = downloaded_artifact(repo, run["id"], artifact_name)
        if problem:
            found[arch] = problem
        else:
            target = logs_dir / f"run-{run['id']}" / arch / "_versions"
            found[arch] = copy_files(text_files(download), target) or f"{artifact_name} has no version files."
    return found


def ffmpeg(args, mount=None, data=None):
    command = ["docker", "run", "--rm", "--network", "none"]
    if data is not None:
        command.append("--interactive")
    if mount is not None:
        command += ["--mount", f"type=bind,src={mount},dst=/m,readonly"]
    return subprocess.run(
        [*command, FFMPEG_IMAGE, "-hide_banner", *(["-nostdin"] if data is None else []), *args],
        input=data,
        capture_output=True,
        timeout=FFMPEG_TIMEOUT,
        check=True,
    )


@cache
def ffmpeg_problem():
    try:
        ffmpeg(["-version"])
    except (OSError, subprocess.SubprocessError) as error:
        return f"FFmpeg could not run in Docker ({type(error).__name__}); previews are limited."
    return None


def ffmpeg_error(error):
    if isinstance(error, subprocess.CalledProcessError):
        lines = (error.stderr or b"").decode(errors="replace").strip().splitlines()
        return f"FFmpeg failed: {lines[-1] if lines else f'exit {error.returncode}'}"
    return f"FFmpeg failed: {type(error).__name__}"


def jpegs(data):
    # FFmpeg's MJPEG frames have no thumbnails, so each one ends at the first end-of-image marker.
    parts = data.split(b"\xff\xd9")
    return [part + b"\xff\xd9" for part in parts if part.startswith(b"\xff\xd8")]


SCALE = f"scale=w={PREVIEW_SIDE}:h={PREVIEW_SIDE}:force_original_aspect_ratio=decrease"
JPEG_OUTPUT = ["-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "pipe:1"]


def luma(stderr):
    """Each frame's luma statistics, and the video size, from FFmpeg's signalstats output."""
    frames = []
    for line in stderr.splitlines():
        if re.search(r"\] frame:\d+ ", line):
            frames.append({})
        elif (match := LUMA.search(line)) and frames:
            frames[-1][match.group(1)] = float(match.group(2))
    size = VIDEO_SIZE.search(stderr)
    return frames, (int(size.group(1)), int(size.group(2))) if size else None


def describe_output(path, previews):
    """Measure one output image or video and write its previews; returns its entry for the agent."""
    kind = MEDIA_KINDS[path.suffix.lower()]
    entry = {"file": path.name, "kind": kind, "bytes": path.stat().st_size, "flags": [], "previews": []}
    if problem := ffmpeg_problem():
        entry["error"] = problem
        if kind == "image" and entry["bytes"] <= MAX_RAW_PREVIEW_BYTES:
            previews.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, previews / path.name)
            entry["previews"].append({"path": str(previews / path.name), "frame": 0})
        return entry
    split = f"[0:v]split=2[s][p];[s]signalstats,metadata=print[stats];[p]{SCALE}[preview]"
    try:
        if kind == "image":
            result = ffmpeg(
                ["-i", f"/m/{path.name}", "-filter_complex", split, "-map", "[stats]", "-f", "null", "-"]
                + ["-map", "[preview]", "-frames:v", "1", *JPEG_OUTPUT],
                mount=path.parent,
            )
            frames, size = luma(result.stderr.decode(errors="replace"))
            shown, images = [0], jpegs(result.stdout)[:1]
        else:
            result = ffmpeg(
                ["-i", f"/m/{path.name}", "-vf", "signalstats,metadata=print", "-f", "null", "-"], mount=path.parent
            )
            frames, size = luma(result.stderr.decode(errors="replace"))
            shown = sorted({0, len(frames) // 2, max(len(frames) - 1, 0)})
            select = "+".join(f"eq(n,{index})" for index in shown)
            result = ffmpeg(
                ["-i", f"/m/{path.name}", "-vf", f"select='{select}',{SCALE}", "-fps_mode", "passthrough"]
                + JPEG_OUTPUT,
                mount=path.parent,
            )
            images = jpegs(result.stdout)
    except (OSError, subprocess.SubprocessError) as error:
        entry["error"] = ffmpeg_error(error)
        return entry
    previews.mkdir(parents=True, exist_ok=True)
    for index, image in zip(shown, images):
        target = previews / (f"{path.stem}.jpg" if kind == "image" else f"{path.stem}-frame{index:04d}.jpg")
        target.write_bytes(image)
        entry["previews"].append({"path": str(target), "frame": index})
    entry["frames"] = len(frames)
    if size:
        entry["width"], entry["height"] = size
    if not frames or not size:
        entry["error"] = "FFmpeg reported no frames."
        return entry
    dark = sum(frame.get("YMAX", 255) <= DARK_LUMA for frame in frames)
    flat = sum(
        frame.get("YMAX", 255) > DARK_LUMA and frame.get("YMAX", 255) - frame.get("YMIN", 0) <= FLAT_LUMA_RANGE
        for frame in frames
    )
    entry["luma"] = {
        key.lower(): round(sum(frame.get(key, 0) for frame in frames) / len(frames), 1)
        for key in ("YMIN", "YAVG", "YMAX")
    }
    if dark:
        entry["flags"].append(f"black: {dark} of {len(frames)} frame(s) have no luma above {DARK_LUMA}")
    if flat:
        entry["flags"].append(f"flat: {flat} of {len(frames)} frame(s) are one flat colour")
    if kind == "video":
        bits = entry["bytes"] * 8 / (size[0] * size[1] * len(frames))
        entry["video_bits_per_pixel"] = round(bits, 3)
        changes = [frame["YDIF"] for frame in frames[1:] if "YDIF" in frame]
        if changes:
            entry["luma"]["change_between_frames"] = round(sum(changes) / len(changes), 2)
            if sum(changes) / len(changes) <= FROZEN_LUMA_CHANGE:
                entry["flags"].append("frozen: the frames hardly change")
        if bits >= NOISE_VIDEO_BITS_PER_PIXEL:
            entry["flags"].append(f"noise-like: the video hardly compresses ({bits:.2f} bits per pixel per frame)")
    return entry


def experiment_arguments(stdout):
    """The model, prompt and input images an experiment ran with, from its stdout.txt."""
    found = {}
    try:
        lines = stdout.read_text(errors="replace").splitlines() if stdout.is_file() else []
    except OSError:
        lines = []
    for line in lines:
        if (match := EXPERIMENT_ARGUMENT.search(line)) and match.group(1) not in found:
            try:
                value = ast.literal_eval(match.group(2))
            except (ValueError, SyntaxError):
                value = match.group(2)
            if isinstance(value, list) and len(value) == 1 and match.group(1) in ("prompt", "negative_prompt"):
                value = value[0]
            found[match.group(1)] = value
    return found


def fetch_input_image(source):
    """The bytes of an input image named in an experiment's arguments, or why they were not fetched."""
    if source.startswith("/app/data/"):
        name = source.removeprefix("/app/data/")
        path = ASSET_DATA / name
        if not SAFE_NAME.fullmatch(name) or not path.is_file():
            return None, "Not in this checkout's assets/data."
        return path.read_bytes()[: MAX_INPUT_IMAGE_BYTES + 1], None
    url = urlparse(source)
    host = url.hostname or ""
    if url.scheme != "https" or not any(host == each or host.endswith(f".{each}") for each in INPUT_IMAGE_HOSTS):
        return None, "Only Hugging Face URLs and /app/data files are fetched."
    try:
        with urlopen(Request(source, headers={"User-Agent": "daily-benchmark-report"}), timeout=60) as response:
            return response.read(MAX_INPUT_IMAGE_BYTES + 1), None
    except (OSError, ValueError) as error:
        return None, f"Download failed: {error}"


@cache
def input_image_preview(source, previews):
    data, problem = fetch_input_image(source)
    if problem:
        return {"source": source, "error": problem}
    if len(data) > MAX_INPUT_IMAGE_BYTES:
        return {"source": source, "error": f"Larger than {MAX_INPUT_IMAGE_BYTES >> 20} MiB."}
    previews.mkdir(parents=True, exist_ok=True)
    target = previews / f"input-{len(list(previews.iterdir())):02d}.jpg"
    if problem := ffmpeg_problem():
        suffix = Path(urlparse(source).path).suffix.lower()
        if MEDIA_KINDS.get(suffix) != "image":
            return {"source": source, "error": problem}
        target = target.with_suffix(suffix)
        target.write_bytes(data)
        return {"source": source, "preview": str(target), "note": problem}
    try:
        result = ffmpeg(["-i", "pipe:0", "-vf", SCALE, "-frames:v", "1", *JPEG_OUTPUT], data=data)
    except (OSError, subprocess.SubprocessError) as error:
        return {"source": source, "error": ffmpeg_error(error)}
    if not (images := jpegs(result.stdout)):
        return {"source": source, "error": "FFmpeg produced no preview."}
    target.write_bytes(images[0])
    return {"source": source, "preview": str(target)}


def run_media(repo, run, section, current, media_dir):
    """Every experiment's outputs in the run's benchmark artifacts, with previews for the agent."""
    entry = {
        "section": section,
        "number": run["run_number"],
        "url": run["html_url"],
        "branch": run["head_branch"],
        "experiments": [],
    }
    for arch in sorted({arch for arch, _ in current.keys()}):
        download, problem = downloaded_artifact(repo, run["id"], f"{run['run_number']}-benchmarks-{arch}")
        if problem:
            entry.setdefault("errors", []).append(problem)
            continue
        for directory in sorted(download.iterdir()):
            if not directory.is_dir() or directory.is_symlink() or not SAFE_NAME.fullmatch(directory.name):
                continue
            previews = media_dir / f"run-{run['id']}" / arch / directory.name
            arguments = experiment_arguments(directory / "stdout.txt")
            outputs = [
                describe_output(path, previews)
                for path in sorted(directory.iterdir())
                if path.is_file() and not path.is_symlink() and path.suffix.lower() in MEDIA_KINDS
            ]
            images = arguments.pop("input_images", None) or []
            entry["experiments"].append(
                {
                    "arch": arch,
                    "experiment": directory.name,
                    **arguments,
                    "input_images": [
                        input_image_preview(source, media_dir / "inputs")
                        for source in (images if isinstance(images, list) else [images])
                        if isinstance(source, str)
                    ],
                    "outputs": outputs,
                    **({} if outputs else {"note": "No output files; the experiment failed or wrote none."}),
                }
            )
    return entry


def commit_list(compare):
    return [
        {"sha": commit["sha"][:12], "message": (commit["commit"]["message"].splitlines() or [""])[0]}
        for commit in compare["commits"][-MAX_COMMITS:]
    ]


def commits_between(repo, base, head):
    """The commits head has and base lacks, and the other way round, with the files they change."""
    if not base or not head:
        return None
    if base == head:
        return {"status": "identical", "commits": [], "baseline_only_commits": [], "files": []}
    try:
        compare = api(f"repos/{repo}/compare/{base}...{head}")
        # A newer baseline, such as a release branch, can have commits the run lacks.
        reverse = api(f"repos/{repo}/compare/{head}...{base}") if compare["behind_by"] else None
    except subprocess.CalledProcessError:
        return {"error": f"{repo} could not compare {base} with {head}."}
    return {
        "status": compare["status"],
        "ahead_by": compare["ahead_by"],
        "behind_by": compare["behind_by"],
        "commits": commit_list(compare),
        "baseline_only_commits": commit_list(reverse) if reverse else [],
        "files": sorted(
            {changed["filename"] for each in (compare, reverse) if each for changed in each.get("files", [])}
        )[:200],
    }


def regression_entry(repo, run, nightly, version, current, baselines, current_hardware, logs_dir):
    """The context for analysing a nightly's slowdowns of DEEP_DIVE_PERCENT or more, or None without any."""
    measured = sorted(set(current.latencies) - current.failed)
    changes = {}
    for baseline in baselines:
        if baseline.data:
            for key in measured:
                if (pct := change(current.latencies[key], baseline.data.latencies.get(key))) is not None:
                    changes.setdefault(key, {})[baseline.label] = pct
    slow = sorted(
        (key for key, pcts in changes.items() if max(pcts.values()) >= DEEP_DIVE_PERCENT),
        key=lambda key: -max(changes[key].values()),
    )
    if not slow:
        return None
    archs = sorted({arch for arch, _ in slow})
    compared = []
    for baseline in baselines:
        if not baseline.data:
            continue
        # Only a baseline that the slowdown shows against gets its logs downloaded.
        against = {key for key in slow if changes[key].get(baseline.label, 0) >= DEEP_DIVE_PERCENT}
        entry = {
            "label": baseline.label,
            "number": baseline.run["run_number"],
            "url": baseline.run["html_url"],
            "head_sha": baseline.run["head_sha"],
            "version": baseline.version,
            "hardware": baseline.hardware,
            "same_gpus": same_gpus(current_hardware, baseline.hardware or {}),
            "repository_changes": commits_between(repo, baseline.run["head_sha"], run["head_sha"]),
            "logs": experiment_logs(repo, baseline.run, against, logs_dir),
            "versions": version_files(repo, baseline.run, {arch for arch, _ in against}, logs_dir),
        }
        if nightly.get("upstream") and baseline.version and version:
            entry["dependency_changes"] = commits_between(nightly["upstream"], baseline.version, version)
        compared.append(entry)
    return {
        "section": nightly["name"],
        "number": run["run_number"],
        "url": run["html_url"],
        "head_sha": run["head_sha"],
        "dependency": {"label": nightly["version_label"], "version": version},
        "hardware": current_hardware,
        "baselines": compared,
        "regressions": [
            {
                "arch": arch,
                "benchmark": name,
                "current_seconds": current.latencies[(arch, name)],
                "change_percent": changes[(arch, name)],
            }
            for arch, name in slow
        ],
        # Every comparable experiment on those architectures, to tell a general slowdown from a specific one.
        "all_changes": {arch: {name: pcts for (each, name), pcts in changes.items() if each == arch} for arch in archs},
        "logs": experiment_logs(repo, run, set(slow), logs_dir),
        "versions": version_files(repo, run, archs, logs_dir),
    }


def classify(items, default_branch, nightlies):
    # Nightly workflows run on other branches are watched by hand, so they are reported like build runs.
    release, development = [], []
    nightly_runs = {nightly["workflow"]: [] for nightly in nightlies}
    for item in items:
        run = item[0]
        nightly = nightly_for(run)
        if nightly and nightly["workflow"] in nightly_runs and run["head_branch"] == default_branch:
            nightly_runs[nightly["workflow"]].append(item)
        elif release_version(run["head_branch"]):
            release.append(item)
        else:
            development.append(item)
    return release, [(nightly, nightly_runs[nightly["workflow"]]) for nightly in nightlies], development


def run_heading(run, fw, extra=""):
    icon = STATUS_ICON.get(run["conclusion"], "❌")
    return (
        f"\n### {icon} [{md(run['head_branch'])} · {md(fw or 'unknown framework')} · run #{run['run_number']}]"
        f"({run['html_url']}) — {md(run['conclusion'])}{extra}"
    )


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ.get("RUN_ID", "").strip()
    releases = release_branches(
        [branch for page in api_pages(f"repos/{repo}/branches?per_page=100") for branch in page]
    )
    newest_release = releases[0] if releases else None
    default_branch = api(f"repos/{repo}")["default_branch"]

    if run_id:
        if not run_id.isdigit():
            raise ValueError(f"RUN_ID must be a workflow run ID, got {run_id!r}.")
        run = completed_run(repo, run_id)
        jobs = jobs_for(repo, run["id"])
        items, in_progress = [(run, jobs)], 0
        # A run of a nightly's workflow that is not the nightly itself is reported like a build run.
        nightlies = [
            nightly for nightly in NIGHTLIES if nightly is nightly_for(run) and is_nightly_run(repo, nightly, jobs)
        ]
        report = [
            f"# Build and benchmark report - run #{run['run_number']}",
            f"[{md(run['display_title'])}]({run['html_url']}) on `{md(run['head_branch'])}` — {md(run['conclusion'])}.",
        ]
    else:
        day, start, end = day_window(datetime.now(timezone.utc), os.environ.get("PREVIOUS_DAY") == "true")
        since = (start - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
        existing = workflow_files(repo)
        nightlies = [nightly for nightly in NIGHTLIES if nightly["workflow"] in existing]
        items, in_progress = select_runs(repo, recent_runs(repo, BUILD_WORKFLOW, since), start, end)
        for nightly in nightlies:
            selected, pending = select_runs(repo, recent_runs(repo, nightly["workflow"], since), start, end)
            items += [(run, jobs) for run, jobs in selected if is_nightly_run(repo, nightly, jobs)]
            in_progress += pending
        report = [
            f"# Daily build and benchmark report - {day} (Europe/Helsinki)",
            f"Runs completed from {start.isoformat()} through {end.isoformat()} (exclusive).",
        ]
    release_runs, nightly_runs, dev_runs = classify(items, default_branch, nightlies)

    if not run_id:
        report.extend(
            counts_table(
                [("Release branches", [run for run, _ in release_runs])]
                + [(nightly["name"], [run for run, _ in selected]) for nightly, selected in nightly_runs]
                + [("Development branches", [run for run, _ in dev_runs])]
            )
        )
    if in_progress:
        report.append(f"{in_progress} run(s) still in progress are not included.")
    report.append(
        "Latency change is relative to the baseline; negative is faster. "
        f"Changes of {HIGHLIGHT_PERCENT:g}% or more are highlighted (🏆 faster, ⚠️ slower). "
        "Comparisons only use runs of the same framework."
    )

    failures = []
    regressions = []
    media = []
    output = Path(os.environ.get("BENCHMARK_REPORT_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    # The runner can keep /tmp between jobs, so an earlier run's logs and previews are removed.
    regression_logs = output / "regression-logs"
    media_dir = output / "benchmark-media"
    for stale in (regression_logs, media_dir):
        if stale.is_symlink() or stale.is_file():
            stale.unlink()
        elif stale.exists():
            shutil.rmtree(stale)

    def check_outputs(run, section, current):
        if current.keys():
            media.append(run_media(repo, run, section, current, media_dir))
            report.append("Its outputs are checked in the triage below.")

    if release_runs or not run_id:
        report.append("\n## Release branches")
    if not release_runs and not run_id:
        report.append("No release branch runs completed in this period.")
    for run, jobs in sorted(
        release_runs, key=lambda item: (release_version(item[0]["head_branch"]), item[0]["run_number"]), reverse=True
    ):
        fw = framework(run, "xdit")
        report.append(run_heading(run, fw))
        if run["conclusion"] == "cancelled":
            report.append("Cancelled; not analysed.")
            continue
        current, error = benchmarks_for(repo, run["id"])
        if error:
            report.append(f"**Benchmark results unavailable:** {error}")
            current = Benchmarks()
        baselines = release_baselines(repo, run, fw, releases)
        report.extend(baseline_lines(baselines, run_hardware(repo, run["id"]) if current.keys() else None))
        if current.keys():
            report.extend(highlights(current, baselines))
            keys = current.keys().union(*(baseline.data.keys() for baseline in baselines if baseline.data))
            report.append(benchmark_table(current, baselines, keys))
        else:
            report.append("**No benchmarks ran in this run**, so there is nothing to compare.")
        check_outputs(run, "Release branches", current)
        if run["conclusion"] != "success":
            failures.append(failure_entry(repo, run, jobs, "release", "Release branches", fw, current, {}))
            report.append("Failure triage follows below.")

    def compatibility_section(title, runs, category, nightly=None):
        if not runs and run_id:
            return
        report.append(f"\n## {title}")
        if not runs:
            report.append("No runs completed in this period.")
        for run, jobs in sorted(runs, key=lambda item: item[0]["run_number"], reverse=True):
            fw = nightly["framework"] if nightly else framework(run, "xdit")
            extra = {}
            heading = ""
            if nightly:
                version = dependency_version(repo, jobs, nightly)
                extra["dependency"] = {"label": nightly["version_label"], "version": version}
                heading = f" · {nightly['version_label']} `{md(version or 'unknown')}`"
            report.append(run_heading(run, fw, heading))
            if run["conclusion"] == "cancelled":
                report.append("Cancelled; not analysed.")
                continue
            current, error = benchmarks_for(repo, run["id"])
            if error:
                report.append(f"**Benchmark results unavailable:** {error}")
                current = Benchmarks()
            baselines = [
                benchmarked_baseline(repo, newest_release, newest_release, fw)
                if newest_release
                else Baseline("release", None, None, "No release branch found.")
            ]
            if nightly:
                baselines.append(nightly_baseline(repo, nightly, run))
            current_hardware = run_hardware(repo, run["id"]) if current.keys() else None
            report.extend(baseline_lines(baselines, current_hardware))
            report.extend(highlights(current, baselines))
            report.append(benchmark_table(current, baselines, current.keys()))
            if nightly and current.latencies:
                entry = regression_entry(
                    repo, run, nightly, version, current, baselines, current_hardware, regression_logs
                )
                if entry:
                    regressions.append(entry)
                    report.append(f"Slowdowns of {DEEP_DIVE_PERCENT:g}% or more are analysed in the triage below.")
            check_outputs(run, title, current)
            if run["conclusion"] != "success":
                if nightly:
                    extra["last_success"] = last_nightly_success(repo, nightly, run)
                failures.append(failure_entry(repo, run, jobs, category, title, fw, current, extra))
                report.append("Failure triage follows below.")

    for nightly, selected in nightly_runs:
        compatibility_section(nightly["name"], selected, "nightly", nightly)
    compatibility_section("Development branches", dev_runs, "development")

    (output / "benchmark-failures.json").write_text(json.dumps(failures, indent=2))
    (output / "benchmark-regressions.json").write_text(json.dumps(regressions, indent=2))
    (output / "benchmark-media.json").write_text(json.dumps(media, indent=2))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary_file:
        summary_file.write("\n\n".join(report) + "\n")


def last_nightly_success(repo, nightly, run):
    for previous, jobs in earlier_nightly_runs(repo, nightly, run):
        return {
            "number": previous["run_number"],
            "url": previous["html_url"],
            "head_sha": previous["head_sha"],
            "version": dependency_version(repo, jobs, nightly),
            "image": benchmark_image(repo, jobs, nightly),
        }
    return None


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print(f"::error::Daily report data collection failed: {error}", file=sys.stderr)
        raise
