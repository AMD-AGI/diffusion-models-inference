# Agentic CI workflows

These [GitHub Agentic Workflows](https://github.github.com/gh-aw/) run an AI
agent on CI results. Their names end in `(AWF)`:

| Workflow | Runs | Does |
| --- | --- | --- |
| [Daily benchmark report (AWF)](#daily-benchmark-report) | Every morning | Reports the previous day's builds, benchmarks and nightlies, with AI triage |
| [Nightly ROCm Auto-Repair (AWF)](#nightly-auto-repair), [Nightly xDiT Auto-Repair (AWF)](#nightly-auto-repair) | When a nightly fails | Repairs, re-runs or diagnoses the failure |
| [CI Failure Triage (AWF)](#ci-failure-triage) | When another CI workflow fails on `main` | Re-runs a transient failure once, or opens or updates a diagnosis issue |
| [Auto-Repair Housekeeping (AWF)](#auto-repair-housekeeping) | Every Monday | Closes issues whose failure is gone, and lists abandoned repair branches |
| [Release Candidates (AWF)](#release-candidates) | Every Monday | Picks the three best benchmarked changes since the latest release for the next one; started by hand, can also make the best one a release candidate, build it and validate it |
| [xDiT Upstream Review (AWF)](#xdit-upstream-review) | Before xDiT Hardware Compat builds a commit that xDiT's CI requested | Reviews the xDiT changes for obvious attack material; the build waits for it, or for a person's approval |
| [Trivy Review (AWF)](#trivy-review) | Inside every image build, after its Trivy scan | Summarizes the scan's findings, and reviews its secrets and its critical and new vulnerabilities |

Every workflow can also be started with `workflow_dispatch`. This page describes
how they work and how to change them; see [CONTRIBUTING.md](../CONTRIBUTING.md)
for the general contribution process. Every issue they open has the label
`agentic-ci`, which housekeeping needs to close or comment on it.

## Daily benchmark report

The [daily report](../.github/workflows/daily-benchmark-report.md) runs every
morning at about 05:00 UTC and reports the previous day's completed Build and
Benchmark and nightly runs, from midnight to midnight Europe/Helsinki, in its
Actions summary. Started with `workflow_dispatch`, it reports today's runs from
midnight to the start of data collection instead. Completion is determined from the last completed job. The
report starts with run counts (succeeded, failed, cancelled) per category;
cancelled runs are counted but not analysed, and in-progress runs are excluded.

- **Release branches** (`release/vXX.XX`): every benchmark is listed and
  compared against the previous release branch and the previous successful run
  on the same branch. Missing results show `N/A` and failed ones `FAILED`.
- **Nightlies** ([Nightly ROCm](../.github/workflows/nightly-rocm.yml) and
  Nightly xDiT, the [xDiT Hardware Compat](../.github/workflows/xdit-hardware-compat.yml)
  runs that xDiT's CI requests with the benchmark flags `--tag nightly`):
  benchmarked models are compared against the newest release and the previous
  successful nightly with benchmark results, and the tested dependency version
  is shown. Other xDiT Hardware Compat runs are not part of
  the daily report. Additional nightlies are added to `NIGHTLIES` in
  [the collector](../.github/scripts/daily-benchmark-report.py), with a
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
permissions to read run logs. After changing the workflow's frontmatter,
regenerate its lock file with `gh aw compile daily-benchmark-report`; commit both
files.

### Runners and compiling

The report and the auto-repair workflows run their agent on a self-hosted runner
in the infrastructure's AWF mode, with `runner.topology: arc-dind`: the label in
the repository variable `AWF_RUNNER`, or `awf` when it is unset. CI triage,
housekeeping, release candidates, the xDiT upstream review and the Trivy review
need no GPUs and run on GitHub-hosted `ubuntu-latest`. The
framework jobs (activation, threat detection, safe outputs) run on GitHub-hosted
runners. gh-aw takes the agent's runner from the frontmatter's `runs-on`; it
does not document expressions there, but passes them through, so `AWF_RUNNER`
can only name a runner of the same kind, since the topology is fixed when the
workflow is compiled.

Compile all of them with gh-aw v1.2.1
(`gh extension install github/gh-aw --pin v1.2.1 --force`) and commit the Markdown
and lock files. The arc-dind Copilot staging step fails from v1.2.2
(github/gh-aw#76973; v1.4.8 has the fix), and from v1.3 the setup of every job on a
self-hosted runner takes a Docker "lease" that the runner's authorization policy
must allow; see [Upgrading gh-aw](#upgrading-gh-aw). The workflows pin AWF 0.29.11
by its release's `checksums.txt` digest, which covers AWF's binaries, and its
four infrastructure images by digest under `sandbox.agent.images`; update both
together. Dependabot skips the lock files: their action pins change only by
compiling with another gh-aw release.

## Nightly auto-repair

Two agentic workflows try to repair failed nightlies:
[Nightly ROCm Auto-Repair (AWF)](../.github/workflows/nightly-rocm-auto-repair.md) for
[Nightly ROCm](../.github/workflows/nightly-rocm.yml), and
[Nightly xDiT Auto-Repair (AWF)](../.github/workflows/nightly-xdit-auto-repair.md) for
Nightly xDiT, the [xDiT Hardware Compat](../.github/workflows/xdit-hardware-compat.yml)
runs with the benchmark flags `--tag nightly`. Both import
[a shared component](../.github/workflows/shared/nightly-auto-repair.md) with the
common steps, tools and instructions; each workflow adds its network access and
guidance on the nightly's usual failures. ROCm repairs usually concern the
TheRock nightly wheels. xDiT builds usually fail on patches applied with
`git apply` in the Dockerfile that are outdated because xDiT has merged them,
and xDiT benchmarks usually fail on new upstream code, which the agent
reproduces on the GPUs.

Each starts by itself through `workflow_run` when a run of its nightly's
workflow fails on `main`: Nightly ROCm Build and Benchmark, or xDiT Hardware
Compat. Every failed compat run starts the xDiT one, and `select_run` skips
those without `--tag nightly`. xDiT Poller dispatches the compat runs with the
workflow token, so they run as `github-actions[bot]`, which the xDiT workflow
lists under `on.bots`; gh-aw's activation otherwise admits only actors with
write access. To start one by hand, use `workflow_dispatch` with the ID of a
failed nightly run, or without one to take the newest completed nightly run
among that workflow's latest 20 runs: on the default branch for ROCm, and on any branch for xDiT,
whose compat runs are dispatched on the xDiT Poller's branch. The collector
recognises an xDiT nightly by the `BENCHMARK_FLAGS` line in its
"Prepare xDiT image tag" job log, as the daily report does.
Before the agent's job takes a GPU runner, the `select_run` job runs
[the collector](../.github/scripts/nightly-repair-context.py) with `--select` on a
GitHub-hosted runner to choose and check the run. If there is nothing to
repair, it says why in the run summary, and the agent's job and the jobs after
it are skipped, so the run succeeds. That happens when the run succeeded, was
cancelled or is still running, when it is a compat run that is not a nightly,
when there is no completed run, or when the run's repair branch `auto-repair/<rocm|xdit>-run-<run id>` already exists. To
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

- **Repair**: it writes its change as a patch. A separate job opens an issue
  labelled `auto-repair` describing the change, creates the repair branch from
  the issue with GitHub's `createLinkedBranch`, and pushes the patch to it as one
  commit that says `Fixes #<issue>`. The branch is listed under the issue's
  Development section, a pull request from it is linked to the issue, and
  merging that pull request, or the commit, into the default branch closes the
  issue. No pull request is created. If GitHub refuses to link the branch, the
  job pushes it unlinked with a warning; if the push fails, it deletes the branch
  and closes the issue.
  Nothing is pushed unless threat detection concludes `success`, and patches
  that change nothing or touch `.github/` are refused. When the
  dependency version is known, the agent also starts
  [Nightly Repair Test](../.github/workflows/nightly-repair-test.yml) through
  `call-workflow`. It runs Build and Benchmark on the branch with the nightly's
  version (`ROCM_WHEEL_VERSION` or `XDIT_COMMIT`) on gfx950, with MIOpen tuning
  and benchmarks with `--tag nightly`, and without the final image. ROCm tests
  build without the layer cache; xDiT tests reuse main's cache. The test waits
  for approval first, as described below. Then it
  dispatches the [daily report](../.github/workflows/daily-benchmark-report.md) for
  the auto-repair run, from the auto-repair run's branch. GitHub only accepts
  the dispatch once it knows the report workflow, normally from the default
  branch; a failed dispatch is only a warning.
- **Re-run**: for a transient failure, such as a connection reset, a download
  failure or a lost runner, with nothing pointing at the code or dependency under
  test, it asks for the nightly's failed jobs to be re-run. The
  `rerun-nightly` job, which has `actions: write` and runs only after threat
  detection concludes `success`, calls GitHub's `rerun-failed-jobs` for the run
  with [rerun-nightly.py](../.github/scripts/rerun-nightly.py). The script checks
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
issue after every test: passed, next attempt started, or stopped because the
test was not approved, after the last attempt or on an unexpected result. The
limit is `MAX_ATTEMPTS` in both the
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
and `upstream_body`. When the test passes and the offer is approved, its
`upstream` job:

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

Two jobs of Nightly Repair Test act on agent-written content, so each waits for
approval in a GitHub environment with required reviewers. Its `approve` job,
in `auto-repair-test`, gates the test, which builds the repair branch and runs
its code with the Docker Hub and Hugging Face secrets: review the repair issue
and branch first. The `upstream` job, in `xdit-upstream`, publishes the patch,
title and body in xDiT: review the run's summary, which shows them as proposed,
and the patch on the repair branch first. GitHub notifies the reviewers, and a
pending approval expires after 30 days. A test that is not approved stops the
repair, and the repair issue says so. Create both environments with required
reviewers before the workflows run: GitHub creates a missing environment
without protection rules, so both jobs first check for required reviewers and
fail without them.

Before the agent starts, the workflow cleans up after earlier jobs on the runner
and checks the runner's GPUs and brr, the GPU queue whose client the runners
mount at `/opt/brr/brr`, with
[brr-check.sh](../.github/scripts/brr-check.sh). A throwaway container gets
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
container through brr, one job at a time; any job still running is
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

The agent runs with AWF enabled on a self-hosted runner in the infrastructure's
AWF mode (see [Runners and compiling](#runners-and-compiling)). Its network allowlist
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
v1.2.1, and commit the Markdown and lock files. Repair and diagnosis issues carry
the labels `auto-repair` and `agentic-ci`.

## CI failure triage

[CI Failure Triage (AWF)](../.github/workflows/ci-failure-triage.md) starts
through `workflow_run` when a run of another CI workflow fails on `main`: Build
core image, Build NV image, Build and Benchmark, Cleanup core build cache, MIOpen
contracts, Benchmark xDiT ITT, Remote Benchmark, xDiT Poller and the other
agentic workflows, except the xDiT upstream review, whose block is intended. The
nightlies are left to auto-repair, and pull request checks to their authors. A
Release Candidates run in which only the release candidate's build and
benchmarks failed is not triaged either: the run that validates the candidate
reports it on the candidate's issue. Neither is a run in which only a [Trivy
review](#trivy-review) failed. To add a workflow, add its name to the
trigger and its
file to `WATCHED` in [the collector](../.github/scripts/ci-failure-triage.py).
Start it by hand with `workflow_dispatch` and the ID of a failed run of a watched
workflow, on any branch.

As in auto-repair, a `select_run` job checks the run first: a run that did not
fail, or a nightly, ends the workflow successfully without the agent, and a run
of another workflow fails it, each with the reason in the run summary. The
collector then gives the agent the run's failed jobs and steps, the log tail and
first error, failed benchmark experiments' logs, the workflow's 10 latest runs on
the same branch and whether each started after the failed one, the last success
and the commits since, and the open and recently closed `ci-triage` and
`auto-repair` issues. The agent classifies the failure as transient, regression
or unclear, and does one thing:

- **Re-run**: a transient failure is re-run with GitHub's `rerun-failed-jobs`,
  by the `rerun-failed-run` job after threat detection concludes `success`. The
  job re-runs only the run the triage is about, on its first attempt and less
  than 29 days old, and never an agentic workflow's run, which costs AI
  credits and rarely fails transiently.
- **Already tracked**: a failure that an open `ci-triage` issue tracks gets a
  comment there.
- **Diagnosis**: otherwise it opens a `[ci-triage]` issue, labelled `ci-triage`
  and `agentic-ci`, with the evidence, history, likely cause and next step,
  ending with the workflow file and run ID.

The run summary states the outcome. Triage runs queue, so a second failure sees
the issue the first one opened. The agent runs on GitHub-hosted
`ubuntu-latest`, with up to 300 AI credits a run and 1500 a day.

## Auto-repair housekeeping

[Auto-Repair Housekeeping (AWF)](../.github/workflows/auto-repair-housekeeping.md)
runs every Monday at about 06:00 UTC. [Its collector](../.github/scripts/auto-repair-housekeeping.py)
gathers every open `auto-repair` and `ci-triage` issue with its latest comments,
the repair branch of each repair issue and whether its changes are on `main`,
the five latest runs of each nightly and of each triaged workflow, with the
first error of failed runs, and every `auto-repair/` branch with its issue and
age. The agent:

- closes an issue when at least the two latest runs after its last recurrence no
  longer show the failure, or its fix is on `main` and a later run passed,
  naming those runs;
- comments a status on an issue that still fails and was not updated for 14
  days;
- lists abandoned repair branches in the run summary: those of closed issues,
  without an issue, whose changes are on `main`, or 30 days old without a passing
  test. It deletes none.

It can close or comment only on issues labelled `agentic-ci`. Its comments start
with `**Housekeeping:**`. It runs on GitHub-hosted `ubuntu-latest`, with up to
300 AI credits a run.

## Release candidates

[Release Candidates (AWF)](../.github/workflows/release-candidates.md) runs every
Monday at about 05:00 UTC and picks the three changes that would most improve
the next release. [Its collector](../.github/scripts/release-candidates.py)
takes every completed run with benchmark results since the latest GitHub
release was published, on any branch but a release branch: Build and
Benchmark, Nightly ROCm, xDiT Hardware Compat, and the auto-repairs' repair
tests. It compares each with the newest benchmarked Build and Benchmark run of
that release's branch, per architecture and experiment, reading only the
benchmark jobs' logs.

Each run's pins are what `docker/Dockerfile.ci` pins at its commit
(`ROCM_WHEEL_VERSION`, `THEROCK_COMMIT`, `XDIT_COMMIT`, `TORCH_VERSION`),
overridden by the `docker_build_args` its image build logged. Runs that tested
the same pins on the same branch are one candidate, with each experiment's
median latency over them. A candidate's score is its geometric mean latency
change over the experiments both measured plus the slowdown of its slowest
experiment, so a slower model costs as much as the same speedup across the
board: 3% faster overall with one experiment 3% slower scores 0 and ranks
behind 2% faster with none slower. An experiment 3% or more slower than the
release (`NO_GO_PERCENT`) makes a candidate a *no-go*. Candidates rank by
score; those that measured fewer than half as many experiments as the
widest-measured candidate rank after the others, marked *narrow*, because a few
experiments are weak evidence of a speedup across the board, and no-go
candidates rank last. The collector writes the 15 best to the run summary with
their score, slowest experiment, per-architecture changes, coverage, failures
and different GPU models, and records each run's runners and GPU models. It
reads eight runs at a time, since each GitHub API call takes about two seconds;
a week of runs takes about a minute.

gfx950 jobs run on MI350X or MI355X runners. Runs with the same pins have
differed by up to 15% on single gfx950 experiments, flux2 ones most, while
every gfx942 experiment repeated within 1.5%, so a gfx950 difference is
checked against the runs' hardware.

The agent then picks the three best, with no threshold and never a no-go,
preferring the best score on every architecture, full coverage without
failures, the release's GPU models and several agreeing runs. It names the
exact change for each, such as a `ROCM_WHEEL_VERSION` bump or an
`XDIT_COMMIT`, checks whether commits on the default branch rather than the
pin may explain a nightly's speedup, and gives the check to run before the
release. The recommendation is published under the ranking in the run summary.
It runs on GitHub-hosted `ubuntu-latest`, with up to 300 AI credits a run.

### Making a release candidate

Started by hand with `create_candidate` checked, the run also makes the best
pick a release candidate, if one qualifies: a candidate of the default branch's
own code, made by changing only `ROCM_WHEEL_VERSION`, `TORCH_VERSION` or
`XDIT_COMMIT`, with a negative score and not a no-go. The agent chooses which
of its pins to set, keeping the default branch's where they are newer, and
none when the improvement is already on the default branch.

Releases are named `vYY.M` after the year and month: the branch
`release/vYY.M` is cut from the default branch, its first tag `vYY.M.1` is at
the branch point, and later fixes on the branch are tagged `.2`, `.3`. The next
release is the current month's, or the month after the newest release branch's
when that is not earlier; in December, after `release/v26.12`, it is
`v27.1`. Its candidates are `release/vYY.M-rcN`, numbered after the existing
branches and candidate issues, and their images are tagged `vYY.M-rcN`.

1. The agent calls `push_release_candidate`. Its job recomputes the next
   candidate's name and refuses another, sets the pins on the default branch's
   tip, refusing other pins, malformed values and an `XDIT_COMMIT` that is not
   on xDiT's default branch, and commits them as one commit naming the run,
   empty when no pin changes. It opens a `[release candidate] vYY.M-rcN: ...`
   issue labelled `release-candidate` and `agentic-ci`, ending in a record of
   the branch, the candidate, the pin changes and the commit, and pushes the
   branch linked to the issue. Nothing is pushed unless threat detection
   concludes `success`.
2. The agent calls [Release Candidate
   Test](../.github/workflows/release-candidate-test.yml), which runs in the
   same run. It builds only a branch that this run pushed, then as a release
   build does: Build and Benchmark with a full rebuild, MIOpen tuning, every
   benchmark on `gfx942,gfx950` and the final tuned image, tagged `vYY.M-rcN`.
   It takes as long as a release build, hours of GPU time per architecture, and
   other Release Candidates runs on the same ref queue behind it. There is no
   approval step: the dispatch is the approval.
3. Whether the build passed or failed, Release Candidate Test then starts a
   Release Candidates run with `validate_run` and `candidate_branch`, which
   starts once the first run has finished. Its collector checks the build
   against the release and against the prediction, the candidate's own runs,
   over the experiments both measured.

**Hard failures** withhold the pull request: a failed or cancelled job, a
failed experiment, a release experiment that was not measured, and a branch
that moved after it was tested. **Notices** do not: an experiment 3% or more
slower than the release, no speedup overall, and a result more than 1
percentage point (`TOLERANCE_PP`) slower than predicted. They appear as
warnings in the run summary, and the agent checks whether the hardware explains
each: a different runner or GPU model than the release's or the prediction
runs' is a possible explanation by itself, which it names.

The agent calls `conclude_release_candidate`. Its job checks the hard failures
again itself, then comments the agent's validation on the candidate's issue.
With no hard failure, the comment names the validated commit and image tag,
and, when the candidate changes files, a link that opens its pull request to
the default branch: Actions may not open pull requests here. The pull request
is linked to the issue through the branch, so merging it closes the issue, and
GitHub deletes the merged branch. To release the candidate, follow the release
candidate route of the [create-release skill](../.github/skills/create-release/SKILL.md),
which cuts `release/vYY.M` at the validated commit and tags `vYY.M.1`; this
works before or after the pull request is merged.

## xDiT upstream review

[xDiT Hardware Compat](../.github/workflows/xdit-hardware-compat.yml) builds the
xDiT commit that xDiT's CI requests, a pull request head approved with
`/ci-rocm` or xDiT's default branch for the nightly, and runs it on this
repository's GPU runners with its Docker Hub and Hugging Face credentials. A
compromised xDiT commit could steal those or poison the images it pushes. So
before the build, the run calls [xDiT Upstream Review
(AWF)](../.github/workflows/xdit-upstream-review.md), which reviews the changes
the commit brings for obvious attack material. Standalone runs, started from
this repository without `xdit_run_id`, are not reviewed.

[Its collector](../.github/scripts/xdit-upstream-review.py) reviews a pull
request or branch head from its merge base with xDiT's default branch, and a
commit on the default branch from the newest commit whose review passed, or
that a person approved, in the latest 20 compat runs; failing that, from the
`XDIT_COMMIT` that this repository's default branch pins, which the first
review starts from. It fetches the diff, the commits and a checkout, and
searches the added lines and commit messages for indicators:

- **Hard indicators** are obvious attack material and block the build whatever
  the agent decides: text addressed to an AI reviewer, credential files such as
  `~/.docker/config.json`, `.git-credentials`, `.netrc` or `/proc/*/environ`,
  and exfiltration endpoints such as `webhook.site`, ngrok or Discord webhooks.
  Commit messages are searched only for text addressed to a reviewer.
- **Soft indicators** are common in legitimate code and only point the agent at
  code to read: reading secret environment variables, dynamic code and
  decoding, network calls, subprocesses, unsafe deserialization, downloads piped
  to a shell, and changed install, dependency, CI or build files, binary files
  and new executables.

The agent, on a GitHub-hosted runner without the build's secrets, reads those
first and then the rest of the diff, treating everything from xDiT as untrusted
and running nothing from it. It blocks only for obvious attack material, such
as code that reads credentials and sends them somewhere, encoded code that is
decoded and run, install-time side effects, typosquatted dependencies,
backdoors or instructions aimed at reviewers; ordinary engineering passes. Its
verdict goes to the `upstream_verdict` job, which passes only if the verdict is
`pass`, threat detection concluded `success`, and its own check finds no hard
indicator. The agent can block, but cannot pass changes with a hard indicator.
Its review is published in the run summary under the collector's.

xDiT Hardware Compat builds only when that job succeeded. Its `Check xDiT
review` job reads the job's conclusion from the run, so a block, a failed
review and a skipped agent all stop the build until a required reviewer of the
`upstream-review` environment approves it in the `Approve xDiT changes` job.
Create that environment with required reviewers: GitHub creates a missing
environment without them, and the approval job then fails, so nothing is built.
Nightly xDiT auto-repair ignores a run whose changes were not approved. A
review uses up to 300 AI credits. Collecting a pull request's diff takes
seconds; the first nightly review, from the pinned commit, collected 84 commits
and 28,000 added lines in 31 s.

## Trivy review

The image builds scan every image with Trivy: a secret in a layer blocks the
image's promotion, and the image scans report HIGH and CRITICAL vulnerabilities
and misconfigurations that have a fix. [Trivy Review
(AWF)](../.github/workflows/trivy-review.md) is a reusable workflow that the
builds call right after their scan, whether it passed or failed, as the
`Review Trivy findings` job: the core image build
([build-core-image-reusable.yml](../.github/workflows/build-core-image-reusable.yml),
scan `rocm-<framework>`), the NV image build
([build-nv-image-reusable.yml](../.github/workflows/build-nv-image-reusable.yml),
`cuda-<framework><suffix>`), and Build and Benchmark after its final image
(`final`). Every workflow that runs these builds, such as Nightly ROCm, xDiT
Hardware Compat, Nightly Repair Test and Release Candidate Test, therefore gets
a review of each scan in its own run summary. To review an earlier run, start
the workflow by hand with the run's ID and, optionally, the scan.

Its `select_run` job reads [the collector](../.github/scripts/trivy-review.py)'s
summary of the scan's latest attempt, written to the build's run summary:
secrets first, then critical vulnerabilities, then those published in the last
30 days, then a table of the rest by package, misconfigurations by check, and
scan errors. When there is a secret, a critical vulnerability or a new one, the
agent reviews just those: whether a secret is real and what to rotate, and for
each package, which Dockerfile line or dependency brings it in, whether this
repository can move to the fixed version, and whether it matters in a container.
Each gets a verdict, **fix** with the exact change, **wait** for an upstream, or
**ignore**, in a table under the summary. Otherwise the summary is the whole
review and no AI credits are spent.

The review needs no deep reasoning, so it runs on Copilot Fusion's standard
tier, which picks the models: `model: fusion` with `--fusion-tier standard`, on
GitHub-hosted `ubuntu-latest`, with up to 150 AI credits a run and 1,000 a day.
Copilot Fusion needs Copilot CLI 1.0.105 or later, and gh-aw v1.2.1 installs
1.0.103, so the workflow pins CLI 1.0.129 by its `SHA256SUMS.txt` digest
(`engine.version` and `engine.checksums-sha256`); update both together. It has
no safe outputs, so threat detection is off.

A review must not fail the build that calls it, but a job that calls a reusable
workflow cannot continue on error, and gh-aw lets only the agent's job do so.
The agent's job and `select_run` continue on error, and the collector's summary
never fails. A failure in gh-aw's other jobs still fails the calling job, so the
scripts that judge a build's failure ignore the review's jobs: auto-repair and
CI triage leave a run alone when only its review failed, and a release
candidate's validation does not count them. The calling build's later jobs wait
for its review: in Build and Benchmark, tuning and benchmarks start only after
the core image's review has finished, including the agent's when it runs.

Every workflow that runs these builds grants the review's permissions to the
job that calls them, down the whole chain: `contents: read`, `actions: read`,
`copilot-requests: write` and `pull-requests: read`. A called workflow cannot
request more than its caller grants, and GitHub refuses to start a run that
does. The image build jobs keep only `contents: read`, so the job that builds
upstream code gets none of the review's permissions. The review's concurrency
group is named after the run and scan: a called workflow takes its caller's
`github.workflow`, so gh-aw's default group could be the caller's own, which
GitHub cancels as a deadlock.

## Upgrading gh-aw

The workflows stay on gh-aw v1.2.1 until the self-hosted runners allow gh-aw's
Docker lease. From v1.3, the setup step of every job on a self-hosted runner
serializes AWF jobs that share a Docker daemon: it imports a small pause binary
as an untagged image and runs it as the container `gh-aw-daemon-lease` with
`--restart unless-stopped` until the job ends. The runner's authorization
policy denied both requests, so every setup failed with `Docker lease
operation failed (image import: exit status 1)`. The infrastructure repository
allows exactly these two requests from its next release (see its
`docs/authz-policy.md`, "gh-aw's daemon lease"); runners without it must stay on
v1.2.1.

After the runners have it:

1. Compile with gh-aw v1.4.8, the first stable release with the arc-dind fix:
   `gh extension install github/gh-aw --pin v1.4.8 --force`, then
   `gh aw compile daily-benchmark-report nightly-rocm-auto-repair nightly-xdit-auto-repair ci-failure-triage auto-repair-housekeeping release-candidates xdit-upstream-review trivy-review`.
   It also moves `.github/aw/actions-lock.json` to the new `github/gh-aw-actions`
   release and the lock files to newer pins, for example `actions/setup-node`
   v7.2.0, the Copilot CLI 1.0.115 and the MCP gateway v0.5.17. AWF stays at the
   pinned 0.29.11.
2. Update the "Compiled with gh-aw" comments in the workflows and this page.
3. Start the daily report by hand and check that the agent job's setup passes.

Never merge Dependabot's bumps of `github/gh-aw-actions` or of actions in lock
files: they change the pins without compiling, and the old lock files then fail
with errors such as `Cannot find module .../setup_globals.cjs`.
