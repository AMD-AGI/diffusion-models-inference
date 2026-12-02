#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

# Checks that this runner can use brr, without doing GPU work: the client
# reaches its daemon, the daemon reports GPUs, and brr grants one shared GPU to
# a command that only prints the device variables brr set for it. Writes the
# results to the step summary, and fails when brr does not work. GPUs that stay
# busy for the whole wait are reported but do not fail the check, since brr
# queueing the request already shows it works.
#
# Env vars:
#   BRR_CLIENT          Client path; defaults to /opt/brr/brr, where runners
#                       with brr mount it.
#   BRR_CHECK_MAX_WAIT  How long to queue for the GPU, in brr's --max-wait
#                       syntax; defaults to 2m.

set -euo pipefail

client=${BRR_CLIENT:-/opt/brr/brr}
max_wait=${BRR_CHECK_MAX_WAIT:-2m}
rows=()
failed=0

brr() { python3 "$client" "$@"; }

result() {
  rows+=("| $1 | $2 | $3 |")
  printf '==> %s: %s %s\n' "$1" "$2" "$3"
  if [ "$2" = "❌" ]; then failed=1; fi
}

# shellcheck disable=SC2329 # run by the EXIT trap
write_summary() {
  {
    echo "## brr check"
    echo
    echo "| Check | Result | Details |"
    echo "|---|---|---|"
    printf '%s\n' "${rows[@]}"
    echo
  } >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
}
trap write_summary EXIT

if [ ! -f "$client" ]; then
  result "Client" "❌" "\`$client\` not found: brr is not installed on the host, or the runner was started without it"
  exit 1
fi
if ! version=$(brr --version 2>&1); then
  result "Client" "❌" "\`brr --version\` failed: $version"
  exit 1
fi
result "Client" "✅" "$version"

echo "::group::brr doctor"
rc=0
brr doctor || rc=$?
echo "::endgroup::"
case $rc in
  0) result "Daemon" "✅" "\`brr doctor\` passed" ;;
  11) result "Daemon" "❌" "unreachable (exit 11); see \`brr doctor\` in the log" ;;
  *) result "Daemon" "❌" "\`brr doctor\` exited $rc; see the log" ;;
esac
if [ "$failed" = 1 ]; then exit 1; fi

echo "::group::brr status"
brr status --full || true
echo "::endgroup::"
rc=0
status=$(brr status --json) || rc=$?
if [ "$rc" != 0 ]; then
  result "GPUs" "❌" "\`brr status --json\` exited $rc"
  exit 1
fi
# Prints the GPU count, then a one-line description.
gpus=$(python3 -c '
import json, sys
s = json.loads(sys.argv[1])
gpus = s.get("gpus") or []
if not gpus:
    print(0)
    print("brr reports no GPUs" + (": %s" % s["no_gpus"] if s.get("no_gpus") else ""))
    sys.exit()
kinds = sorted({" ".join(filter(None, (g.get("model"), g.get("gfx")))) or "unknown model" for g in gpus})
free = sum(1 for g in gpus if not g.get("holders") and not g.get("reserved"))
desc = "%d GPU(s), %s; %d not allocated, %d request(s) queued" % (
    len(gpus), ", ".join(kinds), free, len(s.get("queue") or []))
node = s.get("node_mode")
if node:
    desc += "; the whole node is held by %s (%s)" % (node.get("job"), node.get("label"))
print(len(gpus))
print(desc)
' "$status")
if [ "${gpus%%$'\n'*}" = 0 ]; then
  result "GPUs" "❌" "${gpus#*$'\n'}"
  exit 1
fi
result "GPUs" "✅" "${gpus#*$'\n'}"

# One shared GPU at low priority, released at once, for a command that does not
# touch it: this exercises brr's queue and grant without disturbing other work.
echo "::group::brr run"
rc=0
out=$(brr run --shared --gpus 1 --max-wait "$max_wait" --grace 0 --priority low -- \
  sh -c 'env | grep "_VISIBLE_DEVICES=" | sort' 2>&1) || rc=$?
printf '%s\n' "$out"
echo "::endgroup::"
granted=
visible=
while IFS= read -r line; do
  case $line in
    "brr: got gpu"*) [ -n "$granted" ] || granted=${line#brr: } ;;
  esac
  if [[ $line =~ ^[A-Z_]+_VISIBLE_DEVICES= ]]; then
    visible+="${visible:+ }\`$line\`"
  fi
done <<<"$out"
case $rc in
  0) result "Allocation" "✅" "${granted:-granted}; the command saw ${visible:-no device variables}" ;;
  13) result "Allocation" "⚠️" "no GPU was free within $max_wait; brr queued the request, so it works" ;;
  *) result "Allocation" "❌" "\`brr run\` exited $rc; see the log" ;;
esac

exit "$failed"
