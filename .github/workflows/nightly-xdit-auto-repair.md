---
name: Nightly xDiT Auto-Repair
on:
  # TEMP: on push, repairs the latest Nightly xDiT run if it failed, so this can be tested before it is on main. Remove before merging.
  push:
    branches: [feature/agentic-run-analyzer-workflow]
  workflow_dispatch:
    inputs:
      run_id:
        description: 'Failed Nightly xDiT run to repair, on any branch; leave empty for the latest completed run on any branch'
        required: false
        default: ''
      attempt:
        description: 'Repair attempt; 1 starts a new repair branch. nightly-repair-test.yml sets later attempts.'
        required: false
        default: '1'
      previous_run:
        description: 'For attempt 2 or later, the auto-repair run whose repair test failed'
        required: false
        default: ''

permissions:
  contents: read
  actions: read
  issues: read
  copilot-requests: write

concurrency:
  job-discriminator: ${{ inputs.run_id || github.run_id }}

engine: copilot
# A self-hosted runner in the infrastructure's AWF mode (rootless DinD, GPUs through brr).
runs-on: [self-hosted, awf]
runner:
  topology: arc-dind
# Compiled with gh-aw v1.2.1: v1.2.2+ breaks arc-dind (github/gh-aw#76973). Keep the
# AWF release the runner's authz policy was validated against; v1.2.1 defaults to 0.29.7
# and has no reviewed pin for 0.29.11. The SHA256 of its checksums.txt is the v1.2.2 pin.
sandbox:
  agent:
    id: awf
    version: "0.29.11"
    checksums-sha256: "d520f7716e3ee942490e1823b0f6c73b5933172961115bf702d22850d8a6f527"
    # Extra CA for the API proxy, from the runner's AWF_API_PROXY_CA_CERT (empty when
    # unset): AMD's network routes the Copilot API through a TLS-intercepting proxy.
    ca-cert: /opt/awf-api-proxy-ca.crt
network:
  allowed:
    - python
timeout-minutes: 60
max-ai-credits: 1000
max-daily-ai-credits: 3000

imports:
  - uses: shared/nightly-auto-repair.md
    with:
      nightly: xdit
      # Nightly xDiT is also dispatched on other branches; repair those runs from their own commit.
      any_branch: true
---

## Nightly xDiT

Nightly xDiT builds this repository's images against the latest xDiT commit;
the dependency version is that commit, passed to the build as `XDIT_COMMIT`.
The image tags are in the failing run's log; use those, or the last successful
run's, for GPU checks.

`docker/Dockerfile.ci` clones `https://github.com/xdit-project/xDiT`, resets it
to `XDIT_COMMIT`, applies this repository's `patches/xfuser_*.patch` with
`git apply` (the patches directory is bind-mounted, not copied), and installs
it with pip. The most common failure is an outdated patch: `git apply` fails
during the image build because upstream changed the patched code, and usually
upstream has already made the same change. Read upstream xDiT through the
GitHub tools, or with `curl -f` from `raw.githubusercontent.com` or the GitHub
API compare endpoint, at the failing commit and at the last successful run's
commit.

For a patch that no longer applies:

1. Identify the failing patch in `first_error_excerpt` and the files it
   touches.
2. Download those files at the failing commit into a scratch tree under
   `/tmp/gh-aw/agent/xdit/`, keeping their upstream paths, for example with
   `curl -f --max-time 60 --create-dirs -o /tmp/gh-aw/agent/xdit/<path>
   https://raw.githubusercontent.com/xdit-project/xDiT/<commit>/<path>`.
3. Check the patch against that tree from the checkout with
   `git apply --check --unsafe-paths --directory=/tmp/gh-aw/agent/xdit patches/<patch>`.
   Adding `--reverse` checks whether upstream already contains the change.
4. If upstream already contains the patch's change, entirely or in an
   equivalent form you have compared line by line, remove the patch file and
   its `git apply` line from `docker/Dockerfile.ci`. If only part of it is
   upstream, or upstream moved the code, refresh the patch so that it applies
   to the failing commit and keeps the same behaviour, and check it as in step
   3. Never drop a patch whose change upstream lacks.

For other failures, such as dependency conflicts or API changes in xDiT,
compare upstream xDiT between the two commits and check the packages it now
requires on PyPI.
