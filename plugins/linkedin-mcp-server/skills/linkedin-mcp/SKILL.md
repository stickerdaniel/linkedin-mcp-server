---
name: linkedin-mcp
description: Use LinkedIn data for profile, company, job, post, feed, inbox, recruiting, and outreach work through the bundled LinkedIn MCP server. Use only for an explicit LinkedIn request.
---

# LinkedIn MCP

Use the bundled `linkedin` MCP server only when the user explicitly asks for
LinkedIn data or an action on LinkedIn. Do not call LinkedIn tools for unrelated
work, health checks, or background maintenance.

## Operating rules

- Start with the smallest read operation that can answer the request.
- Treat profile, company, job, post, feed, and message results as live LinkedIn
  evidence. Distinguish retrieved facts from inference.
- Keep searches and result pages modest. Do not collect data in bulk or spam.
- Never enable the plugin or its MCP server, edit the host's plugin configuration,
  or start a login flow merely because LinkedIn might be useful. If either
  component is disabled, explain that state and stop.
- `send_message`, `reply_to_conversation` and `connect_with_person` are write
  actions. Use them only when the user explicitly authorizes the
  exact recipient and action. Confirm the final message or connection note
  unless the user has already supplied it.
- `archive_conversation` is a write action too: it moves a thread out of the
  user's inbox. Use it only when the user explicitly asks to archive that
  thread.
- `save_job` adds a job to the user's saved jobs. Use it only for jobs the user
  asked to save.
- `dismiss_job`, and `search_jobs` given `dismiss_ids`, hide a job from every
  later search and cannot be undone. Use them only for jobs the user asked to
  dismiss.
- `submit_easy_apply` is a write action too, and it writes even when it does not
  submit: LinkedIn saves the answers to the account and prefills them into the
  next application. Use it only when the user authorizes the posting and the
  answers. Only `confirm_submit` sends the application, and a sent one cannot be
  taken back.
- Do not retry a failed write action unless the result proves it was not sent.

## Browser and authentication

The server uses a managed Chromium browser and the user's own LinkedIn session.
Installing or enabling the plugin does not sign in. The first LinkedIn data
request may prepare the browser, import an existing local session, or require a
visible login window. If LinkedIn presents a captcha, two-factor prompt, or
other user-owned authentication step, stop and ask the user to complete it.

If browser setup or authentication is still in progress, report that exact
state and retry once after it finishes. Do not loop, launch extra browser
instances, clear profiles, or replace the user's browser session.

## Tool selection

- Profiles: `get_my_profile`, `get_person_profile`, `search_people`, and
  `get_sidebar_profiles`.
- Companies: `get_company_profile`, `get_company_posts`, `search_companies`,
  and `get_company_employees`.
- Jobs: `search_jobs`, `get_saved_jobs`, `get_job_details`,
  `get_job_apply_url` and `get_easy_apply_form`. `get_easy_apply_form` opens
  the Easy Apply form, so use it only when the user is preparing an
  application. Read the form before answering it: `submit_easy_apply` keys its
  answers by the exact labels that read returned.
- Content: `get_feed`, `search_posts`, `get_my_posts`, and `get_post`.
  `get_post` returns only the discussion currently loaded, not a complete
  comment export. Use `get_post_analytics` for your own posts' private metrics.
  It requires an activity URN or a permalink identifying that activity.
  Keep likes distinct from total reactions and missing counts distinct from
  zero; the tools do not supply an engagement score or ranking.
- Scheduled posts: `get_scheduled_posts` reads the queue without changing it.
  Preserve the displayed time zone and report it as unknown when absent.
- Messages: `get_inbox`, `get_conversation`, and `search_conversations`.
- Writes: `send_message`, `reply_to_conversation` (answer an existing thread,
  InMail included), `connect_with_person`, `archive_conversation`,
  `save_job`, `dismiss_job`, `search_jobs` with `dismiss_ids`, `unsave_job`,
  `archive_job` and `submit_easy_apply`, subject to the explicit authorization
  rules above.
- Session: `get_session_status` says whether a login is saved without opening
  a browser or a login window; it does not prove LinkedIn still accepts it.
- Cleanup: use `close_session` only when the user asks to end the managed
  browser session or when the current LinkedIn task is finished and no follow-up
  call is expected.
