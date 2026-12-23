# Notes — create-release

## 1. Draft vs published

Published releases create the git tag immediately, which pins future builds to
the exact tagged commit. Only use `--draft` if the user explicitly requests it —
drafts do not create a tag until published.

## 2. Versioning

The version is the release month, not the publication date: `v26.11.2` was a fix
published in December, after `v26.12.1`. A release candidate's version and number
come from the release branches and earlier candidates, so do not rename one.

## 3. Release candidates

Release Candidates (AWF), started by hand with `create_candidate`, commits the
best candidate's pins on the default branch's tip as `release/vYY.M-rcN`, builds
and benchmarks it as a release build does, and comments the validation on its
issue. Failed jobs or experiments, unmeasured release experiments, or a branch
that moved after its build withhold the validation; slower experiments and a
result below its prediction only add notices.

The release branch is cut at the validated commit, the exact commit built and
benchmarked, not at the default branch, which may have moved on; the pins reach
the default branch through the candidate's pull request. Merging that pull
request deletes the candidate branch, but the pull request keeps its commit, so
the release branch can still be cut after the merge. A candidate that changes no
files has no pull request: cut its release branch before deleting its branch.
