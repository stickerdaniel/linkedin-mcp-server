---
name: review-pr
description: Review GitHub PRs or post PR comments, inline findings, approvals, or requests for changes.
---

Read the PR head and verify findings. Keep private feedback in chat. Ordinary comments: non-code coordination or questions. One review per diff: each code finding (even optional test suggestions) gets its own 1–2-sentence thread on the changed line. Summary: cross-cutting points only.

- `COMMENT`: nonblocking feedback or your own PR.
- `REQUEST_CHANGES`: verified merge blockers.
- `APPROVE` only for requested sign-off on a checked, merge-ready PR.

Preview `{repo,issue: PR number,body}` or `{repo,pr,commit_id: head SHA,event,body,comments:[{path,line,side,body}]}` in `draft.json`. Resolve requires `GH_TOKEN`, `GITHUB_TOKEN`, or (public PRs only) `preview.login` set to the posting account.

Before each preview, run the platform block. Reserve its install directory for official latest-stable installs. Add `--width 1440` only for inline reviews.

macOS/Linux:

```sh
(
  unset SOSIE_VERSION SOSIE_RELEASES_URL &&
  export SOSIE_INSTALL_DIR="$HOME/.local/share/sosie/latest" &&
  installer=$(curl -q -fsSL https://sosie.page/install) &&
  test -n "$installer" &&
  sh -c "$installer" >&2 &&
  "$SOSIE_INSTALL_DIR/sosie" resolve draft.json resolved.json &&
  "$SOSIE_INSTALL_DIR/sosie" render resolved.json preview
)
```

Windows: run `powershell.exe -NoProfile -File latest.ps1` with this script:

```powershell
$ErrorActionPreference = 'Stop'
$env:SOSIE_VERSION = $null
$env:SOSIE_RELEASES_URL = $null
$env:SOSIE_INSTALL_DIR = Join-Path $env:LOCALAPPDATA 'sosie\latest'
$installer = Invoke-RestMethod -Uri https://sosie.page/install.ps1
if ([string]::IsNullOrWhiteSpace($installer)) { throw 'Empty installer' }
& ([scriptblock]::Create($installer)) -NoPath
& (Join-Path $env:SOSIE_INSTALL_DIR 'sosie.exe') resolve draft.json resolved.json
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& (Join-Path $env:SOSIE_INSTALL_DIR 'sosie.exe') render resolved.json preview
exit $LASTEXITCODE
```

Check for clipping. Show the target PR and only a successful, complete, unclipped render with every thread in diff context.

Get one explicit human approval in chat of the exact render before posting, even pending reviews. Stop on rejection. After approval, reread the PR head even for comments. If head or draft changed, preview again for fresh approval. Otherwise publish once. REST body: only `body` for comments, only `commit_id,event,body,comments` for reviews.
