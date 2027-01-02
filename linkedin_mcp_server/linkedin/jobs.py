"""Job posting, job search and saved-job list workflows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlparse

import asyncio
import logging
import time

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.core.exceptions import (
    InvalidReferenceError,
    LinkedInOperationError,
)
from linkedin_mcp_server.error_diagnostics import build_issue_diagnostics
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    rate_limited_section_error,
)
from linkedin_mcp_server.linkedin.identifiers import job_view_url, normalize_job_id
from linkedin_mcp_server.linkedin.job_pages import (
    DISMISS_CLICK_RESERVE,
    EasyApplyDraftLeftError,
    JobPageReader,
    TrackerCardAction,
    TrackerCardOutcome,
    TrackerListing,
)
from linkedin_mcp_server.linkedin.job_policy import (
    EasyApplyAnswer,
    JOB_SEARCH_PATHS,
    MAX_INLINE_DISMISSALS,
    RESULTS_PER_LINKEDIN_PAGE,
    SAVED_JOBS_PAGE_SIZE,
    SAVED_JOBS_PATHS,
    SAVED_JOBS_URL,
    SCROLL_BUDGET_TOTAL,
    SCROLL_DEADLINE_MAX,
    SEARCH_TIMEOUT_FRACTION,
    WORLDWIDE_GEO_ID,
    ActiveTrackerStage,
    JobsTrackerStage,
    apply_link_missing_section_error,
    dropped_filters_section_error,
    dropped_offset_section_error,
    easy_apply_draft_section_error,
    label_similar_jobs,
    lost_keywords_section_error,
    missing_description_section_error,
    no_matching_jobs_section_error,
    normalize_dismiss_ids,
    posting_state,
    reconcile_search_references,
    tracker_page_unreachable_section_error,
    tracker_stage_url,
    tracker_tab_count,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference, dedupe_references
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.search_urls import build_job_search_url
from linkedin_mcp_server.linkedin.session import NAV_DELAY
from linkedin_mcp_server.linkedin.text import (
    JOB_APPLY_EN_US,
    JOB_POSTING_EN_US,
    JOB_SAVE_EN_US,
    JOB_SEARCH_EN_US,
    JOB_TRACKER_EN_US,
    JobApplyTextTable,
    JobSaveTextTable,
    JobSearchTextTable,
    JobTrackerTextTable,
)

logger = logging.getLogger(__name__)

# The `search_jobs` dismissal outcomes after which the job may be gone from the
# next load of the search, which the next page's offset makes up for.
_LEAVES_LATER_LOADS = frozenset({"dismissed", "already_dismissed", "not_dismissed"})

# Why a posting could not be saved, for each state that shows no lone Save
# control. Applied and closed postings show none at all.
_SAVE_REFUSALS: dict[str, str] = {
    "applied": (
        "Job {job_id} has been applied to, and an applied posting has no Save "
        "control. The job tracker lists it under applied jobs."
    ),
    "closed": (
        "Job {job_id} no longer accepts applications, and a closed posting has "
        "no Save control."
    ),
    "ambiguous": (
        "Job {job_id}'s posting shows more than one Save control, so none was clicked."
    ),
    "absent": "Job {job_id}'s posting shows no Save control.",
    "unreadable_language": (
        "Job {job_id}'s posting is not in English, the only language whose "
        "Save labels are known, so nothing was clicked."
    ),
}


def _on_tracker_tab(url: str, stage: JobsTrackerStage) -> bool:
    """Whether ``url`` is LinkedIn's own tracker, showing the ``stage`` tab.

    Host and parsed path rather than a substring, so another origin serving
    the same path is not the account's list. No ``?stage=`` is the saved tab.
    """
    parsed = urlparse(url)
    landed_stage = parse_qs(parsed.query).get("stage", ["saved"])[0]
    return (
        parsed.netloc == "www.linkedin.com"
        and parsed.path.rstrip("/") in SAVED_JOBS_PATHS
        and landed_stage == stage
    )


class JobReader:
    """Own every workflow whose subject is a LinkedIn job posting or list.

    The pages themselves are read by `JobPageReader`, which is a service under
    this rather than a peer domain owner: it answers with a `JobPageCapture`
    and knows nothing about budgets, offsets or which page comes next. The two
    list walks below deliberately check their captures in different orders,
    because a search proves its query survived before it accepts an empty
    page while a saved list has no query to prove.
    """

    def __init__(
        self,
        navigator: PageNavigator,
        capture: SectionCapture,
        pages: JobPageReader,
        search_text: JobSearchTextTable = JOB_SEARCH_EN_US,
        apply_text: JobApplyTextTable = JOB_APPLY_EN_US,
        save_text: JobSaveTextTable = JOB_SAVE_EN_US,
        tracker_text: JobTrackerTextTable = JOB_TRACKER_EN_US,
    ):
        self._navigator = navigator
        self._capture = capture
        self._pages = pages
        self._search_text = search_text
        self._apply_text = apply_text
        self._save_text = save_text
        self._tracker_text = tracker_text

    async def read_job(self, job_id: str) -> dict[str, Any]:
        """Read a single job posting.

        Returns:
            {url, sections: {name: text}}, plus {apply: {type}} when the
            posting shows it was applied to or has closed.
        """
        job_id = normalize_job_id(job_id)
        url = job_view_url(job_id, "/")
        extracted = await self._capture.capture(
            url,
            section_name="job_posting",
            plan=CapturePlan(CaptureMode.JOB_POSTING),
        )

        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
            sections["job_posting"] = extracted.text
            if extracted.references:
                references["job_posting"] = label_similar_jobs(
                    extracted.references, job_id
                )
            if not JOB_POSTING_EN_US.has_description(extracted.text):
                section_errors["job_posting"] = missing_description_section_error()
        elif extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_errors["job_posting"] = rate_limited_section_error()
        elif extracted.error:
            section_errors["job_posting"] = extracted.error

        result: dict[str, Any] = {
            "url": url,
            "sections": sections,
        }
        if references:
            result["references"] = references
        if "job_posting" in sections:
            state = posting_state(sections["job_posting"], self._apply_text)
            if state is not None:
                result["apply"] = {"type": state}
        if section_errors:
            result["section_errors"] = section_errors
        return result

    async def get_job_apply_url(self, job_id: str) -> dict[str, Any]:
        """Read how a posting takes applications and where the employer's form is.

        Returns:
            {url, apply: {type, url?}}, or {url, section_errors} when the
            posting could not be read. An external posting whose Apply
            revealed no link carries a section error beside its type.
        """
        job_id = normalize_job_id(job_id)
        url = job_view_url(job_id, "/")
        try:
            read = await self._pages.read_apply_link(url, job_id, self._apply_text)
        except LinkedInOperationError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to read how %s takes applications: %s", url, e)
            return {
                "url": url,
                "section_errors": {
                    "apply": build_issue_diagnostics(
                        e,
                        context="get_job_apply_url",
                        target_url=url,
                        section_name="apply",
                    )
                },
            }

        apply: dict[str, str] = {"type": read.type}
        result: dict[str, Any] = {"url": url, "apply": apply}
        if read.url is not None:
            apply["url"] = read.url
        elif read.type == "external":
            result["section_errors"] = {"apply": apply_link_missing_section_error()}
        return result

    async def get_easy_apply_form(self, job_id: str) -> dict[str, Any]:
        """Read the questions of a posting's Easy Apply form.

        Returns:
            {url, apply: {type}, form?: {steps, complete}}, with form present
            for Easy Apply postings only, or {url, section_errors} when the
            form could not be read. A draft left undiscarded is a section
            error beside the form, or in place of it when the read failed too.
        """
        job_id = normalize_job_id(job_id)
        url = job_view_url(job_id, "/")
        try:
            read = await self._pages.read_easy_apply_form(url, job_id, self._apply_text)
        except LinkedInOperationError:
            raise
        except EasyApplyDraftLeftError as e:
            logger.warning(
                "Failed to read the Easy Apply form of %s: %s", url, e.__cause__
            )
            return {
                "url": url,
                "section_errors": {"form": easy_apply_draft_section_error()},
            }
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to read the Easy Apply form of %s: %s", url, e)
            return {
                "url": url,
                "section_errors": {
                    "form": build_issue_diagnostics(
                        e,
                        context="get_easy_apply_form",
                        target_url=url,
                        section_name="form",
                    )
                },
            }

        result: dict[str, Any] = {"url": url, "apply": {"type": read.type}}
        if read.type == "easy_apply":
            result["form"] = {"steps": list(read.steps), "complete": read.complete}
        if not read.discarded:
            result["section_errors"] = {"form": easy_apply_draft_section_error()}
        return result

    async def submit_easy_apply(
        self,
        job_id: str,
        answers: Mapping[str, EasyApplyAnswer] | None = None,
        follow_company: bool = False,
        confirm_submit: bool = False,
    ) -> dict[str, Any]:
        """Answer a posting's Easy Apply form, and send it when asked to.

        Returns:
            {url, apply: {type}, submitted, form?: {steps, complete}, follow?,
            confirmation?}, with form present for Easy Apply postings only and
            shaped as get_easy_apply_form's. follow is the state the
            follow-the-company checkbox ended in, and confirmation is what
            LinkedIn said about a submitted application, its own modal or the
            posting's applied line; it is absent when neither spoke, which says
            nothing about whether the application was sent. An answer the form
            refuses raises; a form that could not be walked at all is a section
            error, as is a draft left undiscarded.
        """
        job_id = normalize_job_id(job_id)
        url = job_view_url(job_id, "/")
        try:
            read = await self._pages.submit_easy_apply(
                url,
                job_id,
                self._apply_text,
                answers or {},
                confirm_submit=confirm_submit,
                follow_company=follow_company,
            )
        except LinkedInOperationError:
            raise
        except EasyApplyDraftLeftError as e:
            logger.warning(
                "Failed to answer the Easy Apply form of %s: %s", url, e.__cause__
            )
            return {
                "url": url,
                "submitted": False,
                "section_errors": {"form": easy_apply_draft_section_error()},
            }
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to answer the Easy Apply form of %s: %s", url, e)
            return {
                "url": url,
                "submitted": False,
                "section_errors": {
                    "form": build_issue_diagnostics(
                        e,
                        context="submit_easy_apply",
                        target_url=url,
                        section_name="form",
                    )
                },
            }

        result: dict[str, Any] = {
            "url": url,
            "apply": {"type": read.type},
            "submitted": read.submitted,
        }
        if read.type == "easy_apply":
            result["form"] = {"steps": list(read.steps), "complete": read.complete}
        if read.follow is not None:
            result["follow"] = read.follow
        # Empty is not an account of anything, and a key carrying it reads as
        # one. Absent says the same thing without the invitation to read it.
        if read.confirmation:
            result["confirmation"] = read.confirmation
        if not read.discarded:
            result["section_errors"] = {"form": easy_apply_draft_section_error()}
        return result

    async def search_jobs(
        self,
        keywords: str,
        location: str | None = None,
        max_pages: int = 3,
        date_posted: str | None = None,
        job_type: str | None = None,
        experience_level: str | None = None,
        work_type: str | None = None,
        easy_apply: bool = False,
        sort_by: str | None = None,
        tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
        start: int = 0,
        dismiss_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search for jobs with pagination and job ID extraction.

        Scrolls the job sidebar (not the main page) and paginates through
        results. Uses LinkedIn's "Page X of Y" indicator to cap pagination,
        and stops early when a page yields no new job IDs.

        Args:
            keywords: Search keywords
            location: Optional location filter
            max_pages: Maximum pages to load (1-10, default 3)
            date_posted: Filter by date posted (past_hour, past_24_hours, past_week, past_month)
            job_type: Filter by job type (full_time, part_time, contract, temporary, volunteer, internship, other)
            experience_level: Filter by experience level (internship, entry, associate, mid_senior, director, executive)
            work_type: Filter by work type (on_site, remote, hybrid)
            easy_apply: Only show Easy Apply jobs
            sort_by: Sort results (date, relevance)
            tool_timeout: Seconds the caller allows the whole search
            start: Result offset of the first page, usually a previous
                call's ``pagination.next_offset``
            dismiss_ids: Jobs to dismiss where this search meets them. Each
                card is dismissed on the results page it was read from, after
                the page is read, so ``job_ids`` still lists it. LinkedIn
                leaves it out of later loads, so each later offset, the
                returned ``next_offset`` included, is one lower for it.

        Returns:
            {url, sections: {search_results: text}, job_ids: [str],
            pagination: {pages_fetched, next_offset, reason}}. ``pagination``
            is absent when a failure stopped the search, which
            ``section_errors`` then explains. With ``dismiss_ids``, also
            ``dismissed: {job_id: outcome}`` for every one of them the search
            met.
        """
        to_dismiss = set(normalize_dismiss_ids(dismiss_ids))
        dismissed: dict[str, str] = {}
        clicks = 0
        base_url = build_job_search_url(
            keywords,
            location=location,
            date_posted=date_posted,
            job_type=job_type,
            experience_level=experience_level,
            work_type=work_type,
            easy_apply=easy_apply,
            sort_by=sort_by,
        )
        all_job_ids: list[str] = []
        seen_ids: set[str] = set()
        page_texts: list[str] = []
        page_references: list[Reference] = []
        section_errors: dict[str, dict[str, Any]] = {}
        # Kept beside the errors rather than in them. A filter LinkedIn
        # dropped describes the results that came back, and those stay in the
        # response whatever stops the loop later, so a rate limit on page two
        # used to hide that page one had been unfiltered all along.
        filters_warning: dict[str, str] | None = None
        total_pages: int | None = None
        total_pages_queried = False
        total: dict[str, Any] | None = None
        promoted_ids: list[str] = []
        # False once a page that added ids could not be read. The list would
        # then cover only some of `job_ids`, and a caller takes a job missing
        # from it as not promoted.
        promoted_complete = True
        # Why paging stopped, for every stop that is not a failure. A search
        # the clock or `max_pages` cut short otherwise has exactly the shape
        # of one that ran out of results, and only the caller knows whether
        # asking again would help. Left unset by a failure, whose
        # `section_errors` entry already says why the list ends there.
        stop_reason: str | None = None
        pages_fetched = 0

        # The search-wide scroll budget is spent as it goes rather than
        # divided up front, because dividing it charges every navigation for
        # navigations that may never run. At max_pages=10 each page got 6s,
        # and a first card that takes 4.5s leaves no room for the batch behind
        # it, so asking for more pages returned fewer jobs than asking for
        # three. Each page now takes the per-page cap or what is left,
        # whichever is smaller, and the total is the same 60s.
        scroll_budget_left = SCROLL_BUDGET_TOTAL
        # The offset follows what the pages actually rendered. LinkedIn's own
        # stride would skip every result it renders beyond it.
        offset = start
        # How far the last page's dismissals stepped the offset back. A page
        # that then brings nothing new repeats only what that step-back
        # reached over, so it is passed rather than read as the list's end.
        stepped_back = 0

        # The next navigation is costed from the slowest one so far rather than
        # a constant: the real figure is 6.5s and the `goto` timeout alone is
        # 30s, so a fixed guess is wrong in both directions.
        started = time.monotonic()
        budget = tool_timeout * SEARCH_TIMEOUT_FRACTION
        slowest_page = 0.0

        for page_num in range(max_pages):
            # Stop once the offset is past the last advertised result
            if (
                total_pages is not None
                and offset >= total_pages * RESULTS_PER_LINKEDIN_PAGE
            ):
                logger.debug(
                    "Offset %d is past the %d advertised pages, stopping",
                    offset,
                    total_pages,
                )
                stop_reason = "complete"
                break

            elapsed = time.monotonic() - started
            if page_num > 0 and elapsed + NAV_DELAY + slowest_page > budget:
                logger.debug(
                    "Stopping after %d pages: %.1fs spent, another page costs "
                    "up to %.1fs and the budget is %.1fs",
                    page_num,
                    elapsed,
                    NAV_DELAY + slowest_page,
                    budget,
                )
                stop_reason = "time_budget"
                break

            if page_num > 0:
                await asyncio.sleep(NAV_DELAY)

            # Started after the delay, because the prediction above adds
            # `NAV_DELAY` to `slowest_page` itself. Timing from before the
            # sleep folds it into every page after the first and then charges
            # it a second time, which stops a page early for every two seconds
            # of delay the run has already paid for.
            page_started = time.monotonic()

            url = base_url if offset == 0 else f"{base_url}&start={offset}"
            # Against what is left of the tool's own timeout as well. The
            # per-page cap is twelve seconds and the whole search gets
            # `tool_timeout` times the fraction above, so a caller passing ten
            # seconds had the first scroll alone allowed to outlast the call
            # and take every page gathered with it. Navigation and the
            # rate-limit retry are handed the budget's end below.
            scroll_deadline = min(
                SCROLL_DEADLINE_MAX,
                scroll_budget_left,
                max(0.0, budget - (time.monotonic() - started)),
            )

            try:
                capture = await self._pages._extract_search_page(
                    url,
                    section_name="search_results",
                    scroll_deadline=scroll_deadline,
                    page_deadline=started + budget,
                )
                extracted = capture.section
                pages_fetched += 1
                slowest_page = max(slowest_page, time.monotonic() - page_started)
                scroll_budget_left = max(
                    0.0, scroll_budget_left - capture.scroll_seconds
                )

                # Rate limits and extraction failures are already classified;
                # they win over route diagnostics. A clean empty page is not
                # accepted yet, because a redirect that dropped the keywords,
                # filters or offset can render empty too. Calling that "no jobs"
                # is a successful answer to a different search.
                if extracted.text == RATE_LIMITED_SECTION_TEXT:
                    section_errors["search_results"] = rate_limited_section_error()
                    break
                if not extracted.text and extracted.error:
                    section_errors["search_results"] = extracted.error
                    break

                # Prove the destination still represents the requested search
                # before accepting even an empty result. The id extraction is
                # later, after a clean empty page has stopped the loop.
                #
                # The parsed path, like the redirect check above, and not a
                # prefix: `/jobs/search?keywords=x` is the same route, and the
                # `?` sits where a prefix test wants the slash. That page is
                # healthy, passes the redirect check, and yields its text,
                # while this guard skipped extraction and ended pagination,
                # so the search returned `job_ids: []` with nothing to say
                # why. LinkedIn was not observed serving the slashless form,
                # but a same-document `replaceState` can produce it.
                #
                # Both routes, because LinkedIn 302s `/jobs/search/` to
                # `/jobs/search-results` for the redesigned experience. The
                # destination is the search, serves the same results and
                # honours `start`, so refusing it skipped extraction on every
                # account already moved over.
                parsed_url = urlparse(capture.landed_url)
                if (
                    parsed_url.netloc != "www.linkedin.com"
                    or parsed_url.path.rstrip("/") not in JOB_SEARCH_PATHS
                ):
                    logger.debug(
                        "Unexpected page URL after extraction: %s — "
                        "skipping job ID extraction",
                        capture.landed_url,
                    )
                    # Dropped whole. Keeping its text and references handed a
                    # page that is not the search back under `search_results`,
                    # carrying whatever job links it held. Raised rather than
                    # broken out of, because a result with no ids and nothing
                    # beside it is what an exhausted search looks like.
                    await self._navigator._raise_if_auth_barrier(capture.landed_url)
                    raise RuntimeError(
                        f"Search navigation ended on {capture.landed_url}"
                    )

                # The offset has to have survived as well as the route. A
                # navigation canonicalised back to the bare search URL serves
                # the first page again, and the loop then reads it a second
                # time, appends its text to itself under `search_results`, and
                # stops on the repeated ids with no error to say so. The
                # saved list does exactly this since LinkedIn moved it, so
                # this is not hypothetical; job search was measured honouring
                # `start` at 0, 10 and 21, which is why the mismatch stops the
                # loop rather than raising. Only `start` is compared, because
                # LinkedIn appends `currentJobId` to the query by itself.
                # The filters have to have survived too, and their presence
                # is what can be checked: a redirect to the bare search page
                # keeps the route and drops the query whole, and generic
                # recommendations then come back as a filtered search. Not
                # their values, because a query LinkedIn re-encodes on its way
                # would fail a comparison every healthy call makes.
                #
                # Losing the keywords ends the search, since what comes back
                # is not a narrower answer to the question but an answer to a
                # different one. Losing any other filter is reported and the
                # results kept: they are broader than asked for and still
                # about the same keywords, and stopping on a parameter
                # LinkedIn merely renamed would return nothing at all.
                landed_query = parse_qs(parsed_url.query)
                asked = parse_qs(urlparse(base_url).query)
                is_no_match = bool(extracted.text) and (
                    self._search_text.shows_no_match(extracted.text)
                    or await self._matches_none_before_notice(extracted.text)
                )
                asked_keywords = asked.get("keywords", [""])[0]
                landed_keywords = landed_query.get("keywords", [""])[0]
                if asked_keywords and landed_keywords != asked_keywords:
                    logger.debug(
                        "Search keywords did not survive navigation "
                        "(asked %r, landed %r on %s), stopping",
                        asked_keywords,
                        landed_keywords,
                        capture.landed_url,
                    )
                    section_errors["search_results"] = lost_keywords_section_error(
                        asked_keywords, landed_keywords
                    )
                    break

                # Presence only for the rest, where the keywords are compared
                # by value: LinkedIn encodes several of these itself, a
                # location becoming a `geoUrn`, so a value comparison would
                # fail on every healthy call that used one.
                lost = sorted(
                    name
                    for name in asked
                    if name not in ("keywords", "start") and not landed_query.get(name)
                )
                if lost and not is_no_match:
                    logger.debug(
                        "Search filters %s did not survive navigation to %s",
                        lost,
                        capture.landed_url,
                    )
                    filters_warning = dropped_filters_section_error(
                        lost, capture.landed_url
                    )

                landed_start = landed_query.get("start", ["0"])[0]
                if landed_start != str(offset):
                    logger.debug(
                        "Search offset %d did not survive navigation "
                        "(landed on %s), stopping",
                        offset,
                        capture.landed_url,
                    )
                    section_errors["search_results"] = dropped_offset_section_error(
                        offset, capture.landed_url
                    )
                    break

                if not extracted.text:
                    # The route and query survived, so this is a real empty
                    # result rather than a redirect that silently replaced the
                    # search. Do not read ids from a DOM that supplied no text.
                    stop_reason = "complete"
                    break

                if is_no_match:
                    # LinkedIn's substitute for zero results keeps the route
                    # and the query, so every check above passes, and its
                    # cards are real job links. Read as a result page it
                    # returned unrelated postings as `job_ids`, and a second
                    # page served the same ones again. After a page of real
                    # results it only means the list has ended.
                    logger.debug(
                        "Search page %d shows recommendations, not results",
                        page_num + 1,
                    )
                    # Only a search read from its first result can have
                    # matched nothing. A resumed one reaching this page has
                    # run past the end of a list an earlier call read from,
                    # so it is complete like the case after real results.
                    if not all_job_ids and start == 0:
                        section_errors["search_results"] = (
                            no_matching_jobs_section_error(keywords)
                        )
                    stop_reason = "complete"
                    break

                if page_num == 0:
                    count = self._search_text.result_count(extracted.text)
                    if count is not None:
                        total = {"count": count[0], "exact": count[1]}

                # Read total pages from pagination state (once only, best-effort)
                if not total_pages_queried:
                    total_pages_queried = True
                    try:
                        total_pages = await self._pages._get_total_search_pages()
                    except Exception as e:  # noqa: BLE001
                        logger.debug("Could not read total pages: %s", e)
                    else:
                        if total_pages is not None:
                            logger.debug("LinkedIn reports %d total pages", total_pages)

                page_ids = list(
                    dict.fromkeys(await self._pages._extract_job_ids(scoped=True))
                )
                # Advance by what this navigation rendered, including ids seen
                # on earlier pages: the next unseen result sits right behind them.
                #
                # This counts the whole document because everything the page
                # holds also sits in the rail. That is only true while the
                # next URL is built from `base_url`. LinkedIn appends
                # `currentJobId` to the landed URL after a navigation, and
                # carrying that forward opens a detail pane for a job the
                # rail has not reached, whose permalink is then counted as a
                # result and skips one. Keep paging from `base_url`.
                offset += len(page_ids)
                new_ids = [jid for jid in page_ids if jid not in seen_ids]

                page_refs = reconcile_search_references(extracted.references, page_ids)

                if not new_ids and stepped_back:
                    # Dismissals that did not take left the jobs in place, so
                    # this load repeated them. The offset already moved past
                    # it; the next page gets no step-back, so a page that
                    # repeats again stops below.
                    logger.debug(
                        "Page %d repeated %d jobs stepped back over, continuing",
                        page_num + 1,
                        stepped_back,
                    )
                    stepped_back = 0
                    continue
                if not new_ids:
                    page_texts.append(extracted.text)
                    if page_refs:
                        page_references.extend(page_refs)
                    logger.debug("No new job IDs on page %d, stopping", page_num + 1)
                    stop_reason = "no_new_ids"
                    break

                # Best effort, like the page count: a read that fails costs the
                # key and never the page.
                try:
                    promoted = set(
                        await self._pages._extract_promoted_job_ids(
                            self._search_text.promoted_label
                        )
                    )
                except LinkedInOperationError:
                    raise
                except Exception as e:  # noqa: BLE001
                    logger.debug("Could not read promoted jobs: %s", e)
                    promoted_complete = False
                else:
                    promoted_ids.extend(jid for jid in new_ids if jid in promoted)

                for jid in new_ids:
                    seen_ids.add(jid)
                    all_job_ids.append(jid)

                page_texts.append(extracted.text)
                if page_refs:
                    page_references.extend(page_refs)

                # Last on the page, once everything it contributes is kept,
                # and before the next navigation reloads the cards away.
                stepped_back = 0
                for jid in new_ids:
                    if jid not in to_dismiss:
                        continue
                    if clicks >= MAX_INLINE_DISMISSALS:
                        dismissed[jid] = "skipped_cap"
                        continue
                    # Room for the spacing and the click, and every wait
                    # after it ends at the budget's end: a dismissal that ran
                    # past it could have the tool timeout take every page
                    # gathered so far.
                    spacing = NAV_DELAY if clicks else 0.0
                    if (
                        started + budget - time.monotonic()
                        < spacing + DISMISS_CLICK_RESERVE
                    ):
                        dismissed[jid] = "skipped_time_budget"
                        continue
                    if spacing:
                        await asyncio.sleep(spacing)
                    dismissed[jid] = await self._dismiss_listed(
                        jid, deadline=started + budget
                    )
                    if dismissed[jid] in ("dismissed", "not_dismissed"):
                        clicks += 1
                    # LinkedIn leaves a dismissed job out of every later load,
                    # so the next page, at `start=offset`, would begin one
                    # place late for each and the job behind it would never
                    # be read. Counted wherever the job may have gone: a
                    # click the undo state never confirmed may still have
                    # landed, and a card already in its undo state on a page
                    # just loaded was dismissed since. An overlap only repeats
                    # ids `seen_ids` drops; a gap loses one for good.
                    if dismissed[jid] in _LEAVES_LATER_LOADS:
                        offset -= 1
                        stepped_back += 1

            except LinkedInOperationError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("Error on search page %d: %s", page_num + 1, e)
                section_errors["search_results"] = build_issue_diagnostics(
                    e,
                    context="search_jobs",
                    target_url=url,
                    section_name="search_results",
                )
                break
        else:
            stop_reason = "max_pages"

        result: dict[str, Any] = {
            # The first page this call asked for, so a resumed search names
            # the offset it read from rather than the search's first page.
            "url": base_url if start == 0 else f"{base_url}&start={start}",
            "sections": {"search_results": "\n---\n".join(page_texts)}
            if page_texts
            else {},
            "job_ids": all_job_ids,
        }
        if total is not None:
            result["total"] = total
        # Each page adds its ids only after its promoted read, so ids with no
        # failed read mean every page that contributed was read.
        if all_job_ids and promoted_complete:
            result["promoted_job_ids"] = promoted_ids
        if page_references:
            result["references"] = {
                "search_results": dedupe_references(page_references)
            }
        if filters_warning is not None:
            existing = section_errors.get("search_results")
            if existing is None:
                section_errors["search_results"] = filters_warning
            else:
                # Both are true of this response, and only one slot holds
                # them. The stop reason leads, since it explains why the list
                # ends where it does, and the filter note follows it whole.
                existing["error_message"] = (
                    f"{existing['error_message']} {filters_warning['error_message']}"
                )
        if section_errors:
            result["section_errors"] = section_errors
        if stop_reason is not None:
            result["pagination"] = {
                "pages_fetched": pages_fetched,
                "next_offset": offset,
                "reason": stop_reason,
            }
        if dismiss_ids is not None:
            result["dismissed"] = dismissed
        return result

    async def _dismiss_listed(self, job_id: str, *, deadline: float) -> str:
        """Dismiss a card on the open results page, answering with its outcome.

        A card the rail listed but no `data-occludable-job-id` card holds is
        reported as ``no_button``, since from the caller's side the same thing
        is missing, and one the ``deadline`` left no time to click as
        ``skipped_time_budget``. An operation error, such as a rate limit or an
        auth barrier, raises as it would anywhere on the page; any other
        failure is ``not_dismissed`` and never costs the search its results.
        """
        try:
            outcome = await self._pages.dismiss_listed_card(job_id, deadline)
        except LinkedInOperationError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not dismiss job %s: %s", job_id, e)
            return "not_dismissed"
        if outcome == "absent":
            return "no_button"
        if outcome == "out_of_time":
            return "skipped_time_budget"
        return outcome

    async def _matches_none_before_notice(self, text: str) -> bool:
        """Whether the redesigned search put no result above its notice.

        That search has no no-match page. A query matching nothing renders
        the promoted cards, then the notice saying what follows may not be an
        exact match, then a full page of unrelated postings, under "99+
        results" like any other search. Measured live on a nonsense query:
        three promoted cards above the notice. A narrow query put 24 cards
        above it, and the broad ones never showed it.

        False when the read fails or finds no notice, which keeps the page,
        as every search was read before.
        """
        notice = self._search_text.inexact_notice(text)
        if notice is None:
            return False
        try:
            organic = await self._pages._count_organic_before_notice(
                notice, self._search_text.promoted_label
            )
        except LinkedInOperationError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug("Could not read results above the notice: %s", e)
            return False
        return organic == 0

    async def get_saved_jobs(
        self, max_pages: int = 3, stage: JobsTrackerStage = "saved"
    ) -> dict[str, Any]:
        """List the authenticated user's jobs at one job-tracker stage.

        Navigates to ``/jobs-tracker/?stage=<stage>``, extracts innerText and
        job IDs from each page, and reaches the pages after the first by
        clicking the tab's pager: the tracker drops `start=` from its address
        (#764), so no URL names a later page.

        Args:
            max_pages: Maximum pages to load (1-10, default 3)
            stage: Tracker tab to read: saved, in_progress, applied,
                interview, archived

        Returns:
            {url, sections: {saved_jobs: text}, job_ids: [str]}
        """
        base_url = f"{SAVED_JOBS_URL}?stage={stage}"
        # One address for every page: the pager keeps it while it changes the
        # list, so this is what a failure on page three has to name too.
        url = base_url
        page_was_full = False
        all_job_ids: list[str] = []
        seen_ids: set[str] = set()
        page_texts: list[str] = []
        page_references: list[Reference] = []
        section_errors: dict[str, dict[str, Any]] = {}
        total_pages: int | None = None
        total_pages_queried = False
        tab_count: int | None = None

        for page_num in range(max_pages):
            if total_pages is not None and page_num >= total_pages:
                logger.debug("All %d saved-jobs pages fetched, stopping", total_pages)
                break

            if page_num > 0:
                await asyncio.sleep(NAV_DELAY)

            try:
                if page_num == 0:
                    capture = await self._pages._extract_saved_jobs_page(
                        url, section_name="saved_jobs"
                    )
                else:
                    move = await self._pages.advance_tracker_page(page_num + 1)
                    # A tab of one page renders no pager, so nothing being
                    # there is the end of a list that ended. It is only worth
                    # reporting after a full page, where a pager is what
                    # LinkedIn shows and its absence is a page unread, unless
                    # the tab's own count says that page was all of it.
                    if move == "exhausted" or (
                        move == "unpaged"
                        and (not page_was_full or tab_count == len(all_job_ids))
                    ):
                        logger.debug(
                            "The job tracker's %s tab ends on page %d",
                            stage,
                            page_num,
                        )
                        break
                    if move != "advanced":
                        logger.debug(
                            "Could not reach page %d of the tracker's %s tab (%s)",
                            page_num + 1,
                            stage,
                            move,
                        )
                        section_errors["saved_jobs"] = (
                            tracker_page_unreachable_section_error(page_num + 1)
                        )
                        break
                    capture = await self._pages.read_shown_tracker_page(
                        section_name="saved_jobs"
                    )
                extracted = capture.section

                # Rate limit first: it is the more specific diagnosis, and a
                # page that was throttled may carry a generic error too. Then
                # the extraction error, which names what actually failed and
                # would be masked by the route guard below.
                if extracted.text == RATE_LIMITED_SECTION_TEXT:
                    section_errors["saved_jobs"] = rate_limited_section_error()
                    break
                if extracted.error:
                    section_errors["saved_jobs"] = extracted.error
                    break

                # Host and parsed path, like the job-search guard: a
                # substring test accepts any origin that happens to serve
                # this path, and an interstitial carrying a single
                # /jobs/view/ anchor would come back as the account's saved
                # jobs.
                #
                # The stage too: a tracker that dropped it shows another tab,
                # and applied jobs would come back as saved ones. No
                # parameter is the saved tab.
                if not _on_tracker_tab(capture.landed_url, stage):
                    logger.debug(
                        "Unexpected page URL after saved-jobs extraction: %s "
                        "(requested %s) — skipping job ID extraction",
                        capture.landed_url,
                        url,
                    )
                    # The page is dropped whole. Keeping its text and
                    # references put a stranger's page under `saved_jobs`
                    # with the job links it happened to carry, which reads
                    # as the account's own list. Raised and not broken out
                    # of, because an empty result with nothing beside it is
                    # what an account with nothing saved looks like.
                    # Classified first, so an expired session reaches the
                    # relogin path instead of a diagnostic. Against the page
                    # that answered, because that is where the barrier is; the
                    # address that was asked for is on the line above.
                    await self._navigator._raise_if_auth_barrier(capture.landed_url)
                    raise RuntimeError(
                        f"Saved jobs navigation ended on {capture.landed_url}"
                    )

                if not extracted.text:
                    # Nothing to read, and the page is the one that was asked
                    # for: an account with nothing saved.
                    break

                if page_num == 0:
                    tab_count = tracker_tab_count(
                        extracted.text, self._tracker_text.tab_labels[stage]
                    )

                if not total_pages_queried:
                    total_pages_queried = True
                    try:
                        total_pages = await self._pages._get_total_list_pages()
                    except Exception as e:  # noqa: BLE001
                        logger.debug("Could not read saved-jobs page count: %s", e)
                    else:
                        if total_pages is not None:
                            logger.debug(
                                "LinkedIn reports %d saved-jobs pages", total_pages
                            )

                # Read here rather than taken from the capture: the page-count
                # read above is a whole navigation's worth of opportunity for
                # the address to move, and the capture predates it. A page
                # that lost `?stage=` there would hand the saved tab's ids
                # back as the stage asked for.
                landed_url = self._pages.current_url
                if not _on_tracker_tab(landed_url, stage):
                    logger.debug(
                        "Saved-jobs page moved to %s while its page count "
                        "was read (requested %s)",
                        landed_url,
                        url,
                    )
                    await self._navigator._raise_if_auth_barrier(landed_url)
                    raise RuntimeError(f"Saved jobs page moved to {landed_url}")

                page_ids = await self._pages._extract_job_ids()
                page_was_full = len(page_ids) >= SAVED_JOBS_PAGE_SIZE
                new_ids = [jid for jid in page_ids if jid not in seen_ids]

                if not new_ids:
                    page_texts.append(extracted.text)
                    if extracted.references:
                        page_references.extend(extracted.references)
                    logger.debug(
                        "No new saved job IDs on page %d, stopping", page_num + 1
                    )
                    break

                for jid in new_ids:
                    seen_ids.add(jid)
                    all_job_ids.append(jid)

                page_texts.append(extracted.text)
                if extracted.references:
                    page_references.extend(extracted.references)

            except LinkedInOperationError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("Error on saved jobs page %d: %s", page_num + 1, e)
                section_errors["saved_jobs"] = build_issue_diagnostics(
                    e,
                    context="get_saved_jobs",
                    target_url=url,
                    section_name="saved_jobs",
                )
                break

        result: dict[str, Any] = {
            "url": base_url,
            "sections": {"saved_jobs": "\n---\n".join(page_texts)}
            if page_texts
            else {},
            "job_ids": all_job_ids,
        }
        if page_references:
            result["references"] = {
                "saved_jobs": dedupe_references(page_references, cap=15)
            }
        if section_errors:
            result["section_errors"] = section_errors
        return result

    async def save_job(self, job_id: str) -> dict[str, Any]:
        """Save a job posting to the account's saved jobs.

        Clicks the posting's Save control, which turns to Saved. That is not
        yet a change LinkedIn kept, so the posting is loaded again and has to
        show Saved too. A posting that already shows Saved is left alone.

        Only an open posting the account has not applied to shows the control.
        An applied or closed one raises, naming which, rather than answering
        either way: whether such a job is saved shows only in the job tracker.

        Returns:
            {url, job_id, saved: True, already_saved}
        """
        job_id = normalize_job_id(job_id)
        url = job_view_url(job_id, "/")
        state = await self._pages.read_save_control(job_id, self._save_text)
        if state == "unsaved":
            if not await self._pages.click_save_control(self._save_text):
                raise LinkedInOperationError(
                    f"The Save control of job {job_id} was clicked, but it did "
                    "not turn to Saved."
                )
            await asyncio.sleep(NAV_DELAY)
            state = await self._pages.read_save_control(job_id, self._save_text)
            if state != "saved":
                raise LinkedInOperationError(
                    f"The Save control of job {job_id} turned to Saved, but "
                    "the posting did not show it as saved after a reload."
                )
            return {"url": url, "job_id": job_id, "saved": True, "already_saved": False}
        if state == "saved":
            return {"url": url, "job_id": job_id, "saved": True, "already_saved": True}
        raise LinkedInOperationError(_SAVE_REFUSALS[state].format(job_id=job_id))

    async def dismiss_job(self, job_id: str) -> dict[str, Any]:
        """Dismiss a job from job search, so later searches no longer show it.

        Acts on the job's card in the first page of a worldwide search for
        the title and company its posting names, which has to list it: a
        search by `currentJobId` shows the job only in the detail pane, which
        has no dismiss control. Worldwide, because a search without a location
        is scoped to the account's remembered one. The card turning to its
        undo state is not yet a change LinkedIn kept, so the search is loaded
        again and must not list the job either, while rendering the other
        cards it showed before. Irreversible: the undo is
        offered only in place, before any reload.

        A dismissed job and a search that missed it look the same, since
        neither lists the job, so a job the search does not list is an error
        naming both.

        Returns:
            {url, job_id, keywords, dismissed: True, already_dismissed}
        """
        job_id = normalize_job_id(job_id)
        card_title, company = await self._pages.read_posting_title(job_id)
        keywords = f"{card_title} {company}"
        url = f"{build_job_search_url(keywords)}&geoId={WORLDWIDE_GEO_ID}"
        await asyncio.sleep(NAV_DELAY)
        outcome, cards = await self._pages.dismiss_search_card(url, job_id)
        if outcome == "absent":
            raise LinkedInOperationError(
                f"Job {job_id} is not on the first page of a worldwide search "
                f"for {keywords!r}. Either it is already dismissed, or that "
                "search does not list it on its first page."
            )
        if outcome == "no_button":
            raise LinkedInOperationError(
                f"Job {job_id} is in the search results, but its dismiss button "
                "could not be found."
            )
        if outcome == "not_dismissed":
            raise LinkedInOperationError(
                f"The dismiss button of job {job_id} was clicked, but its card "
                "did not change."
            )
        if outcome == "dismissed":
            await asyncio.sleep(NAV_DELAY)
            if await self._pages.search_lists_job(url, job_id, cards - 1):
                raise LinkedInOperationError(
                    f"Job {job_id} was dismissed, but it was back in the search "
                    "after a reload."
                )
        return {
            "url": url,
            "job_id": job_id,
            "keywords": keywords,
            "dismissed": True,
            "already_dismissed": outcome == "already_dismissed",
        }

    async def unsave_job(self, job_id: str) -> dict[str, Any]:
        """Remove a job from the account's saved jobs, from the job tracker.

        The tracker rather than the posting, because a posting shows its Save
        control only while it is open and not applied to: a closed saved job
        has none, and is exactly the kind a caller cleans up. A job the saved
        tab does not list is already unsaved, which includes every applied job:
        LinkedIn moves those to the applied tab, whose menu has no Unsave.

        Returns:
            {url, job_id, saved: False, already_unsaved}
        """
        job_id = normalize_job_id(job_id)
        outcome = await self._act_on_tracker_card(
            "saved", job_id, self._tracker_text.unsave_item
        )
        if outcome == "beyond_first_page":
            raise _beyond_first_page(job_id, "saved")
        return {
            "url": tracker_stage_url("saved"),
            "job_id": job_id,
            "saved": False,
            "already_unsaved": outcome == "absent",
        }

    async def archive_job(
        self, job_id: str, stage: JobsTrackerStage = "applied"
    ) -> dict[str, Any]:
        """Move a job from one job-tracker tab to the archived one.

        What ends an application the tracker still lists: an applied job
        cannot be unsaved, only archived. Reversible from the archived tab
        with Change stage. A job ``stage`` does not list but the archived tab
        does is already archived; one neither lists is an error, because the
        caller named a tab it is not in. The archived tab is asked too when
        ``stage`` never held the job, since a job archived from it is gone
        from it.

        Returns:
            {url, job_id, stage, archived: True, already_archived}
        """
        job_id = normalize_job_id(job_id)
        if stage == "archived":
            raise ValueError("stage names the tab the job is archived from")
        outcome = await self._act_on_tracker_card(
            stage, job_id, self._tracker_text.archive_item
        )
        if outcome != "removed":
            await asyncio.sleep(NAV_DELAY)
            listing = await self._pages.read_tracker_listing(
                "archived", job_id, self._tracker_text
            )
            if not listing.listed:
                raise _in_neither_tab(
                    job_id, stage, "archived", outcome, listing, argument="stage"
                )
        return {
            "url": tracker_stage_url("archived"),
            "job_id": job_id,
            "stage": stage,
            "archived": True,
            "already_archived": outcome != "removed",
        }

    async def set_job_stage(
        self,
        job_id: str,
        stage: ActiveTrackerStage,
        from_stage: JobsTrackerStage = "saved",
    ) -> dict[str, Any]:
        """Move a job from one job-tracker tab to another with Change stage.

        Confirmed by the job being listed on a fresh load of the ``stage`` tab,
        which says more than its absence from ``from_stage``. A job
        ``from_stage`` does not list but ``stage`` does is already there; one
        neither lists is an error, because the caller named a tab it is not in.

        Returns:
            {url, job_id, stage, already_in_stage}
        """
        job_id = normalize_job_id(job_id)
        if stage == from_stage:
            raise InvalidReferenceError(
                f"stage and from_stage are both {stage!r}. Pass the tab the job "
                "is in now as from_stage."
            )
        action = await self._choose_on_tracker_card(
            from_stage, job_id, self._tracker_text.change_stage_item, into=stage
        )
        moved = action.outcome == "removed"
        await asyncio.sleep(NAV_DELAY)
        listing = await self._pages.read_tracker_listing(
            stage, job_id, self._tracker_text
        )
        if moved and not listing.loaded:
            # A tab now and then renders nothing within its wait, and a move
            # that worked should not be reported as unconfirmed over that.
            await asyncio.sleep(NAV_DELAY)
            listing = await self._pages.read_tracker_listing(
                stage, job_id, self._tracker_text
            )
        if not listing.listed:
            if moved:
                raise LinkedInOperationError(
                    f"Job {job_id} left the job tracker's {from_stage} tab, but "
                    f"a reload did not show it in the {stage} one, so whether "
                    "the change held could not be confirmed. Check the job "
                    "tracker before trying again."
                )
            raise _in_neither_tab(
                job_id,
                from_stage,
                stage,
                action.outcome,
                listing,
                argument="from_stage",
            )
        return {
            "url": tracker_stage_url(stage),
            "job_id": job_id,
            "stage": stage,
            "already_in_stage": not moved,
        }

    async def _choose_on_tracker_card(
        self,
        stage: JobsTrackerStage,
        job_id: str,
        item: str,
        into: JobsTrackerStage | None = None,
    ) -> TrackerCardAction:
        """Choose ``item`` for ``job_id`` on a tracker tab.

        Answers ``removed``, ``absent`` or ``beyond_first_page``, which only
        the caller can settle, and raises for everything else.
        """
        action = await self._pages.act_on_tracker_card(
            stage, job_id, item, self._tracker_text, into=into
        )
        outcome = action.outcome
        tab = f"the job tracker's {stage} tab"
        if outcome == "unloaded":
            raise LinkedInOperationError(
                f"{tab.capitalize()} showed no jobs and no count of zero, so it "
                "may not have finished loading. Nothing was changed."
            )
        if outcome == "no_menu":
            raise LinkedInOperationError(
                f"Job {job_id} is listed in {tab}, but its menu could not be "
                "found or did not open."
            )
        if outcome == "no_item":
            raise LinkedInOperationError(
                f"The menu of job {job_id} in {tab} has no {item!r} item."
            )
        if outcome == "no_stage":
            raise LinkedInOperationError(
                f"{item!r} was opened for job {job_id} in {tab}, but the {into} "
                "stage could not be chosen there. Nothing was changed."
            )
        if outcome == "not_removed":
            raise LinkedInOperationError(
                f"{item!r} was chosen for job {job_id}, but it stayed in {tab}."
            )
        return action

    async def _act_on_tracker_card(
        self, stage: JobsTrackerStage, job_id: str, item: str
    ) -> TrackerCardOutcome:
        """Choose ``item`` for ``job_id`` on a tracker tab, and prove it held.

        A card that left the list is not yet a change LinkedIn kept, so the tab
        is loaded again and must not list the job either.
        """
        action = await self._choose_on_tracker_card(stage, job_id, item)
        outcome = action.outcome
        tab = f"the job tracker's {stage} tab"
        if outcome == "removed":
            await asyncio.sleep(NAV_DELAY)
            # As far as the card was found and no further: a job the first
            # page held is proven gone by the first page, and walking the
            # whole tab to say so would cost a click a page on every action.
            listing = await self._pages.read_tracker_listing(
                stage, job_id, self._tracker_text, max_pages=action.pages_read
            )
            if listing.listed:
                raise LinkedInOperationError(
                    f"{item!r} was chosen for job {job_id} and it left {tab}, "
                    "but it was back after a reload."
                )
            if not listing.loaded:
                raise LinkedInOperationError(
                    f"{item!r} was chosen for job {job_id} and it left {tab}, "
                    "but the reload showed no jobs and no count of zero, so "
                    "whether the change held could not be confirmed."
                )
            if not listing.ended and listing.pages_read < action.pages_read:
                # The pager stopped before the page the job was on, so the
                # pages that could hold it again were never read.
                raise LinkedInOperationError(
                    f"{item!r} was chosen for job {job_id} and it left {tab}, "
                    f"but after a reload the tab's pager stopped at page "
                    f"{listing.pages_read}, before page {action.pages_read} "
                    "where the job was, so whether the change held could not "
                    "be confirmed."
                )
        return outcome


def _in_neither_tab(
    job_id: str,
    source: JobsTrackerStage,
    target: JobsTrackerStage,
    outcome: TrackerCardOutcome,
    listing: TrackerListing,
    *,
    argument: str,
) -> LinkedInOperationError | InvalidReferenceError:
    """The error for a job seen in neither the tab it leaves nor the one it enters.

    Only two tabs read whole make it the caller's to correct, by passing
    another tab as ``argument``.
    """
    unknown = f"so whether the job is already {target} could not be told."
    if not listing.loaded:
        # The archived tab shows no job count, so an empty read of it is never
        # proof: it may simply not have loaded.
        return LinkedInOperationError(
            f"Job {job_id} is not in the job tracker's {source} tab, and its "
            f"{target} tab showed no jobs, {unknown} Nothing was changed."
        )
    if outcome == "beyond_first_page":
        return _beyond_first_page(job_id, source)
    if not listing.ended:
        return LinkedInOperationError(
            f"Job {job_id} is not in the job tracker's {source} tab, and its "
            f"{target} tab could not be read past page {listing.pages_read}, "
            f"{unknown} Nothing was changed."
        )
    return InvalidReferenceError(
        f"Job {job_id} is in neither the job tracker's {source} tab nor its "
        f"{target} one. Pass the tab it is in as {argument}."
    )


def _beyond_first_page(job_id: str, stage: JobsTrackerStage) -> LinkedInOperationError:
    """The error for a job a tracker tab may hold past the page it shows."""
    return LinkedInOperationError(
        f"Job {job_id} was not on the pages read of the job tracker's {stage} "
        "tab, and its pager stopped before the tab ended. Act on it from "
        "LinkedIn."
    )
