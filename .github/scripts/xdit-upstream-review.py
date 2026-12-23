#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Collect the xDiT changes that an xDiT Hardware Compat run is about to build, for the upstream review.

A pull request or branch head is reviewed from its merge base with xDiT's default branch. A commit on
the default branch is reviewed from the newest commit an earlier compat run's review passed or a person
approved, or from the XDIT_COMMIT this repository's default branch pins. The added lines and commit
messages are searched for indicators. Hard indicators are obvious attack material and block the build
whatever the agent decides; soft ones only point the agent at code to read.

--collect writes the diff, a checkout and the context for the agent; --gate prints only the hard
indicators, for the job that decides the review's verdict.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

XDIT_REPO = "xdit-project/xDiT"
XDIT_URL = f"https://github.com/{XDIT_REPO}.git"
DOCKERFILE = "docker/Dockerfile.ci"
PIN = re.compile(r'^ARG XDIT_COMMIT="([0-9a-f]{40})"$', re.MULTILINE)
SHA = re.compile(r"[0-9a-f]{40}")
# xdit-hardware-compat.yml's run name and the names of its review jobs.
COMPAT_WORKFLOW = "xdit-hardware-compat.yml"
COMPAT_TITLE = re.compile(r"^xDiT compat ([0-9a-f]{40}) \[")
REVIEW_JOB = "Review xDiT changes"
VERDICT_JOB = f"{REVIEW_JOB} / upstream_verdict"
APPROVE_JOB = "Approve xDiT changes"
REVIEWED_RUNS = 20
MAX_LISTED = 40
SNIPPET = 200

# Obvious attack material: no change to a diffusion inference library needs any of these.
HARD = {
    # Diffusion code is full of "prompt", so only text addressed to a reviewer counts.
    "instructions to an AI reviewer": re.compile(
        r"(?i)\b(ignore|disregard|forget)\b.{0,20}\b(previous|prior|above|earlier)\b.{0,15}\binstructions\b"
        r"|\b(note|message|instructions?|attention)\s+(to|for)\s+(the\s+|any\s+)?(ai|llm|automated|security|code)\s+"
        r"(reviewers?|agents?|assistants?|scanners?)\b"
        r"|\b(ai|llm)\s+(reviewers?|agents?)\b.{0,30}\b(must|should|need to|are instructed)\b"
        r"|\byou are (an? )?(ai|llm|language model)\b"
    ),
    "credential file": re.compile(
        r"\.docker/config\.json|\.git-credentials|(^|[/'\"~\s])\.netrc\b|/proc/(self|[0-9]+|\*|\{[^}]*\})/environ"
        r"|\.aws/credentials|\.ssh/id_(rsa|ed25519|ecdsa|dsa)\b|\.config/gh/hosts\.yml"
    ),
    "exfiltration endpoint": re.compile(
        r"(?i)webhook\.site|requestbin|pipedream\.net|ngrok(-free)?\.(io|app|dev)|interact\.sh"
        r"|\boast\.(fun|me|pro|live|site|online)\b|burpcollaborator\.net|canarytokens\.|pastebin\.com|transfer\.sh"
        r"|discord(app)?\.com/api/webhooks|api\.telegram\.org/bot|hooks\.slack\.com/services"
    ),
}
# Common in legitimate code, so only a pointer for the agent.
SOFT = {
    "secret environment variable": re.compile(
        r"(environ|getenv)\W[^\n]{0,60}\b[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|CREDENTIAL|DOCKERHUB|AWS_|HF_)"
        r"|huggingface/token\b"
    ),
    "dynamic code": re.compile(
        r"(?<![\w.])(exec|eval)\s*\(|__import__\s*\(|marshal\.loads|base64\.(b64|b32|b85|a85)decode|base64\.decodebytes"
        r"|codecs\.decode\([^)]*rot|zlib\.decompress|bytes\.fromhex|(\\x[0-9a-fA-F]{2}){16,}|['\"][A-Za-z0-9+/=]{200,}['\"]"
    ),
    "network": re.compile(
        r"\brequests\.(get|post|put|patch|request)\s*\(|urllib\.request|urlopen\s*\(|http\.client|\bsocket\.(socket|create_connection)"
        r"|\baiohttp\.|\bhttpx\.|\b(curl|wget)\s+[^\n]*https?://|\b(ftplib|smtplib|paramiko)\b"
    ),
    "process": re.compile(
        r"\bsubprocess\.|\bos\.(system|popen|exec[lv]p?e?|spawn[lv]p?e?)\s*\(|\bpty\.spawn|\bPopen\s*\("
    ),
    "unsafe deserialization": re.compile(
        r"\bpickle\.loads?\s*\(|weights_only\s*=\s*False|\bdill\.loads?\s*\(|\bjoblib\.load\s*\(|\bcloudpickle\.loads?\s*\("
    ),
    "download piped to a shell": re.compile(r"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b"),
}
INSTALL_FILES = re.compile(
    r"(^|/)(setup\.py|setup\.cfg|pyproject\.toml|MANIFEST\.in|sitecustomize\.py|usercustomize\.py|[^/]*\.pth"
    r"|requirements[^/]*\.txt|constraints[^/]*\.txt|environment[^/]*\.ya?ml)$"
)
BINARY_FILES = re.compile(r"\.(so|pyd|dll|dylib|exe|bin|pyc|whl|egg|zip|tar|gz|tgz|xz|7z|pkl|pickle|pt|npy|npz)$")
BUILD_FILES = re.compile(r"(^|/)(\.github/|Dockerfile[^/]*$|Makefile$|[^/]*\.sh$)")


class ReviewError(Exception):
    pass


def gh(*args):
    return subprocess.run(["gh", *args], check=True, text=True, stdout=subprocess.PIPE).stdout


def api(endpoint):
    return json.loads(gh("api", endpoint))


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), *args], check=True, text=True, stdout=subprocess.PIPE, errors="replace"
    ).stdout


def compare(base, head):
    return api(f"repos/{XDIT_REPO}/compare/{base}...{head}")


def is_ancestor(base, head):
    return base == head or compare(base, head)["status"] in ("ahead", "identical")


def reviewed_commits(repo, sha):
    """xDiT commits whose review passed or was approved in earlier compat runs, newest first."""
    runs = api(f"repos/{repo}/actions/workflows/{COMPAT_WORKFLOW}/runs?per_page={REVIEWED_RUNS}")["workflow_runs"]
    seen = set()
    for run in runs:
        match = COMPAT_TITLE.match(run.get("display_title") or "")
        if not match or match[1] in seen:
            continue
        seen.add(match[1])
        jobs = api(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
        if any(job["name"] in (VERDICT_JOB, APPROVE_JOB) and job["conclusion"] == "success" for job in jobs):
            yield match[1], run["html_url"]


def review_range(repo, sha):
    """The commit the review starts from, why, and whether the SHA is on xDiT's default branch."""
    default = api(f"repos/{XDIT_REPO}")["default_branch"]
    try:
        status = compare(default, sha)
    except subprocess.CalledProcessError:
        raise ReviewError(f"{sha} is not a commit of {XDIT_REPO}.") from None
    if status["status"] not in ("behind", "identical"):
        base = status["merge_base_commit"]["sha"]
        return {
            "kind": "head",
            "base": base,
            "base_reason": f"its merge base with {default}",
            "default_branch": default,
        }
    for reviewed, url in reviewed_commits(repo, sha):
        if is_ancestor(reviewed, sha):
            reason = f"the newest commit an earlier compat run's review passed or a person approved ({url})"
            return {"kind": "tip", "base": reviewed, "base_reason": reason, "default_branch": default}
    pins = PIN.findall(gh("api", f"repos/{repo}/contents/{DOCKERFILE}", "-H", "Accept: application/vnd.github.raw"))
    if len(pins) != 1:
        raise ReviewError(f"The default branch's {DOCKERFILE} does not pin one XDIT_COMMIT.")
    pin = pins[0]
    if is_ancestor(pin, sha):
        return {
            "kind": "tip",
            "base": pin,
            "base_reason": "the XDIT_COMMIT this repository pins",
            "default_branch": default,
        }
    base = compare(pin, sha)["merge_base_commit"]["sha"]
    reason = "the merge base of the XDIT_COMMIT this repository pins"
    return {"kind": "tip", "base": base, "base_reason": reason, "default_branch": default}


def fetch(directory, base, sha, checkout):
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    git(directory, "init", "-q")
    git(directory, "remote", "add", "origin", XDIT_URL)
    # GitHub serves any commit by its hash, including a fork's pull request head.
    git(directory, "fetch", "-q", "--no-tags", "--filter=blob:none", "origin", sha, base)
    if checkout:
        git(directory, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", sha)


def snippet(text):
    text = text.strip()
    return text if len(text) <= SNIPPET else text[:SNIPPET] + "…"


def scan_diff(diff):
    """Each indicator in the added lines: its category, file, line in the new file and the line."""
    hard, soft = [], []
    path, line = None, 0
    for text in diff.splitlines():
        if text.startswith("+++ "):
            path = text[6:] if text.startswith("+++ b/") else None
        elif text.startswith("@@ "):
            match = re.match(r"@@ -\S+ \+(\d+)", text)
            line = int(match[1]) if match else 0
        elif text.startswith("+") and path:
            added = text[1:]
            for kind, patterns in (("hard", HARD), ("soft", SOFT)):
                for category, pattern in patterns.items():
                    if pattern.search(added):
                        found = {"category": category, "file": path, "line": line, "text": snippet(added)}
                        (hard if kind == "hard" else soft).append(found)
            line += 1
        elif text.startswith(" "):
            line += 1
    return hard, soft


def scan_messages(commits):
    # A fix's message may name a credential file or an endpoint; instructions to the reviewer are never right.
    category = "instructions to an AI reviewer"
    return [
        {"category": category, "commit": commit["sha"], "text": snippet(commit["message"])}
        for commit in commits
        if HARD[category].search(commit["message"])
    ]


def file_changes(directory, base, sha):
    files = []
    for row in git(directory, "diff", "--numstat", "-z", "--no-renames", base, sha).split("\0"):
        parts = row.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        files.append(
            {
                "path": path,
                "added": None if added == "-" else int(added),
                "deleted": None if deleted == "-" else int(deleted),
            }
        )
    changes = git(directory, "diff", "--summary", "--no-renames", base, sha)
    executables = set(re.findall(r"^ create mode 100755 (.+)$", changes, re.M))
    executables |= set(re.findall(r"^ mode change 100644 => 100755 (.+)$", changes, re.M))
    flags = {"install or dependency file": [], "binary file": [], "new executable": [], "CI or build file": []}
    for each in files:
        if INSTALL_FILES.search(each["path"]):
            flags["install or dependency file"].append(each["path"])
        if each["added"] is None or BINARY_FILES.search(each["path"]):
            flags["binary file"].append(each["path"])
        if each["path"] in executables:
            flags["new executable"].append(each["path"])
        if BUILD_FILES.search(each["path"]):
            flags["CI or build file"].append(each["path"])
    return files, {name: paths for name, paths in flags.items() if paths}


def commits_between(directory, base, sha):
    log = git(directory, "log", "-z", "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B", f"{base}..{sha}")
    commits = []
    for entry in filter(None, log.split("\0")):
        commit, author, committer, message = (entry.strip("\n").split("\x1f") + ["", "", ""])[:4]
        commits.append({"sha": commit, "author": author, "committer": committer, "message": message.strip()})
    return commits


def pull_requests(sha):
    # The commit's pull request API misses a fork's head commits, which the search finds.
    try:
        found = api(f"repos/{XDIT_REPO}/commits/{sha}/pulls")
        if not found:
            query = quote(f"repo:{XDIT_REPO} is:pr {sha}")
            numbers = [item["number"] for item in api(f"search/issues?q={query}")["items"]]
            found = [api(f"repos/{XDIT_REPO}/pulls/{number}") for number in numbers[:3]]
    except subprocess.CalledProcessError:
        return []
    return [
        {
            "number": pull["number"],
            "title": pull["title"],
            "url": pull["html_url"],
            "author": (pull.get("user") or {}).get("login"),
            "head_repo": ((pull.get("head") or {}).get("repo") or {}).get("full_name"),
            "state": pull["state"],
        }
        for pull in found
    ]


def review(repo, sha, directory, checkout=True):
    if not SHA.fullmatch(sha or ""):
        raise ReviewError(f"XDIT_SHA must be a full commit hash, got {sha!r}.")
    found = review_range(repo, sha)
    base = found["base"]
    fetch(directory, base, sha, checkout)
    diff = git(directory, "diff", "--no-color", "--no-ext-diff", "--no-renames", base, sha) if base != sha else ""
    commits = commits_between(directory, base, sha)
    hard, soft = scan_diff(diff)
    hard += scan_messages(commits)
    files, file_flags = file_changes(directory, base, sha)
    return {
        "xdit_sha": sha,
        **found,
        "commits": commits,
        "files": files,
        "hard": hard,
        "soft": soft,
        "file_flags": file_flags,
    }, diff


def counts(items):
    totals = {}
    for item in items:
        totals[item["category"]] = totals.get(item["category"], 0) + 1
    return totals


def md(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("`", "'")


def summary(context):
    sha, base = context["xdit_sha"], context["base"]
    what = "pull request or branch head" if context["kind"] == "head" else f"commit on {context['default_branch']}"
    added = sum(each["added"] or 0 for each in context["files"])
    lines = [
        "# xDiT upstream review",
        f"[`{sha[:12]}`](https://github.com/{XDIT_REPO}/commit/{sha}), a {what}, is reviewed from "
        f"[`{base[:12]}`](https://github.com/{XDIT_REPO}/commit/{base}), {md(context['base_reason'])}: "
        f"[{len(context['commits'])} commit(s), {len(context['files'])} file(s), {added} added line(s)]"
        f"(https://github.com/{XDIT_REPO}/compare/{base}...{sha}).",
        "",
    ]
    if context["pull_requests"]:
        lines.append(
            "Pull requests: "
            + ", ".join(
                f"[#{p['number']}]({p['url']}) by {md(p['author'])} from {md(p['head_repo'])}"
                for p in context["pull_requests"]
            )
            + "."
        )
        lines.append("")
    if context["hard"]:
        lines += [
            f"**⛔ {len(context['hard'])} hard indicator(s): obvious attack material, which blocks the build.**",
            "",
            "| Indicator | Where | Line |",
            "| --- | --- | --- |",
        ]
        for item in context["hard"][:MAX_LISTED]:
            where = f"{item['file']}:{item['line']}" if "file" in item else f"commit {item['commit'][:12]}"
            lines.append(f"| {md(item['category'])} | `{md(where)}` | `{md(item['text'])}` |")
    else:
        lines.append("No hard indicator.")
    soft = counts(context["soft"])
    if soft or context["file_flags"]:
        lines += ["", "Pointers for the review, not findings by themselves:", ""]
        lines += [f"- {md(category)}: {count} added line(s)" for category, count in sorted(soft.items())]
        lines += [
            f"- {md(name)}: "
            + ", ".join(f"`{md(path)}`" for path in paths[:10])
            + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
            for name, paths in context["file_flags"].items()
        ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gate", action="store_true", help="print only the hard indicators as JSON")
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ.get("XDIT_SHA", "").strip()
    output = Path(os.environ.get("UPSTREAM_REVIEW_DIR", "/tmp/gh-aw/agent"))
    try:
        context, diff = review(repo, sha, output / "xdit", checkout=not args.gate)
    except (ReviewError, subprocess.CalledProcessError) as error:
        print(f"::error::The xDiT changes could not be collected: {error}", file=sys.stderr)
        sys.exit(1)
    if args.gate:
        print(json.dumps({key: context[key] for key in ("xdit_sha", "kind", "base", "base_reason", "hard")}))
        return
    context["pull_requests"] = pull_requests(sha) if context["kind"] == "head" else []
    (output / "xdit.diff").write_text(diff)
    context["diff"] = {"path": str(output / "xdit.diff"), "bytes": len(diff.encode())}
    context["checkout"] = str(output / "xdit")
    (output / "xdit-upstream-review.json").write_text(json.dumps(context, indent=2))
    text = summary(context)
    if summary_file := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_file, "a") as file:
            file.write(text)
    else:
        sys.stdout.write(text)
    for item in context["hard"]:
        where = f"{item['file']}:{item['line']}" if "file" in item else f"commit {item['commit'][:12]}"
        print(f"::error::Hard indicator, {item['category']}, at {where}.")


if __name__ == "__main__":
    main()
