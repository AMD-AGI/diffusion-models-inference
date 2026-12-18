#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/container-name.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/container-output.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/with-brr.sh"

case "${XDIT_TEST_SUITE:-}" in
  single) export BRR_GPU_REQUEST=1 ;;
  multi) export BRR_GPU_REQUEST=8 ;;
  *)
    echo "::error::XDIT_TEST_SUITE must be single or multi." >&2
    exit 1
    ;;
esac

RUNNER_WORK_ROOT=${RUNNER_WORK_ROOT:-/home/runner/_work}
for path in "$GITHUB_WORKSPACE" "$SCRIPT_DIR" "$WITH_BRR"; do
  [[ "$path" == "$RUNNER_WORK_ROOT/"* ]] ||
    { echo "::error::Test workspace and scripts must be inside $RUNNER_WORK_ROOT" >&2; exit 1; }
done

output_dir="$GITHUB_WORKSPACE/xdit-hw-tests/$ARCH"
mkdir -p "$output_dir"
rm -f "$output_dir/$XDIT_TEST_SUITE.xml"
container=$(container_name xdit-hw-tests)
container_output_dir=/var/tmp/xdit-hw-tests

prepare_brr_container
# The work root is mounted read-only, so the report is copied out of the container
# instead of being written to the host.
docker rm -f "$container" >/dev/null 2>&1 || true
trap 'docker rm -f "$container" >/dev/null 2>&1 || true' EXIT

echo "Running $XDIT_TEST_SUITE GPU tests (requesting $BRR_GPU_REQUEST GPU(s))"
status=0
docker run \
  --security-opt seccomp=unconfined \
  --device=/dev/kfd \
  --device=/dev/dri \
  --shm-size 128G \
  --name "$container" \
  --mount "type=bind,src=$RUNNER_WORK_ROOT,dst=$RUNNER_WORK_ROOT,readonly" \
  "${BRR_DOCKER_ARGS[@]}" \
  -e CUDA_VISIBLE_DEVICES \
  -e XDIT_TEST_SUITE \
  -e "XDIT_TEST_OUTPUT_DIR=$container_output_dir" \
  "$DOCKER_IMAGE" "${BRR_CONTAINER_LAUNCH[@]}" bash "$SCRIPT_DIR/run-in-container.sh" || status=$?
docker_cp_regular "$container:$container_output_dir/$XDIT_TEST_SUITE.xml" "$output_dir/$XDIT_TEST_SUITE.xml" ||
  echo "::warning::No $XDIT_TEST_SUITE test report was produced." >&2
exit "$status"
