# MCP Server for LinkedIn

<!-- mcp-name: io.github.stickerdaniel/linkedin-mcp-server -->

<p align="left">
  <a href="https://pypi.org/project/mcp-server-linkedin/" target="_blank"><img src="https://img.shields.io/pypi/v/mcp-server-linkedin?color=blue" alt="PyPI"></a>
  <a href="https://github.com/stickerdaniel/linkedin-mcp-server/actions/workflows/ci.yml" target="_blank"><img src="https://github.com/stickerdaniel/linkedin-mcp-server/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI Status"></a>
  <a href="https://github.com/stickerdaniel/linkedin-mcp-server/actions/workflows/release.yml" target="_blank"><img src="https://github.com/stickerdaniel/linkedin-mcp-server/actions/workflows/release.yml/badge.svg?branch=main" alt="Release"></a>
  <a href="https://github.com/stickerdaniel/linkedin-mcp-server/blob/main/LICENSE" target="_blank"><img src="https://img.shields.io/badge/License-Apache%202.0-%233fb950?labelColor=32383f" alt="License"></a>
</p>

Open-source MCP server that connects LinkedIn to Claude, Codex, Cursor and any other MCP client. It runs on your machine with your own browser session. Your agent reads profiles, researches companies, finds and saves jobs, and sends messages and connection requests. Cadenza is my hosted version.

## Ask your agent

`get_company_profile` and `get_company_posts` read a company page and its posts:

```text
Summarize this company
and its latest posts.
```

`search_jobs` and `save_job` find jobs and save them to your account:

```text
Find product manager jobs
in Berlin and save the best ones.
```

`get_inbox` reads your recent conversations:

```text
List the conversations in my
inbox that need a reply.
```

> Independent open-source project. Not affiliated with LinkedIn or Microsoft. LinkedIn is a trademark of LinkedIn Corporation.

<br/>
<details open>
<summary><strong>LinkedIn MCP Sponsor</strong></summary>
<br/>
<a href="https://www.unipile.com/?utm_source=partner&amp;utm_campaign=linkedin-mcp-server" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://github.com/user-attachments/assets/c2e7f3b4-6812-4f28-8728-10f882a44e0e">
    <img src="https://github.com/user-attachments/assets/89ab8932-ae79-41c2-8416-a699e924218b" alt="Unipile, one API for every LinkedIn feature" width="100%">
  </picture>
</a>

> This MCP server is supported by [**Unipile**](https://www.unipile.com/?utm_source=partner&utm_campaign=linkedin-mcp-server). Unipile is the fully managed cloud option for developers: a hosted LinkedIn API for Classic, Sales Navigator, and Recruiter that handles auth, sessions, and infrastructure for you.

[Try Unipile free for 7 days →](https://www.unipile.com/?utm_source=partner&utm_campaign=linkedin-mcp-server)

<br/>

<a href="https://cadenza.page/?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=oss_sponsor&amp;utm_content=banner" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://github.com/user-attachments/assets/e7dc04a7-4b2c-4f8f-bffa-77895f02a9b4">
    <img src="https://github.com/user-attachments/assets/8b8ffaf4-ac80-4943-bb14-88562d636a35" alt="Cadenza, hosted LinkedIn MCP for your AI assistant" width="100%">
  </picture>
</a>

> [**Cadenza**](https://cadenza.page/?utm_source=github&utm_medium=readme&utm_campaign=oss_sponsor&utm_content=name) is the single hosted MCP server for all your LinkedIn needs. It covers Classic, Sales Navigator, and Recruiter with 100+ actions, each within limits you set. Works on web, desktop, and mobile.

<a href="https://cadenza.page/?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=oss_sponsor&amp;utm_content=cta">Try Cadenza →</a>

<br/>

<a href="https://zernio.link/sticker-daniel-banner" target="_blank">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://github.com/user-attachments/assets/f8b34875-c2b7-4466-b430-51fda4875720">
    <img src="https://github.com/user-attachments/assets/ef30cb05-80a7-4b03-a9d4-186c6db2fe43" alt="Zernio, official APIs for every social channel" width="100%">
  </picture>
</a>

> [**Zernio**](https://zernio.link/sticker-daniel-link) gives your agents official APIs for every social channel. Post, reply, and run ads on Instagram, TikTok, X, YouTube, Threads, and more, through one API or MCP server.

[Try Zernio free →](https://zernio.link/sticker-daniel-free)
</details>

---

<a id="installation-methods"></a>

<a id="installation-methods---linkedin-mcp-server"></a>

## Install the LinkedIn MCP Server

[![uvx](https://img.shields.io/badge/uvx-Quick_Install-de5fe9?style=for-the-badge&logo=data:image/svg+xml;base64,PHN2ZyB3aWR0aD0iNDEiIGhlaWdodD0iNDEiIHZpZXdCb3g9IjAgMCA0MSA0MSIgZmlsbD0ibm9uZSIgeG1sbnM9Imh0dHA6Ly93d3cudzMub3JnLzIwMDAvc3ZnIj4KPHBhdGggZD0iTS01LjI4NjE5ZS0wNiAwLjE2ODYyOUwwLjA4NDMwOTggMjAuMTY4NUwwLjE1MTc2MiAzNi4xNjgzQzAuMTYxMDc1IDM4LjM3NzQgMS45NTk0NyA0MC4xNjA3IDQuMTY4NTkgNDAuMTUxNEwyMC4xNjg0IDQwLjA4NEwzMC4xNjg0IDQwLjA0MThMMzEuMTg1MiA0MC4wMzc1QzMzLjM4NzcgNDAuMDI4MiAzNS4xNjgzIDM4LjIwMjYgMzUuMTY4MyAzNlYzNkwzNy4wMDAzIDM2TDM3LjAwMDMgMzkuOTk5Mkw0MC4xNjgzIDM5Ljk5OTZMMzkuOTk5NiAtOS45NDY1M2UtMDdMMjEuNTk5OCAwLjA3NzU2ODlMMjEuNjc3NCAxNi4wMTg1TDIxLjY3NzQgMjUuOTk5OEwyMC4wNzc0IDI1Ljk5OThMMTguMzk5OCAyNS45OTk4TDE4LjQ3NzQgMTYuMDMyTDE4LjM5OTggMC4wOTEwNTkzTC01LjI4NjE5ZS0wNiAwLjE2ODYyOVoiIGZpbGw9IiNERTVGRTkiLz4KPC9zdmc+Cg==)](#connect-linkedin-to-any-mcp-client-with-uvx-recommended)
[![Install MCP Bundle](https://img.shields.io/badge/Claude_Desktop_MCPB-d97757?style=for-the-badge&logo=anthropic)](#connect-linkedin-to-claude-desktop-mcp-bundle)
[![Codex Plugin](https://img.shields.io/badge/Codex-Plugin-24292f?style=for-the-badge&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI%2BPHBhdGggZmlsbD0iI2ZmZmZmZiIgZmlsbC1ydWxlPSJldmVub2RkIiBjbGlwLXJ1bGU9ImV2ZW5vZGQiIGQ9Ik04LjA4Ni40NTdhNi4xMDUgNi4xMDUgMCAwMTMuMDQ2LS40MTVjMS4zMzMuMTUzIDIuNTIxLjcyIDMuNTY0IDEuN2EuMTE3LjExNyAwIDAwLjEwNy4wMjljMS40MDgtLjM0NiAyLjc2Mi0uMjI0IDQuMDYxLjM2NmwuMDYzLjAzLjE1NC4wNzZjMS4zNTcuNzAzIDIuMzMgMS43NyAyLjkxOCAzLjE5OC4yNzguNjc5LjQxOCAxLjM4OC40MjEgMi4xMjZhNS42NTUgNS42NTUgMCAwMS0uMTggMS42MzEuMTY3LjE2NyAwIDAwLjA0LjE1NSA1Ljk4MiA1Ljk4MiAwIDAxMS41NzggMi44OTFjLjM4NSAxLjkwMS0uMDEgMy42MTUtMS4xODMgNS4xNGwtLjE4Mi4yMmE2LjA2MyA2LjA2MyAwIDAxLTIuOTM0IDEuODUxLjE2Mi4xNjIgMCAwMC0uMTA4LjEwMmMtLjI1NS43MzYtLjUxMSAxLjM2NC0uOTg3IDEuOTkyLTEuMTk5IDEuNTgyLTIuOTYyIDIuNDYyLTQuOTQ4IDIuNDUxLTEuNTgzLS4wMDgtMi45ODYtLjU4Ny00LjIxLTEuNzM2YS4xNDUuMTQ1IDAgMDAtLjE0LS4wMzJjLS41MTguMTY3LTEuMDQuMTkxLTEuNjA0LjE4NWE1LjkyNCA1LjkyNCAwIDAxLTIuNTk1LS42MjIgNi4wNTggNi4wNTggMCAwMS0yLjE0Ni0xLjc4MWMtLjIwMy0uMjY5LS40MDQtLjUyMi0uNTUxLS44MjFhNy43NCA3Ljc0IDAgMDEtLjQ5NS0xLjI4MyA2LjExIDYuMTEgMCAwMS0uMDE3LTMuMDY0LjE2Ni4xNjYgMCAwMC4wMDgtLjA3NC4xMTUuMTE1IDAgMDAtLjAzNy0uMDY0IDUuOTU4IDUuOTU4IDAgMDEtMS4zOC0yLjIwMiA1LjE5NiA1LjE5NiAwIDAxLS4zMzMtMS41ODkgNi45MTUgNi45MTUgMCAwMS4xODgtMi4xMzJjLjQ1LTEuNDg0IDEuMzA5LTIuNjQ4IDIuNTc3LTMuNDkzLjI4Mi0uMTg4LjU1LS4zMzQuODAyLS40MzguMjg2LS4xMi41NzMtLjIyLjg2MS0uMzA0YS4xMjkuMTI5IDAgMDAuMDg3LS4wODdBNi4wMTYgNi4wMTYgMCAwMTUuNjM1IDIuMzFDNi4zMTUgMS40NjQgNy4xMzIuODQ2IDguMDg2LjQ1N3ptLS44MDQgNy44NWEuODQ4Ljg0OCAwIDAwLTEuNDczLjg0MmwxLjY5NCAyLjk2NS0xLjY4OCAyLjg0OGEuODQ5Ljg0OSAwIDAwMS40Ni44NjRsMS45NC0zLjI3MmEuODQ5Ljg0OSAwIDAwLjAwNy0uODU0bC0xLjk0LTMuMzkzem01LjQ0NiA2LjI0YS44NDkuODQ5IDAgMDAwIDEuNjk1aDQuODQ4YS44NDkuODQ5IDAgMDAwLTEuNjk2aC00Ljg0OHoiLz48L3N2Zz4%3D)](#connect-linkedin-to-codex-plugin)
[![Claude Code Plugin](https://img.shields.io/badge/Claude_Code-Plugin-d97757?style=for-the-badge&logo=claude&logoColor=d97757)](#connect-linkedin-to-claude-code-plugin)
[![Cursor Plugin](https://img.shields.io/badge/Cursor-Plugin-000000?style=for-the-badge&logo=cursor)](#connect-linkedin-to-cursor-plugin)
[![Docker](https://img.shields.io/badge/Docker-Universal_MCP-008fe2?style=for-the-badge&logo=docker&logoColor=008fe2)](#run-the-linkedin-mcp-server-in-docker)

| Tool | Description |
|------|-------------|
| `get_person_profile` | Read profile sections: experience, education, skills, projects, volunteering, posts. |
| `get_my_profile` | Read your own profile, with the same section selection as other profiles. |
| `connect_with_person` | Send a connection request with an optional note, or accept an incoming one. |
| `get_sidebar_profiles` | Find recommended profile links, including people you may know. |
| `get_inbox` | List recent inbox conversations, with links to open individual threads. |
| `get_conversation` | Read a conversation's messages using a LinkedIn username or thread ID. |
| `search_conversations` | Search messages by keyword and return links to matching conversation threads. |
| `archive_conversation` | Archive a conversation by thread ID; a repeat call reports it already archived. |
| `send_message` | Message a profile after confirmation. Threads use `reply_to_conversation`. |
| `reply_to_conversation` | Reply inside an existing thread or InMail by thread ID. Sends after confirmation. |
| `get_company_profile` | Read company information, with optional sections for posts and open jobs. |
| `get_company_posts` | Read recent posts from a company's feed, with links to the original posts. |
| `search_companies` | Find companies by keyword and return links to their LinkedIn profiles. |
| `get_company_employees` | Find company employees, optionally filtered by name, title, or skill. |
| `search_jobs` | Find job postings by keyword and location, with job IDs; can dismiss known ones. |
| `get_saved_jobs` | List your saved job postings, with job IDs for looking up their details. |
| `save_job` | Save a job posting to your saved jobs. Leaves an already saved job alone. |
| `unsave_job` | Remove a job from your saved jobs, closed postings included. |
| `archive_job` | Move a job to the job tracker's archived tab. |
| `dismiss_job` | Dismiss a job from job search so later searches no longer show it. Irreversible. |
| `search_people` | Find people by keyword, location, degree, company, and mutual connections. |
| `get_job_details` | Read a job posting's description, requirements, and company details. |
| `get_job_apply_url` | Check whether a job uses Easy Apply or links to an employer's application. |
| `get_easy_apply_form` | Read an Easy Apply form's fields, options and prefilled values. Never submits. |
| `submit_easy_apply` | Answer an Easy Apply form by label and send it. Every run saves the answers. |
| `get_feed` | Read recent posts from your home feed, with links to the original posts. |
| `search_posts` | Search posts by keyword, optionally filtered by recency or content type. |
| `get_my_posts` | Read your recent posts and the engagement text LinkedIn shows beside them. |
| `get_post` | Read a post's text, visible comments, and engagement counters. |
| `get_post_analytics` | Read the private analytics page for one of your own posts. |
| `get_scheduled_posts` | Read your scheduled-post queue through LinkedIn's English scheduling dialog. |
| `get_session_status` | Check your saved login and browser state without opening a browser. |
| `close_session` | Close the shared browser session without deleting your saved login. |
| `open_login` | Docker: show the LinkedIn sign-in inside the chat, in clients that show MCP Apps. |

### Working with posts

Start with `get_my_posts` to find a post, then pass its permalink or activity URN
to `get_post`. The own-posts lookup also returns the `main_profile` section,
alongside `posts`. Reads return the page's text and references. Scrolling is bounded:
`max_scrolls` defaults to 5 for your posts and 3 for an individual post. Collapsed
comments and replies are not expanded, so the returned discussion can be partial.

Use `get_post_analytics` with an activity URN or a permalink identifying that
activity for a post's private performance details. It reads what LinkedIn makes
available to your account; it does not calculate a score or rank posts. Keep
impressions, members reached, likes, total reactions, comments, and reposts
distinct. A missing metric means it was not shown or captured, not zero.

`get_scheduled_posts` reads the queue without creating, editing, or deleting a
scheduled post. It currently recognizes the English dialog and defaults to 3
scrolls. Dates, times, and any time zone are returned as LinkedIn displays them;
the server does not infer a missing zone.

<br/>
<br/>

<a id="setup-with-uvx-recommended"></a>

## Connect LinkedIn to Any MCP Client with uvx (Recommended)

**Prerequisites:** [Install uv](https://docs.astral.sh/uv/getting-started/installation/).

### Installation

**Add to your MCP client's `mcpServers` configuration**

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "uvx",
      "args": ["mcp-server-linkedin@latest"],
      "env": { "UV_HTTP_TIMEOUT": "300" }
    }
  }
}
```

The `@latest` tag turns on automatic updates, which keep the server working with LinkedIn's current page structure. The server starts quickly and prepares the shared Patchright Chromium browser cache in the background under `~/.linkedin-mcp/patchright-browsers`. On the first tool call that needs authentication, it reuses a LinkedIn session from a signed-in local browser if it finds one, and otherwise opens a LinkedIn login browser window.

AI agent? Get a quick confirmation from the user before enabling automatic updates.

> [!NOTE]
> Early tool calls may return a setup/authentication-in-progress error until browser setup or login finishes. If you prefer to create a session explicitly, run `uvx mcp-server-linkedin@latest --login`.

### Setup Help

<details>
<summary><b>🔧 Configuration</b></summary>

<details>
<summary>Transport modes</summary>

- **Default (stdio)**: Standard communication for local MCP servers
- **Streamable HTTP**: For a web-based MCP server
- If no transport is specified, the server defaults to `stdio`
- An interactive terminal without explicit transport shows a chooser prompt

</details>

<details>
<summary>CLI options</summary>

**Session:**

- `--login` - Open a browser to sign in and save the session
- `--import-from-browser [BROWSER]` - Reuse a session from a locally signed-in Chromium browser (`chrome`, `chromium`, `brave`, `edge`, `arc`, `vivaldi`, `helium`, `yandex`, `whale`, `coccoc`, `opera`, `opera_gx`, `auto`). Bare flag picks `auto`, the most recently used browser with a live LinkedIn session.
- `--auto-import` / `--no-auto-import` - Import a session from a signed-in local browser on the first tool call that needs one, before falling back to manual login (default: on). Skipped in Docker, behind a proxy, and on a non-loopback HTTP bind. On macOS the keychain may prompt once.
- `--logout` - Clear the stored session
- `--login-viewer` - Docker only: show the `--login` browser at a token-protected URL on port 6080 (see [Authentication](#authentication))
- `--user-data-dir PATH` - Browser profile directory (default: ~/.linkedin-mcp/profile). Rotating or clearing a session deletes this directory *and its parent*, which holds the stored cookies and derived profiles.
- `--claim-profile-root` - Take over a profile directory the server will not claim on its own, such as one whose parent already holds other files. Needed once per directory.

**Transport:**

- `--transport {stdio,streamable-http}` - Force the transport mode (default: stdio)
- `--host HOST` / `--port PORT` / `--path PATH` - HTTP server address (defaults: 127.0.0.1, 8000, /mcp)
- `--http-token-file PATH` - Require `Authorization: Bearer <token>` from HTTP clients, with the token read from this file (one trailing newline ignored, at least 32 characters). A file whose permission bits grant group or other access is refused (`chmod 600`). ACLs are not read, so on macOS also remove ACL entries (`chmod -N <file>`, check with `ls -le`). Windows does not check its permissions, so keep it in a folder only your account can read, or use the environment variable. Required for a `--host` other than loopback. Environment: `LINKEDIN_MCP_HTTP_TOKEN`; the file wins when both are set.

**Timeouts:**

- `--timeout MS` - Timeout for a single page operation (default: 5000)
- `--tool-timeout SECONDS` - Timeout for a whole tool call (default: 180). Raise it for calls that read many pages, slow networks, or a cold-start browser.
- `--login-timeout SECONDS` - How long the login browser waits for you to finish signing in (default: 1800; 0 = no limit). `--login-viewer` ends the session after 30 minutes either way.
- `--login-inline-wait SECONDS` - How long a tool call waits for a login to finish before telling the model to retry (default: 25, max 45; 0 = return at once)

**Shared browser:**

- `--browser-wait SECONDS` - How long to wait for another server process to hand over the shared browser (default: 25, max 45; 0 = report busy at once). Only matters with several MCP clients running at once.
- `--browser-min-hold SECONDS` - Shortest time this process keeps the shared browser before handing it over (default: 20). Clamped to 3 seconds below `--browser-wait`, so raise that one along with it. Higher means fewer browser restarts but longer waits for other clients.
- `--browser-idle-timeout SECONDS` - Close an idle browser and release the profile after this long without a tool call (default: 600; 0 = keep it open)

**Browser:**

- `--no-headless` - Show the browser window (useful for debugging)
- `--chrome-path PATH` - Path to a Chrome/Chromium executable
- `--proxy-server URL` - Route browser traffic through a proxy, as `scheme://host:port`. Set it up **before** `--login`; see [Using a proxy](#using-a-proxy).

**Other:**

- `--log-level {DEBUG,INFO,WARNING,ERROR}` - Logging level (default: WARNING)

</details>

<details>
<summary>Import a session from your everyday browser</summary>

If you are already signed into LinkedIn in Chrome, Chromium, Brave, Edge, Arc, Vivaldi, Helium, Yandex, Naver Whale, Cốc Cốc, Opera, or Opera GX, you can skip the manual `--login` step and reuse that session:

```bash
# Auto-pick the most recently used browser with a live LinkedIn session
uvx mcp-server-linkedin@latest --import-from-browser
# Or target a specific browser
uvx mcp-server-linkedin@latest --import-from-browser brave
```

This reads the browser's LinkedIn cookies, validates them against your feed, and saves them to `~/.linkedin-mcp/profile/`, the same place `--login` writes to. Notes:

- With several signed-in browsers, the most recently used live LinkedIn session is tried first. If LinkedIn rejects it (revoked or remote-logged-out), the next most recent is tried automatically; the first the server accepts is imported. There is no prompt to pick. Pass a browser name to target one specifically.
- On macOS the OS keychain may prompt to allow access to the browser's Safe Storage. Close the source browser first for the most reliable read.
- Cookies protected by Chrome 127+ app-bound encryption (`v20`) cannot be decrypted without OS elevation; in that case use `--login` instead.
- Imported cookies match a real login's on-disk set. The local server reads them back in full from the saved profile; the Docker bridge narrows to the same minimal auth subset it uses for a normal session.

</details>

<details>
<summary>HTTP mode and debugging</summary>

**Basic Usage Examples:**

```bash
# Run with debug logging
uvx mcp-server-linkedin@latest --log-level DEBUG
```

**HTTP Mode Example (for web-based MCP clients):**

```bash
uvx mcp-server-linkedin@latest --transport streamable-http --host 127.0.0.1 --port 8080 --path /mcp
```

Any other `--host` needs a token: set `LINKEDIN_MCP_HTTP_TOKEN` or pass `--http-token-file` (a file only your account can read), and send `Authorization: Bearer <token>` from the client. The Docker HTTP example under [Setup with Docker](#run-the-linkedin-mcp-server-in-docker) shows both halves.

Runtime server logs are emitted by FastMCP/Uvicorn.

Several MCP clients can run at once and share one LinkedIn session. If one gets
a "browser is busy" message, retry. The first client to sign in signs in all of
them.

Do not run `--login` or `--logout` on the host while a Docker container uses the
same `~/.linkedin-mcp` directory.

**Test with mcp inspector:**

1. Install and run mcp inspector ```bunx @modelcontextprotocol/inspector```
2. Click pre-filled token url to open the inspector in your browser
3. Select `Streamable HTTP` as `Transport Type`
4. Set `URL` to `http://localhost:8080/mcp`
5. Connect
6. Test tools

</details>

</details>

<details>
<summary><b>❗ Troubleshooting</b></summary>

<details>
<summary>Installation issues</summary>

- Ensure you have uv installed: `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Check uv version: `uv --version` (should be 0.4.0 or higher)
- On first run, `uvx` downloads all Python dependencies. On slow connections, uv's default 30s HTTP timeout may be too short. The recommended config above already sets `UV_HTTP_TIMEOUT=300` (seconds) to avoid this.
- *Windows, `DLL load failed while importing _greenlet`*: move to greenlet 3.5.5 or newer, whose published Windows wheels carry the C++ runtime inside the extension again. A fresh `uvx` run resolves that on its own; an environment that pins its dependencies needs `uv lock --upgrade-package greenlet`. Only greenlet 3.3.1 through 3.5.4 need `MSVCP140.dll`, which neither the python.org installer nor the `uv`-managed builds carry, and a greenlet built from source can need it at any version. Where the version cannot be moved, the [Microsoft Visual C++ Redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist) supplies that DLL. Reported as [greenlet#525](https://github.com/python-greenlet/greenlet/issues/525), fixed in [greenlet#526](https://github.com/python-greenlet/greenlet/pull/526).

</details>

<details>
<summary>Session issues</summary>

- Browser profile is stored at `~/.linkedin-mcp/profile/`
- Managed browser downloads are cached at `~/.linkedin-mcp/patchright-browsers/`
- *The browser cache keeps growing*: a server upgrade can bring a new Chromium revision, and Patchright keeps the old one for as long as any installed version still references it. `uvx` keeps one archive per version you have ever run, so every one of them holds such a reference and the old revisions stay. The server logs a warning naming the revisions it is holding and how much space they take. To reclaim it, stop every LinkedIn MCP Server instance, delete `~/.linkedin-mcp/patchright-browsers/`, and let the next launch download the current browser.

</details>

<details>
<summary>Login issues</summary>

- Make sure you have only one active LinkedIn session at a time
- LinkedIn may require a login confirmation in the LinkedIn mobile app for `--login`
- LinkedIn may show a captcha challenge during login. Run `uvx mcp-server-linkedin@latest --login` which opens a browser where you can solve it manually.

</details>

<details>
<summary>Timeout issues</summary>

- *Page operations failing* (elements not found, navigation hangs): increase the browser page-op timeout: `--timeout 10000` or `TIMEOUT=10000` (milliseconds, default 5000).
- *Entire tool calls timing out* (e.g. multi-section profiles, cold-start Chromium, slow containers): increase the per-tool execution timeout: `--tool-timeout 300` or `TOOL_TIMEOUT=300` (seconds, default 180).
- *First tool call with no session*: if a locally logged-in browser has a live LinkedIn session, the server auto-imports it (see `AUTO_IMPORT_FROM_BROWSER` / `--auto-import`) instead of forcing a manual login. On macOS the keychain may prompt once for Safe Storage access. If no importable browser session exists, it falls back to opening a login window and waits up to `LOGIN_INLINE_WAIT` seconds (default 25, max 45; `--login-inline-wait`) so a quick sign-in resolves in one call. If the wait elapses, the tool returns a pending signal and the model retries in about 30 seconds. Neither the auto-import nor the inline wait applies under Docker or when the server is bound to a non-loopback HTTP host. Create the session on the host with `--login`, or use the explicit Docker `--login --login-viewer` command.
- Users on slow connections may need higher values for either.

</details>

<details>
<summary>Told to run <code>--login</code> on the host when you already did</summary>

- If tool calls answer "No valid LinkedIn session is available in Docker" on a machine that is *not* a container, the runtime was misdetected. This happened on Linux hosts running a Docker daemon for unrelated services. Set `LINKEDIN_MCP_CONTAINER=false` to override the detection; `true` forces the opposite.

</details>

<details>
<summary>Custom Chrome path</summary>

- If Chrome is installed in a non-standard location, use `--chrome-path /path/to/chrome`
- Can also set via environment variable: `CHROME_PATH=/path/to/chrome`
- On macOS and Linux the browser must be at least as new as the one that last opened your profile, and the server refuses the launch otherwise. (Not on Windows: a browser there cannot be asked its version without starting one, so the check is off.) An older browser can silently drop stores a newer one wrote, the saved session among them, and the failure then looks exactly like an expired login. The message names both versions. Going back to the bundled Chromium after running a newer Chrome once is the usual way to meet this; either run the newer browser again, whichever one that was, or run `--login`, which moves the stored session aside and signs in fresh with the browser you have. `--logout` also clears it but discards the old session instead of keeping it recoverable, and it asks for confirmation on the terminal, so it is not usable from a server an MCP client started.
- Only Chrome, Chromium and Chrome for Testing are compared this way. Forks number themselves differently (Vivaldi is on 7.x, Edge's build number sits far below Chrome's under the same major), so pointing `CHROME_PATH` at one turns the check off rather than producing a refusal nothing could satisfy.

</details>

</details>

<br/>
<br/>

<a id="claude-desktop-mcp-bundle-formerly-dxt"></a>

## Connect LinkedIn to Claude Desktop (MCP Bundle)

**Prerequisites:** [Claude Desktop](https://claude.ai/download).

### Installation

1. Download the latest `.mcpb` artifact from [releases](https://github.com/stickerdaniel/linkedin-mcp-server/releases/latest)
2. Click the downloaded `.mcpb` file to install it into Claude Desktop
3. Call any LinkedIn tool

On startup, the MCP Bundle prepares the shared Patchright Chromium browser cache in the background. On the first tool call that needs authentication, the server reuses a LinkedIn session from a signed-in local browser if it finds one, and otherwise opens a LinkedIn login browser window.

> [!NOTE]
> Early tool calls may return a setup/authentication-in-progress error until browser setup or login finishes. Retry the tool call once the browser download or sign-in completes.

### Setup Help

<details>
<summary><b>❗ Troubleshooting</b></summary>

<details>
<summary>First-time setup behavior</summary>

- Claude Desktop starts the bundle immediately; browser setup continues in the background
- If the Patchright Chromium browser is still downloading, retry the tool after a short wait
- Managed browser downloads are shared under `~/.linkedin-mcp/patchright-browsers/`
- *The browser cache keeps growing*: Patchright keeps an old Chromium revision for as long as any installed version still references it, so an upgrade can leave both on disk. The server logs a warning naming what it holds. To reclaim the space, stop every LinkedIn MCP Server instance, delete `~/.linkedin-mcp/patchright-browsers/`, and let the next launch download the current browser.
- *Windows, the bundle exits with `DLL load failed while importing _greenlet`*: install the [Microsoft Visual C++ Redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist), or reinstall a bundle pinning greenlet 3.5.5 or newer, whose published Windows wheels carry the C++ runtime inside the extension again. A bundle pinning greenlet 3.3.1 through 3.5.4 needs `MSVCP140.dll` from that redistributable, which neither the python.org installer nor the `uv`-managed builds carry, and a greenlet built from source can need it at any version. The server names this itself on startup, and only after checking that the loader cannot produce that DLL. Reported as [greenlet#525](https://github.com/python-greenlet/greenlet/issues/525), fixed in [greenlet#526](https://github.com/python-greenlet/greenlet/pull/526).

</details>

<details>
<summary>Login issues</summary>

- Make sure you have only one active LinkedIn session at a time
- LinkedIn may require a login confirmation in the LinkedIn mobile app for `--login`
- LinkedIn may show a captcha challenge during login. Run `uvx mcp-server-linkedin@latest --login` which opens a browser where you can solve captchas manually. See the [uvx setup](#connect-linkedin-to-any-mcp-client-with-uvx-recommended) for prerequisites.

</details>

<details>
<summary>Timeout issues</summary>

- *Page operations failing* (elements not found, navigation hangs): increase the browser page-op timeout: `--timeout 10000` or `TIMEOUT=10000` (milliseconds, default 5000).
- *Entire tool calls timing out* (e.g. multi-section profiles, cold-start Chromium, slow containers): increase the per-tool execution timeout: `--tool-timeout 300` or `TOOL_TIMEOUT=300` (seconds, default 180).
- *First tool call with no session*: if a locally logged-in browser has a live LinkedIn session, the server auto-imports it (see `AUTO_IMPORT_FROM_BROWSER` / `--auto-import`) instead of forcing a manual login. On macOS the keychain may prompt once for Safe Storage access. If no importable browser session exists, it falls back to opening a login window and waits up to `LOGIN_INLINE_WAIT` seconds (default 25, max 45; `--login-inline-wait`) so a quick sign-in resolves in one call. If the wait elapses, the tool returns a pending signal and the model retries in about 30 seconds. Neither the auto-import nor the inline wait applies under Docker or when the server is bound to a non-loopback HTTP host. Create the session on the host with `--login`, or use the explicit Docker `--login --login-viewer` command.
- Users on slow connections may need higher values for either.

</details>

<details>
<summary>Use your own Chrome</summary>

- Set **Chrome executable** in the extension's settings to a Chrome, Chromium or Chrome for Testing binary, such as `/usr/bin/google-chrome`. Leave it blank to keep the bundled Chromium. It sets `CHROME_PATH`, described under *Custom Chrome path* in the uvx setup help.
- This is the fix when tool calls refuse to open the profile because a newer browser last opened it: point the setting at that newer browser instead of signing in again.

</details>

<details>
<summary>Told to run <code>--login</code> on the host when you already did</summary>

- If tool calls answer "No valid LinkedIn session is available in Docker" on a machine that is *not* a container, the runtime was misdetected. This happened on Linux hosts running a Docker daemon for unrelated services. Set `LINKEDIN_MCP_CONTAINER=false` to override the detection; `true` forces the opposite.

</details>

</details>

<br/>
<br/>

<a id="codex-plugin"></a>

## Connect LinkedIn to Codex (Plugin)

**Prerequisites:** [Codex](https://github.com/openai/codex) and [uv](https://docs.astral.sh/uv/getting-started/installation/).

### Installation

**Run in a terminal**

```bash
codex plugin marketplace add stickerdaniel/linkedin-mcp-server
codex plugin add linkedin-mcp-server@linkedin-mcp-server
```

The plugin runs the latest server release. On the first tool call that needs authentication, the server reuses a LinkedIn session from a signed-in local browser or opens a login window.

> [!NOTE]
> Early tool calls may return a setup/authentication-in-progress error until browser setup or login finishes. Retry the tool call once the browser download or sign-in completes.

<br/>
<br/>

<a id="claude-code-plugin"></a>

## Connect LinkedIn to Claude Code (Plugin)

**Prerequisites:** [Claude Code](https://code.claude.com/docs) and [uv](https://docs.astral.sh/uv/getting-started/installation/).

### Installation

**Run in a terminal**

```bash
claude plugin marketplace add stickerdaniel/linkedin-mcp-server
claude plugin install linkedin-mcp-server@linkedin-mcp-server
```

The plugin runs the latest server release. On the first tool call that needs authentication, the server reuses a LinkedIn session from a signed-in local browser or opens a login window.

> [!NOTE]
> Early tool calls may return a setup/authentication-in-progress error until browser setup or login finishes. Retry the tool call once the browser download or sign-in completes.

<br/>
<br/>

<a id="cursor-plugin"></a>

## Connect LinkedIn to Cursor (Plugin)

**Prerequisites:** [Cursor](https://cursor.com/) and [uv](https://docs.astral.sh/uv/getting-started/installation/) on your `PATH`.

### Installation

**From the Cursor Marketplace:** open **Customize** in the sidebar, search for **LinkedIn MCP**, and choose **Install**. The plugin bundles the LinkedIn skill.

**One-click MCP install** (server only, without the skill):

[![Add to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=linkedin&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJtY3Atc2VydmVyLWxpbmtlZGluQGxhdGVzdCIsIi0tdHJhbnNwb3J0Iiwic3RkaW8iXSwiZW52Ijp7IlVWX0hUVFBfVElNRU9VVCI6IjMwMCJ9fQ%3D%3D)

Both run the latest server release. On the first tool call that needs authentication, the server reuses a LinkedIn session from a signed-in local browser or opens a login window.

> [!NOTE]
> Early tool calls may return a setup/authentication-in-progress error until browser setup or login finishes. Retry the tool call once the browser download or sign-in completes.

<br/>
<br/>

<a id="setup-with-docker"></a>

## Run the LinkedIn MCP Server in Docker

<details>
<summary><strong>I know what I'm doing</strong></summary>

**Prerequisites:** Make sure [Docker](https://www.docker.com/get-started/) is installed and running.

### Authentication

Create the session directory first: `mkdir -p ~/.linkedin-mcp` (on Windows, `%USERPROFILE%\.linkedin-mcp`).

**Sign in from the chat.** In Claude Desktop and other clients that show MCP Apps, the LinkedIn sign-in opens inside the chat when a tool needs it. Ctrl+V (Cmd+V on a Mac) pastes.

**Or use the login viewer**, which shows the login browser in your own browser tab.

macOS / Linux:

```bash
docker run -it --rm \
  -v ~/.linkedin-mcp:/home/pwuser/.linkedin-mcp \
  -p 127.0.0.1:6080:6080 \
  stickerdaniel/linkedin-mcp-server:latest \
  --login --login-viewer
```

PowerShell (Windows):

```powershell
$sessionDir = Join-Path $env:USERPROFILE ".linkedin-mcp"
New-Item -ItemType Directory -Force -Path $sessionDir | Out-Null
docker run -it --rm `
  -v "${sessionDir}:/home/pwuser/.linkedin-mcp" `
  -p 127.0.0.1:6080:6080 `
  stickerdaniel/linkedin-mcp-server:latest `
  --login --login-viewer
```

Open the full URL the command prints (it carries the access token) and sign in. Ctrl+V (Cmd+V on a Mac) pastes plain ASCII text, such as a password from your password manager, into the login browser. The viewer closes itself afterwards; let the command exit on its own so the session is stored completely. It gives up after 30 minutes.

Keep the same host directory mounted at `/home/pwuser/.linkedin-mcp` on every later `docker run`, otherwise the server cannot find the session.

**Add to your MCP client's `mcpServers` configuration**

**macOS / Linux (absolute path in JSON):**

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "-v", "/absolute/path/to/.linkedin-mcp:/home/pwuser/.linkedin-mcp",
        "stickerdaniel/linkedin-mcp-server:latest"
      ]
    }
  }
}
```

Spell that first path out in full. A client runs `docker` directly rather than through a shell, so a leading `~` reaches Docker unexpanded and it refuses the mount.

**PowerShell (Windows):** use a forward-slash JSON path. A backslash path like
`C:\Users\Alice\.linkedin-mcp` fails JSON parsing because `\U` is an invalid
escape. Use `C:/Users/Alice/.linkedin-mcp` instead, replacing `Alice` with your
username.

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "-v", "C:/Users/Alice/.linkedin-mcp:/home/pwuser/.linkedin-mcp",
        "stickerdaniel/linkedin-mcp-server:latest"
      ]
    }
  }
}
```

> [!NOTE]
> In PowerShell, `~` is not expanded inside a composite Docker `-v` argument.
> Use `C:/Users/<you>/.linkedin-mcp` or build the path with
> `$env:USERPROFILE\.linkedin-mcp` before passing it to Docker.

> [!NOTE]
> Sessions expire over time. When tool calls start asking for authentication, sign in from the chat again, repeat the login viewer command above, or run `uvx mcp-server-linkedin@latest --login` on the host.

### Setup Help

<details>
<summary><b>🔧 Configuration</b></summary>

<details>
<summary>Transport modes</summary>

- **Default (stdio)**: Standard communication for local MCP servers
- **Streamable HTTP**: For a web-based MCP server
- If no transport is specified, the server defaults to `stdio`
- An interactive terminal without explicit transport shows a chooser prompt

</details>

<details>
<summary>CLI options</summary>

**Session:**

- `--auto-import` / `--no-auto-import` - Import a session from a signed-in local browser on the first tool call that needs one, before falling back to manual login (ignored in Docker). On macOS the keychain may prompt once.
- `--logout` - Clear the stored session and every profile derived from it
- `--login-viewer` - With `--login`, show the login browser at a token-protected URL on port 6080. Needs the profile mount from [Authentication](#authentication).
- `--user-data-dir PATH` - Browser profile directory (default: ~/.linkedin-mcp/profile). Rotating or clearing a session deletes this directory *and its parent*, which holds the stored cookies and derived profiles.
- `--claim-profile-root` - Take over a profile directory the server will not claim on its own, such as one whose parent already holds other files. Needed once per directory.

**Transport:**

- `--transport {stdio,streamable-http}` - Force the transport mode (default: stdio)
- `--host HOST` / `--port PORT` / `--path PATH` - HTTP server address (defaults: 127.0.0.1, 8000, /mcp)
- `--http-token-file PATH` - Require `Authorization: Bearer <token>` from HTTP clients, with the token read from this file (one trailing newline ignored, at least 32 characters). A file whose permission bits grant group or other access is refused (`chmod 600`). ACLs are not read, so on macOS also remove ACL entries (`chmod -N <file>`, check with `ls -le`). Windows does not check its permissions, so keep it in a folder only your account can read, or use the environment variable. Required for a `--host` other than loopback. Environment: `LINKEDIN_MCP_HTTP_TOKEN`; the file wins when both are set.

**Timeouts:**

- `--timeout MS` - Timeout for a single page operation (default: 5000)
- `--tool-timeout SECONDS` - Timeout for a whole tool call (default: 180). Raise it for calls that read many pages, slow networks, or a cold-start browser.
- `--login-timeout SECONDS` - How long the login browser waits for you to finish signing in (default: 1800; 0 = no limit). `--login-viewer` ends the session after 30 minutes either way.
- `--login-inline-wait SECONDS` - How long a tool call waits for a login to finish before telling the model to retry (default: 25, max 45; 0 = return at once)

**Shared browser:**

- `--browser-wait SECONDS` - How long to wait for another server process to hand over the shared browser (default: 25, max 45; 0 = report busy at once). Only matters with several MCP clients running at once.
- `--browser-min-hold SECONDS` - Shortest time this process keeps the shared browser before handing it over (default: 20). Clamped to 3 seconds below `--browser-wait`, so raise that one along with it. Higher means fewer browser restarts but longer waits for other clients.
- `--browser-idle-timeout SECONDS` - Close an idle browser and release the profile after this long without a tool call (default: 600; 0 = keep it open)

**Browser:**

- `--chrome-path PATH` - Path to a Chrome/Chromium executable (rarely needed in Docker)
- `--proxy-server URL` - Route browser traffic through a proxy, as `scheme://host:port`. Set it up **before** `--login`; see [Using a proxy](#using-a-proxy).

**Other:**

- `--log-level {DEBUG,INFO,WARNING,ERROR}` - Logging level (default: WARNING)

> [!NOTE]
> Plain `--login` still has no visible window in Docker. Add `--login-viewer` and publish `127.0.0.1:6080:6080` only for the one-shot login command. Docker is already headed by default, so `--no-headless` changes nothing. The experimental `--daemon` is ignored in Docker because its owner can outlive the virtual display.

</details>

<details>
<summary>HTTP mode</summary>

**HTTP Mode Example (for web-based MCP clients):**

A server bound beyond loopback requires a bearer token, and `--host 0.0.0.0`
inside the container is beyond loopback. Generate a token, hand it to the
container, and send it from the client.

Bash / macOS / Linux:

```bash
export LINKEDIN_MCP_HTTP_TOKEN="$(openssl rand -hex 32)"
docker run -it --rm \
  -v ~/.linkedin-mcp:/home/pwuser/.linkedin-mcp \
  -e LINKEDIN_MCP_HTTP_TOKEN \
  -p 127.0.0.1:8080:8080 \
  stickerdaniel/linkedin-mcp-server:latest \
  --transport streamable-http --host 0.0.0.0 --port 8080 --path /mcp
```

PowerShell (Windows):

```powershell
$env:LINKEDIN_MCP_HTTP_TOKEN = [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
$sessionDir = Join-Path $env:USERPROFILE ".linkedin-mcp"
docker run -it --rm `
  -v "${sessionDir}:/home/pwuser/.linkedin-mcp" `
  -e LINKEDIN_MCP_HTTP_TOKEN `
  -p 127.0.0.1:8080:8080 `
  stickerdaniel/linkedin-mcp-server:latest `
  --transport streamable-http --host 0.0.0.0 --port 8080 --path /mcp
```

`-e LINKEDIN_MCP_HTTP_TOKEN` without a value copies the variable from your
shell, so the token stays out of the `docker run` command line. Use the
variable rather than `--http-token-file` in Docker: a read-only secrets mount
often reports mode `0444`, which the file check refuses. The client sends the
token as a header on every request:

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "url": "http://127.0.0.1:8080/mcp",
      "headers": { "Authorization": "Bearer <your token>" }
    }
  }
}
```

The token is a static header, not an OAuth login, so a client has to support
custom headers. A request without it, or with a different one, gets `401`. The
token needs at least 32 characters.

`--host 0.0.0.0` and the `127.0.0.1:` prefix on `-p` do different jobs, and
both are needed. `--host 0.0.0.0` makes the server reachable *inside* the
container: a process bound to `127.0.0.1` in there cannot be reached through a
published port at all. The `127.0.0.1:` in front of `-p` limits it *outside*,
to this machine. Plain HTTP sends the token unencrypted, so reach the server
from another machine through an SSH tunnel or an HTTPS reverse proxy, never by
publishing the port on your network.

Without a token, a bind beyond loopback refuses to start.
`LINKEDIN_MCP_ALLOW_UNAUTHENTICATED_HTTP=true` starts it anyway, with a
warning. That is unsafe: anyone who can reach the port can use your LinkedIn
session. Use it only when something else restricts the port.

Loopback publishing limits this to the machine, not to the container. Other
containers on the same host can still reach it through `host.docker.internal`
wherever that name resolves, which is the default on Docker Desktop and
OrbStack but not on native Linux Docker.

Runtime server logs are emitted by FastMCP/Uvicorn.

The HTTP server answers requests addressed to `localhost` or to the address it
is bound to, and refuses others with `421`. That is what stops a website you
merely visit from pointing a domain at this server and using your LinkedIn
session through your own browser.

Reaching the server by any other name is refused, including a machine name on
your network and the public name in front of a reverse proxy. Either have the
proxy rewrite the upstream `Host` to the backend address, or name the host you
serve it under:

```bash
FASTMCP_HTTP_ALLOWED_HOSTS='["mcp.example"]'
```

That permits exactly that name and keeps refusing everything else. Requests
under that name still need the bearer token, and the proxy in front should
terminate HTTPS so the token never crosses the network in plain text.

**Test with mcp inspector:**

1. Install and run mcp inspector ```bunx @modelcontextprotocol/inspector```
2. Click pre-filled token url to open the inspector in your browser
3. Select `Streamable HTTP` as `Transport Type`
4. Set `URL` to `http://localhost:8080/mcp`
5. Connect
6. Test tools

</details>

</details>

<details>
<summary><b>❗ Troubleshooting</b></summary>

<details>
<summary>Docker issues</summary>

- Make sure [Docker](https://www.docker.com/get-started/) is installed
- Check if Docker is running: `docker ps`
- *Permission errors on `~/.linkedin-mcp`*: an older rootful Docker run may have created the directory as root. Fix it with `sudo chown -R "$(id -u):$(id -g)" ~/.linkedin-mcp`.

</details>

<details>
<summary>Login issues</summary>

- Make sure you have only one active LinkedIn session at a time
- LinkedIn may require a login confirmation in the LinkedIn mobile app for `--login`
- LinkedIn may show a captcha challenge during login. Run `uvx mcp-server-linkedin@latest --login` which opens a browser where you can solve captchas manually. See the [uvx setup](#connect-linkedin-to-any-mcp-client-with-uvx-recommended) for prerequisites.
- If Docker auth becomes stale after you re-login on the host, restart Docker once so it can fresh-bridge from the new source session generation.

</details>

<details>
<summary>Timeout issues</summary>

- *Page operations failing* (elements not found, navigation hangs): increase the browser page-op timeout: `--timeout 10000` or `TIMEOUT=10000` (milliseconds, default 5000).
- *Entire tool calls timing out* (e.g. multi-section profiles, cold-start Chromium, slow containers): increase the per-tool execution timeout: `--tool-timeout 300` or `TOOL_TIMEOUT=300` (seconds, default 180).
- *First tool call with no session*: if a locally logged-in browser has a live LinkedIn session, the server auto-imports it (see `AUTO_IMPORT_FROM_BROWSER` / `--auto-import`) instead of forcing a manual login. On macOS the keychain may prompt once for Safe Storage access. If no importable browser session exists, it falls back to opening a login window and waits up to `LOGIN_INLINE_WAIT` seconds (default 25, max 45; `--login-inline-wait`) so a quick sign-in resolves in one call. If the wait elapses, the tool returns a pending signal and the model retries in about 30 seconds. Neither the auto-import nor the inline wait applies under Docker or when the server is bound to a non-loopback HTTP host. Create the session on the host with `--login`, or use the explicit Docker `--login --login-viewer` command.
- Users on slow connections may need higher values for either.

</details>

<details>
<summary>Told to run <code>--login</code> on the host when you already did</summary>

- If tool calls answer "No valid LinkedIn session is available in Docker" on a machine that is *not* a container, the runtime was misdetected. This happened on Linux hosts running a Docker daemon for unrelated services. Set `LINKEDIN_MCP_CONTAINER=false` to override the detection; `true` forces the opposite.

</details>

<details>
<summary>Custom Chrome path</summary>

- If Chrome is installed in a non-standard location, use `--chrome-path /path/to/chrome`
- Can also set via environment variable: `CHROME_PATH=/path/to/chrome`
- On macOS and Linux the browser must be at least as new as the one that last opened your profile, and the server refuses the launch otherwise. (Not on Windows: a browser there cannot be asked its version without starting one, so the check is off.) An older browser can silently drop stores a newer one wrote, the saved session among them, and the failure then looks exactly like an expired login. The message names both versions. Going back to the bundled Chromium after running a newer Chrome once is the usual way to meet this; either run the newer browser again, whichever one that was, or run `--login`, which moves the stored session aside and signs in fresh with the browser you have. `--logout` also clears it but discards the old session instead of keeping it recoverable, and it asks for confirmation on the terminal, so it is not usable from a server an MCP client started.
- Only Chrome, Chromium and Chrome for Testing are compared this way. Forks number themselves differently (Vivaldi is on 7.x, Edge's build number sits far below Chrome's under the same major), so pointing `CHROME_PATH` at one turns the check off rather than producing a refusal nothing could satisfy.
- In the documented Docker setup this check does not apply. The container never opens the profile you created with `--login`; it derives its own from your cookies, and by default rebuilds that from scratch on every start, so there is nothing for an older image to downgrade. With `EXPERIMENTAL_PERSIST_DERIVED_RUNTIME` the derived profile is kept, and an image tag that moves backwards then throws it away and re-derives it, again with nothing for you to do. The check matters on the host, where the server opens that profile directly. Not during `--login` itself, which moves the old profile aside before it starts a browser and so can never trip it.

</details>

</details>

</details>

<br/>
<br/>


## Using a proxy

LinkedIn scores the address a session signs in from. Your account's usual IP address is the safe one. You should use a proxy in your country when the server cannot use it: a VPS, another country, or a second account that must not share the first one's address.

With a paid provider, use a sticky residential session that holds one address (never per-request rotation). A WireGuard full tunnel or Tailscale exit node on your home network works when the server should use your usual home address.

### Setup Help

<details>
<summary><b>🔧 Configuration</b></summary>

- Set the proxy up **before** `--login`. Moving an existing session to a new address triggers a LinkedIn checkpoint. That includes a session from `--import-from-browser`, which was created on your real address.
- `--proxy-server scheme://host:port` or `PROXY_SERVER`, with `http`, `https`, `socks4` or `socks5`. Only browser traffic is routed, not the MCP transport.
- Pass credentials through `PROXY_USERNAME` and `PROXY_PASSWORD`, or include them in `PROXY_SERVER` using the combined `http://user:pass@host:port` form. The combined form is not accepted by the `--proxy-server` CLI option.
- `PROXY_BYPASS=localhost,127.0.0.1,::1` reaches local targets directly. With a proxy set, Chromium routes `localhost` through it too.

</details>

<details>
<summary><b>❗ Troubleshooting</b></summary>

- Chromium cannot authenticate to a SOCKS proxy, so credentials require an `http(s)` endpoint. If your provider only offers authenticated SOCKS5, run a local relay that holds the credentials and point the server at that.
- A wrong proxy password shows up as a timeout or a failed sign-in, because Chromium retries the authentication challenge until the page times out. If sessions stop working right after you add a proxy, check the proxy credentials first.
- Auto-import is skipped while a proxy is configured: the imported session would move from your real address to the proxy. Use `--login`.
- Inside a container `127.0.0.1` is the container itself, so a relay on the host is `host.docker.internal`; native Linux Docker also needs `--add-host=host.docker.internal:host-gateway`.

</details>

<br/>
<br/>

## Setup from Source (Develop & Contribute)

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/stickerdaniel/linkedin-mcp-server/blob/main/.github/CONTRIBUTING.md) for architecture guidelines and checklists. Search existing issues first, then use the [issue forms](https://github.com/stickerdaniel/linkedin-mcp-server/issues/new/choose) for anything new. AI agents follow the [issue-packet skill](https://github.com/stickerdaniel/linkedin-mcp-server/blob/main/.agents/skills/issue-packet/SKILL.md).

**Prerequisites:** [Git](https://git-scm.com/downloads) and [uv](https://docs.astral.sh/uv/) installed

### Installation

**Run in a terminal**

```bash
# 1. Clone repository
git clone https://github.com/stickerdaniel/linkedin-mcp-server
cd linkedin-mcp-server

# 2. Install UV package manager (if not already installed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 3. Install dependencies
uv sync
uv sync --group dev

# 4. Install pre-commit hooks
uv run pre-commit install

# 5. Start the server
uv run -m linkedin_mcp_server
```

### Setup Help

<details>
<summary><b>🔧 Configuration</b></summary>

<details>
<summary>CLI options</summary>

**Session:**

- `--login` - Open a browser to sign in and save the session
- `--import-from-browser [BROWSER]` - Reuse a session from a locally signed-in Chromium browser (`chrome`, `chromium`, `brave`, `edge`, `arc`, `vivaldi`, `helium`, `yandex`, `whale`, `coccoc`, `opera`, `opera_gx`, `auto`). Bare flag picks `auto`, the most recently used browser with a live LinkedIn session.
- `--auto-import` / `--no-auto-import` - Import a session from a signed-in local browser on the first tool call that needs one, before falling back to manual login (default: on). Skipped in Docker, behind a proxy, and on a non-loopback HTTP bind. On macOS the keychain may prompt once.
- `--status` - Check whether the stored session is valid, then exit
- `--logout` - Clear the stored session
- `--user-data-dir PATH` - Browser profile directory (default: ~/.linkedin-mcp/profile). Rotating or clearing a session deletes this directory *and its parent*, which holds the stored cookies and derived profiles.
- `--claim-profile-root` - Take over a profile directory the server will not claim on its own, such as one whose parent already holds other files. Needed once per directory.

**Transport:**

- `--transport {stdio,streamable-http}` - Force the transport mode (default: stdio)
- `--host HOST` / `--port PORT` / `--path PATH` - HTTP server address (defaults: 127.0.0.1, 8000, /mcp)
- `--http-token-file PATH` - Require `Authorization: Bearer <token>` from HTTP clients, with the token read from this file (one trailing newline ignored, at least 32 characters). A file whose permission bits grant group or other access is refused (`chmod 600`). ACLs are not read, so on macOS also remove ACL entries (`chmod -N <file>`, check with `ls -le`). Windows does not check its permissions, so keep it in a folder only your account can read, or use the environment variable. Required for a `--host` other than loopback. Environment: `LINKEDIN_MCP_HTTP_TOKEN`; the file wins when both are set.

**Timeouts:**

- `--timeout MS` - Timeout for a single page operation (default: 5000)
- `--tool-timeout SECONDS` - Timeout for a whole tool call (default: 180). Raise it for calls that read many pages, slow networks, or a cold-start browser.
- `--login-timeout SECONDS` - How long the login browser waits for you to finish signing in (default: 1800; 0 = no limit). `--login-viewer` ends the session after 30 minutes either way.
- `--login-inline-wait SECONDS` - How long a tool call waits for a login to finish before telling the model to retry (default: 25, max 45; 0 = return at once)

**Shared browser:**

- `--browser-wait SECONDS` - How long to wait for another server process to hand over the shared browser (default: 25, max 45; 0 = report busy at once). Only matters with several MCP clients running at once.
- `--browser-min-hold SECONDS` - Shortest time this process keeps the shared browser before handing it over (default: 20). Clamped to 3 seconds below `--browser-wait`, so raise that one along with it. Higher means fewer browser restarts but longer waits for other clients.
- `--browser-idle-timeout SECONDS` - Close an idle browser and release the profile after this long without a tool call (default: 600; 0 = keep it open)

**Browser:**

- `--no-headless` - Show the browser window (useful for debugging)
- `--slow-mo MS` - Delay between browser actions (default: 0, useful for debugging)
- `--viewport WxH` - Viewport size (default: 1280x720). Applies to windowless mode only; a headed launch uses the real window size.
- `--chrome-path PATH` - Path to a Chrome/Chromium executable
- `--installer-temp-dir PATH` - Existing directory for browser installation temporary files (environment: `INSTALLER_TEMP_DIR`).
- `--proxy-server URL` - Route browser traffic through a proxy, as `scheme://host:port`. Set it up **before** `--login`; see [Using a proxy](#using-a-proxy).

**Other:**

- `--log-level {DEBUG,INFO,WARNING,ERROR}` - Logging level (default: WARNING)
- `--help` - Show help

> **Note:** Most CLI options have environment variable equivalents. See `.env.example` for details.

</details>

<details>
<summary>HTTP mode and Claude Desktop</summary>

**HTTP Mode Example (for web-based MCP clients):**

```bash
uv run -m linkedin_mcp_server --transport streamable-http --host 127.0.0.1 --port 8000 --path /mcp
```

Any other `--host` needs a token: set `LINKEDIN_MCP_HTTP_TOKEN` or pass `--http-token-file` (a file only your account can read), and send `Authorization: Bearer <token>` from the client.

**Claude Desktop:**

```json
{
  "mcpServers": {
    "mcp-server-linkedin": {
      "command": "uv",
      "args": ["--directory", "/path/to/linkedin-mcp-server", "run", "-m", "linkedin_mcp_server"]
    }
  }
}
```

`stdio` is used by default for this config.

</details>

</details>

<details>
<summary><b>❗ Troubleshooting</b></summary>

<details>
<summary>Login issues</summary>

- Make sure you have only one active LinkedIn session at a time
- LinkedIn may require a login confirmation in the LinkedIn mobile app for `--login`
- LinkedIn may show a captcha challenge during login. The `--login` command opens a browser where you can solve it manually.

</details>

<details>
<summary>Tool issues</summary>

- Use `--no-headless` to watch the browser when a tool returns wrong or missing data
- Add `--log-level DEBUG` to see more detailed logging

</details>

<details>
<summary>Session issues</summary>

- Browser profile is stored at `~/.linkedin-mcp/profile/`
- Managed browser downloads are cached at `~/.linkedin-mcp/patchright-browsers/`, shared with the `uvx` and MCP Bundle installations
- *The browser cache keeps growing*: Patchright keeps an old Chromium revision for as long as any installed version still references it, and a `uv` archive or a second worktree is such a reference. The server logs a warning naming what it holds. To reclaim the space, stop every LinkedIn MCP Server instance, delete `~/.linkedin-mcp/patchright-browsers/`, and let the next launch download the current browser.
- Use `--logout` to clear the profile and start fresh

</details>

<details>
<summary>Python/Patchright issues</summary>

- Check Python version: `python --version` (should be 3.12.4+)
- Reinstall Patchright: `uv run patchright install chromium`
- Reinstall dependencies: `uv sync --reinstall`

</details>

<details>
<summary>Timeout issues</summary>

- *Page operations failing* (elements not found, navigation hangs): increase the browser page-op timeout: `--timeout 10000` or `TIMEOUT=10000` (milliseconds, default 5000).
- *Entire tool calls timing out* (e.g. multi-section profiles, cold-start Chromium, slow containers): increase the per-tool execution timeout: `--tool-timeout 300` or `TOOL_TIMEOUT=300` (seconds, default 180).
- *First tool call with no session*: if a locally logged-in browser has a live LinkedIn session, the server auto-imports it (see `AUTO_IMPORT_FROM_BROWSER` / `--auto-import`) instead of forcing a manual login. On macOS the keychain may prompt once for Safe Storage access. If no importable browser session exists, it falls back to opening a login window and waits up to `LOGIN_INLINE_WAIT` seconds (default 25, max 45; `--login-inline-wait`) so a quick sign-in resolves in one call. If the wait elapses, the tool returns a pending signal and the model retries in about 30 seconds. Neither the auto-import nor the inline wait applies under Docker or when the server is bound to a non-loopback HTTP host. Create the session on the host with `--login`, or use the explicit Docker `--login --login-viewer` command.
- Users on slow connections may need higher values for either.

</details>

<details>
<summary>Told to run <code>--login</code> on the host when you already did</summary>

- If tool calls answer "No valid LinkedIn session is available in Docker" on a machine that is *not* a container, the runtime was misdetected. This happened on Linux hosts running a Docker daemon for unrelated services. Set `LINKEDIN_MCP_CONTAINER=false` to override the detection; `true` forces the opposite.

</details>

<details>
<summary>Custom Chrome path</summary>

- If Chrome is installed in a non-standard location, use `--chrome-path /path/to/chrome`
- Can also set via environment variable: `CHROME_PATH=/path/to/chrome`
- On macOS and Linux the browser must be at least as new as the one that last opened your profile, and the server refuses the launch otherwise. (Not on Windows: a browser there cannot be asked its version without starting one, so the check is off.) An older browser can silently drop stores a newer one wrote, the saved session among them, and the failure then looks exactly like an expired login. The message names both versions. Going back to the bundled Chromium after running a newer Chrome once is the usual way to meet this; either run the newer browser again, whichever one that was, or run `--login`, which moves the stored session aside and signs in fresh with the browser you have. `--logout` also clears it but discards the old session instead of keeping it recoverable, and it asks for confirmation on the terminal, so it is not usable from a server an MCP client started.
- Only Chrome, Chromium and Chrome for Testing are compared this way. Forks number themselves differently (Vivaldi is on 7.x, Edge's build number sits far below Chrome's under the same major), so pointing `CHROME_PATH` at one turns the check off rather than producing a refusal nothing could satisfy.

</details>

</details>

<br/>
<br/>

## FAQ

<details>
<summary><strong>Is this safe to use? Will I get banned?</strong></summary>
<br/>

This tool controls a real browser session; it doesn't exploit undocumented APIs or bypass authentication. LinkedIn's User Agreement prohibits automated access, and accounts using automated tools can be restricted or banned. Use at your own risk; there is no guarantee of account safety. If you encounter any issues, let me know in the [Discussions](https://github.com/stickerdaniel/linkedin-mcp-server/discussions).

</details>

<details>
<summary><strong>What does this server do to protect my account?</strong></summary>
<br/>

It runs on your machine in a real browser with your own LinkedIn session, and keeps that session in `~/.linkedin-mcp`, which only your operating system user can read. Tool calls run in a queue, one at a time, also across several MCP clients. When LinkedIn shows a rate limit, the tool asks your agent to wait. It tells your agent to leave captchas and other checks to you. The server cannot enforce a global request limit, so you decide how many requests your agents make; use it sparingly and prompt your agents responsibly.

</details>

<details>
<summary><strong>Does it use the LinkedIn API?</strong></summary>
<br/>

No. It opens LinkedIn pages in a browser on your machine and reads what your account can see there.

</details>

## Contributors

Thanks to everyone who has contributed code, bug reports and fixes.

<a href="https://github.com/stickerdaniel/linkedin-mcp-server/graphs/contributors">
  <img alt="Contributors to linkedin-mcp-server" src="https://contrib.rocks/image?repo=stickerdaniel/linkedin-mcp-server" />
</a>

## Acknowledgements

Built with [FastMCP](https://gofastmcp.com/) and [Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python).

Use in accordance with [LinkedIn's User Agreement](https://www.linkedin.com/legal/user-agreement). Automated access may violate LinkedIn's terms and can lead to account restrictions. This tool is for personal use only and comes with no warranty of any kind.

## License

This project is licensed under the Apache 2.0 license.

Building on this project is welcome! See the [license](https://github.com/stickerdaniel/linkedin-mcp-server/blob/main/LICENSE) for terms and the [`NOTICE`](https://github.com/stickerdaniel/linkedin-mcp-server/blob/main/NOTICE) for attribution.

<br>
