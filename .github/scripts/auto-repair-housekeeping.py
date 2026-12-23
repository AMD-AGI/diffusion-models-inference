#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Collect the state of the agentic CI issues and repair branches for the weekly housekeeping agent.

For every open auto-repair and CI triage issue: its comments, its repair branch and whether that
reached the default branch, and the latest runs of the nightly or workflow it is about. For every
auto-repair branch: its issue, age and whether its changes are on the default branch.
"""

import importlib.util
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

spec = importlib.util.spec_from_file_location(
    "nightly_repair_context", Path(__file__).with_name("nightly-repair-context.py")
)
context = importlib.util.module_from_spec(spec)
spec.loader.exec_module(context)
report = context.report

LABELS = ("auto-repair", "ci-triage")
KINDS = {"[auto-repair] ": "repair", "[auto-repair diagnosis] ": "diagnosis", "[ci-triage] ": "triage"}
# push-repair-branch ends every repair issue with this branch link.
BRANCH_LINK = re.compile(r"Branch \[`(auto-repair/[A-Za-z0-9._-]+)`\]\(")
BRANCH_NAME = re.compile(r"auto-repair/(rocm|xdit)-run-(\d+)")
# CI triage ends every issue body with this line.
TRIAGE_FOOTER = re.compile(r"^Workflow: ([A-Za-z0-9._-]+\.ya?ml), run (\d+)\.$", re.MULTILINE)
LATEST_RUNS = 5
SCANNED_RUNS = 30
BODY_CHARS = 4000
COMMENT_CHARS = 1500
COMMENTS = 5
EXCERPT_LINES = 15


def kind_of(title):
    return next((kind for prefix, kind in KINDS.items() if title.startswith(prefix)), "other")


def open_issues(repo):
    issues = {}
    for label in LABELS:
        for page in report.api_pages(f"repos/{repo}/issues?labels={label}&state=open&per_page=100"):
            for issue in page:
                if "pull_request" not in issue:
                    issues[issue["number"]] = issue
    return [issues[number] for number in sorted(issues)]


def comments(repo, number):
    pages = report.api_pages(f"repos/{repo}/issues/{number}/comments?per_page=100")
    return [
        {
            "author": comment["user"]["login"],
            "created_at": comment["created_at"],
            "body": comment["body"][:COMMENT_CHARS],
        }
        for page in pages
        for comment in page
    ][-COMMENTS:]


def branch_state(repo, default_branch, branch):
    try:
        info = report.api(f"repos/{repo}/branches/{quote(branch, safe='')}")
    except subprocess.CalledProcessError:
        info = None
    pulls = report.api(f"repos/{repo}/pulls?head={quote(repo.split('/')[0] + ':' + branch, safe='')}&state=all")
    state = {
        "name": branch,
        "exists": info is not None,
        "pull_requests": [
            {
                "number": pull["number"],
                "state": pull["state"],
                "merged": bool(pull.get("merged_at")),
                "url": pull["html_url"],
            }
            for pull in pulls
        ],
    }
    if info:
        compare = report.api(f"repos/{repo}/compare/{quote(default_branch, safe='')}...{quote(branch, safe='')}")
        state.update(
            {
                "last_commit_at": info["commit"]["commit"]["committer"]["date"],
                "ahead_by": compare["ahead_by"],
                "behind_by": compare["behind_by"],
                # Commits the default branch lacks; 0 means its changes are there, merged or not.
                "changes_on_default_branch": compare["ahead_by"] == 0,
            }
        )
    return state


def run_summary(repo, run, jobs=None):
    entry = {
        "run_id": run["id"],
        "number": run["run_number"],
        "url": run["html_url"],
        "created_at": run["created_at"],
        "head_sha": run["head_sha"][:12],
        "conclusion": run["conclusion"],
    }
    if run["conclusion"] in context.FAILED:
        jobs = jobs if jobs is not None else report.jobs_for(repo, run["id"])
        entry["failed"] = [
            f"{job['name']} / {', '.join(step['name'] for step in job.get('steps', []) if step['conclusion'] == 'failure')}"
            for job in jobs
            if job["conclusion"] in context.FAILED
        ]
        log, _ = report.log_for(repo, run["id"], failed=True)
        entry["first_error_excerpt"] = "\n".join(context.first_error_excerpt(log).splitlines()[:EXCERPT_LINES])
    return entry


def latest_nightly_runs(repo, nightly, default_branch):
    endpoint = (
        f"repos/{repo}/actions/workflows/{nightly['workflow']}/runs"
        f"?branch={quote(default_branch, safe='')}&per_page={SCANNED_RUNS}"
    )
    found = []
    for run in report.api(endpoint)["workflow_runs"]:
        if run["status"] != "completed":
            continue
        jobs = report.jobs_for(repo, run["id"])
        if report.is_nightly_run(repo, nightly, jobs):
            found.append(run_summary(repo, run, jobs))
        if len(found) == LATEST_RUNS:
            break
    return found


def latest_workflow_runs(repo, workflow_file, default_branch):
    endpoint = (
        f"repos/{repo}/actions/workflows/{workflow_file}/runs?branch={quote(default_branch, safe='')}&per_page=20"
    )
    try:
        runs = report.api(endpoint)["workflow_runs"]
    except subprocess.CalledProcessError:
        return None
    return [run_summary(repo, run) for run in runs if run["status"] == "completed"][:LATEST_RUNS]


def collect(repo, now=None):
    now = now or datetime.now(timezone.utc)
    default_branch = report.api(f"repos/{repo}")["default_branch"]
    nightly_runs = {
        nightly["id"]: latest_nightly_runs(repo, nightly, default_branch)
        for nightly in report.NIGHTLIES
        if nightly["workflow"] in report.workflow_files(repo)
    }
    issues = []
    branch_issues = {}
    for issue in open_issues(repo):
        body = issue["body"] or ""
        kind = kind_of(issue["title"])
        entry = {
            "number": issue["number"],
            "title": issue["title"],
            "kind": kind,
            "url": issue["html_url"],
            "labels": [label["name"] for label in issue["labels"]],
            "created_at": issue["created_at"],
            "updated_at": issue["updated_at"],
            "days_since_update": (now - report.timestamp(issue["updated_at"])).days,
            "body": body[:BODY_CHARS],
            "body_truncated": len(body) > BODY_CHARS,
            "comments": comments(repo, issue["number"]),
        }
        if branch := BRANCH_LINK.search(body):
            entry["branch"] = branch.group(1)
            branch_issues[branch.group(1)] = issue["number"]
        if nightly := BRANCH_NAME.search(entry.get("branch", "")):
            entry["nightly"] = nightly.group(1)
        elif kind in ("repair", "diagnosis"):
            entry["nightly"] = next(
                (n["id"] for n in report.NIGHTLIES if n["name"].lower() in issue["title"].lower()), None
            )
        if footer := TRIAGE_FOOTER.search(body):
            entry["workflow_file"], entry["triaged_run_id"] = footer.group(1), int(footer.group(2))
            entry["latest_runs"] = latest_workflow_runs(repo, footer.group(1), default_branch)
        issues.append(entry)

    # Closed repair issues still name their branches, so a branch of a closed issue can be told from an orphan.
    for page in report.api_pages(f"repos/{repo}/issues?labels=auto-repair&state=closed&per_page=100"):
        for issue in page:
            if branch := BRANCH_LINK.search(issue["body"] or ""):
                branch_issues.setdefault(branch.group(1), issue["number"])
    states = {
        issue["number"]: issue["state"]
        for label in LABELS
        for page in report.api_pages(f"repos/{repo}/issues?labels={label}&state=all&per_page=100")
        for issue in page
    }
    branches = []
    names = sorted(
        branch["name"]
        for page in report.api_pages(f"repos/{repo}/branches?per_page=100")
        for branch in page
        if branch["name"].startswith("auto-repair/")
    )
    for name in names:
        state = branch_state(repo, default_branch, name)
        number = branch_issues.get(name)
        state["issue"] = {"number": number, "state": states.get(number)} if number else None
        state["days_since_commit"] = (now - report.timestamp(state["last_commit_at"])).days if state["exists"] else None
        branches.append(state)
    for issue in issues:
        if branch := issue.get("branch"):
            issue["branch_state"] = next((b for b in branches if b["name"] == branch), None) or branch_state(
                repo, default_branch, branch
            )
    return {
        "now": now.isoformat(),
        "default_branch": default_branch,
        "issues": issues,
        "nightly_runs": nightly_runs,
        "branches": branches,
    }


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    output = Path(os.environ.get("HOUSEKEEPING_CONTEXT_DIR", "/tmp/gh-aw/agent"))
    output.mkdir(parents=True, exist_ok=True)
    state = collect(repo)
    (output / "housekeeping-context.json").write_text(json.dumps(state, indent=2))
    print(
        f"Housekeeping context written: {len(state['issues'])} open issue(s), "
        f"{len(state['branches'])} auto-repair branch(es)."
    )


if __name__ == "__main__":
    main()
