# create-release

Creates a GitHub release in the repository associated with the current checkout.
Supports GitHub-generated notes, user-provided Markdown, or output from the
`create-release-notes` skill.
It can also release a candidate made and validated by Release Candidates (AWF),
cutting `release/vYY.M` at the validated commit, or start a new candidate.
