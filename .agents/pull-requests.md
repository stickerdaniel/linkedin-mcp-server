# Pull requests

## PR body

- Under a `## Synthetic prompt` heading, write a Markdown blockquote with a short prompt that would reproduce the PR diff in a fresh Claude Code session. Don't copy the user's first message; distill the conversation into a single instruction covering the full scope of changes.
- End PR bodies with `<Job> with <model> (<effort>) in <tool> via <host>.`
  Repeat `<job> with <model> (<effort>)` joined by `and` for each model that did a job.
  Example: `Implemented with Claude Opus 5.5 (xhigh) and reviewed with GPT-6 Pro (max) in Claude Code via T3 Code.`
  Effort is the run's reasoning setting. Read it for each model from the host's thread settings (T3 Code: `modelSelection`), launch flags, the environment (`$CLAUDE_EFFORT`), a subagent's definition or a delegate call. Humans are `Human`. Ask for other unknown values.
  Write names as their makers do; an operating system is not a host.
  Keep attribution in that line: before pushing, amend agent `Co-authored-by` trailers out of your commits.

## Submitting

`gt submit` opens one PR per branch. To ship a multi-commit change as a single
PR, keep it on one branch and use `gh pr create`.

## Merging a stack

Use `gt merge`, which merges every PR from `main` up to the current branch. Do
not merge a stack one PR at a time with `gh pr merge`: deleting the merged
branch can close the PR above, which then cannot be reopened or retargeted.

If that happens, rebase the closed PR's branch onto `main`, force-push with a
lease, open a replacement, and link it in a comment on the closed one.

## Greptile reviews

Greptile reviews no draft on its own; converting the PR out of draft starts the
first pass.

A later push to a non-draft PR is reviewed again, but Greptile edits its
existing comment instead of posting a new one. Verify that its
`Last reviewed commit` SHA equals the PR's current head; don't rely on a
timestamp.

Greptile posts initial reviews as PR review comments, but follow-ups as **issue comments**. Always check both.

```bash
gh api repos/{owner}/{repo}/pulls/{pr}/reviews    # initial reviews
gh api repos/{owner}/{repo}/pulls/{pr}/comments   # inline comments
gh api repos/{owner}/{repo}/issues/{pr}/comments   # follow-up reviews

# Succeeds only if Greptile reviewed the current head.
sha='^[0-9a-f]{40}$'
head=$(gh pr view {pr} --json headRefOid --jq .headRefOid) &&
reviewed=$(gh api repos/{owner}/{repo}/issues/{pr}/comments \
  --jq '[.[]
         | select(.user.login == "greptile-apps[bot]")
         | select(.body | contains("Last reviewed commit:"))
         | .body
         | capture("Last reviewed commit:.*?/commit/(?<sha>[0-9a-f]{40})").sha]
        | last') &&
printf '%s\n' "$head" | grep -Eq "$sha" &&
printf '%s\n' "$reviewed" | grep -Eq "$sha" &&
test "$reviewed" = "$head"
```
