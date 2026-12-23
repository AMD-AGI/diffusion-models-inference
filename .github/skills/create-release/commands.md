# Commands — create-release

## Resolve context

```bash
REPO=$(gh repo view --json nameWithOwner --jq '.nameWithOwner')
DEFAULT_BRANCH=$(gh repo view "$REPO" --json defaultBranchRef --jq '.defaultBranchRef.name')
```

## List recent tags

```bash
git tag --list 'v*' --sort=-version:refname | head -10
```

## Verify tag and release

Both commands must report no match before creation:

```bash
git tag --list 'TAG'
git ls-remote --exit-code --tags origin 'refs/tags/TAG' 2>/dev/null || true
gh release view TAG --repo "$REPO" --json tagName 2>/dev/null || true
```

## Create release auto notes

Published (default):

```bash
gh release create TAG \
  --repo "$REPO" \
  --title "TITLE" \
  --target TARGET \
  --generate-notes \
  --notes-start-tag PREVIOUS_TAG
```

## Create release auto notes draft

```bash
gh release create TAG \
  --repo "$REPO" \
  --title "TITLE" \
  --target TARGET \
  --draft \
  --generate-notes \
  --notes-start-tag PREVIOUS_TAG
```

## Create release explicit notes

```bash
gh release create TAG \
  --repo "$REPO" \
  --title "TITLE" \
  --target TARGET \
  --notes "RELEASE_NOTES_MARKDOWN"
```

## Create release explicit notes draft

```bash
gh release create TAG \
  --repo "$REPO" \
  --title "TITLE" \
  --target TARGET \
  --draft \
  --notes "RELEASE_NOTES_MARKDOWN"
```

## Publish draft

```bash
gh release edit TAG --repo "$REPO" --draft=false
```

## View release URL

```bash
gh release view TAG --repo "$REPO" --json url --jq '.url'
```

## List release candidates

```bash
gh issue list --repo "$REPO" --label release-candidate --state all --limit 10 \
  --json number,state,title,url --jq '.[] | "#\(.number) \(.state) \(.title) \(.url)"'
```

## Candidate record and validation

The record that `push_release_candidate` wrote at the end of the issue, then the newest
validation comment by GitHub Actions:

```bash
gh issue view ISSUE --repo "$REPO" --json body \
  --jq '.body | capture("<!-- release-candidate (?<record>\\{.*\\}) -->").record | fromjson'
gh issue view ISSUE --repo "$REPO" --json comments \
  --jq '[.comments[] | select(.author.login == "github-actions" and (.body | startswith("## Validation")))] | last | .body'
```

## Verify release branch

Must report no match before creation:

```bash
git ls-remote --heads origin 'refs/heads/release/VERSION'
```

## Create release branch at commit

```bash
gh api "repos/$REPO/git/refs" -f ref='refs/heads/release/VERSION' -f sha='SHA'
```

## Record the release on the candidate

Merging the candidate's pull request has already closed its issue; otherwise close it:

```bash
gh issue comment ISSUE --repo "$REPO" --body "Released as [TAG](RELEASE_URL) from \`release/VERSION\` at \`SHA\`."
gh issue close ISSUE --repo "$REPO" --reason completed
```

## Make a release candidate

```bash
gh workflow run release-candidates.lock.yml --repo "$REPO" --ref "$DEFAULT_BRANCH" -f create_candidate=true
gh run list --repo "$REPO" --workflow release-candidates.lock.yml --event workflow_dispatch --limit 1 \
  --json databaseId,url,status --jq '.[0]'
```
