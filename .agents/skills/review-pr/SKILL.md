---
name: review-pr
description: Review GitHub PRs or post PR comments, inline findings, approvals, or requests for changes.
---

Read the PR head and verify findings. Keep private feedback in chat. Ordinary comments: non-code coordination or questions. One review per diff: each code finding (even optional test suggestions) gets its own 1–2-sentence thread on the changed line. Summary: cross-cutting points only.

- `COMMENT`: nonblocking feedback or your own PR.
- `REQUEST_CHANGES`: verified merge blockers.
- `APPROVE` only for requested sign-off on a checked, merge-ready PR.

Write `{repo,issue: PR number,body}` or `{repo,pr,commit_id: head SHA,event,body,comments:[{path,line,side,body}]}` to `draft.json`. Preview it:

- If sosie is on `PATH` or at `~/.local/share/sosie/latest/sosie` (Windows: `%LOCALAPPDATA%\sosie\latest\sosie.exe`), run `<found path> resolve draft.json resolved.json`, then `<found path> render resolved.json preview`. Add `--width 1440` only for inline reviews. Resolve requires `GH_TOKEN`, `GITHUB_TOKEN`, or (public PRs only) `preview.login` set to the posting account. Render exit 3 with only the `author-association-unknown` loss warning is success. Check for clipping. Show the target PR and the complete render with every thread in diff context.
- If sosie is missing, fails or clips, install nothing. Show in chat the target PR, event, body, and each inline comment with path, line and side. Put bodies verbatim in code blocks with fences longer than any inside.

Get one explicit human approval in chat of the exact preview before posting, even pending reviews. Stop on rejection. After approval, reread the PR head even for comments. If head or draft changed, preview again for fresh approval. Otherwise publish once. REST body: only `body` for comments, only `commit_id,event,body,comments` for reviews.
