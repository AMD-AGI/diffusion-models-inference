---
name: create-release
description: "Create a GitHub release with tag and notes, directly or from a validated release candidate. Use when: create release, tag release, publish release, draft release, new version, cut release, release candidate, release a candidate, make a release candidate."
argument-hint: "<vYY.M.P | release/vYY.M-rcN>"
user-invocable: true
disable-model-invocation: false
---

# Create GitHub Release

## Preflight

Complete the shared [repository skill preflight](../preflight/SKILL.md) before continuing.

## Versioning [^2](./notes.md#2-versioning)

- A release `vYY.M` is named after the year and month. Its branch `release/vYY.M` is cut from
  the default branch, its first tag `vYY.M.1` is at the branch point, and fixes on the branch
  are tagged `vYY.M.2`, `vYY.M.3`.
- The next release is the current month's, or the month after the newest release branch's
  when that is not earlier.
- A release candidate is the branch `release/vYY.M-rcN` with image tag `vYY.M-rcN`, made and
  validated by Release Candidates (AWF).

## Choose a route

- **Release a candidate** — a new release `vYY.M.1` from a validated candidate, when the user
  names a candidate branch or issue or asks to release one: [From a release candidate](#from-a-release-candidate)
- **Make a candidate** — when the user asks for a candidate rather than a release:
  [dispatch Release Candidates (AWF) with `create_candidate`](./commands.md#make-a-release-candidate),
  report the run, and stop; it comments the validation on the candidate's issue
- **Direct** — any other release, for example a fix `vYY.M.2` on a release branch: [Steps](#steps)

## From a release candidate [^3](./notes.md#3-release-candidates)

1. **Identify the candidate** — [list release candidates](./commands.md#list-release-candidates);
   if the user named none, show the newest and ask which
2. **Check its validation** — [read its record and validation](./commands.md#candidate-record-and-validation)
   2.1. Stop and report why unless the newest validation comment says `✅ **Validated:**` and
        names the record's `sha`
   2.2. Report the validation's notices, such as slower experiments and their hardware explanation
   2.3. If the record has pin `changes`, report whether the candidate's pull request is merged;
        the release does not wait for it, but ask the user to confirm when it is not
3. **Determine the release** — version from the record, tag `<version>.1`, branch `release/<version>`
   3.1. [Verify the tag and release do not exist](./commands.md#verify-tag-and-release) and
        [the release branch does not exist](./commands.md#verify-release-branch)
   3.2. Previous tag: the latest version tag from [recent tags](./commands.md#list-recent-tags)
   3.3. Ask draft or published (default: published) [^1](./notes.md#1-draft-vs-published)
4. **Determine release notes** — as in step 2 of the direct route, from the previous tag to the record's `sha`
5. **Present commands** — [create the release branch at the record's `sha`](./commands.md#create-release-branch-at-commit),
   then the matching release command with `--target release/<version>`; wait for one explicit confirmation
6. **Execute** — create the branch, then the release, then [show the release URL](./commands.md#view-release-url)
   and [record the release on the candidate's issue](./commands.md#record-the-release-on-the-candidate)
7. **Report the image** — the candidate's tested final image has the tag in the record's
   `image_tag`; `orchestrate-release` or `trigger-build-and-benchmark` can use it as `base_image`
   for the release build

## Steps

1. **Determine the tag** — convention: `vYY.M.P` (e.g., `v26.5.1`)
   1.1. [List recent tags](./commands.md#list-recent-tags) to suggest next logical tag
   1.2. [Resolve repository and default branch](./commands.md#resolve-context)
   1.3. [Verify the tag and release do not exist](./commands.md#verify-tag-and-release)
   1.4. Ask target commit/branch (default: repository default branch)
   1.5. Ask draft or published (default: published) [^1](./notes.md#1-draft-vs-published)
2. **Determine release notes** — offer three options:
   2.1. Auto-generate from commits — [find previous tag](./commands.md#list-recent-tags) for `--notes-start-tag`
   2.2. User provides markdown directly
   2.3. Use `create-release-notes` skill first, then pass output here
3. **Build the command** — pick the matching template:
   3.1. Auto-generated notes → [create-release-auto](./commands.md#create-release-auto-notes)
   3.2. Auto-generated notes, draft → [create-release-auto-draft](./commands.md#create-release-auto-notes-draft)
   3.3. Explicit notes → [create-release-explicit](./commands.md#create-release-explicit-notes)
   3.4. Explicit notes, draft → [create-release-explicit-draft](./commands.md#create-release-explicit-notes-draft)
4. **Present command** — show to user, wait for explicit confirmation
5. **Execute** — run command, then [show the release URL](./commands.md#view-release-url)
6. **Publish draft** (optional) — [publish-draft](./commands.md#publish-draft)
