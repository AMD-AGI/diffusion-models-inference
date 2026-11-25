# Contributing to diffusion-models-inference

This repository contains scripts, configurations, and tooling for benchmarking, profiling, and
optimizing diffusion model inference on AMD GPUs. It is the source for the public
[rocm/pytorch-xdit](https://hub.docker.com/r/rocm/pytorch-xdit) Docker image.

We welcome contributions from the community. Please review the following guidance before
submitting issues or pull requests. Security vulnerabilities must be reported privately
according to the [security policy](SECURITY.md), not through a public issue.

## Repository structure

| Directory | Purpose |
|---|---|
| `benchmark_configs/` | YAML benchmark configurations organized by runner (`xdit`, `sgld`, `omni`) |
| `docker/` | Dockerfiles for different targets (ROCm, CUDA, RDNA4, SGL-D, vLLM-Omni) |
| `src/` | Python tools — `miopen_tuning`, `sweep_tooling` |
| `data/` | MIOpen and hipBLASLt tuning databases and workload definitions |
| `patches/` | Patches applied to upstream projects (xFuser, Dynamo, etc.) |
| `.ci/` | CI benchmark runner scripts and validation tools |
| `integrations/` | External integration tooling (e.g. MAD) |
| `assets/` | Documentation and reference data |

## Development workflow

### Issue tracking

Before filing a new issue, search the
[existing issues](https://github.com/AMD-AGI/diffusion-models-inference/issues) to check
whether your issue is already tracked.

When creating a new issue, use one of the provided templates:

* **Release** — for tracking image releases
* **Feature** — for feature requests
* **Bug** — for bug reports

Provide as much context as possible, including hardware, software versions, and steps to reproduce.

### Pull requests

All pull requests should target the **main** branch.

The repository includes a
[pull request template](.github/pull_request_template.md) that asks for background, goals,
tasks, and test results. Please fill it out thoroughly.

When creating a PR:

* Link to the relevant issue
* Ensure your code builds successfully (at minimum, verify a local Docker build)
* Run existing unit tests and add new tests for new functionality
* Do not break existing tests
* Describe what you tested and on what hardware in the PR
* Report benchmark numbers when applicable

Once submitted, a reviewer from the appropriate team will be assigned based on the
[CODEOWNERS](.github/CODEOWNERS) file. After approval, the change enters the internal CI
pipeline for validation on supported GPU architectures before it can be included in a release.

> [!IMPORTANT]
> By creating a PR, you agree to allow your contribution to be licensed under the terms of the
> [LICENSE](LICENSE) file in this repository.

## Code ownership

Reviewers are automatically assigned via [CODEOWNERS](.github/CODEOWNERS). The ownership
rules are:

| Area | Scope |
|---|---|
| Default | All files — `@AMD-AGI/siloai-diffusion-inference` |
| Core | `benchmark_common/`, `benchmark_configs/`, `data/`, `integrations/`, `src/` — `@AMD-AGI/siloai-diffusion-inference-core` |
| CI | `.github/workflows/`, `.github/actions/`, `docker/`, `Makefile` — `@AMD-AGI/siloai-diffusion-inference-ci` |
| Admin | `.github/CODEOWNERS`, `.github/pull_request_template.md`, `CONTRIBUTING.md`, `SECURITY.md`, `LICENSE` — `@AMD-AGI/siloai-diffusion-inference-admin` |

## Testing and quality

### Automated PR checks

Every pull request targeting `main` runs the checks defined in
`.github/workflows/pr-checks.yml`. Each check runs **only on files changed in the PR**:

| Check | Tool | What it catches |
|---|---|---|
| Python lint | [ruff](https://docs.astral.sh/ruff/) | Syntax errors, unused imports, style issues (configured in `ruff.toml`) |
| YAML lint | [yamllint](https://yamllint.readthedocs.io/) | Structural YAML issues (configured in `.yamllint.yaml`) |
| SPDX headers | `.ci/check_spdx_headers.sh` | Missing copyright/license headers on first-party data files |
| Shell lint | [ShellCheck](https://www.shellcheck.net/) | Common shell script bugs, quoting issues, portability |
| Workflow lint | [actionlint](https://github.com/rhysd/actionlint) | GitHub Actions workflow syntax and correctness |

### Running checks locally

Install [pre-commit](https://pre-commit.com/) to run the same checks automatically on
every commit:

```sh
python3 -m venv venv
source venv/bin/activate
pip install pre-commit
pre-commit install
```

After installation, the hooks run on staged files each time you commit. To run them
manually against your branch's changes:

```sh
pre-commit run --from-ref main --to-ref HEAD
```

Or run individual tools directly on changed files:

```sh
# List changed files
changed=$(git diff --name-only --diff-filter=ACMR main...HEAD)

# Python lint
echo "$changed" | grep '\.py$' | xargs --no-run-if-empty ruff check

# YAML lint
echo "$changed" | grep '\.ya\?ml$' | xargs --no-run-if-empty yamllint -s

# Shell lint
echo "$changed" | grep '\.sh$' | xargs --no-run-if-empty shellcheck

# SPDX headers (no-args mode checks all known paths)
.ci/check_spdx_headers.sh
```

### What contributors should do

* **Unit tests** — run tests under `src/*/tests/` for any Python tool changes
* **Local Docker build** — verify that your changes don't break the image build
  (see `docker/` for the relevant Dockerfile)
* **Local inference** — if you have access to AMD GPU hardware, run the affected
  workloads and verify functionality and output quality
* **Document your testing** — clearly describe in the PR what you tested, on what
  hardware, and include benchmark numbers or sample outputs where relevant

### What happens after merge

Contributors do not have access to the full CI and release pipelines. After a PR is
merged, the maintainer team runs the internal build-and-benchmark pipeline across
supported GPU architectures to validate performance and output quality. Changes that
affect the public `rocm/pytorch-xdit` image go through additional quality gates before
release.

If the internal validation reveals regressions, the team will follow up with you.

## Docker

Development and testing are container-based. The `docker/` directory contains Dockerfiles
for various targets — see [docker/README.md](docker/README.md) for descriptions.

To build an image locally:

```sh
docker build -f docker/Dockerfile.ci --target final -t pytorch-xdit-dev .
```

This build does not require a GPU. ROCm and the PyTorch stack come as
TheRock nightly Python wheels, pinned by `ROCM_WHEEL_VERSION` and the
`TORCH*_VERSION` arguments in the Dockerfile.
See [docker/README.md](docker/README.md) for the ROCm package and architecture
settings.

The CI pipeline (`.github/workflows/build-and-benchmark.yml`) automates image builds
and benchmark runs on supported hardware. The release path from staging to the public
`rocm/pytorch-xdit` image is managed internally.

### Daily benchmark report

The [daily report](.github/workflows/daily-benchmark-report.md) is manual-only
while being tested. It reports today's completed Build and Benchmark and
nightly runs, from midnight Europe/Helsinki to the start of data collection, in
its Actions summary. Completion is determined from the last completed job. The
report starts with run counts (succeeded, failed, cancelled) per category;
cancelled runs are counted but not analysed, and in-progress runs are excluded.

- **Release branches** (`release/vXX.XX`): every benchmark is listed and
  compared against the previous release branch and the previous successful run
  on the same branch. Missing results show `N/A` and failed ones `FAILED`.
- **Nightlies** ([Nightly ROCm](.github/workflows/nightly-rocm.yml) and
  Nightly xDiT, the [xDiT Hardware Compat](.github/workflows/xdit-hardware-compat.yml)
  runs that xDiT's CI requests with the benchmark flags `--tag nightly`):
  benchmarked models are compared against the newest release and the previous
  successful nightly with benchmark results, and the tested dependency version
  is shown. Other xDiT Hardware Compat runs are not part of
  the daily report. Additional nightlies are added to `NIGHTLIES` in
  [the collector](.github/scripts/daily-benchmark-report.py), with a
  `selector` when only some runs of their workflow are nightlies.
- **Development branches**: same as nightlies. Nightly workflow runs on
  branches other than the default branch are reported here.

AI triage classifies each failure as transient, regression or unclear and
suggests a likely cause and next step; the report only writes the Actions
summary and creates no issues. Comparisons
only use runs of the same framework and skip baselines without benchmark
results. Latency changes of 5% or more are highlighted as improvements or
regressions.

Each run and baseline lists, per architecture, its runner and the GPU model
that the benchmark job logs (`GPU model: AMD Instinct MI350X`, from `rocminfo`
in the benchmark container), because one architecture spans SKUs that perform
differently. A baseline on another GPU model is marked. Runs from before the
GPU model was logged show only the runner. When a nightly's experiment is 15%
or more slower than a baseline (`DEEP_DIVE_PERCENT` in the collector), the
collector writes the slow experiments, every comparable experiment's change,
both runs' hardware, this repository's commits in both directions, the xDiT
commits between two xDiT nightlies, and the slow experiments' logs and the
images' ROCm package lists from both runs' artifacts. The AI triage then rules
out a different GPU, separates a general slowdown from a specific one, gives a
likely cause with its evidence, and proposes a fix in this repository or in
xDiT, or the check that would confirm the cause.

The AI triage also checks every benchmark output of every analysed run. The
collector downloads each run's `<run number>-benchmarks-<arch>` artifacts and
reads each experiment's prompt, negative prompt and input images from its
`stdout.txt`. It fetches the input images from Hugging Face or this
repository's `assets/data`, which the image has as `/app/data`. With a static
FFmpeg build, pinned by digest in the collector (`FFMPEG_IMAGE`) and run in
Docker without network, it writes JPEG previews of at most 1024 pixels: each
image, and a video's first, middle and last frame. It also measures luma and
flags black or flat frames, frozen videos, and videos that hardly compress,
like noise. Docker must be able to mount `RUNNER_TEMP`, where the artifacts
are downloaded. The agent opens every preview and rates each output as ok,
suspicious or broken against its prompt and inputs. A noise image compresses
as well as a detailed one, so images get no noise flag, and only the agent's
look catches them.

With the `run_id` input, the report covers only that workflow run, waiting up
to 15 minutes for it to complete, and its summary is titled with the run
number; an xDiT Hardware Compat run without `--tag nightly` is reported as a
development run. The auto-repair tests use this to report on their build and
benchmark jobs.

The workflow requires organization-billed Copilot CLI access and GitHub Actions
permissions to read run logs. Start it with `workflow_dispatch`. After changing
the workflow's frontmatter, regenerate its lock file with
`gh aw compile daily-benchmark-report`; commit both files. All agentic
workflows run on the self-hosted `awf` runner with `runner.topology: arc-dind`.
Compile them with gh-aw v1.2.1
(`gh extension install github/gh-aw --pin v1.2.1 --force`), because the
arc-dind Copilot staging step in v1.2.2 and later fails (github/gh-aw#76973).
Run the report's
focused tests with `python3 -m unittest discover -s .github/scripts/tests -p
'test_daily_benchmark_report.py'`.

### Nightly auto-repair

Two agentic workflows try to repair failed nightlies:
[Nightly ROCm Auto-Repair](.github/workflows/nightly-rocm-auto-repair.md) for
[Nightly ROCm](.github/workflows/nightly-rocm.yml), and
[Nightly xDiT Auto-Repair](.github/workflows/nightly-xdit-auto-repair.md) for
Nightly xDiT, the [xDiT Hardware Compat](.github/workflows/xdit-hardware-compat.yml)
runs with the benchmark flags `--tag nightly`. Both import
[a shared component](.github/workflows/shared/nightly-auto-repair.md) with the
common steps, tools and instructions; each workflow adds its network access and
guidance on the nightly's usual failures. ROCm repairs usually concern the
nightly deb packages. xDiT builds usually fail on patches applied with
`git apply` in the Dockerfile that are outdated because xDiT has merged them,
and xDiT benchmarks usually fail on new upstream code, which the agent
reproduces on the GPUs.

Start a workflow with `workflow_dispatch` and the ID of a failed nightly run,
or without one to take the newest completed nightly run among that workflow's
latest 20 runs: on the default branch for ROCm, and on any branch for xDiT,
whose compat runs are dispatched on the xDiT Poller's branch. The collector
recognises an xDiT nightly by the `BENCHMARK_FLAGS` line in its
"Prepare xDiT image tag" job log, as the daily report does.
Before the agent's job takes a GPU runner, the `select_run` job runs
[the collector](.github/scripts/nightly-repair-context.py) with `--select` on a
GitHub-hosted runner to choose and check the run. If there is nothing to
repair, it says why in the run summary, and the agent's job and the jobs after
it are skipped, so the run succeeds. That happens when the run succeeded, was
cancelled or is still running, when there is no completed run, or when the
run's repair branch `auto-repair/<rocm|xdit>-run-<run id>` already exists. To
start over on a run, delete its branch. An invalid request, such as a run of
another workflow or a bad `attempt` or `previous_run`, is explained in the
summary too, but fails the run. The agent's job then collects the context of the
chosen run: the run's jobs,
logs and first error, the dependency version under test, and the repository
changes since the last successful nightly. The version is the TheRock wheel
build for ROCm, read from the "Newest ROCm build" line of the "Resolve latest
ROCm nightly" job, and the xDiT commit for xDiT. For failed benchmarks it also
extracts each failed experiment's logs (`stderr.txt`, `stdout.txt`, timings)
from the run's `<run number>-benchmarks-<arch>` artifact, where the error is:
the job log only points to that `stderr.txt`. For comparison, it extracts the
same logs of the run's other experiments. It also lists the
models in the runner's Hugging Face cache and, for xDiT, names the images the
run and the last successful nightly benchmarked. The repair branch starts from the
auto-repair run's own commit for ROCm, so repair a ROCm run on another branch
from that branch, and from the default branch's tip for xDiT. GitHub refused
to let the workflow token push a branch started from an older commit of another
branch, treating its `.github/workflows/` differences from that branch as
workflow changes, which need the `workflows` permission. The shared
component's `any_branch` input selects the xDiT behaviour.

The agent first checks whether the failure is already tracked. The collector
lists this repository's open `auto-repair` issues and those closed in the last
60 days (`ISSUE_LOOKBACK_DAYS`). If an open issue has the same failure, the
same first diagnostic in the same component, the agent comments the new failed
run on it instead of opening another issue or repair branch. The exception is
an open diagnosis that a new fix supersedes; the repair then names it. A
matching closed issue is named as history, for example a merged fix whose
failure is back. The agent also searches upstream for known issues: xDiT for
xDiT, and ROCm/TheRock, ROCm/rocm-libraries and ROCm/rocm-systems for ROCm.
It never reports anything upstream, except a tested fix offered to xDiT as
described below.

The agent then does one of three things:

- **Repair**: it writes its change as a patch. A separate job pushes the patch as
  one commit to the repair branch and opens an issue labelled `auto-repair`
  describing the change and linking the branch. No pull request is created.
  Nothing is pushed unless threat detection concludes `success`, and patches
  that change nothing or touch `.github/` are refused. When the
  dependency version is known, the agent also starts
  [Nightly Repair Test](.github/workflows/nightly-repair-test.yml) through
  `call-workflow`. It runs Build and Benchmark on the branch with the nightly's
  version (`ROCM_WHEEL_VERSION` or `XDIT_COMMIT`) on gfx950, with MIOpen tuning
  and benchmarks with `--tag nightly`, and without the final image. ROCm tests
  build without the layer cache; xDiT tests reuse main's cache. Then it
  dispatches the [daily report](.github/workflows/daily-benchmark-report.md) for
  the auto-repair run, from the auto-repair run's branch. GitHub only accepts
  the dispatch once it knows the report workflow, normally from the default
  branch; a failed dispatch is only a warning.
- **Re-run**: for a transient failure, such as a connection reset, a download
  failure or a lost runner, with nothing pointing at the code or dependency under
  test, it asks for the nightly's failed jobs to be re-run. The
  `rerun-nightly` job, which has `actions: write` and runs only after threat
  detection concludes `success`, calls GitHub's `rerun-failed-jobs` for the run
  with [rerun-nightly.py](.github/scripts/rerun-nightly.py). The script checks
  with the collector's own rules that the run is a failed run of that nightly,
  and re-runs only a run on its first attempt (`MAX_RUN_ATTEMPTS`) that started
  less than 29 days ago, as GitHub re-runs runs only for 30 days. So each
  nightly run is re-run at most once, and only by a first repair attempt. A
  failure that an open issue already tracks keeps coming back and is not
  treated as transient. No issue is opened for a re-run.
- **No repair**: for transient failures that were re-run already, bugs that
  cannot be patched or pinned around from this repository, fixes that need
  `.github/` changes, or causes it cannot identify, it opens an
  `[auto-repair diagnosis]` issue with the evidence, hypotheses and next steps.
  Blocked investigations are reported as incomplete.

Either way, the agent writes a short run summary to the run's Actions summary:
the outcome, the failure's class, symptom and cause, the fix, evidence such as
GPU jobs and measured latencies, related upstream issues and pull requests,
and blocked checks. Without a repair, the summary says so plainly, with the
reason and the next step. If the agent's job ends without a summary, for
example because a step before the agent failed, the summary says that instead.

A build stops at its first failing step, so a working fix can uncover the next
failure. A repair therefore takes up to three attempts. When a repair test
fails, Nightly Repair Test dispatches the auto-repair workflow again with
`attempt` set to the next number and `previous_run` set to the failed run; the
new run waits for the current one to finish. The collector then adds the failed
test's jobs and first error, and the agent works on the repair branch's head.
It can revise the earlier fix, add a fix for the new error, or re-run the test
without a change after a transient failure. Each new fix is a new commit on the
same branch, described in a comment on the repair issue; a diagnosis without a
fix is also a comment, and ends the repair. Nightly Repair Test comments on the
issue after every test: passed, next attempt started, or stopped after the last
attempt or an unexpected result. The limit is `MAX_ATTEMPTS` in both the
collector and Nightly Repair Test; keep them equal. To continue a repair by
hand, dispatch with `run_id`, the next `attempt` and a `previous_run` whose
repair test failed. A run that stops before its agent starts, for example
because the collector refuses it, does not comment on the issue.

Fixes to xDiT's own code are also offered to
[xdit-project/xDiT](https://github.com/xdit-project/xDiT). First, the agent
searches xDiT's issues and pull requests for the failure. If an open pull
request already fixes it, the agent bases its patch on that change and offers
nothing upstream. If xDiT has merged a fix after the failing commit, it does
not repair and names the fix in its diagnosis. A matching issue is referenced
in the upstream pull request. For the fixes it offers, the
agent adds a new standalone patch `patches/xfuser_<name>.patch` that holds
the fix and a regression test under xDiT's `tests/`, runs the tests on the
GPUs, and passes the patch, a pull request title and a body following
xDiT's template to Nightly Repair Test as `upstream_patch`, `upstream_title`
and `upstream_body`. When the test passes, its `upstream` job:

1. Applies the patch to the tested `XDIT_COMMIT`.
2. Pushes it as one commit to the branch `amd-auto-repair/run-<run id>` in xDiT.
3. Opens a draft pull request against xDiT's default branch.
4. Comments `/ci-rocm run_tests=true` on it. That comment runs xDiT Hardware
   Compat, with xDiT's tests, on the pull request's head.
5. Links the pull request on the repair issue.

The job refuses a patch that is already on this repository's default branch,
and a patch that changes anything outside `xfuser/` and `tests/`. A re-run
reuses the branch and pull request if the change is the same.

The pull request, its commit and its comments are authored by the owner of
the `XDIT_UPSTREAM_TOKEN` secret. This must be a fine-grained token with:

- resource owner `xdit-project`;
- access to the xDiT repository only;
- Contents and Pull requests set to read and write;
- no Workflows permission, so it cannot change xDiT's workflows.

xdit-project must allow fine-grained tokens, and an owner may have to approve
the token before it works. Only members of xdit-project can choose it as the
resource owner; a repository collaborator cannot. The token's owner must be listed
in `XDIT_CI_ALLOWED_ACTORS`, because xDiT Poller only starts a `/ci-rocm` run
for those users. Without the secret, the job fails after the test passes.

Threat detection runs Copilot with its working directory set to the staged
detection inputs, because on `arc-dind` runners its default directories do not
include them ([github/gh-aw#66926](https://github.com/github/gh-aw/issues/66926)).

The test build runs code from the repair branch with the Docker Hub and
Hugging Face secrets, so review repair issues before trusting their results.
Before the agent starts, the workflow cleans up after earlier jobs on the runner
and checks the runner's GPUs and brr with
[brr-check.sh](.github/scripts/brr-check.sh). A throwaway container gets
`/dev/kfd` and `/dev/dri` as GPU jobs do and opens `/dev/kfd` and each render
node; nodes of inactive compute partitions, which amdgpu refuses with `ENOENT`,
are skipped, but at least one render node must open. Then the brr
daemon must answer, report GPUs, and grant one shared GPU to a command that does
no GPU work. A failed check is passed to the agent, which then skips the GPU
tools. Another throwaway container lists the runner's Hugging Face cache as GPU
jobs mount it; if that fails, GPU jobs get no cache, and the agent reports the
error. The cache and its directories must be readable by containers' root, which
in rootless DinD is not the host's root. Otherwise the agent can run GPU jobs with the `gpu-run`, `gpu-wait`,
`gpu-cancel`, `gpu-status` and `gpu-files` tools, which queue a command in a
container through [brr](brr/), one job at a time; any job still running is
cancelled after the agent finishes. A job gets up to 8 GPUs (or none) for up to
60 minutes, without network access. It sees the checkout read-only, the
runner's Hugging Face cache and the run's downloads read-only and offline
through `HF_HUB_CACHE=/tmp/hf_hub`, which links their models, and a
writable `/out` whose files the agent reads with `gpu-files`, and it has the
benchmark jobs' 128 GB of shared memory and no seccomp filter. A job with GPUs
gets brr mounted in its container and runs its command under `brr run`, which
grants the GPUs. The `gpu-download` tool downloads a model in the same job
queue, with the `HF_TOKEN` secret, in a pinned `python:3.12-slim` image that
installs a pinned `huggingface_hub` when it starts. Only the models of the
failed experiments that the cache lacks may be downloaded: the collector
exports them as `DOWNLOADABLE_MODELS` before the agent starts. A run's
downloads go to `$RUNNER_TEMP/hf-download`, may hold 150 GiB and must leave
20 GiB of disk free, and are deleted after the agent finishes. Jobs and
downloads left by earlier runs on the runner are removed before the agent
starts.

The agent runs with AWF enabled on a self-hosted runner with the `awf` label,
which is a runner in the infrastructure's AWF mode. Its network allowlist
includes GitHub and the default infrastructure domains, plus HTTPS access to
`nightly.repo.amd.com` for ROCm and PyPI for xDiT. It can only create branches
and issues in this repository, comment on its `auto-repair` issues, and re-run a
nightly's failed jobs once; only Nightly
Repair Test writes to xDiT, as described above. Each run is capped
at 1000 AI credits, and each workflow at 3000 per day. Runs time out after
180 minutes, because benchmark failures can need several hour-long GPU jobs. After editing a workflow
or the shared component,
regenerate the lock files with
`gh aw compile nightly-rocm-auto-repair nightly-xdit-auto-repair` using gh-aw
v1.2.1, and commit the Markdown and lock files. Run the collector's focused
tests with `python3 -m unittest discover -s .github/scripts/tests -p
'test_nightly_repair_context.py'`.

## Common contribution patterns

### Adding a new model or workload

1. Add a benchmark YAML config to `benchmark_configs/<runner>/`
2. Add MIOpen workload definitions to `data/miopen/workloads/` if applicable
3. Update CI scripts in `.ci/` if the new workload needs to be included in automated runs

### Adding or updating tuning data

Tuning databases live under `data/miopen/` and `data/hipblaslt/`. Include the workload
files and database entries for the relevant GPU architectures.

### Upstream patches

Patches for upstream projects go in `patches/`. Name the patch file descriptively and
ensure it applies cleanly against the upstream version pinned in the Dockerfiles. These
patches apply to upstream code governed by the upstream project's license. Preserve
license headers from upstream; patch files are excluded from first-party SPDX checks.

### Pre-commit hooks

Install [pre-commit](https://pre-commit.com/) and run `pre-commit install` to enable the
repository checks locally. The hooks configured in `.pre-commit-config.yaml` are:

* **ruff** — Python linting and formatting (configuration in `ruff.toml`)
* **yamllint** — YAML syntax and structure (configuration in `.yamllint.yaml`)
* **shellcheck** — shell script analysis
* **SPDX header check** — verifies first-party data files start with:

```text
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
```

Files listed in `.ci/spdx_exclude.txt` are excluded from this check, as are patch files
which may contain legitimate upstream license headers.
