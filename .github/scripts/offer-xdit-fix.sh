#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

# Pushes a fix to xDiT's own code that a nightly xDiT auto-repair tested to the
# branch amd-auto-repair/run-<nightly run id> in xdit-project/xDiT, with your gh
# login, and prints the link that opens its pull request. Nightly Repair Test
# keeps the fix as the auto-repair run's xdit-upstream-fix artifact and posts this
# command on the repair issue.
#
# Usage: offer-xdit-fix.sh <auto-repair run id>
#
# Needs git, jq, and gh logged in to github.com as a user who can push to xDiT.
# Your git identity authors the commit.

set -euo pipefail

REPO=AMD-AGI/diffusion-models-inference
UPSTREAM=xdit-project/xDiT
# GitHub answers compare links of about 7000 characters with HTTP 500 and longer
# ones with 414, so a longer link leaves the body out.
MAX_URL_LENGTH=6000

fail() { echo "error: $1" >&2; exit 1; }

[[ $# -eq 1 && "$1" =~ ^[0-9]+$ ]] || fail "usage: $0 <auto-repair run id>"
repair_run=$1
for tool in git jq gh; do
  command -v "$tool" >/dev/null || fail "$tool is not installed."
done
[ "$(gh api "repos/$UPSTREAM" --jq .permissions.push)" = true ] ||
  fail "Your gh login cannot push to $UPSTREAM."

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
gh run download "$repair_run" --repo "$REPO" --name xdit-upstream-fix --dir "$work/fix" ||
  fail "Run $repair_run of $REPO has no xdit-upstream-fix artifact, or it has expired."
fix=$work/fix/fix.json
# The title and body come from the repair agent, and this script prints them.
jq -e '
  (.title | type == "string" and length > 0 and (test("[\u0000-\u001f\u007f-\u009f]") | not)) and
  (.body | type == "string" and length > 0 and (test("[\u0000-\u0008\u000b-\u001f\u007f-\u009f]") | not))
' "$fix" >/dev/null || fail "The fix needs a one-line title and a body, without control characters."
field() { jq -r --arg key "$1" '.[$key] | strings' "$fix"; }
branch=$(field repair_branch)
commit=$(field xdit_commit)
patch=$(field patch)
title=$(field title)
body=$(field body)
[[ "$branch" =~ ^auto-repair/xdit-run-([0-9]+)$ ]] || fail "Not an xDiT repair branch: $branch"
upbranch=amd-auto-repair/run-${BASH_REMATCH[1]}
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "Not an xDiT commit: $commit"
[[ "$patch" =~ ^patches/xfuser_[A-Za-z0-9_.-]+\.patch$ ]] || fail "Not an xDiT patch: $patch"

git clone -q --filter=blob:none --no-checkout "https://github.com/$UPSTREAM.git" "$work/xdit"
cd "$work/xdit"
git checkout -q --detach "$commit" || fail "$commit is not on a branch of $UPSTREAM."
git apply --index "$work/fix/fix.patch" || fail "$patch does not apply to $commit."
# Your login can change anything in xDiT, including its workflows.
mapfile -d '' -t files < <(git diff --cached --name-only --no-renames -z)
[ "${#files[@]}" -gt 0 ] || fail "$patch changes nothing."
for file in "${files[@]}"; do
  case "$file" in
    xfuser/*|tests/*) ;;
    *) fail "$patch changes $file; upstream pull requests may change only xfuser/ and tests/." ;;
  esac
done
git commit -q -m "$title" -m "Proposed by https://github.com/$REPO/actions/runs/$repair_run"

rc=0
git ls-remote --exit-code --heads origin "refs/heads/$upbranch" >/dev/null || rc=$?
case "$rc" in
  0) git fetch -q --no-tags origin "refs/heads/$upbranch"
     git diff --quiet HEAD FETCH_HEAD || fail "$upbranch exists in $UPSTREAM with other changes."
     echo "$upbranch is in $UPSTREAM already, with this change." ;;
  2) git -c credential.helper= -c 'credential.helper=!gh auth git-credential' \
       push -q origin "HEAD:refs/heads/$upbranch"
     echo "Pushed $upbranch to $UPSTREAM." ;;
  *) fail "Could not check whether $upbranch exists in $UPSTREAM." ;;
esac

pr=$(gh pr list --repo "$UPSTREAM" --head "$upbranch" --state all --json url,state \
  --jq '.[0] // empty | "\(.url) (\(.state | ascii_downcase))"')
if [ -n "$pr" ]; then
  echo "Its pull request is $pr."
  exit 0
fi
base=$(gh api "repos/$UPSTREAM" --jq .default_branch)
uri() { jq -rn --arg value "$1" '$value | @uri'; }
link="https://github.com/$UPSTREAM/compare/$base...$upbranch?quick_pull=1&title=$(uri "$title")"
full="$link&body=$(uri "$body")"
if [ "${#full}" -le "$MAX_URL_LENGTH" ]; then
  printf '\nOpen the pull request:\n%s\n' "$full"
else
  printf '\nOpen the pull request, and paste the body below into its description:\n%s\n\n%s\n' "$link" "$body"
fi
printf "\nThen comment /ci-rocm run_tests=true on it to run xDiT Hardware Compat with xDiT's tests.\n"
