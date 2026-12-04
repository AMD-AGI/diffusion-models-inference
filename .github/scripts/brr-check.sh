#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

# Checks that this runner can use its GPUs and brr, without doing GPU work: a
# throwaway container gets /dev/kfd and /dev/dri the way GPU jobs get them and
# opens each node of an active compute partition, the brr client reaches its
# daemon, the daemon reports GPUs,
# and brr grants one shared GPU to a command that only prints the device
# variables brr set for it. Writes the results to the step summary, and fails
# when a check fails. GPUs that stay busy for the whole wait are reported but do
# not fail the check, since brr queueing the request already shows it works.
#
# Env vars:
#   BRR_CLIENT          Client path; defaults to /opt/brr/brr, where runners
#                       with brr mount it.
#   BRR_CHECK_MAX_WAIT  How long to queue for the GPU, in brr's --max-wait
#                       syntax; defaults to 2m.
#   BRR_CHECK_IMAGE     Image for the device check, pulled when Docker does not
#                       have it; defaults to a pinned busybox.
#   GPU_GROUP_IDS       Comma-separated groups the device check's container
#                       gets, as GPU jobs do; the AWF runner sets it.

set -euo pipefail

client=${BRR_CLIENT:-/opt/brr/brr}
max_wait=${BRR_CHECK_MAX_WAIT:-2m}
device_image=${BRR_CHECK_IMAGE:-busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec}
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

# Runs in the device check's container. `<>` opens a node read-write, as ROCm
# does, and closes it at once; it would also create a missing file, hence -c.
# Partitionable GPUs such as the MI300 and MI350 series have a render node for
# each possible compute partition, and amdgpu refuses to open those of inactive
# partitions with ENOENT, which busybox reports as "nonexistent directory".
# ROCm skips them too, so they are counted but are not failures.
# shellcheck disable=SC2016 # expanded by the container's shell
device_probe='
ls -ln /dev/kfd /dev/dri
total=0
bad=0
renders=0
inactive=0
first=
for f in /dev/kfd /dev/dri/renderD*; do
  total=$((total + 1))
  if [ ! -c "$f" ]; then
    err="$f: missing or not a device node"
  elif err=$({ true <>"$f"; } 2>&1); then
    case $f in /dev/dri/*) renders=$((renders + 1)) ;; esac
    continue
  else
    err="$f: ${err##*: }"
    case $f:$err in
      /dev/dri/*"nonexistent directory" | /dev/dri/*"No such file or directory")
        inactive=$((inactive + 1))
        continue
        ;;
    esac
  fi
  echo "$err"
  bad=$((bad + 1))
  first=${first:-$err}
done
who="as uid $(id -u) with groups $(id -G)"
if [ "$bad" != 0 ]; then
  echo "could not open $bad of $total device node(s) $who; first: $first"
  exit 1
fi
if [ "$renders" = 0 ]; then
  echo "opened /dev/kfd, but none of $inactive render node(s) $who: no compute partition is active"
  exit 1
fi
skipped=
if [ "$inactive" != 0 ]; then
  skipped="; $inactive render node(s) of inactive compute partitions refused with ENOENT"
fi
echo "opened /dev/kfd and $renders render node(s) read-write $who$skipped"
'

# Mirrors gpu-run in shared/nightly-auto-repair.md, without a GPU from brr: opening the
# nodes starts no GPU work.
check_devices() {
  local out rc=0 gid gids note=
  local args=(--rm --network none --device /dev/kfd --device /dev/dri)
  if ! command -v docker >/dev/null; then
    result "Devices" "❌" "\`docker\` not found"
    return
  fi
  if ! docker image inspect "$device_image" >/dev/null 2>&1; then
    out=$(timeout 2m docker pull -q "$device_image" 2>&1) || rc=$?
    if [ "$rc" != 0 ]; then
      printf '%s\n' "$out"
      result "Devices" "❌" "could not pull \`$device_image\` (exit $rc): ${out##*$'\n'}"
      return
    fi
  fi
  IFS=, read -ra gids <<<"${GPU_GROUP_IDS:-}"
  for gid in "${gids[@]}"; do
    args+=(--group-add "$gid")
  done
  if [ "${#gids[@]}" -eq 0 ]; then
    note="; \`GPU_GROUP_IDS\` is empty, so the container got no GPU groups"
  fi
  echo "::group::GPU devices"
  out=$(timeout 2m docker run "${args[@]}" "$device_image" sh -c "$device_probe" 2>&1) || rc=$?
  printf '%s\n' "$out"
  echo "::endgroup::"
  case $rc in
    0) result "Devices" "✅" "${out##*$'\n'}" ;;
    1) result "Devices" "❌" "${out##*$'\n'}$note" ;;
    *) result "Devices" "❌" "\`docker run\` exited $rc: ${out##*$'\n'}$note" ;;
  esac
}
check_devices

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
if [ "$rc" != 0 ]; then exit 1; fi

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
