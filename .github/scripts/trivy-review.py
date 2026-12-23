#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Summarize the Trivy reports of a build run, for the Trivy review.

Every Trivy scan of the run uploads a trivy-reports-<scan>-attempt-<n> artifact; the latest attempt of
each scan is read. The image scans report HIGH and CRITICAL findings that have a fix. Secrets, critical
vulnerabilities and vulnerabilities published in the last NEW_DAYS days are listed first, for the agent
to review; everything else is a table by package.

--select writes the summary to the run summary and says whether there is anything for the agent;
without it, the findings for the agent are written as JSON.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

ARTIFACT = re.compile(r"trivy-reports-(.+)-attempt-(\d+)")
NEW_DAYS = 30
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
MAX_ROWS = 60


def gh(*args):
    return subprocess.run(["gh", *args], check=True, text=True, stdout=subprocess.PIPE).stdout


def api(endpoint):
    return json.loads(gh("api", endpoint))


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def md(value):
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("`", "'")


def latest_artifacts(repo, run_id):
    """The newest attempt's report artifact of each scan, by scan."""
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"))
    latest = {}
    for artifact in (artifact for page in pages for artifact in page["artifacts"]):
        match = ARTIFACT.fullmatch(artifact["name"])
        if match and not artifact["expired"]:
            scan, attempt = match[1], int(match[2])
            if scan not in latest or attempt > latest[scan][0]:
                latest[scan] = (attempt, artifact["name"])
    return {scan: name for scan, (_, name) in sorted(latest.items())}


def download(repo, run_id, artifacts, directory):
    # gh refuses to extract over existing files.
    shutil.rmtree(directory, ignore_errors=True)
    for name in artifacts.values():
        gh("run", "download", str(run_id), "--repo", repo, "--name", name, "--dir", str(directory / name))


def package_kind(result):
    if result.get("Class") == "os-pkgs":
        os_name = re.search(r"\(([^()]+)\)$", result.get("Target", ""))
        return f"OS package ({os_name[1]})" if os_name else "OS package"
    return {"python-pkg": "Python package"}.get(
        result.get("Type"), result.get("Type") or result.get("Class") or "unknown"
    )


def cvss(vulnerability):
    scores = [
        score
        for each in (vulnerability.get("CVSS") or {}).values()
        for score in (each.get("V3Score"), each.get("V40Score"))
        if score
    ]
    return max(scores, default=None)


def severity_order(each):
    return (SEVERITIES.index(each["severity"]) if each["severity"] in SEVERITIES else 9, each["package"], each["id"])


def collect(directory, artifacts, created_at):
    """The secrets, vulnerabilities, misconfigurations and errors of every scan."""
    secrets, vulnerabilities, misconfigurations, errors, scans = [], {}, {}, [], []
    new_since = created_at - timedelta(days=NEW_DAYS)
    for scan, name in artifacts.items():
        root = directory / name
        try:
            summary = json.loads((root / "summary.json").read_text())
        except (OSError, json.JSONDecodeError) as error:
            errors.append(f"{scan}: no readable summary.json ({error})")
            continue
        scans.append(
            {"scan": scan, "artifact": name, "targets": [target["name"] for target in summary.get("targets", [])]}
        )
        errors += [
            f"{scan}: {error}" for error in summary.get("scan_errors", []) + summary.get("image_scan_errors", [])
        ]
        for finding in summary.get("secret_findings", []):
            secrets.append(
                {
                    "found_in": "layer blob",
                    "scan": scan,
                    "rule": finding.get("rule_id"),
                    "title": finding.get("title"),
                    "severity": None,
                    "path": finding.get("path"),
                    "line": finding.get("line"),
                    "match": finding.get("match"),
                    "images": finding.get("targets", []),
                }
            )
        for image in summary.get("image_scans", []):
            label = (
                image["target"] if image["platform"] in image["target"] else f"{image['target']} ({image['platform']})"
            )
            try:
                report = json.loads((root / image["report"]).read_text())
            except (OSError, json.JSONDecodeError) as error:
                errors.append(f"{scan}: unreadable report for {label} ({error})")
                continue
            for result in report.get("Results") or []:
                for secret in result.get("Secrets") or []:
                    secrets.append(
                        {
                            "found_in": "image",
                            "scan": scan,
                            "rule": secret.get("RuleID"),
                            "title": secret.get("Title"),
                            "severity": secret.get("Severity"),
                            "path": result.get("Target"),
                            "line": secret.get("StartLine"),
                            "match": secret.get("Match"),
                            "images": [label],
                        }
                    )
                kind = package_kind(result)
                for each in result.get("Vulnerabilities") or []:
                    key = (each["VulnerabilityID"], each["PkgName"], each.get("InstalledVersion"))
                    found = vulnerabilities.setdefault(
                        key,
                        {
                            "id": each["VulnerabilityID"],
                            "package": each["PkgName"],
                            "installed": each.get("InstalledVersion"),
                            "fixed": each.get("FixedVersion"),
                            "severity": each.get("Severity", "UNKNOWN"),
                            "title": each.get("Title") or "",
                            "published": each.get("PublishedDate"),
                            "url": each.get("PrimaryURL"),
                            "cvss": cvss(each),
                            "kind": kind,
                            "paths": set(),
                            "images": set(),
                        },
                    )
                    if each.get("PkgPath"):
                        found["paths"].add(each["PkgPath"])
                    found["images"].add(label)
                for each in result.get("Misconfigurations") or []:
                    if each.get("Status", "FAIL") != "FAIL":
                        continue
                    found = misconfigurations.setdefault(
                        (each.get("ID"), each.get("Title")),
                        {
                            "id": each.get("ID"),
                            "title": each.get("Title"),
                            "severity": each.get("Severity"),
                            "files": set(),
                        },
                    )
                    found["files"].add(result.get("Target"))
    for each in vulnerabilities.values():
        published = timestamp(each["published"])
        each["new"] = bool(published and published >= new_since)
        each["paths"], each["images"] = sorted(each["paths"]), sorted(each["images"])
    for each in misconfigurations.values():
        each["files"] = sorted(each["files"])
    return {
        "scans": scans,
        "secrets": secrets,
        "vulnerabilities": sorted(vulnerabilities.values(), key=severity_order),
        "misconfigurations": sorted(
            misconfigurations.values(), key=lambda each: (-len(each["files"]), each["id"] or "")
        ),
        "errors": errors,
    }


def link(each):
    return f"[{md(each['id'])}]({each['url']})" if each.get("url") else md(each["id"])


def vulnerability_rows(items):
    rows = [
        "| Vulnerability | Package | Installed → fixed | Kind | CVSS | Published | Images |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for each in items[:MAX_ROWS]:
        rows.append(
            f"| {link(each)}{' 🆕' if each['new'] else ''} | `{md(each['package'])}` | "
            f"{md(each['installed'])} → {md(each['fixed'] or '–')} | {md(each['kind'])} | {each['cvss'] or '–'} | "
            f"{(each['published'] or '–')[:10]} | {md(', '.join(each['images']))} |"
        )
    if len(items) > MAX_ROWS:
        rows.append(f"| … {len(items) - MAX_ROWS} more | | | | | | |")
    return rows


def summary(run, findings):
    critical = [each for each in findings["vulnerabilities"] if each["severity"] == "CRITICAL"]
    new = [each for each in findings["vulnerabilities"] if each["new"] and each["severity"] != "CRITICAL"]
    rest = [each for each in findings["vulnerabilities"] if each["severity"] != "CRITICAL" and not each["new"]]
    lines = [
        f"# Trivy review: {md(run['name'])} [#{run['run_number']}]({run['html_url']})",
        f"`{md(run['head_branch'])}` at `{run['head_sha'][:12]}`; scans "
        + ", ".join(f"`{md(scan['scan'])}` ({md(', '.join(scan['targets']))})" for scan in findings["scans"])
        + ". Image scans report HIGH and CRITICAL findings that have a fix; 🆕 marks a vulnerability published in the "
        f"last {NEW_DAYS} days.",
        "",
    ]
    if findings["secrets"]:
        lines += [
            f"## 🚨 Secrets: {len(findings['secrets'])}",
            "",
            "A secret in a layer blocks the image's promotion. Matches are masked.",
            "",
            "| Rule | Where | Line | Found in | Images | Masked match |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        lines += [
            f"| {md(each['rule'])} | `{md(each['path'])}` | {each['line'] or '–'} | {md(each['found_in'])} | "
            f"{md(', '.join(each['images']))} | `{md(each['match'])}` |"
            for each in findings["secrets"][:MAX_ROWS]
        ]
    else:
        lines.append("## Secrets: none ✅")
    lines += ["", f"## Critical vulnerabilities: {len(critical)}", ""]
    lines += vulnerability_rows(critical) if critical else ["None."]
    lines += ["", f"## New vulnerabilities, published in the last {NEW_DAYS} days: {len(new)}", ""]
    lines += vulnerability_rows(new) if new else ["None besides the critical ones."]
    packages = {}
    for each in rest:
        package = packages.setdefault(
            (each["package"], each["installed"]), {"fixed": set(), "ids": [], "kind": each["kind"], "images": set()}
        )
        package["fixed"].update(version.strip() for version in (each["fixed"] or "–").split(","))
        package["ids"].append(each["id"])
        package["images"].update(each["images"])
    lines += ["", f"## Other vulnerabilities: {len(rest)} in {len(packages)} package(s)", ""]
    if packages:
        lines += [
            "| Package | Installed | Fixed in | Kind | Vulnerabilities | Images |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for (name, installed), package in sorted(packages.items())[:MAX_ROWS]:
            lines.append(
                f"| `{md(name)}` | {md(installed)} | {md(', '.join(sorted(package['fixed'])))} | {md(package['kind'])} | "
                f"{md(', '.join(package['ids']))} | {md(', '.join(sorted(package['images'])))} |"
            )
    else:
        lines.append("None.")
    misconfigurations = findings["misconfigurations"]
    lines += ["", f"## Misconfigurations: {len(misconfigurations)} kind(s)", ""]
    if misconfigurations:
        lines += ["| Check | Severity | Files | Example |", "| --- | --- | --- | --- |"]
        lines += [
            f"| {md(each['id'])} {md(each['title'])} | {md(each['severity'])} | {len(each['files'])} | `{md(each['files'][0])}` |"
            for each in misconfigurations[:MAX_ROWS]
        ]
    else:
        lines.append("None.")
    if findings["errors"]:
        lines += ["", f"## Scan errors: {len(findings['errors'])}", ""]
        lines += [f"- {md(error)}" for error in findings["errors"][:MAX_ROWS]]
    return "\n".join(lines) + "\n"


def to_review(findings):
    """What the agent reviews: every secret, critical vulnerability and new vulnerability."""
    return {
        "secrets": findings["secrets"],
        "critical": [each for each in findings["vulnerabilities"] if each["severity"] == "CRITICAL"],
        "new": [each for each in findings["vulnerabilities"] if each["new"] and each["severity"] != "CRITICAL"],
    }


def append(variable, text):
    if path := os.environ.get(variable):
        with open(path, "a") as file:
            file.write(text)
    else:
        sys.stdout.write(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--select", action="store_true", help="write the summary and whether the agent has work")
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ.get("RUN_ID", "").strip()
    if not run_id.isdigit():
        print(f"::error::RUN_ID must be a workflow run ID, got {run_id!r}.", file=sys.stderr)
        sys.exit(1)
    run = api(f"repos/{repo}/actions/runs/{run_id}")
    # A run's name can be its run-name; the summary names the workflow.
    run["name"] = api(run["workflow_url"].removeprefix("https://api.github.com/"))["name"]
    work = Path(os.environ.get("TRIVY_REVIEW_DIR", "/tmp/gh-aw/agent"))
    artifacts = latest_artifacts(repo, run_id)
    if not artifacts:
        if args.select:
            append(
                "GITHUB_STEP_SUMMARY",
                f"No Trivy reports in [{md(run['name'])} #{run['run_number']}]({run['html_url']}); nothing to review.\n",
            )
            append("GITHUB_OUTPUT", f"review=false\nrun_id={run_id}\n")
        return
    download(repo, run_id, artifacts, work / "trivy-reports")
    findings = collect(work / "trivy-reports", artifacts, timestamp(run["created_at"]))
    review = to_review(findings)
    if args.select:
        append("GITHUB_STEP_SUMMARY", summary(run, findings))
        has_work = any(review.values())
        append("GITHUB_OUTPUT", f"review={'true' if has_work else 'false'}\nrun_id={run_id}\n")
        return
    context = {
        "run": {
            key: run[key]
            for key in ("id", "name", "run_number", "html_url", "head_branch", "head_sha", "created_at", "conclusion")
        },
        "scans": findings["scans"],
        "new_days": NEW_DAYS,
        **review,
        "other_vulnerabilities": len(findings["vulnerabilities"]) - len(review["critical"]) - len(review["new"]),
        "reports": str(work / "trivy-reports"),
    }
    (work / "trivy-review.json").write_text(json.dumps(context, indent=2))
    print(
        f"{len(review['secrets'])} secret(s), {len(review['critical'])} critical and {len(review['new'])} new vulnerabilities to review."
    )


if __name__ == "__main__":
    main()
