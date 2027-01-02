"""Routing, paging and reporting policy for the job workflows."""

from __future__ import annotations

import re
from ipaddress import IPv6Address, ip_address
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse


from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.linkedin.identifiers import job_id_from_path, normalize_job_id
from linkedin_mcp_server.linkedin.link_metadata import (
    Reference,
    _SEARCH_RESULTS_REFERENCE_CAP,
)
from linkedin_mcp_server.linkedin.text import JobApplyTextTable


def reconcile_search_references(
    references: list[Reference], ids: list[str]
) -> list[Reference]:
    """Align one page's references with the job ids read from its rail.

    References come from the whole `<main>`, which also holds the detail pane;
    ids come from the selected results rail. The rail therefore decides which
    jobs exist, while the DOM references supply richer labels when available.
    Non-job references share the search-results cap's remaining allowance.
    """
    ordered_ids = list(dict.fromkeys(ids))
    kept_ids = set(ordered_ids)
    emitted_ids: set[str] = set()
    ancillary_left = max(0, _SEARCH_RESULTS_REFERENCE_CAP - len(ordered_ids))
    out: list[Reference] = []

    for ref in references:
        if ref.get("kind") == "job":
            job_id = job_id_from_path(str(ref.get("url", "")))
            if job_id is None:
                continue
            if job_id not in kept_ids or job_id in emitted_ids:
                continue
            out.append(ref)
            emitted_ids.add(job_id)
            continue

        if ancillary_left:
            out.append(ref)
            ancillary_left -= 1

    for job_id in ordered_ids:
        if job_id not in emitted_ids:
            out.append({"kind": "job", "url": f"/jobs/view/{job_id}/"})

    return out


def label_similar_jobs(references: list[Reference], job_id: str) -> list[Reference]:
    """Mark every job a posting links to, other than itself, as a similar job.

    Compared by id rather than by where the link sits, so the posting's own
    apply link keeps the section's context and the "More jobs" cards do not
    read as the posting.
    """
    own_url = f"/jobs/view/{job_id}/"
    out: list[Reference] = []
    for ref in references:
        if ref["kind"] == "job" and ref["url"] != own_url:
            ref = Reference(**ref)
            ref["context"] = "similar job"
        out.append(ref)
    return out


def lost_keywords_section_error(asked: str, landed: str) -> dict[str, str]:
    """The ``section_errors`` entry for a search that is not the one asked for.

    Both values are named, because the one shape this cannot rule out is
    LinkedIn re-encoding a query rather than changing it. `parse_qs` folds
    `%20` and `+` together, so ordinary spacing differences are already gone
    by the time they are compared; an unencoded `C++` read back as `C` and
    two spaces is the measured exception, and naming both sides is what makes
    that diagnosable from the response instead of from a debugger.
    """
    return {
        "error_type": "search_replaced",
        "error_message": (
            f"LinkedIn answered a search for {landed!r} where {asked!r} was "
            "asked for, so the results are about something else."
        ),
    }


def tracker_tab_count(text: str, label: str) -> int | None:
    """The job count the tracker's tab strip shows beside ``label``, if any."""
    match = re.search(rf"^{re.escape(label)} · (\d+)$", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def no_matching_jobs_section_error(keywords: str) -> dict[str, str]:
    """The ``section_errors`` entry for a search LinkedIn found nothing for.

    LinkedIn answers it with unrelated postings on the same route and query,
    and those came back as `job_ids`. They are dropped, and the empty list is
    explained, because an empty list alone also describes a page that did not
    render.
    """
    return {
        "error_type": "no_matching_jobs",
        "error_message": (
            f"LinkedIn found no jobs matching {keywords!r} and showed unrelated "
            "recommendations instead, so none are returned."
        ),
    }


def tracker_page_unreachable_section_error(page_number: int) -> dict[str, str]:
    """The ``section_errors`` entry for a tracker page the pager did not show.

    The tracker has no address for its later pages, so the pager is the only
    way to them and a pager that does not answer ends the list early. Said
    out loud, because a short list otherwise reads as the whole tab.
    """
    return {
        "error_type": "pagination_stopped",
        "error_message": (
            f"LinkedIn's job tracker did not show page {page_number}, so this "
            "is only what its earlier pages hold."
        ),
    }


def dropped_offset_section_error(offset: int, landed: str) -> dict[str, str]:
    """The ``section_errors`` entry for a list that cannot be paged further.

    LinkedIn dropping the offset serves the first page again, so the loop
    stops there. Stopping quietly is also what an exhausted list does, and the
    caller cannot tell the two apart: it reads a short list as the whole list
    and never asks again. Being told is what lets a client decide.
    """
    return {
        "error_type": "pagination_stopped",
        "error_message": (
            f"LinkedIn did not keep offset {offset} (landed on {landed}), "
            "so the list stops at the results already read."
        ),
    }


# The two filters the redesigned route reads out of the query's words instead
# of its parameters. Every other filter it drops (`f_JT`, `f_E`, `sortBy`) has
# no such second home, so naming the keywords for one of those would offer a
# repair that does not exist.
_KEYWORD_FILTERS = frozenset({"location", "f_WT"})


def dropped_filters_section_error(names: list[str], landed: str) -> dict[str, str]:
    """The ``section_errors`` entry for filters LinkedIn did not keep.

    Reported rather than raised, and the results kept: they are broader than
    the caller asked for and still about the same keywords, so a location or
    a work type LinkedIn dropped costs relevance rather than correctness.
    Saying nothing is what cannot be defended, since a search for remote
    Python in Berlin then returns Python anywhere and reads as though Berlin
    had none.

    Of the parameters this server sends, the redesigned route keeps only the
    keywords, `f_TPR`, `f_AL` and `start`, and it reads a location and a work
    type from the words of the query instead, so there the message says where
    they go. Measured: "remote forward deployed engineer in France" returned
    remote postings in France. Only when one of those two is what was dropped:
    the route drops the rest as well, and a search that lost its job type is
    told to rewrite keywords that cannot carry one.
    """
    message = (
        f"LinkedIn did not keep {', '.join(names)} (landed on {landed}), "
        "so the results are broader than the search asked for."
    )
    if route(landed)[1] == "/jobs/search-results" and _KEYWORD_FILTERS & set(names):
        message += (
            " Its redesigned search reads location and work type from the "
            'keywords instead, as in "remote python developer in France".'
        )
    return {"error_type": "filters_dropped", "error_message": message}


def missing_description_section_error() -> dict[str, str]:
    """Report an absent description heading without discarding captured text."""
    return {
        "error_type": "description_missing",
        "error_message": (
            "The captured posting text has no recognized description heading "
            "and may be incomplete. The text was kept; calling again may "
            "return more."
        ),
    }


# LinkedIn's offset stride in the search URL. It is NOT how many cards a
# page renders: the classic `/jobs/search/` page served 10 or 11 per
# navigation while advertising 25 per page, so paging by this number skipped
# over half the jobs. The redesigned `/jobs/search-results/` page renders 25,
# which matches the stride only by coincidence. Only the "are we past the
# last page" check may use it.
RESULTS_PER_LINKEDIN_PAGE = 25

# The routes a job search may legitimately end on. `/jobs/search` is what the
# URL builder produces; `/jobs/search-results` is where LinkedIn's redesigned
# experience redirects it. Compared as parsed paths rather than as a prefix,
# because `/jobs/search?keywords=x` is the same route and puts a `?` where a
# prefix test wants the slash.
JOB_SEARCH_PATHS = frozenset({"/jobs/search", "/jobs/search-results"})


# LinkedIn's "Worldwide" location. A search without a location is not
# unscoped: LinkedIn applies the account's remembered location, so a posting
# listed elsewhere drops out of it.
WORLDWIDE_GEO_ID = "92000000"

# A posting's document title is "<card title> | <company> | LinkedIn", with
# "(3) " in front while notifications are unread. The card title can itself
# hold " | ", so the split runs from the right.
_UNREAD_PREFIX_RE = re.compile(r"^\(\d+\+?\)\s*")


def parse_posting_title(title: str) -> tuple[str, str] | None:
    """The card title and company named by a job posting's document title.

    None while the title has another shape, such as the bare "LinkedIn" shown
    before the posting renders.
    """
    parts = _UNREAD_PREFIX_RE.sub("", title.strip()).rsplit(" | ", 2)
    if len(parts) != 3 or parts[2].strip() != "LinkedIn":
        return None
    card_title, company = parts[0].strip(), parts[1].strip()
    if not card_title or not company:
        return None
    return card_title, company


def route(target: str) -> tuple[str, str]:
    """Host and path, which is what identifies a LinkedIn page.

    Not the whole URL: LinkedIn appends `currentJobId` to the query of a
    search page by itself, measured across three live searches where neither
    the path nor the rest of the query moved. The host has to come along, or
    a redirect that keeps the path reads as no redirect at all.
    """
    parsed = urlparse(target)
    return parsed.netloc, parsed.path.rstrip("/")


def same_job_search(before: tuple[str, str], after: tuple[str, str]) -> bool:
    """Whether a route change is LinkedIn moving a search to its redesign.

    `/jobs/search/` 302s to `/jobs/search-results/` for accounts on the new
    experience. The destination is the same search: it keeps the keywords,
    honours `start`, and renders the same results, so treating the hop as a
    page replacement ended every such search on its first page.

    Only between those two, and only on one host. The point of the comparison
    around it is that a search which ends up somewhere else is not a search,
    and an account picker served in place of one moves the route exactly like
    this redirect does.
    """
    return (
        before[0] == after[0]
        and before[1] in JOB_SEARCH_PATHS
        and after[1] in JOB_SEARCH_PATHS
    )


# Scrolling is bounded per navigation and across a whole search, because
# max_pages reaches 10 and tool_timeout_seconds defaults to 180.
SCROLL_DEADLINE_MAX = 12.0
SCROLL_BUDGET_TOTAL = 60.0

# A cancelled tool returns nothing, so the search stops itself while there is
# still time to hand back what it has. Measured: ten navigations of a Paris
# developer search take 83s in total, 6.5s each, so this leaves the normal case
# untouched and only catches a run that is genuinely running out.
#
# The prediction decides whether to *start* a page. Once started, the page is
# handed the end of this budget: `goto` times out at it rather than after its
# own 30s, the scroll takes what is left of it after navigating, and the
# rate-limit retry is not started unless its backoff and a page fit before it.
# The reserve still covers what runs past the end regardless: the `<main>`
# wait and the settle after a redirect, each on its own short timeout, and the
# extraction and assembly after the last navigation.
#
# The timeout arrives as an argument so this budget matches the timeout the
# server registered for the tool, including directly constructed servers.
SEARCH_TIMEOUT_FRACTION = 0.8

# How many cards one `search_jobs` call may click dismiss on. Each click is a
# write to the account, and LinkedIn flags automated volume; a known job past
# the cap is met again, and dismissed, by a later search.
MAX_INLINE_DISMISSALS = 10


def normalize_dismiss_ids(ids: list[str] | None) -> list[str]:
    """``search_jobs``'s ``dismiss_ids`` as numeric job ids, first seen first.

    Raises `InvalidReferenceError` on an id that is not a job's, so a typo is
    refused before any browser work rather than silently never matched.
    """
    normalized: dict[str, None] = {}
    for job_id in ids or ():
        try:
            normalized[normalize_job_id(job_id)] = None
        except InvalidReferenceError as e:
            raise InvalidReferenceError(f"dismiss_ids holds {job_id!r}: {e}") from e
    return list(normalized)


# The job tracker, which lists the account's jobs one stage at a time with
# `?stage=`. The old `/my-items/saved-jobs/` redirects here and drops the
# query on the way, so the tool navigates here directly.
SAVED_JOBS_URL = "https://www.linkedin.com/jobs-tracker/"
# Where a tracker navigation may legitimately end. The old route stays allowed
# for accounts the redirect has not reached.
SAVED_JOBS_PATHS = frozenset({"/my-items/saved-jobs", "/jobs-tracker"})
# The tracker tabs, as LinkedIn spells them in `?stage=`. A page without the
# parameter shows saved jobs.
JobsTrackerStage = Literal["saved", "in_progress", "applied", "interview", "archived"]
# The stages a tracker card can be in besides the archived one, which a card
# enters by its Archive item and not by Change stage.
ActiveTrackerStage = Literal["saved", "in_progress", "applied", "interview"]


def tracker_stage_url(stage: JobsTrackerStage) -> str:
    """The tracker tab listing the account's jobs at ``stage``."""
    return f"{SAVED_JOBS_URL}?stage={stage}"


def on_tracker_stage(url: str, stage: JobsTrackerStage) -> bool:
    """Whether ``url`` is the tracker tab for ``stage``.

    Host and parsed path rather than a substring, and the stage too: a tracker
    that dropped it shows another tab, whose cards are not the ones asked for.
    No parameter is the saved tab.
    """
    parsed = urlparse(url)
    landed_stage = parse_qs(parsed.query).get("stage", ["saved"])[0]
    return (
        parsed.netloc == "www.linkedin.com"
        and parsed.path.rstrip("/") in SAVED_JOBS_PATHS
        and landed_stage == stage
    )


# The my-items lists page in 10s, unlike job search. Verified live: ?start=10
# returns the 11th saved job, while ?start=25 lands past the end of a two-page
# list and yields nothing.
SAVED_JOBS_PAGE_SIZE = 10

ApplyType = Literal["easy_apply", "external", "applied", "closed", "unknown"]


def posting_state(
    text: str, table: JobApplyTextTable
) -> Literal["applied", "closed"] | None:
    """The state a posting's captured text shows above its description, if any.

    The same reading `get_job_apply_url` makes on the page, on the same lines,
    so `get_job_details` answers it without a second navigation.
    Applied is read first, as there. None covers an open posting and a capture
    without any of its description headings alike: the lines are only trusted
    above the earliest one, and without it there is no boundary.
    """
    lines = [line.strip() for line in text.splitlines()]
    end = next(
        (i for i, line in enumerate(lines) if line in table.description_headings),
        None,
    )
    if end is None:
        return None
    top = lines[:end]
    if any(table.applied_pattern.match(line) for line in top):
        return "applied"
    if any(line in table.closed_lines for line in top):
        return "closed"
    return None


# LinkedIn's interstitial for links that leave the site, with the destination in
# its `url` parameter. Measured on 2026-09-19: an external posting's Apply is
# such a link, `/safety/go/?url=https%3A%2F%2Fgrnh.se%2F...`.
SAFETY_REDIRECT_PATH = "/safety/go"


# Name suffixes reserved for a host's own network, which no registry serves.
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")

# A hexadecimal number as the URL standard reads one in a host, `0x` included.
_HEX_LABEL = re.compile(r"0x[0-9a-f]*")


def reaches_the_public_internet(host: str) -> bool:
    """Whether an apply destination names somewhere outside this host.

    The destination of an external Apply is chosen by whoever posted the job.
    The server never loads it, but it hands it to a caller that may: a
    loopback, link-local or private-range address would turn that into a
    request against whatever the caller's host can reach, on a stranger's word.
    None of those is an employer's site, so they answer as no address at all.

    Judged on the address as written. A public name that resolves into private
    space, or a redirect into one, is only reached by loading the address,
    which is the caller's decision and not this server's.
    """
    # Judged in the form the browser would ask for: it folds fullwidth letters,
    # digits and dots into ASCII before resolving, so `.local` spelled with a
    # fullwidth `l` is still `.local`.
    try:
        name = host.encode("idna").decode("ascii").rstrip(".").lower()
    except UnicodeError:
        return False
    try:
        address = ip_address(name)
    except ValueError:
        # Not a literal `ipaddress` accepts. A name's rightmost label is never
        # a number, so one that is belongs to an address written the long way
        # round (`0177.0.0.1`, `0x7f.0.0.1`, `127.0.0.0x1`), which the browser
        # still resolves to the loopback.
        label = name.rpartition(".")[2]
        if not label or label.isdigit() or _HEX_LABEL.fullmatch(label):
            return False
        # A single-label name has no public registry behind it.
        return "." in name and not name.endswith(_PRIVATE_SUFFIXES)
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global


def employer_apply_url(href: str) -> str | None:
    """The employer's address an apply link leads to, or None.

    The interstitial answers with its destination, and any other address off
    LinkedIn answers as itself. A LinkedIn page that is not the interstitial is
    not the employer's site, so it answers None rather than passing for one.
    An address that never leaves this host is refused the same way.
    """
    try:
        parsed = urlparse(href)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    # Chromium decodes host escapes and treats a backslash as a slash;
    # urllib.parse does neither. Do not validate one host and load another.
    if "%" in host or "\\" in parsed.netloc:
        return None
    if not reaches_the_public_internet(host):
        return None
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return href
    if parsed.path.rstrip("/") != SAFETY_REDIRECT_PATH:
        return None
    destination = parse_qs(parsed.query).get("url", [""])[0]
    return employer_apply_url(destination) if destination else None


def apply_link_missing_section_error() -> dict[str, str]:
    """The ``section_errors`` entry for an external Apply with no usable link.

    The posting is still external, which is worth keeping, but a type with no
    link and nothing beside it reads as a posting that has none. Being told is
    what lets a caller open the posting itself.
    """
    return {
        "error_type": "apply_link_missing",
        "error_message": (
            "The Apply link names no employer address outside LinkedIn and "
            "this host's own network, so none is returned."
        ),
    }


# Answers arrive keyed by the label the read returned, and each one is a
# value the caller chose: text for a typed or picked control, a list for a
# checkbox group answered with several options, a bool for a lone checkbox,
# and a path for a file input.
EasyApplyAnswer = str | bool | list[str]

EASY_APPLY_TYPEAHEAD_REFUSED = (
    "A typeahead is answered by picking one of the suggestions LinkedIn offers "
    "while the value is typed, so it needs an answer naming it. Name this "
    "field in the answers with the value to look up."
)

EASY_APPLY_NO_CONTROL = (
    "LinkedIn gave this control no id, so there is no way to address it."
)


def easy_apply_answer_refused(field: dict[str, Any], reason: str) -> str:
    """The message for an answer that cannot be placed in ``field``.

    The label, the type and the options travel with the reason because the fix
    is in the caller's answers rather than in the dialog: they name the field
    by the same label the read returned, and they need to see what it accepts.
    """
    described = f"{field.get('label') or '(unlabelled)'} ({field.get('type')})"
    options = field.get("options")
    if options:
        described += ", options: " + ", ".join(repr(option) for option in options)
    return f"{reason} Field: {described}."


# How many of LinkedIn's suggestions a refusal quotes. Enough to recognise the
# spelling that was meant; a city query that comes back with more than this was
# too vague to be the answer anyway.
_EASY_APPLY_QUOTED_SUGGESTIONS = 20


def easy_apply_no_suggestion_error(
    field: dict[str, Any], answer: str, offered: list[str]
) -> str:
    """The message for a typeahead whose suggestions never held ``answer``.

    What LinkedIn offered travels with it, because the vocabulary is LinkedIn's
    and the caller has no other way to learn it: the read cannot publish a list
    that only exists as a response to a query. One refusal is meant to be
    enough to write the retry.
    """
    if not offered:
        listed = "LinkedIn offered no suggestions for it."
    else:
        quoted = ", ".join(
            repr(option) for option in offered[:_EASY_APPLY_QUOTED_SUGGESTIONS]
        )
        rest = len(offered) - _EASY_APPLY_QUOTED_SUGGESTIONS
        listed = f"LinkedIn offered {quoted}" + (
            f" and {rest} more." if rest > 0 else "."
        )
    return easy_apply_answer_refused(
        field, f"No suggestion is labelled {answer!r}. {listed}"
    )


def easy_apply_pick_unconfirmed_error(
    field: dict[str, Any], answer: str, held: str
) -> str:
    """The message for a suggestion that was clicked and did not take.

    The click landed on a suggestion LinkedIn was offering, so what follows is
    LinkedIn's side of it: the field is left holding something other than the
    answer, or the list never closed on the pick. Either way nothing was
    chosen, and saying so beats sending an application whose answer is a string
    that was typed rather than an entity that was picked.
    """
    return easy_apply_answer_refused(
        field,
        f"Its suggestion {answer!r} was clicked and LinkedIn did not take it; "
        f"the field was left holding {held!r}.",
    )


def easy_apply_duplicate_label_error(label: str) -> str:
    """The message for two fields on one step sharing a label.

    Never resolved by picking one. The answer was written against a label, and
    two fields wearing it means the answer names a question the form asks
    twice, which only whoever wrote the answers can settle.
    """
    return (
        f"Two fields on this step are both labelled {label!r}, so an answer "
        "naming it could go to either one."
    )


def easy_apply_unknown_answers_error(labels: list[str]) -> str:
    """The message for answers no field on the form wears.

    A stale answers file is the likely cause, and the risk it carries is the
    one thing worth stopping for: an answer that silently goes nowhere leaves a
    question filled with whatever LinkedIn prefilled, on an application that is
    then submitted as though it had been answered.
    """
    named = ", ".join(repr(label) for label in sorted(labels))
    return (
        f"The form asks nothing labelled {named}, so those answers would go "
        "nowhere. The labels have to match what the form read returned."
    )


def easy_apply_required_unanswered_error(fields: list[dict[str, Any]]) -> str:
    """The message for required fields left empty on a step about to be sent.

    LinkedIn would refuse the step anyway, and the run would end on its error
    rather than on the caller's answers. Stopping first names every one of them
    at once, which is what a second run needs.
    """
    named = "; ".join(
        f"{field.get('label') or '(unlabelled)'} ({field.get('type')})"
        for field in fields
    )
    return (
        f"This step requires an answer for: {named}. None of them holds one, "
        "prefilled or supplied, so nothing further was sent."
    )


def easy_apply_upload_unconfirmed_error(names: list[str]) -> str:
    """The message for a file LinkedIn never showed back.

    Raised rather than reported, because the shape it guards against is an
    application sent with the resume it was meant to replace. The upload is the
    one answer whose result cannot be read off the control that took it, so the
    form showing the file back is the only evidence there is.
    """
    named = ", ".join(repr(name) for name in sorted(names))
    return (
        f"LinkedIn did not show {named} back on the form after it was "
        "uploaded, so there is no evidence it was attached and nothing was "
        "sent. The form may still have been rebuilding; try again."
    )


EASY_APPLY_SUBMIT_UNCONFIRMED = (
    "Submit was clicked and the Easy Apply dialog stayed open, so the "
    "application was probably not sent. Read the form again to see what "
    "LinkedIn is asking for."
)


EASY_APPLY_SUBMIT_UNKNOWN = (
    "The Easy Apply dialog's last page does not say for certain that its "
    "button is Submit: its progress does not read 100, and it is not a "
    "one-page form showing the follow-the-company box. Its Submit could not be "
    "told from Next. Nothing was sent."
)


EASY_APPLY_DRAFT_LEFT = (
    "The Easy Apply dialog could not be closed and its draft discarded, so "
    "LinkedIn may keep a saved application for this posting."
)


def easy_apply_draft_section_error() -> dict[str, str]:
    """The ``section_errors`` entry for an Easy Apply dialog left open.

    A saved draft is resumed, with whatever it holds, the next time Easy Apply
    is opened on the posting, so the caller has to know one may exist.
    """
    return {
        "error_type": "easy_apply_draft_left",
        "error_message": EASY_APPLY_DRAFT_LEFT,
    }
