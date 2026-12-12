---
name: review-pr
description: Review GitHub PRs or post PR comments, inline findings, approvals, or requests for changes.
---

Read the PR head and verify findings. Keep private feedback in chat. Ordinary comments: non-code coordination or questions. One review per diff: each code finding (even optional test suggestions) gets its own 1–2-sentence thread on the changed line. Summary: cross-cutting points only.

- `COMMENT`: nonblocking feedback or your own PR.
- `REQUEST_CHANGES`: verified merge blockers.
- `APPROVE` only for requested sign-off on a checked, merge-ready PR.

Install if needed: `cargo install --git https://github.com/stickerdaniel/sosie --tag v0.4.0 --locked sosie-cli`. Resolve requires `GH_TOKEN`, `GITHUB_TOKEN`, or (public PRs only) `preview.login` set to the posting account.

Preview `{repo,issue: PR number,body}` or `{repo,pr,commit_id: head SHA,event,body,comments:[{path,line,side,body}]}`. Run `sosie resolve draft.json resolved.json` then `sosie render resolved.json preview`. Add `--width 1440` only for inline reviews. Check for clipping. Show the target PR and only a successful, complete, unclipped render with every thread in diff context.

Get one explicit human approval in chat of the exact render before posting, even pending reviews. Stop on rejection. After approval, reread the PR head even for comments. If head or draft changed, preview again for fresh approval. Otherwise publish once. REST body: only `body` for comments, only `commit_id,event,body,comments` for reviews.
