#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

set -euo pipefail

# Run MIOpen kernel tuning in a Docker container.
# Expects env vars: ARCH, FORCE_RETUNING, DOCKER_IMAGE,
#   DISABLE_BRR, WITH_BRR

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# The helper path is resolved relative to this action at runtime.
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/container-name.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/container-output.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/with-brr.sh"

rm -rf .tuning_successful miopen-run
RUNNER_WORK_ROOT=${RUNNER_WORK_ROOT:-/home/runner/_work}
[[ "$GITHUB_WORKSPACE" == "$RUNNER_WORK_ROOT/"* ]] ||
  { echo "GITHUB_WORKSPACE is outside $RUNNER_WORK_ROOT" >&2; exit 1; }

CONTAINER_NAME="$(container_name miopen-tune)"
echo "Running MIOpen tuning as container '$CONTAINER_NAME'." >&2
prepare_brr_container

# The work root is mounted read-only, so that code in the container cannot change what the
# runner executes afterwards. Tuning runs on a copy of the files it needs inside the
# container, and its report and tuned DB are copied to the workspace when it exits.
CONTAINER_ROOT=/var/tmp/miopen-tuning
HOST_USER_DB="$GITHUB_WORKSPACE/data/miopen/userdb"

collect_output() {
  local failed=0
  mkdir -p miopen-run "$HOST_USER_DB"
  docker_cp_regular "$CONTAINER_NAME:$CONTAINER_ROOT/miopen-run/." miopen-run/ || failed=1
  docker_cp_regular "$CONTAINER_NAME:$CONTAINER_ROOT/data/miopen/userdb/." "$HOST_USER_DB/" || failed=1
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  return "$failed"
}

docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
# Also on an early exit or a cancelled job, so the report still reaches the upload steps.
trap 'collect_output >/dev/null 2>&1 || true' EXIT

# The bash -c body below is deliberately single-quoted: it is expanded by the
# shell inside the container, using the variables passed in with -e.
status=0
# shellcheck disable=SC2016
docker run \
  --security-opt seccomp=unconfined \
  --device=/dev/kfd \
  --device=/dev/dri \
  --shm-size 128G \
  --name "$CONTAINER_NAME" \
  --mount type=bind,src="$RUNNER_WORK_ROOT",dst="$RUNNER_WORK_ROOT",readonly \
  "${BRR_DOCKER_ARGS[@]}" \
  -e HIP_VISIBLE_DEVICES=0,1,2,3,4,5,6,7 \
  -e OMP_NUM_THREADS=16 \
  -e ARCH="$ARCH" \
  -e FORCE_RETUNING="$FORCE_RETUNING" \
  -e ROOTDIR="$CONTAINER_ROOT" \
  -e MIOPEN_USER_DB_PATH="$CONTAINER_ROOT/data/miopen/userdb" \
  -e MIOPEN_FIND_MODE="1" \
  -e MIOPEN_FIND_ENFORCE="3" \
  -e MIOPEN_TUNING_OUTPUT_DIR="$CONTAINER_ROOT/miopen-run" \
  -e MIOPEN_TUNING_IMAGE="$DOCKER_IMAGE" \
  -e GITHUB_ACTIONS \
  -e GITHUB_WORKSPACE \
  "$DOCKER_IMAGE" \
  bash -c '
    mkdir -p "$ROOTDIR/data" &&
      cp -r "$GITHUB_WORKSPACE/data/miopen" "$ROOTDIR/data/" &&
      cp -r "$GITHUB_WORKSPACE/src" "$ROOTDIR/" || exit 1
    "$@" bash "$ROOTDIR/data/miopen/tune.sh"
  ' -- "${BRR_CONTAINER_LAUNCH[@]}" || status=$?

collected=0
collect_output || collected=1
trap - EXIT
if [ "$collected" -ne 0 ] && [ "$status" -eq 0 ]; then
  echo "::error::MIOpen tuning output could not be copied out of the container." >&2
  status=1
fi
exit "$status"
