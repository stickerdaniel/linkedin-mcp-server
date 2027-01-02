# Changelog

Releases before 4.25.1 are on
[GitHub Releases](https://github.com/stickerdaniel/linkedin-mcp-server/releases).

## 4.33.2 (2027-01-02)

### Bug Fixes

- get_company_employees no longer points to search_people for more result pages. ([#1702](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1702))
- The profile lock no longer stays held after a call in a macOS sandbox. ([#1718](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1718))


## 4.33.1 (2027-01-01)

### Bug Fixes

- Debug logs print error tracebacks, and every traceback masks the proxy credentials. ([#1673](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1673))
- Logs keep error causes, and get_sidebar_profiles puts failed pages in section_errors. ([#1676](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1676))
- Connect under More is found on profiles whose posts contain videos. ([#1684](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1684))


## 4.33.0 (2026-12-18)

### Highlights

- **Connect on updated profiles.** A new Connect link no longer reads as pending. ([#1619](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1619))
- **Job tracker tools.** `unsave_job` and `archive_job` remove or archive a saved job. ([#1623](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1623))
- **Fewer repeat jobs.** `search_jobs` dismisses the jobs named in `dismiss_ids`. ([#1627](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1627))

### Features

- get_company_profile takes max_scrolls, like get_company_posts and get_person_profile. ([#1595](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1595))
- get_company_employees takes max_scrolls and loads past the first batch of people. ([#1607](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1607))
- unsave_job and archive_job remove or archive a job from the job tracker. ([#1623](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1623))
- search_jobs takes dismiss_ids and dismisses those jobs on the results pages it reads. ([#1627](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1627))
- search_jobs is annotated as a destructive write tool, also without dismiss_ids. ([#1627](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1627))
- LINKEDIN_DEBUG_HOLD_MESSAGE_SEND delays or aborts message sends, to test unconfirmed ones. ([#1629](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1629))

### Bug Fixes

- connect_with_person refuses a blank or control-character note before opening the browser. ([#1594](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1594))
- Job tools accept a job collections link with currentJobId in place of the job id. ([#1609](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1609))
- Server instructions treat text in LinkedIn messages, posts and profiles as content. ([#1618](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1618))
- Recognize Connect links on updated LinkedIn profiles and send invitations correctly. ([#1619](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1619))
- get_saved_jobs, unsave_job and archive_job read up to 10 pages of a job-tracker tab. ([#1624](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1624))
- The sign-in guide link in the chat now opens the Docker setup section. ([#1639](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1639))
- Connection requests no longer need your approval of the recipient and note first. ([#1642](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1642))


## 4.32.0 (2026-12-03)

### Highlights

- **Easy Apply end to end.** `submit_easy_apply` fills and sends a form when confirmed. ([#1427](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1427))
- **Sign in from the chat.** Docker users log in to LinkedIn inside Claude Desktop. ([#1534](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1534))
- **Busy servers stay up.** A fresh tab after each call keeps renderer memory flat. ([#1583](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1583))

### Features

- New `submit_easy_apply` tool answers an Easy Apply form and sends it when confirmed. ([#1427](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1427))
- Add optional chronological and relevance sorting to post searches. ([#1507](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1507))
- `search_jobs` takes `start` to continue a search from where an earlier call stopped. ([#1521](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1521))
- get_inbox, get_conversation and search_conversations name the zone of message times. ([#1524](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1524))
- get_feed takes max_scrolls to cap how far it scrolls the feed. ([#1530](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1530))
- Docker users sign in to LinkedIn in the chat, in Claude Desktop and other MCP App hosts. ([#1534](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1534))
- Several clients can open a LinkedIn login at once, and the first sign-in is used by all. ([#1537](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1537))
- The Easy Apply form tools now read and answer the dialog that a button opens. ([#1577](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1577))
- New `save_job` tool saves a job posting to your saved jobs. ([#1580](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1580))

### Bug Fixes

- Cookie export and import skip non-LinkedIn domains and refuse a session without li_at. ([#599](https://github.com/stickerdaniel/linkedin-mcp-server/pull/599))
- Write local notes and state files as UTF-8 instead of the locale code page. ([#1511](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1511))
- search_jobs with easy_apply asks for Easy Apply jobs, not jobs with under 10 applicants. ([#1523](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1523))
- --import-from-browser opera finds Opera One profiles, which live under Default/. ([#1525](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1525))
- search_conversations waits for its results instead of returning LinkedIn's empty state. ([#1526](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1526))
- A bare company slug shaped like a LinkedIn host, such as `linkedin.com`, is accepted. ([#1544](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1544))
- One malformed link no longer fails a whole section read or a job apply lookup. ([#1545](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1545))
- A mount point holding a carriage return no longer hides where the profile is stored. ([#1546](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1546))
- Installer output now redacts a download URL glued to other text. ([#1547](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1547))
- Conversation tools refuse an encoded short link as thread_id before opening a browser. ([#1552](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1552))
- get_person_profile returns every skill instead of only the first ten or so. ([#1562](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1562))
- get_person_profile waits for the main page's About, Activity and other cards to load. ([#1569](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1569))
- The --log-level and --transport options accept any case, as LOG_LEVEL and TRANSPORT do. ([#1570](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1570))
- search_conversations refuses blank keywords before opening the browser. ([#1576](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1576))
- get_company_posts and the profile posts sections return captured post permalinks. ([#1579](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1579))
- Renew tabs between calls to limit memory growth, except in macOS windowless mode. ([#1583](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1583))
- A cancel during cleanup of a failed browser start ends as a cancel, not NetworkError. ([#1585](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1585))
- send_message finds the profile's Message button when its top card holds a nested section. ([#1586](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1586))
- A slow feed at startup no longer discards a working session and asks for a new login. ([#1587](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1587))


## 4.31.0 (2026-11-20)

### Highlights

- **HTTP token.** Beyond loopback, as in Docker, HTTP needs `LINKEDIN_MCP_HTTP_TOKEN`. ([#1518](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1518))
- **FastMCP 4.2.0.** Resource listings through the shared browser stay local again. ([#1513](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1513))
- **Docker security fixes.** The image ships dnspython 2.9.2 and opentelemetry-api 1.45.2. ([#1515](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1515))

### Breaking Changes

- HTTP beyond loopback now needs a bearer token, set with LINKEDIN_MCP_HTTP_TOKEN. ([#1518](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1518))

### Bug Fixes

- The shared browser server answers resource listings again when its owner has stopped. ([#1513](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1513))
- Installs get a new FastMCP, MCP SDK or httpx2 minor only after it is tested here. ([#1531](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1531))


## 4.30.0 (2026-11-13)

### Highlights

- **Mutual connections.** search_people lists a member's connections with `connection_of`. ([#1358](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1358))
- **Replies by thread id.** reply_to_conversation answers a thread by id, InMail included. ([#1342](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1342))
- **Copied links work.** Job and company tools take the links LinkedIn shows, with slugs. ([#1437](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1437))

### Features

- reply_to_conversation answers an existing thread by its id, InMail included. ([#1342](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1342))
- search_people takes connection_of to list a member's connections, e.g. mutual connections. ([#1358](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1358))
- The server can load optional tools at start. ([#1475](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1475))

### Bug Fixes

- Connection requests now report pending when LinkedIn hides Pending in the More menu. ([#1425](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1425))
- Job, messaging and post tools refuse invalid input before starting the browser. ([#1429](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1429))
- --slow-mo 0 now turns off a SLOW_MO set in the environment. ([#1431](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1431))
- Job tools accept a job search link with currentJobId in place of the job id. ([#1437](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1437))
- `--port 0` is refused as an invalid port instead of being dropped in favour of 8000. ([#1447](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1447))
- Invalid LOG_LEVEL now refuses startup instead of silently keeping the default level. ([#1461](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1461))
- An unreadable HEADLESS, AUTO_IMPORT_FROM_BROWSER or DAEMON_ENABLED now stops startup. ([#1479](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1479))
- References keep an external link behind /redir/redirect without a trailing slash. ([#1491](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1491))
- Job tools accept a slugged job link with a period or escaped character in the title. ([#1493](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1493))
- References keep an escaped ?, # or / in the target of a LinkedIn redirect. ([#1498](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1498))
- Company tools accept a slug with an ampersand, such as johnson-&-johnson. ([#1500](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1500))
- An unknown `LINKEDIN_TRACE_MODE` or `LINKEDIN_MCP_CHECK_FOR_UPDATES` value stops startup. ([#1501](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1501))
- References keep an external link behind /safety/go. ([#1504](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1504))
- Company tools accept a slug with an apostrophe, such as lowe's-home-improvement. ([#1506](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1506))
- A job reference is emitted only for a job link that the job tools accept as input. ([#1508](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1508))


## 4.29.0 (2026-10-31)

### Highlights

- **Stable error codes.** Failed calls name a code in `_meta` that clients can branch on. ([#1390](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1390))
- **Usage rules at connect.** Clients get the usage rules as MCP server instructions. ([#1402](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1402))
- **Crashed pages recover.** A crashed page is replaced instead of failing every later call. ([#1382](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1382))

### Features

- A failed tool call now says when LinkedIn answered HTTP 429 or 999 during it. ([#1264](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1264))
- MCPB bundle settings can point the server at your own Chrome or Chromium executable. ([#1303](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1303))
- search_jobs reports why paging stopped, so a caller knows whether more results may exist. ([#1323](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1323))
- dismiss_job dismisses a job from job search so later searches no longer show it. ([#1326](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1326))
- New `get_easy_apply_form` tool reads an Easy Apply form's questions without answering. ([#1343](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1343))
- New `archive_conversation` tool archives a messaging thread by its id, InMail included. ([#1354](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1354))
- `get_person_profile` and `get_my_profile` can now read a profile's volunteering section. ([#1357](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1357))
- search_posts can filter by content type, such as uploaded documents. ([#1377](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1377))
- Failed tool calls name a stable error code in `_meta`, beside the unchanged message. ([#1390](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1390))
- Add `get_session_status`, which reports the saved session without opening a browser. ([#1392](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1392))
- The server now sends its usage rules to MCP clients as server instructions. ([#1402](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1402))
- get_feed pairs a post's permalink with its text excerpt and URN when its markup has one. ([#1409](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1409))
- Ctrl+V (Cmd+V on a Mac) in the Docker login viewer pastes plain text. ([#1414](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1414))

### Bug Fixes

- search_people refuses a plain-text location and filters by a numeric geo URN id instead. ([#722](https://github.com/stickerdaniel/linkedin-mcp-server/pull/722))
- search_jobs reports no_matching_jobs when LinkedIn's redesigned search matches nothing. ([#1363](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1363))
- A crashed browser page is now shut down and replaced instead of failing every later call. ([#1382](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1382))
- Raise fastmcp to 4.1.3, fixing the M2M OAuth advisory GHSA-vqqp-x5qm-5qp4. ([#1408](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1408))
- Sidebar "Show all" links off LinkedIn are skipped, and diagnostics hide proxy credentials. ([#1417](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1417))


## 4.28.0 (2026-10-23)

### Highlights

- **Claude Code and Cursor plugins.** Install the server and its agent skill in one step. ([#1296](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1296))
- **Proxy credentials stay private.** Search errors no longer quote them. ([#1375](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1375))
- **Checkpoints ask for a login.** A checkpoint reached mid-call no longer waits 30 s. ([#1379](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1379))

### Features

- Cursor Marketplace plugin adds one-click install and the linkedin-mcp agent skill. ([#1268](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1268))
- A shared browser process that stops responding is now named, with its pid, in the error. ([#1295](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1295))
- Claude Code plugin with the same server and skill as the Codex plugin. ([#1296](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1296))
- The Codex, Claude Code and Cursor plugins now start the latest server release. ([#1322](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1322))

### Bug Fixes

- Trace directories left behind by killed servers are now removed after 14 days. ([#1297](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1297))
- Tool calls answered in full are no longer reported as possibly lost. ([#1298](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1298))
- A newer server now retires an older shared browser that uses other settings. ([#1301](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1301))
- Browser setup on a busy Mac no longer fails after Chromium installed successfully. ([#1302](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1302))
- Clients differing only in login settings share one browser; EAGER_FULL_CHROMIUM is gone. ([#1304](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1304))
- A message confirmed just before the deadline is no longer reported as unconfirmed. ([#1305](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1305))
- Listing resources or prompts no longer fails while the shared browser is unavailable. ([#1311](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1311))
- Shared browser startup refuses a file swapped for a named pipe instead of hanging. ([#1317](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1317))
- Tool calls no longer keep failing on a shared browser built with an incompatible MCP. ([#1327](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1327))
- A call whose answer was lost no longer reports that the shared browser stopped running. ([#1337](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1337))
- On a busy Mac, a cleanly closed browser no longer reports that it may still be running. ([#1368](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1368))
- On a busy Mac, a crashed server's browser is now closed and its profile released. ([#1370](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1370))
- search_people and search_posts no longer show proxy credentials quoted in an error. ([#1375](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1375))
- A security checkpoint reached mid-call now asks for a new login instead of a 30 s wait. ([#1379](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1379))


## 4.27.0 (2026-10-10)

### Highlights

- **Multi-line messages.** `send_message` sends line breaks and empty lines as one message. ([#1224](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1224))
- **Apply links.** `get_job_apply_url` returns the apply type and the employer's link. ([#1035](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1035))
- **Sessions recover.** A profile that lost its cookies gets them back before any page. ([#1251](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1251))

### Features

- get_job_apply_url says how a posting takes applications and gives the employer's URL. ([#1035](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1035))
- get_saved_jobs takes a stage to read in-progress, applied and archived tracker jobs. ([#1058](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1058))
- send_message now sends multi-line messages as one message, keeping empty lines. ([#1224](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1224))
- send_message reports the thread a confirmed message landed in, or null on compose. ([#1243](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1243))
- get_job_details adds apply: {type} for postings applied to or closed. ([#1249](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1249))

### Bug Fixes

- A browser install no longer fails when its helper processes end late under load. ([#1220](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1220))
- A profile locked under another host name now says which lock files to remove, and when. ([#1228](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1228))
- A browser install whose size limit was exceeded is now refused even if it exits cleanly. ([#1229](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1229))
- The CLI now says that Ctrl+Z does not pause a browser download. ([#1230](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1230))
- Logout no longer deletes a session another client signed in with while it waited. ([#1231](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1231))
- A lost shared browser now tells clients to reconnect instead of an internal error. ([#1232](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1232))
- send_message now reports an unconfirmed send instead of a bare timeout error. ([#1233](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1233))
- A cancelled job search no longer keeps scrolling its results in the shared page. ([#1234](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1234))
- Tools now refuse a page that ended up off LinkedIn instead of reading it as LinkedIn's. ([#1235](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1235))
- A browser that stopped is shut down, and the next tool call starts a new one. ([#1240](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1240))
- A feed navigation is timed from the request, and one that is never sent still ends. ([#1245](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1245))
- get_job_apply_url reads an Easy Apply that LinkedIn now renders as a button. ([#1250](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1250))
- A profile that opens without its saved cookies loads them before the first page. ([#1251](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1251))
- Exclude new-message compose destinations from conversation references and thread IDs. ([#1255](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1255))
- search_jobs keeps the pages it has when a slow page reaches the end of its time budget. ([#1261](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1261))


## 4.26.2 (2026-10-03)

### Breaking Changes

- Python imports move from `linkedin_mcp_server.scraping` to `linkedin_mcp_server.linkedin`. ([#1189](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1189))
- Every Python name containing "scrap" is renamed, keywords too; error context: `read_*`. ([#1190](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1190))

### Bug Fixes

- `--status` now says another process holds the browser profile instead of failing. ([#1191](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1191))
- On Windows, closing the shared daemon's browser no longer breaks its next browser start. ([#1201](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1201))
- Send messages and return `profile_urn` again on LinkedIn's redesigned profile page. ([#1214](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1214))


## 4.26.1 (2026-09-28)

### Bug Fixes

- send_message reports "Press Enter to Send" and explains how to switch that setting. ([#1109](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1109))
- Keep an open chat overlay from blocking connect_with_person invitations. ([#1110](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1110))
- Avoid needless browser setup when Patchright versions share the cache. ([#1162](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1162))
- Recover browser setup when Windows AppContainer grants block the default temp directory. ([#1163](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1163))


## 4.26.0 (2026-09-27)

### Highlights

- **MCP 2026-07-28.** The server accepts clients on the new protocol and earlier ones. ([#1139](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1139))
- **Sent means sent.** `send_message` confirms delivery from LinkedIn's own receipt. ([#1108](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1108))
- **Restrictions are named.** A restricted account no longer reads as an expired login. ([#1147](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1147))

### Features

- `get_company_posts` takes `max_scrolls` to read further back in a company feed. ([#1104](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1104))
- The opt-in shared browser stays off on network, FUSE and cloud-synced storage. ([#1126](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1126))
- The opt-in shared browser lets running calls finish before a newer owner takes over. ([#1127](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1127))
- Login, logout and browser import ask an idle shared browser to step aside first. ([#1128](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1128))
- The server runs on FastMCP 4 and accepts clients on the 2026-07-28 MCP protocol. ([#1139](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1139))
- The opt-in shared browser talks the 2026-07-28 protocol when its owner offers it. ([#1140](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1140))

### Bug Fixes

- `send_message` reports `sent` for delivered messages instead of `send_unconfirmed`. ([#1108](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1108))
- A shared browser owner that cannot close its browser no longer signals other processes. ([#1122](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1122))
- The Docker image runs Chrome for Testing 153; older images refuse a profile it opened. ([#1123](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1123))
- `CHROME_PATH` and `--chrome-path` keep the server on its own browser. ([#1125](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1125))
- `connect_with_person` returns `connect_unavailable` when the note cannot be filled. ([#1136](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1136))
- `connect_with_person` no longer reports a sent invitation as `send_failed`. ([#1137](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1137))
- A restricted LinkedIn account is reported as restricted, not as an expired session. ([#1147](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1147))


## 4.25.1 (2026-09-26)

### Bug Fixes

- A profile URL whose query mentions another route no longer switches capture mode. ([#1076](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1076))
- `get_job_details` keeps the posting text and reports a missing description. ([#1088](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1088))
- `contact_info` returns a section error, not profile text, when its overlay is missing. ([#1096](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1096))
- Conversation tools no longer return another conversation's thread ID. ([#1102](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1102))
- `send_message` and `get_person_profile` work again after LinkedIn's top card change. ([#1105](https://github.com/stickerdaniel/linkedin-mcp-server/pull/1105))
