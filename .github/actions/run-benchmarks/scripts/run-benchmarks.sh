#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

set -euo pipefail

# Run xDiT benchmarks in a Docker container.
# Expects env vars: BENCHMARK_ONLY, RUN_PY_FLAGS, INPUT_BENCHMARK_FLAGS,
#   OUTPUT_DIR, ARCH, HF_CACHE_ARGS, HF_TOKEN, DOCKER_IMAGE,
#   COLLECT_HIPBLASLT_LOGS, FORCE_DETERMINISM_CHECK,
#   DISABLE_BRR, WITH_BRR, USE_XDIT_CONFIGS (optional, defaults to false)
#
# With brr the sweep is split into one container per experiment, run back to
# back. run.py wraps only the benchmark subprocess, leaving model downloads and
# result processing outside the GPU allocation. Without brr the sweep runs as
# one container, exactly as it always has.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# The helper path is resolved relative to this action at runtime.
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/container-name.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/container-output.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../../../scripts/with-brr.sh"

USE_XDIT_CONFIGS=${USE_XDIT_CONFIGS:-false}
case "$USE_XDIT_CONFIGS" in
  false) CONFIG_DIR=/app/.ci/benchmark_configs ;;
  true) CONFIG_DIR=/app/.ci/benchmark_configs_xdit ;;
  *)
    echo "::error::use_xdit_configs must be true or false." >&2
    exit 1
    ;;
esac

# The work root is mounted read-only, so that code in a container cannot change what the
# runner executes afterwards. Each container writes its results and its MIOpen user DB to
# these directories of its own, and they are copied to the workspace when it exits.
CONTAINER_OUTPUT_DIR=/var/tmp/benchmark-output
CONTAINER_USER_DB=/var/tmp/miopen-userdb
HOST_USER_DB="$GITHUB_WORKSPACE/data/miopen/userdb"

MIOPEN_USER_DB_PATH_ARGS=()
if [ "$BENCHMARK_ONLY" != "true" ]; then
  MIOPEN_USER_DB_PATH_ARGS=(
    -e "MIOPEN_USER_DB_PATH=$CONTAINER_USER_DB"
    -e "HOST_MIOPEN_USER_DB_PATH=$HOST_USER_DB"
  )
fi

DETERMINISM_ARGS=()
if [ "${FORCE_DETERMINISM_CHECK:-false}" = "true" ]; then
  DETERMINISM_ARGS=(-e CI_RUN_PY_FORCE_DETERMINISM_CHECK=1)
fi

HF_CACHE_DOCKER_ARGS=()
if [ -n "$HF_CACHE_ARGS" ]; then
  read -r -a HF_CACHE_DOCKER_ARGS <<< "$HF_CACHE_ARGS"
fi

EFFECTIVE_BENCHMARK_FLAGS="$RUN_PY_FLAGS $INPUT_BENCHMARK_FLAGS"
if [ "$COLLECT_HIPBLASLT_LOGS" = "true" ]; then
  EFFECTIVE_BENCHMARK_FLAGS="${EFFECTIVE_BENCHMARK_FLAGS} --collect-hipblaslt-logs"
fi

RUNNER_WORK_ROOT=${RUNNER_WORK_ROOT:-/home/runner/_work}
[[ "$GITHUB_WORKSPACE" == "$RUNNER_WORK_ROOT/"* ]] ||
  { echo "GITHUB_WORKSPACE is outside $RUNNER_WORK_ROOT" >&2; exit 1; }

BENCHMARK_OUTPUT_DIR="$GITHUB_WORKSPACE/$OUTPUT_DIR/$ARCH"
CONTAINER_NAME="$(container_name xdit-bench)"
echo "Running benchmarks as container '$CONTAINER_NAME'." >&2

remove_container() {
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
}

# Containers are not started with --rm: this copies their output out, then removes them.
collect_output() {
  local failed=0
  mkdir -p "$BENCHMARK_OUTPUT_DIR"
  docker_cp_regular "$CONTAINER_NAME:$CONTAINER_OUTPUT_DIR/." "$BENCHMARK_OUTPUT_DIR/" || failed=1
  if [ "$BENCHMARK_ONLY" != "true" ]; then
    mkdir -p "$HOST_USER_DB"
    docker_cp_regular "$CONTAINER_NAME:$CONTAINER_USER_DB/." "$HOST_USER_DB/" || failed=1
  fi
  remove_container
  return "$failed"
}

remove_container
# Also on an early exit or a cancelled job, so partial results still reach the upload steps.
trap 'collect_output >/dev/null 2>&1 || true' EXIT

# Preserve the legacy visibility on the direct path. In brr mode the client
# inside the container replaces this value after receiving its allocation.
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0,1,2,3,4,5,6,7}"

DOCKER_ARGS=(
  --security-opt seccomp=unconfined
  --device=/dev/kfd
  --device=/dev/dri
  --shm-size 128G
  --name "$CONTAINER_NAME"
  --mount "type=bind,src=$RUNNER_WORK_ROOT,dst=$RUNNER_WORK_ROOT,readonly"
  "${HF_CACHE_DOCKER_ARGS[@]}"
  "${MIOPEN_USER_DB_PATH_ARGS[@]}"
  "${DETERMINISM_ARGS[@]}"
  -e CUDA_VISIBLE_DEVICES
  -e OMP_NUM_THREADS=16
  -e HF_TOKEN="$HF_TOKEN"
  -e CI_RUN_PY_COLLECT_MIOPEN_DRIVER_COMMANDS=1
  -e BENCHMARK_OUTPUT_DIR="$CONTAINER_OUTPUT_DIR"
  -e HOST_BENCHMARK_OUTPUT_DIR="$BENCHMARK_OUTPUT_DIR"
  -e GITHUB_WORKSPACE
  -e CONFIG_DIR="$CONFIG_DIR"
)

# The container-side snippets below are deliberately single-quoted: they are
# expanded by the shell inside the container, using the variables passed in
# with -e.
# shellcheck disable=SC2016
RESOLVE_GFX_TAG='
    shopt -s nullglob
    CONFIGS=("$CONFIG_DIR"/*.yaml)
    if [ "${#CONFIGS[@]}" -eq 0 ]; then
      echo "::error::No benchmark YAML files found in $CONFIG_DIR" >&2
      exit 1
    fi
    ROCMINFO=$(rocminfo)
    GFX_ARCH=$(printf "%s\n" "$ROCMINFO" | grep -oP "gfx\d+" | head -1)
    # The daily report tells SKUs of one architecture apart, such as MI350X and MI355X, by this line.
    GPU_MODEL=$(printf "%s\n" "$ROCMINFO" | grep -m1 -A5 -P "^\s*Name:\s+gfx\d+" | grep -m1 -oP "Marketing Name:\s*\K.*\S")
    echo "GPU model: ${GPU_MODEL:-unknown}" >&2
    FLAGS="$BENCHMARK_FLAGS"
    if [ -n "$GFX_ARCH" ] && [[ "$FLAGS" != *"--name"* ]]; then
      FLAGS="$FLAGS --tag $GFX_ARCH"
    fi
'

# run.py adds to results.csv, the determinism report, and the MIOpen workload manifest that
# earlier experiments of the sweep left in the results directory, and MIOpen adds to its
# user DB. Each container starts from the copies in the workspace.
# shellcheck disable=SC2016
RUN_BENCHMARKS='
    mkdir -p "$BENCHMARK_OUTPUT_DIR" || exit 1
    for entry in "$HOST_BENCHMARK_OUTPUT_DIR"/*; do
      if [ -f "$entry" ] || { [ -d "$entry" ] && [ "${entry##*/}" = miopen_workloads ]; }; then
        cp -r "$entry" "$BENCHMARK_OUTPUT_DIR/" || exit 1
      fi
    done
    if [ -n "${HOST_MIOPEN_USER_DB_PATH:-}" ]; then
      mkdir -p "$MIOPEN_USER_DB_PATH" || exit 1
      if [ -d "$HOST_MIOPEN_USER_DB_PATH" ]; then
        cp -r "$HOST_MIOPEN_USER_DB_PATH/." "$MIOPEN_USER_DB_PATH/" || exit 1
      fi
    fi
    python3 /app/.ci/run.py $FLAGS "$@" \
      --results-directory "$BENCHMARK_OUTPUT_DIR" \
      --csv-output-path "$BENCHMARK_OUTPUT_DIR/results.csv" \
      "${CONFIGS[@]}"
'

# shellcheck disable=SC2016
LIST_EXPERIMENTS='
    python3 /app/.ci/run.py $FLAGS --list-experiments "${CONFIGS[@]}"
'

# Direct execution does not otherwise resolve a plan before running. Reject an
# empty upstream selection instead of reporting a successful run with no tests.
# shellcheck disable=SC2016
REQUIRE_MATCH='
    PLAN=$(python3 /app/.ci/run.py $FLAGS --list-experiments "${CONFIGS[@]}") || exit "$?"
    printf "%s" "$PLAN" | python3 -c "
import json, sys
try:
    plan = json.load(sys.stdin)
except ValueError:
    sys.exit(\"::error::No valid experiment plan returned for xDiT configs.\")
if not isinstance(plan, list) or not plan:
    sys.exit(\"::error::No experiments matched the xDiT config selection.\")
" || exit "$?"
'

if ! brr_is_usable; then
  PREFLIGHT=''
  if [ "$USE_XDIT_CONFIGS" = true ]; then
    PREFLIGHT=$REQUIRE_MATCH
  fi
  # No brr: one container owns the node for the whole sweep.
  STATUS=0
  docker run "${DOCKER_ARGS[@]}" \
    -e BENCHMARK_FLAGS="$EFFECTIVE_BENCHMARK_FLAGS" \
    "$DOCKER_IMAGE" \
    bash -c "$RESOLVE_GFX_TAG$PREFLIGHT$RUN_BENCHMARKS" || STATUS=$?
  if ! collect_output && [ "$STATUS" -eq 0 ]; then
    echo "::error::Benchmark results could not be copied out of the container." >&2
    STATUS=1
  fi
  exit "$STATUS"
fi

prepare_brr_container

if ! command -v jq >/dev/null 2>&1; then
  echo "jq is required to split the sweep into per-experiment brr jobs" >&2
  exit 1
fi

# Resolve the experiment plan first. This container reads the GPU topology and
# the model cache but allocates no VRAM, so it deliberately runs outside brr.
echo "Resolving experiments to run..." >&2
PLAN=$(docker run "${DOCKER_ARGS[@]}" \
  -e BENCHMARK_FLAGS="$EFFECTIVE_BENCHMARK_FLAGS" \
  "$DOCKER_IMAGE" \
  bash -c "$RESOLVE_GFX_TAG$LIST_EXPERIMENTS")
remove_container

# The run.py of older images lists nothing at all, instead of an empty plan, when nothing matches.
[ -n "${PLAN//[[:space:]]/}" ] || PLAN='[]'
if ! TOTAL=$(printf '%s' "$PLAN" | jq -s 'if length == 1 and (.[0] | type == "array") then .[0] | length else error end' 2>/dev/null); then
  echo "::error::The experiment plan is not a JSON list." >&2
  exit 1
fi

mkdir -p "$BENCHMARK_OUTPUT_DIR"
printf '%s\n' "$PLAN" > "$BENCHMARK_OUTPUT_DIR/experiment_plan.json"

if [ "$TOTAL" -eq 0 ]; then
  if [ "$USE_XDIT_CONFIGS" = true ]; then
    echo "::error::No experiments matched the xDiT config selection." >&2
    exit 1
  fi
  echo "::warning::No experiments matched the given filters." >&2
  exit 0
fi
echo "Resolved $TOTAL experiment(s); running each as its own brr job." >&2

# The plan already resolved the name selection and model-cache policy. Remove
# those inherited options before adding the current experiment's values.
read -r -d '' -a INHERITED_FLAGS < <(printf '%s\0' "$EFFECTIVE_BENCHMARK_FLAGS")
BASE_FLAG_WORDS=()
for ((i = 0; i < ${#INHERITED_FLAGS[@]}; i++)); do
  case "${INHERITED_FLAGS[i]}" in
    --name)
      i=$((i + 1))
      if [ "$i" -ge "${#INHERITED_FLAGS[@]}" ]; then
        echo "::error::--name requires a value." >&2
        exit 1
      fi
      ;;
    --name=*|--clear-model-cache|--no-clear-model-cache) ;;
    *) BASE_FLAG_WORDS+=("${INHERITED_FLAGS[i]}") ;;
  esac
done
BASE_FLAGS="${BASE_FLAG_WORDS[*]}"

FAILED=0
INDEX=0
while IFS=$'\t' read -r NAME GPUS CLEAR_CACHE; do
  INDEX=$((INDEX + 1))

  EXPERIMENT_FLAGS="$BASE_FLAGS --name $NAME"
  if [ "$CLEAR_CACHE" = "true" ]; then
    EXPERIMENT_FLAGS="$EXPERIMENT_FLAGS --clear-model-cache"
  else
    EXPERIMENT_FLAGS="$EXPERIMENT_FLAGS --no-clear-model-cache"
  fi

  if [ -n "$GPUS" ]; then
    export BRR_GPU_REQUEST="$GPUS"
  else
    # No parallelism declared, so the experiment's footprint is unknown and
    # claiming the whole node is the only safe request.
    unset BRR_GPU_REQUEST
    echo "note: $NAME declares no parallelism; requesting the whole node" >&2
  fi

  echo "::group::Experiment $INDEX/$TOTAL: $NAME (${GPUS:-all} GPU(s))"
  STATUS=0
  docker run "${DOCKER_ARGS[@]}" "${BRR_DOCKER_ARGS[@]}" \
    -e BENCHMARK_FLAGS="$EXPERIMENT_FLAGS" \
    "$DOCKER_IMAGE" \
    bash -c "$RESOLVE_GFX_TAG$RUN_BENCHMARKS" -- --command-wrapper "${BRR_CONTAINER_LAUNCH[0]}" || STATUS=$?
  if ! collect_output && [ "$STATUS" -eq 0 ]; then
    echo "::error::Results of $NAME could not be copied out of the container." >&2
    STATUS=1
  fi
  echo "::endgroup::"

  if [ "$STATUS" -ne 0 ]; then
    FAILED=1
    # brr rejects a request it can never satisfy (EXIT_REJECTED). Skipping that
    # experiment keeps one impossible request from blocking the rest.
    if [ "$STATUS" -eq 12 ]; then
      echo "::error::Experiment $NAME asked for ${GPUS:-all} GPU(s), which this node cannot provide; skipped."
    else
      echo "::error::Experiment $NAME failed with exit code $STATUS."
    fi
  fi
done < <(printf '%s' "$PLAN" | jq -r '.[] | [.name, (.num_gpus // "" | tostring), (.clear_model_cache | tostring)] | @tsv')

exit "$FAILED"
