#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

"""Condense the results of an xDiT hardware run into a small report for the xDiT side.

xDiT follows this run through the public Actions API, but downloading its artifacts, which hold
gigabytes of benchmark outputs, is not practical there. This script reads them here and writes
to OUTPUT_DIR:

  report.json  the results as data
  summary.md   Markdown for a step summary
  log.txt      plain-text lines for a job log

It reads, from ARTIFACTS_DIR, one directory per artifact as actions/download-artifact writes them:

  miopen-report-<run>-miopen-<arch>/report.json   MIOpen tuning report
  <run>-benchmarks-<arch>/                         experiment_plan.json, results.csv, <experiment>/stderr.txt
  <run>-xdit-hw-tests-<arch>-<suite>/<suite>.xml   JUnit report of an accelerator test suite

and, from JOBS_DIR, jobs.json listing the failed jobs of this run, with <job id>.log and
<job id>.annotations.json for each.

All of it is written by the code under test or contains its output, so it is read as untrusted
data: file sizes are capped, names are validated before they become paths, and text is stripped
of control characters and escaped for the Markdown it lands in.

Expects env vars: ARTIFACTS_DIR, JOBS_DIR, OUTPUT_DIR, RUN_NUMBER, ARCHITECTURES, RUN_BENCHMARKS,
RUN_TESTS.
"""

import csv
import html
import io
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SUITES = {"single": "single-GPU tests", "multi": "multi-GPU tests"}
FIND_DB = "ufdb.txt"
PERF_DB = "udb.txt"

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_LOG_BYTES = 128 * 1024 * 1024
STDERR_TAIL_BYTES = 64 * 1024
MAX_TEXT = 300
MAX_LISTED = 20
MAX_EXPERIMENTS = 200
DETAIL_LINES = 25
LOG_LINES = 10

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ARCH = re.compile(r"^gfx[0-9a-z]+$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MARKDOWN = re.compile(r"([\\`*_\[\]|~#])")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
EXCEPTION = re.compile(r"^(?:E\s+)?([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Failed|Failure|Timeout)\b.*)$")


def clean(value: Any, limit: int = MAX_TEXT, keep_indent: bool = False) -> str:
    """Return one line of text without escape sequences or control characters, at most `limit` long."""
    text = CONTROL.sub(" ", ANSI.sub("", str(value).expandtabs(4)))
    text = text.rstrip() if keep_indent else text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def md(value: Any, limit: int = MAX_TEXT) -> str:
    """Return text that renders literally in a Markdown table cell or paragraph."""
    return MARKDOWN.sub(r"\\\1", html.escape(clean(value, limit)))


def pre(lines: Iterable[str]) -> List[str]:
    """Return a <pre> block; its lines are escaped as HTML, so none of it is read as Markdown."""
    return ["<pre>", *(html.escape(clean(line, keep_indent=True)) for line in lines), "</pre>"]


def capitalized(text: str) -> str:
    return text[:1].upper() + text[1:]


def read_text(path: Path, limit: int = MAX_FILE_BYTES, tail: bool = False) -> Optional[str]:
    """Read a regular file, or only its last `limit` bytes with `tail`; None if absent or too large."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        size = path.stat().st_size
        if size > limit and not tail:
            return None
        with path.open("rb") as handle:
            if size > limit:
                handle.seek(size - limit)
            return handle.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return None


def read_json(path: Path) -> Any:
    text = read_text(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def as_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def exception_line(lines: List[str]) -> Optional[str]:
    """Return the last line that looks like a Python exception, e.g. 'RuntimeError: ...'."""
    for line in reversed(lines):
        match = EXCEPTION.match(line.strip())
        if match:
            return clean(match.group(1))
    return None


def last_lines(text: str, count: int) -> List[str]:
    lines = [clean(line, keep_indent=True) for line in text.splitlines()]
    return [line for line in lines if line.strip()][-count:]


def read_tuning(directory: Path) -> Dict[str, Any]:
    report = read_json(directory / "report.json")
    if not isinstance(report, dict):
        return {"status": "unreadable"}

    def section(value: Any) -> Dict[str, Any]:
        return value if isinstance(value, dict) else {}

    plan = section(section(report.get("plan")).get("counts"))
    tuning = section(report.get("tuning"))
    diff = section(section(report.get("db")).get("diff"))

    def changes(suffix: str) -> Dict[str, int]:
        entry = section(diff.get(suffix))
        return {
            key: len(entry[key]) if isinstance(entry.get(key), list) else 0 for key in ("added", "replaced", "removed")
        }

    def messages(name: str) -> List[str]:
        value = report.get(name)
        return [clean(item) for item in value[:MAX_LISTED]] if isinstance(value, list) else []

    return {
        "status": clean(report.get("status") or "unknown", 40),
        "tuned": as_int(plan.get("tune")),
        "already_tuned": as_int(plan.get("skip")),
        "rejected": as_int(plan.get("reject")),
        "succeeded": as_int(tuning.get("succeeded")),
        "failed": as_int(tuning.get("failed")),
        "find_db": changes(FIND_DB),
        "perf_db": changes(PERF_DB),
        "errors": messages("errors"),
        "warnings": messages("warnings"),
    }


def read_benchmarks(directory: Path) -> Dict[str, Any]:
    plan = read_json(directory / "experiment_plan.json")
    planned = None
    if isinstance(plan, list):
        planned = [entry["name"] for entry in plan if isinstance(entry, dict) and isinstance(entry.get("name"), str)]

    latencies: Dict[str, float] = {}
    text = read_text(directory / "results.csv")
    if text is not None:
        for row in csv.DictReader(io.StringIO(text)):
            name, latency = row.get("model"), as_float(row.get("performance"))
            if isinstance(name, str) and row.get("metric") == "latency" and latency is not None:
                latencies[name] = latency

    if planned == [] and not latencies:
        return {"status": "nothing_matched", "experiments": []}
    names = list(planned or [])
    names += [name for name in latencies if name not in names]
    if not names:
        return {"status": "unreadable"}

    experiments = []
    for name in names[:MAX_EXPERIMENTS]:
        if name in latencies:
            experiments.append({"name": clean(name), "latency_s": latencies[name]})
            continue
        tail: List[str] = []
        # The name becomes a path only when it cannot leave the artifact directory.
        if NAME.match(name):
            stderr = read_text(directory / name / "stderr.txt", STDERR_TAIL_BYTES, tail=True)
            tail = last_lines(stderr, DETAIL_LINES) if stderr else []
        reason = exception_line(tail) or (clean(tail[-1]) if tail else "no result was recorded")
        experiments.append({"name": clean(name), "failed": True, "reason": reason, "stderr_tail": tail})
    return {"status": "complete", "experiments": experiments}


def read_tests(path: Path) -> Dict[str, Any]:
    text = read_text(path)
    try:
        root = ET.fromstring(text) if text is not None else None
    except ET.ParseError:
        root = None
    if root is None:
        return {"status": "unreadable"}

    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    totals = {
        key: sum(as_int(suite.get(key)) or 0 for suite in suites) for key in ("tests", "failures", "errors", "skipped")
    }
    seconds = sum(as_float(suite.get("time")) or 0.0 for suite in suites)

    failures = []
    for case in root.iter("testcase"):
        element = case.find("failure")
        if element is None:
            element = case.find("error")
        if element is None:
            continue
        module = (case.get("classname") or "").rsplit(".", 1)[-1]
        name = f"{module}::{case.get('name') or ''}" if module else case.get("name") or "unknown test"
        message = (element.get("message") or "").strip()
        tail = last_lines(element.text or message, DETAIL_LINES)
        summary = exception_line(tail) or clean(message.splitlines()[0] if message else (tail[-1] if tail else ""))
        failures.append({"test": clean(name), "error": summary or element.tag, "detail": tail})

    return {
        "status": "complete",
        "passed": max(totals["tests"] - totals["failures"] - totals["errors"] - totals["skipped"], 0),
        "failed": totals["failures"] + totals["errors"],
        "skipped": totals["skipped"],
        "seconds": round(seconds),
        "failures": failures[:MAX_LISTED],
        "unlisted_failures": max(len(failures) - MAX_LISTED, 0),
    }


def read_failed_jobs(jobs_dir: Path) -> List[Dict[str, Any]]:
    jobs = read_json(jobs_dir / "jobs.json")
    if not isinstance(jobs, list):
        return []
    result = []
    for job in jobs[:MAX_LISTED]:
        job_id = as_int(job.get("id")) if isinstance(job, dict) else None
        if job_id is None:
            continue
        lines: List[str] = []
        log = read_text(jobs_dir / f"{job_id}.log", MAX_LOG_BYTES, tail=True)
        if log is not None:
            # The output of the failing step ends where the runner reports the first error.
            before: List[str] = []
            for raw in log.splitlines():
                line = TIMESTAMP.sub("", ANSI.sub("", raw))
                if line.startswith("##[error]"):
                    lines = [clean(item, keep_indent=True) for item in before[-DETAIL_LINES:]]
                    lines.append(clean("Error: " + line[len("##[error]") :]))
                    break
                if line.strip() and not line.startswith(("##[group]", "##[endgroup]")):
                    before.append(line)
        annotations = read_json(jobs_dir / f"{job_id}.annotations.json")
        messages = [
            clean(item.get("message"))
            for item in (annotations if isinstance(annotations, list) else [])
            if isinstance(item, dict) and item.get("annotation_level") == "failure"
        ]
        result.append(
            {
                "name": clean(job.get("name") or "unknown job"),
                "conclusion": clean(job.get("conclusion") or "failure", 40),
                "step": clean(job.get("step") or ""),
                "log_tail": [line for line in lines if line.strip()],
                "annotations": messages[:5],
            }
        )
    return result


def duration(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def number(value: Optional[int]) -> str:
    return "?" if value is None else str(value)


def changes_text(changes: Dict[str, int]) -> str:
    return ", ".join(f"{number(changes.get(key))} {key}" for key in ("added", "replaced", "removed"))


def tuning_text(tuning: Dict[str, Any]) -> str:
    if tuning["status"] == "missing":
        return "no report"
    if tuning["status"] == "unreadable":
        return "the report could not be read"
    return (
        f"{tuning['status']}; {number(tuning['succeeded'])} tuned, {number(tuning['failed'])} failed, "
        f"{number(tuning['already_tuned'])} already tuned, {number(tuning['rejected'])} rejected; "
        f"Find DB: {changes_text(tuning['find_db'])}; Perf DB: {changes_text(tuning['perf_db'])}"
    )


def benchmarks_text(benchmarks: Dict[str, Any]) -> str:
    status = benchmarks["status"]
    if status == "missing":
        return "no results"
    if status == "unreadable":
        return "the results could not be read"
    if status == "nothing_matched":
        return "no benchmark configuration matched the selection"
    experiments = benchmarks["experiments"]
    succeeded = sum(1 for entry in experiments if not entry.get("failed"))
    return f"{succeeded} of {len(experiments)} succeeded"


def tests_text(tests: Dict[str, Any]) -> str:
    if tests["status"] == "missing":
        return "no report"
    if tests["status"] == "unreadable":
        return "the report could not be read"
    return f"{tests['passed']} passed, {tests['failed']} failed, {tests['skipped']} skipped in {duration(tests['seconds'])}"


def nothing_ran(results: Dict[str, Any]) -> bool:
    sections = [results.get("tuning"), results.get("benchmarks"), *results.get("tests", {}).values()]
    return all(section["status"] == "missing" for section in sections if section)


def render_log(report: Dict[str, Any]) -> List[str]:
    lines = []
    for arch, results in report["results"].items():
        if nothing_ran(results):
            lines.append(f"{arch}: no results")
            continue
        if "tuning" in results:
            lines.append(f"{arch} MIOpen tuning: {tuning_text(results['tuning'])}")
            lines += [f"  {message}" for message in results["tuning"].get("errors", [])]
        if "benchmarks" in results:
            lines.append(f"{arch} benchmarks: {benchmarks_text(results['benchmarks'])}")
            for entry in results["benchmarks"].get("experiments", []):
                if entry.get("failed"):
                    lines.append(f"  {entry['name']}: FAILED: {entry['reason']}")
                else:
                    lines.append(f"  {entry['name']}: {entry['latency_s']:.3f} s")
        for suite, tests in results.get("tests", {}).items():
            lines.append(f"{arch} {SUITES[suite]}: {tests_text(tests)}")
            lines += [f"  FAILED {entry['test']}: {entry['error']}" for entry in tests.get("failures", [])]
            if tests.get("unlisted_failures"):
                lines.append(f"  ... and {tests['unlisted_failures']} more")
    for job in report["failed_jobs"]:
        step = f", step '{job['step']}'" if job["step"] else ""
        lines.append(f"{job['name']}: {job['conclusion']}{step}")
        lines += [f"  {line}" for line in (job["log_tail"][-LOG_LINES:] or job["annotations"] or ["no log available"])]
    return lines or ["No results: nothing ran."]


def render_summary(report: Dict[str, Any]) -> List[str]:
    lines = ["### Hardware results", ""]
    for arch, results in report["results"].items():
        lines += [f"#### {md(arch)}", ""]
        if nothing_ran(results):
            lines += ["No results.", ""]
            continue
        if "tuning" in results:
            tuning = results["tuning"]
            lines += [f"**MIOpen tuning:** {md(tuning_text(tuning))}", ""]
            notes = tuning.get("errors", []) + tuning.get("warnings", [])
            if notes:
                lines += [*(f"- {md(message)}" for message in notes), ""]
        if "benchmarks" in results:
            benchmarks = results["benchmarks"]
            lines += [f"**Benchmarks:** {md(benchmarks_text(benchmarks))}", ""]
            experiments = benchmarks.get("experiments", [])
            if experiments:
                lines += ["| Benchmark | Median latency |", "| --- | ---: |"]
                for entry in experiments:
                    value = f"failed: {md(entry['reason'])}" if entry.get("failed") else f"{entry['latency_s']:.3f} s"
                    lines.append(f"| {md(entry['name'])} | {value} |")
                lines.append("")
            for entry in experiments:
                if entry.get("failed") and entry["stderr_tail"]:
                    title = f"<details><summary>{md(entry['name'])}: end of stderr</summary>"
                    lines += [title, "", *pre(entry["stderr_tail"]), "", "</details>", ""]
        for suite, tests in results.get("tests", {}).items():
            lines += [f"**{capitalized(SUITES[suite])}:** {md(tests_text(tests))}", ""]
            failures = tests.get("failures", [])
            if failures:
                lines += ["| Failed test | Error |", "| --- | --- |"]
                lines += [f"| {md(entry['test'])} | {md(entry['error'])} |" for entry in failures]
                if tests.get("unlisted_failures"):
                    lines.append(f"| ... and {tests['unlisted_failures']} more | |")
                lines += ["", "<details><summary>Failure details</summary>", ""]
                for entry in failures:
                    lines += [f"**{md(entry['test'])}**", "", *pre(entry["detail"]), ""]
                lines += ["</details>", ""]
    if report["failed_jobs"]:
        lines += ["#### Failed jobs", ""]
        for job in report["failed_jobs"]:
            step = f", step *{md(job['step'])}*" if job["step"] else ""
            lines += [f"**{md(job['name'])}**: {md(job['conclusion'])}{step}", ""]
            lines += [*pre(job["log_tail"] or job["annotations"] or ["no log available"]), ""]
    if len(lines) == 2:
        lines += ["No results: nothing ran.", ""]
    return lines


def main() -> None:
    artifacts = Path(os.environ["ARTIFACTS_DIR"])
    jobs_dir = Path(os.environ["JOBS_DIR"])
    output = Path(os.environ["OUTPUT_DIR"])
    run = os.environ["RUN_NUMBER"]
    run_benchmarks = os.environ.get("RUN_BENCHMARKS") == "true"
    run_tests = os.environ.get("RUN_TESTS") == "true"
    architectures = [arch for arch in os.environ.get("ARCHITECTURES", "").split(",") if ARCH.match(arch)]

    results: Dict[str, Dict[str, Any]] = {}
    for arch in architectures:
        entry: Dict[str, Any] = {}
        tuning_dir = artifacts / f"miopen-report-{run}-miopen-{arch}"
        benchmarks_dir = artifacts / f"{run}-benchmarks-{arch}"
        if run_benchmarks:
            entry["tuning"] = read_tuning(tuning_dir) if tuning_dir.is_dir() else {"status": "missing"}
            entry["benchmarks"] = read_benchmarks(benchmarks_dir) if benchmarks_dir.is_dir() else {"status": "missing"}
        if run_tests:
            entry["tests"] = {}
            for suite in SUITES:
                path = artifacts / f"{run}-xdit-hw-tests-{arch}-{suite}" / f"{suite}.xml"
                entry["tests"][suite] = read_tests(path) if path.exists() else {"status": "missing"}
        results[arch] = entry

    report = {"schema_version": 1, "results": results, "failed_jobs": read_failed_jobs(jobs_dir)}
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (output / "summary.md").write_text("\n".join(render_summary(report)) + "\n", encoding="utf-8")
    log = (clean(line, 500, keep_indent=True) for line in render_log(report))
    (output / "log.txt").write_text("\n".join(log) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
