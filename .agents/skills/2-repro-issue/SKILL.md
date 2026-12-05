---
name: 2-repro-issue
description: "Reproduce #N, investigate #N, try #N locally, or verify the bug in #N."
argument-hint: '<issue-number-or-url>'
---

# Investigate a LinkedIn-MCP issue

Evaluate the reporter packet, attached HTML, existing fixtures, and the matching source. Agents run nothing against live LinkedIn, even when a maintainer offers a session. Do not check out a PR or attempt a fix. That is `/3-verify-pr-fix`.

## 1. Read the issue

```bash
NUM=$(echo "$ARGUMENTS" | sed -E 's|.*/||; s|#||g' | grep -oE '^[0-9]+' | head -1)
[ -z "$NUM" ] && { echo "Invalid input: '$ARGUMENTS'. Pass an issue number or URL." >&2; exit 1; }
REPO=stickerdaniel/linkedin-mcp-server

gh issue view $NUM --repo $REPO --comments
```

From the thread extract the tool, arguments, observed result, runtime, LinkedIn variant, and related issues. Distinguish observations, source findings, hypotheses, and work not run.

Map the tool to code:

1. `linkedin_mcp_server/tools/<surface>.py`. MCP entrypoint and arg validation
2. `docs/linkedin-architecture.md`. Generated ownership table; follow it to `linkedin_mcp_server/linkedin/<owner>.py` rather than treating `linkedin/extractor.py` as the implementation
3. `linkedin_mcp_server/linkedin/fields.py`. `PERSON_SECTIONS` / `COMPANY_SECTIONS` (each entry = one navigation)
4. The owner-local test, usually `tests/linkedin/test_<owner>.py`; use `tests/test_fields.py`, `tests/test_identifiers.py`, and `tests/test_link_metadata.py` for those owners, and `tests/linkedin/test_facade_*.py` only for facade contracts

## 2. Packet and source

Inspect the relevant source at the current SHA. Do not invent a LinkedIn result or an unimplemented tool call.

This step is complete when the report names the issue, the code SHA, the inspected evidence, the facts established, the unverified runtime claims, and the next decision.

Use one of:

- supported by reporter evidence
- confirmed in source
- reproduced from attached HTML or a fixture
- needs more evidence (list the specific missing fields)
- not supported by the supplied evidence

A capture or fixture from a different account never refutes a failure on the reporter's account. Target content language is not the authenticated account's UI language. Captures and URL or attribute evidence may establish the needed variation.

If the next decision needs a runtime observation, name the exact unresolved question and ask the reporter for redacted page HTML or the captured result.

## 3. Report

```
**#<N>**. <one-line issue summary>
**SHA:** <short-sha>
**Inspected:** <packet fields and source files>
**Facts established:** <list>
**Unverified:** <runtime claims not checked>
**Verdict:** <supported by reporter evidence | confirmed in source | reproduced from attached HTML or a fixture | needs more evidence | not supported by the supplied evidence>
**Evidence:** <2 to 4 lines>
**Likely code path:** <file:line>. <one-line why>
**Next:** <missing fields | /3-verify-pr-fix N | fix sketch>
```

## Non-negotiables

- Do not edit code, commit, or check out a PR.
