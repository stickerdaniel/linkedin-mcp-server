"""Canonical semantic policy-trace scenarios."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from difflib import unified_diff
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import asyncio
import inspect
import json

from patchright.async_api import Page
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.callbacks import ProgressCallback
from linkedin_mcp_server.linkedin import capture as capture_module
from linkedin_mcp_server.linkedin import company as company_module
from linkedin_mcp_server.linkedin import feed as feed_module
from linkedin_mcp_server.linkedin import job_pages as job_pages_module
from linkedin_mcp_server.linkedin import jobs as jobs_module
from linkedin_mcp_server.linkedin import navigation as navigation_module
from linkedin_mcp_server.linkedin import person as person_module
from linkedin_mcp_server.linkedin import post_management as post_management_module
from linkedin_mcp_server.linkedin import session as session_module
from linkedin_mcp_server.linkedin import LinkedInExtractor
from linkedin_mcp_server.linkedin.fields import COMPANY_SECTIONS, PERSON_SECTIONS
from linkedin_mcp_server.server import create_mcp_server

from .support.policy_trace import (
    FakeClock,
    ScriptedPage,
    ScriptedResponse,
    TraceRecorder,
    bind_effective,
)


ROOT = Path(__file__).parents[2]
TRACE_ROOT = ROOT / "tests" / "fixtures" / "policy-traces" / "v1"
_TOOL_SCHEMAS: dict[str, dict[str, Any]] | None = None

_COMMON_ALLOWED = {
    "boundary.auth",
    "boundary.auth_quick",
    "boundary.drain",
    "boundary.modal",
    "boundary.rate_limit",
    "boundary.scroll_body",
    "boundary.scroll_sidebar",
    "boundary.stabilize",
    "boundary.trace",
    "callback.complete",
    "callback.progress",
    "callback.start",
    "evaluate",
    "evaluate_handle",
    "handle.as_element",
    "handle.dispose",
    "handle.evaluate",
    "handle.json_value",
    "keyboard.press",
    "keyboard.type",
    "listener.add",
    "listener.emit",
    "listener.remove",
    "locator.click",
    "locator.count",
    "locator.create",
    "locator.derive",
    "locator.is_visible",
    "locator.get_attribute",
    "locator.scroll_into_view",
    "locator.wait_for",
    "mouse.move",
    "mouse.wheel",
    "navigate",
    "sleep",
    "wait_for_function",
    "wait_for_load_state",
    "wait_for_selector",
}


class TraceCallbacks(ProgressCallback):
    """Record progress callbacks without a mock object."""

    def __init__(self, recorder: TraceRecorder):
        self.recorder = recorder

    async def on_start(self, subject: str, url: str) -> None:
        self.recorder.record("callback.start", operation=subject, url=url)

    async def on_progress(self, message: str, percent: int) -> None:
        self.recorder.record("callback.progress", message=message, percent=percent)

    async def on_complete(self, subject: str, result: Any) -> None:
        self.recorder.record(
            "callback.complete", operation=subject, result_url=result["url"]
        )


@contextmanager
def _diagnostics_bindings(diagnostics: Any) -> Generator[None]:
    """Bind the issue-report boundary in each exercised linkedin module.

    A separate context manager rather than more items in `boundaries`, which
    sat on exactly 20 and is the whole of CPython's static block budget inside
    an async generator: the twenty-first raised `SyntaxError: too many
    statically nested blocks` at import, before any test ran. Each module
    holds its own name for the function, so patching fewer than all of them
    lets the real one write an issue report for a scripted page.
    """

    with (
        patch.object(capture_module, "build_issue_diagnostics", diagnostics),
        patch.object(feed_module, "build_issue_diagnostics", diagnostics),
        patch.object(person_module, "build_issue_diagnostics", diagnostics),
        patch.object(company_module, "build_issue_diagnostics", diagnostics),
        patch.object(job_pages_module, "build_issue_diagnostics", diagnostics),
        patch.object(jobs_module, "build_issue_diagnostics", diagnostics),
    ):
        yield


@asynccontextmanager
async def boundaries(
    recorder: TraceRecorder,
    clock: FakeClock,
    *,
    auth_result: str | None = None,
) -> AsyncGenerator[None]:
    real_scroll_body = session_module.scroll_to_bottom
    real_scroll_sidebar = session_module.scroll_job_sidebar
    real_drain = feed_module.FeedReader._drain_listener_tasks

    async def trace(_page: Any, label: str, *, extra: Any = None) -> None:
        recorder.record("boundary.trace", label=label, extra=extra)

    async def auth_quick(_page: Any) -> None:
        recorder.record("boundary.auth_quick", result=None)
        return None

    async def auth(_page: Any) -> str | None:
        recorder.record("boundary.auth", result=auth_result)
        return auth_result

    async def remember(_page: Any) -> bool:
        return False

    async def stabilize(description: str, _logger: Any) -> None:
        recorder.record(
            "boundary.stabilize",
            description=description,
            result=None,
        )

    async def rate_limit(_page: Any) -> None:
        recorder.record("boundary.rate_limit")

    async def modal(_page: Any) -> bool:
        recorder.record("boundary.modal", dismissed=False)
        return False

    async def scroll_body(*args: Any, **kwargs: Any) -> None:
        values = bind_effective(real_scroll_body, *args, **kwargs)
        values.pop("page")
        actual_scrolls = min(2, values["max_scrolls"])
        recorder.record("boundary.scroll_body", **values, actual_scrolls=actual_scrolls)
        clock.advance(values["pause_time"] * actual_scrolls)

    async def scroll_sidebar(*args: Any, **kwargs: Any) -> bool:
        values = bind_effective(real_scroll_sidebar, *args, **kwargs)
        values.pop("page")
        recorder.record(
            "boundary.scroll_sidebar", **values, actual_scrolls=2, moved=False
        )
        clock.advance(0.4)
        return False

    async def drain(tasks: list[Any]) -> None:
        # The real drain is what runs; the event only marks where it happens,
        # so swapping it with listener removal shows up as a reordered trace.
        recorder.record("boundary.drain", pending=len(tasks))
        await real_drain(tasks)

    def diagnostics(error: Exception, **values: Any) -> dict[str, Any]:
        return {
            "error_type": type(error).__name__,
            "error_message": str(error),
            "context": values.get("context"),
        }

    with (
        patch.object(navigation_module, "record_page_trace", trace),
        patch.object(navigation_module, "detect_auth_barrier_quick", auth_quick),
        patch.object(navigation_module, "detect_auth_barrier", auth),
        patch.object(navigation_module, "resolve_remember_me_prompt", remember),
        patch.object(navigation_module, "stabilize_navigation", stabilize),
        # Every binding of each shared boundary, because the workflows that
        # reach it are split across the modules mid-relocation: generic
        # capture, the feed, conversation reader and message sender go through
        # `PageSession`, while the job pages import the helper into
        # `job_pages`. Patching one side only lets the real helper loose on a
        # scripted page. The scrolls have no facade binding left at all — the job
        # reader held the last one — and neither has the modal close, whose
        # last facade caller left with the conversation reader.
        patch.object(session_module, "detect_rate_limit", rate_limit),
        patch.object(job_pages_module, "detect_rate_limit", rate_limit),
        patch.object(session_module, "handle_modal_close", modal),
        patch.object(job_pages_module, "handle_modal_close", modal),
        patch.object(session_module, "scroll_to_bottom", scroll_body),
        patch.object(job_pages_module, "scroll_to_bottom", scroll_body),
        patch.object(session_module, "scroll_job_sidebar", scroll_sidebar),
        patch.object(job_pages_module, "scroll_job_sidebar", scroll_sidebar),
        _diagnostics_bindings(diagnostics),
        # `staticmethod`, or the class attribute would bind `self` in front of
        # the pending list and the replacement would never match the call.
        patch.object(
            feed_module.FeedReader,
            "_drain_listener_tasks",
            staticmethod(drain),
        ),
        patch.object(session_module.asyncio, "sleep", clock.sleep),
        patch.object(session_module.time, "monotonic", clock.monotonic),
    ):
        yield


def _page(recorder: TraceRecorder, *, url: str = "about:blank") -> ScriptedPage:
    return ScriptedPage(recorder, url=url).script("evaluate:root_content")


def _extractor(page: ScriptedPage) -> LinkedInExtractor:
    return LinkedInExtractor(cast(Page, page))


def _complete_mapping_result(result: dict[str, Any], **derived: Any) -> dict[str, Any]:
    overlap = result.keys() & derived.keys()
    if overlap:
        raise AssertionError(
            f"derived result fields overlap raw result: {sorted(overlap)}"
        )
    return {**result, **derived}


def _root(text: str, references: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "source": "root",
        "text": text,
        "references": references or [],
    }


def _script_absent_show_more(page: ScriptedPage) -> None:
    """Script a company /people/ "Show more results" pager the list does not show.

    The pager is looked for in the click loop and again after the final scroll.
    """
    page.declare_locator("main button", "show_more")
    page.declare_derived(
        "show_more",
        "filter:^Show more results\\b/re.IGNORECASE|re.UNICODE",
        "show_more.filtered",
    )
    page.script("show_more.filtered.count", 0, 0)


async def _generic_capture_scenario(
    name: str,
    url: str,
    *,
    max_scrolls: int | None = None,
    show_more_pager: bool = False,
) -> dict[str, Any]:
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script("evaluate:root_content", _root("Policy content"))
    if show_more_pager:
        _script_absent_show_more(page)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("extract_page", "section"):
            result = await extractor.extract_page(
                url, "section", max_scrolls=max_scrolls
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "extract_page",
            "arguments": {
                "url": url,
                "section_name": "section",
                "max_scrolls": max_scrolls,
            },
        },
        {"text": result.text, "references": result.references},
    )


async def _person_sections_scenario() -> dict[str, Any]:
    name = "read_person__all_sections"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    # 13 valid company anchors against the documented cap of 12 for a section,
    # so dropping the cap shows up as a fourteenth reference in the trace.
    overflowing = [
        {
            "href": f"https://www.linkedin.com/company/policy-employer-{index}/",
            "text": f"Employer {index}",
        }
        for index in range(13)
    ]
    roots = [
        _root(
            f"{section} content",
            overflowing if section == "experience" else None,
        )
        for section in PERSON_SECTIONS
    ]
    page.script("evaluate:root_content", *roots)
    # skills wheel-loads (issue #590): a list that never grows stops after 3 tries
    page.script("evaluate:wheel_load_text_length", 100, 100, 100, 100)
    # the main page settles: no lazy component fetch here, so it waits for the
    # first one until 4 s, then needs one quiet second (1 read + 9 polls)
    page.script("evaluate:settle_text_length", *([1500] * 10))
    _script_profile_target(page)
    page.declare_locator("main button", "show_more")
    page.declare_derived(
        "show_more",
        "filter:^Show (more|all)\\b/re.IGNORECASE|re.UNICODE",
        "show_more.filtered",
    )
    page.script("show_more.filtered.count", *([0] * 9))
    extractor = _extractor(page)
    callbacks = TraceCallbacks(recorder)
    async with boundaries(recorder, clock):
        with recorder.context("read_person"):
            result = await extractor.read_person(
                "ada-lovelace", set(PERSON_SECTIONS), callbacks=callbacks
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "read_person",
            "arguments": {
                "username": "ada-lovelace",
                "requested": list(PERSON_SECTIONS),
            },
        },
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


async def _company_sections_scenario() -> dict[str, Any]:
    name = "read_company__all_sections"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script(
        "evaluate:root_content",
        *[_root(f"{section} content") for section in COMPANY_SECTIONS],
    )
    extractor = _extractor(page)
    callbacks = TraceCallbacks(recorder)
    async with boundaries(recorder, clock):
        with recorder.context("read_company"):
            result = await extractor.read_company(
                "analytical-engine", set(COMPANY_SECTIONS), callbacks=callbacks
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "read_company",
            "arguments": {
                "company_name": "analytical-engine",
                "requested": list(COMPANY_SECTIONS),
            },
        },
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


async def _job_search_scenario(route: str = "/jobs/search/") -> dict[str, Any]:
    is_alias = "search-results" in route
    name = "search_jobs__route_alias" if is_alias else "search_jobs__baseline"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.append(f"https://www.linkedin.com{route}?keywords=python")
    ids = ["101", "102"] if is_alias else [str(101 + index) for index in range(16)]
    references = [
        {
            "href": "https://www.linkedin.com/jobs/view/101/",
            "text": "Senior policy engineer",
            "heading": "",
        },
        *[
            {
                "href": f"https://www.linkedin.com/company/company-{index}/",
                "text": f"Company {index}",
                "heading": "",
            }
            for index in range(20)
        ],
    ]
    page.script("evaluate:root_content", _root("Python jobs\n500+ results", references))
    page.script("evaluate:job_total_pages", None)
    page.script("evaluate:job_ids", {"ids": ids, "scoped": True})
    page.script("evaluate:job_promoted_ids", ["102"])
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("search_jobs", "search_results"):
            result = await extractor.search_jobs("python", max_pages=1)
    page.assert_clean()
    return recorder.trace(
        {"method": "search_jobs", "arguments": {"keywords": "python", "max_pages": 1}},
        result,
    )


async def _job_search_dismiss_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("search_jobs__dismiss_in_place", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.append("https://www.linkedin.com/jobs/search/?keywords=python")
    page.script("evaluate:root_content", _root("Python jobs\n3 results", []))
    page.script("evaluate:job_total_pages", None)
    page.script("evaluate:job_ids", {"ids": ["101", "102", "103"], "scoped": True})
    page.script("evaluate:job_promoted_ids", [])
    page.declare_locator("button[data-mcp-dismiss]", "search_card_dismiss")
    page.script(
        "evaluate:job_search_card",
        {"cards": 3, "matches": 1, "dismiss": 1, "undo": 0},
        {"cards": 3, "matches": 1, "dismiss": 0, "undo": 1},
        {"cards": 3, "matches": 1, "dismiss": 0, "undo": 1},
    )
    page.script("search_card_dismiss.click", None)
    extractor = _extractor(page)
    dismiss_ids = ["102", "103", "999"]
    arguments = {"keywords": "python", "max_pages": 1, "dismiss_ids": dismiss_ids}
    async with boundaries(recorder, clock):
        with recorder.context("search_jobs", "search_results"):
            result = await extractor.search_jobs(
                "python", max_pages=1, dismiss_ids=dismiss_ids
            )
    page.assert_clean()
    return recorder.trace({"method": "search_jobs", "arguments": arguments}, result)


async def _dismiss_job_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("dismiss_job__dismissed", _COMMON_ALLOWED | {"title"})
    clock = FakeClock(recorder)
    page = _page(recorder)
    posting = "https://www.linkedin.com/jobs/view/123/"
    search = (
        "https://www.linkedin.com/jobs/search/"
        "?keywords=Applied+AI+Engineer+Acme&geoId=92000000"
    )
    page.goto_landings.extend([posting, search, search])
    page.script("title", "LinkedIn", "(3) Applied AI Engineer | Acme | LinkedIn")
    page.declare_locator("button[data-mcp-dismiss]", "search_card_dismiss")
    page.script(
        "evaluate:job_search_card",
        {"cards": 25, "matches": 1, "dismiss": 1, "undo": 0},
        {"cards": 25, "matches": 1, "dismiss": 0, "undo": 1},
        # The reload lists the other jobs, and only that makes the job's
        # absence a confirmation.
        {"cards": 24, "matches": 0, "dismiss": 0, "undo": 0},
        {"cards": 24, "matches": 0, "dismiss": 0, "undo": 0},
    )
    page.script("search_card_dismiss.click", None)
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("dismiss_job"):
            result = await extractor.dismiss_job(**arguments)
    page.assert_clean()
    return recorder.trace({"method": "dismiss_job", "arguments": arguments}, result)


def _save_control(*, save: int = 0, saved: int = 0) -> dict[str, Any]:
    return {
        "lang": "en",
        "readable": True,
        "bounded": True,
        "save": save,
        "saved": saved,
        "applied": False,
        "closed": False,
    }


async def _save_job_scenario(*, already_saved: bool) -> dict[str, Any]:
    outcome = "already_saved" if already_saved else "saved"
    recorder = TraceRecorder(f"save_job__{outcome}", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    posting = "https://www.linkedin.com/jobs/view/123/"
    if already_saved:
        page.goto_landings.append(posting)
        page.script("evaluate:job_save_control", _save_control(saved=1))
    else:
        page.goto_landings.extend([posting, posting])
        page.declare_locator("main button[data-mcp-save]", "save_control")
        page.script(
            "evaluate:job_save_control",
            _save_control(save=1),
            _save_control(saved=1),
            # The reload has to show Saved too, and only that confirms it.
            _save_control(saved=1),
        )
        page.script("save_control.click", None)
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("save_job"):
            result = await extractor.save_job(**arguments)
    page.assert_clean()
    return recorder.trace({"method": "save_job", "arguments": arguments}, result)


async def _job_search_upgrade_scenario() -> dict[str, Any]:
    recorder = TraceRecorder(
        "search_jobs__stopping_page_metadata_upgrade", _COMMON_ALLOWED
    )
    clock = FakeClock(recorder)
    page = _page(recorder)
    first = [
        {
            "href": "https://www.linkedin.com/jobs/view/101/",
            "text": "Job",
            "heading": "",
        }
    ]
    second = [
        {
            "href": "https://www.linkedin.com/jobs/view/101/",
            "text": "Senior policy engineer with richer stopping-page metadata",
            "heading": "",
        }
    ]
    page.script(
        "evaluate:root_content",
        _root("First page", first),
        _root("Stopping page", second),
    )
    page.script("evaluate:job_total_pages", None)
    page.script(
        "evaluate:job_ids",
        {"ids": ["101"], "scoped": True},
        {"ids": ["101"], "scoped": True},
    )
    # Read for the first page only: the stopping page has no new ids to flag.
    page.script("evaluate:job_promoted_ids", [])
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("search_jobs", "search_results"):
            result = await extractor.search_jobs("python", max_pages=2)
    page.assert_clean()
    return recorder.trace(
        {"method": "search_jobs", "arguments": {"keywords": "python", "max_pages": 2}},
        result,
    )


async def _saved_jobs_scenario() -> dict[str, Any]:
    name = "get_saved_jobs__redirect_caps_and_upgrade"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.append("https://www.linkedin.com/jobs-tracker/")
    first_references = [
        *[
            {
                "href": f"https://www.linkedin.com/jobs/view/{100 + index}/",
                "text": f"Job {100 + index}",
                "heading": "",
            }
            for index in range(12)
        ],
        {
            "href": "https://www.linkedin.com/company/cap-boundary/",
            "text": "Cap boundary company",
            "heading": "",
        },
        *[
            {
                "href": f"https://www.linkedin.com/jobs/view/{113 + index}/",
                "text": f"Job {113 + index}",
                "heading": "",
            }
            for index in range(7)
        ],
    ]
    second_references = [
        {
            "href": "https://www.linkedin.com/jobs/view/100/",
            "text": "Senior policy engineer with richer duplicate metadata",
            "heading": "",
        },
        *[
            {
                "href": f"https://www.linkedin.com/jobs/view/{112 + index}/",
                "text": f"Job {112 + index}",
                "heading": "",
            }
            for index in range(19)
        ],
    ]
    page.script(
        "evaluate:root_content",
        _root("Saved jobs page one", first_references),
        _root("Saved jobs page two", second_references),
    )
    page.script("evaluate:saved_job_total_pages", 2)
    page.declare_locator("main [data-mcp-tracker-pager]", "tracker_pager")
    page.script("evaluate:job_tracker_pager", {"pages": [1, 2], "marked": True})
    page.script("tracker_pager.click", None)
    first_ids = {"ids": [str(100 + index) for index in range(10)], "scoped": False}
    second_ids = {"ids": [str(110 + index) for index in range(10)], "scoped": False}
    page.script(
        "evaluate:job_ids",
        first_ids,
        # The pager reads the list before its click and again after it: the
        # page it served is the one the ids changed on.
        first_ids,
        second_ids,
        second_ids,
    )
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("get_saved_jobs", "saved_jobs"):
            result = await extractor.get_saved_jobs(max_pages=2)
    page.assert_clean()
    references = result.get("references", {}).get("saved_jobs", [])
    return recorder.trace(
        {"method": "get_saved_jobs", "arguments": {"max_pages": 2}},
        _complete_mapping_result(result, reference_count=len(references)),
    )


async def _unsave_job_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("unsave_job__removed", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.extend(
        [
            "https://www.linkedin.com/jobs-tracker/?stage=saved",
            "https://www.linkedin.com/jobs-tracker/?stage=saved",
        ]
    )
    page.declare_locator("main button[data-mcp-tracker-menu]", "tracker_card_menu")
    page.declare_locator("[data-mcp-tracker-item]", "tracker_menu_item")
    page.script(
        "evaluate:job_tracker_card",
        {"cards": 3, "listed": True, "menus": 1, "lang": "en"},
        {"cards": 2, "listed": False, "menus": 0, "lang": "en"},
        {"cards": 2, "listed": False, "menus": 0, "lang": "en"},
    )
    page.script("evaluate:job_tracker_menu_item", {"menus": 1, "items": 1})
    page.script("tracker_card_menu.click", None)
    page.script("tracker_menu_item.click", None)
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("unsave_job"):
            result = await extractor.unsave_job(**arguments)
    page.assert_clean()
    return recorder.trace({"method": "unsave_job", "arguments": arguments}, result)


async def _archive_job_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("archive_job__already_archived", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.extend(
        [
            "https://www.linkedin.com/jobs-tracker/?stage=applied",
            "https://www.linkedin.com/jobs-tracker/?stage=archived",
        ]
    )
    page.script(
        "evaluate:job_tracker_card",
        {"cards": 4, "listed": False, "menus": 0, "lang": "en"},
        {"cards": 1, "listed": True, "menus": 1, "lang": "en"},
    )
    # A short applied tab with no pager under it: the walk ends there, and
    # the job is looked for in the archived tab instead.
    page.script("evaluate:job_tracker_pager", {"pages": [], "marked": False})
    extractor = _extractor(page)
    arguments = {"job_id": "123", "stage": "applied"}
    async with boundaries(recorder, clock):
        with recorder.context("archive_job"):
            result = await extractor.archive_job(**arguments)
    page.assert_clean()
    return recorder.trace({"method": "archive_job", "arguments": arguments}, result)


async def _feed_stale_scenario() -> dict[str, Any]:
    name = "extract_feed__stale_stop"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
    page.script("evaluate:feed_post_boundaries", {"posts": []})
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("extract_feed", "feed"):
            result = await extractor.extract_feed(num_posts=10)
    page.assert_clean()
    return recorder.trace(
        {"method": "extract_feed", "arguments": {"num_posts": 10}},
        {"references": result.references, "text": result.text},
    )


async def _feed_response_scenario(*, body_failure: bool) -> dict[str, Any]:
    suffix = "body_failure" if body_failure else "body_success"
    recorder = TraceRecorder(
        f"extract_feed__{suffix}",
        _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
    )
    clock = FakeClock(recorder)
    page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
    body: bytes | BaseException
    if body_failure:
        body = RuntimeError("response body unavailable")
    else:
        body = (
            b'{"postSlugUrl":"https://www.linkedin.com/posts/'
            b'policy-ugcPost-123-example"}'
        )
    response = ScriptedResponse(
        recorder,
        "https://www.linkedin.com/feed/",
        body,
    )
    page.script("mouse.wheel", lambda: page.emit("response", response))
    page.script("evaluate:feed_post_boundaries", {"posts": []})
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("extract_feed", "feed"):
            result = await extractor.extract_feed(num_posts=1)
    page.assert_clean()
    return recorder.trace(
        {"method": "extract_feed", "arguments": {"num_posts": 1}},
        {"references": result.references, "text": result.text},
    )


_MESSAGE_PROFILE_URL = "https://www.linkedin.com/in/ada-lovelace/"
_MESSAGE_COMPOSE_URL = (
    "https://www.linkedin.com/messaging/compose/"
    "?recipient=ACoAA-policy&profileUrn=urn%3Ali%3Afsd_profile%3AACoAA-policy"
)
_MESSAGE_ROUTE = "https://www.linkedin.com/messaging/thread/2-policy-thread==/"
_MESSAGE_TARGET = {
    "profilePath": "/in/ada-lovelace/",
    "profileUrn": "ACoAA-policy",
}
_VALID_COMPOSER = {
    "status": "valid",
    "active": False,
    "empty": True,
    "submitCount": 1,
    "submitUsable": True,
}


def _profile_target(
    status: str = "resolved", *, profile_urn: str = "ACoAA-policy"
) -> dict[str, Any]:
    if status == "resolved":
        compose_url = (
            _MESSAGE_COMPOSE_URL
            if profile_urn == "ACoAA-policy"
            else "https://www.linkedin.com/messaging/compose/?recipient=" + profile_urn
        )
        return {
            "status": "resolved",
            "pageUrl": _MESSAGE_PROFILE_URL,
            "displayName": "Ada Lovelace",
            "composeHrefs": [compose_url],
        }
    if status == "unavailable":
        return {"status": "unavailable", "pageUrl": _MESSAGE_PROFILE_URL}
    return {"status": "unresolved"}


def _script_profile_target(
    page: ScriptedPage,
    status: str = "resolved",
    *,
    profile_urn: str = "ACoAA-policy",
) -> None:
    page.script(
        "wait_for_function:profile_message_target_ready",
        None
        if status == "resolved"
        else PlaywrightTimeoutError("profile Message action did not resolve"),
    )
    page.script(
        "evaluate:profile_message_target",
        _profile_target(status, profile_urn=profile_urn),
    )


def _script_message_surface(
    page: ScriptedPage,
    *,
    states: tuple[dict[str, Any], ...],
    route: str = _MESSAGE_ROUTE,
) -> None:
    page.goto_landings.append(_MESSAGE_PROFILE_URL)
    page.goto_landings.append(route)
    _script_profile_target(page)
    page.script("wait_for_function:message_composer_ready", None)
    page.script("evaluate:message_composer_state", *states)


def _script_message_owner(page: ScriptedPage, *, write: str = "written") -> None:
    page.script("evaluate_handle:message_composer_owner", True)
    page.script("handle-1.evaluate:message_composer_write", write)
    page.script("handle-1.evaluate:message_composer_dispose", None)


def _script_confirmation_cleanup(page: ScriptedPage) -> None:
    page.script("evaluate:message_confirmation_dispose", None)


def _script_owned_text_cleanup(page: ScriptedPage, *, removed: bool) -> None:
    page.script("handle-1.evaluate:message_composer_cleanup", removed)


async def _message_target_scenario(status: str) -> dict[str, Any]:
    recorder = TraceRecorder(f"send_message__target_{status}", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.append(_MESSAGE_PROFILE_URL)
    _script_profile_target(page, status)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("send_message", "message"):
            result = await extractor.send_message(
                "ada-lovelace",
                "New text",
                confirm_send=True,
                profile_urn="ACoAA-policy",
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "send_message",
            "arguments": {"target_resolution": status, "confirm_send": True},
        },
        result,
    )


async def _messaging_dry_run_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("send_message__dry_run", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    _script_message_surface(page, states=(_VALID_COMPOSER,))
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("send_message", "message"):
            result = await extractor.send_message(
                "ada-lovelace",
                "New text",
                confirm_send=False,
                profile_urn="ACoAA-policy",
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "send_message",
            "arguments": {
                "linkedin_username": "ada-lovelace",
                "message": "New text",
                "confirm_send": False,
                "profile_urn": "ACoAA-policy",
            },
        },
        result,
    )


async def _occupied_message_scenario(*, restored_during_write: bool) -> dict[str, Any]:
    suffix = "restored_during_write" if restored_during_write else "existing_draft"
    recorder = TraceRecorder(f"send_message__{suffix}", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    second_state = (
        _VALID_COMPOSER
        if restored_during_write
        else {**_VALID_COMPOSER, "empty": False}
    )
    _script_message_surface(page, states=(_VALID_COMPOSER, second_state))
    if restored_during_write:
        _script_message_owner(page, write="occupied")
        _script_owned_text_cleanup(page, removed=False)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("send_message", "message"):
            result = await extractor.send_message(
                "ada-lovelace", "New text", confirm_send=True
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "send_message",
            "arguments": {
                "confirm_send": True,
                "composer_occupied": suffix,
            },
        },
        result,
    )


async def _messaging_submission_scenario(
    outcome: str, message: str = "New text"
) -> dict[str, Any]:
    recorder = TraceRecorder(f"send_message__{outcome}", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    _script_message_surface(page, states=(_VALID_COMPOSER, _VALID_COMPOSER))
    _script_message_owner(page)

    if outcome == "pre_submit_cleanup":
        page.script("handle-1.evaluate:message_submit_ready", "invalid")
        _script_owned_text_cleanup(page, removed=True)
    else:
        ready_states = ("disabled", "ready") if outcome == "sent" else ("ready",)
        page.script("handle-1.evaluate:message_submit_ready", *ready_states)
        page.script("evaluate:message_confirmation_prepare", "confirmation-1")
        if outcome == "submission_rejected":
            page.script("handle-1.evaluate:message_submit", "invalid")
            _script_confirmation_cleanup(page)
            _script_owned_text_cleanup(page, removed=True)
        elif outcome == "submission_interrupted":
            page.script(
                "handle-1.evaluate:message_submit",
                RuntimeError("submission round trip interrupted"),
            )
            _script_confirmation_cleanup(page)
        else:
            page.script("handle-1.evaluate:message_submit", "clicked")
            page.script(
                "wait_for_function:message_confirmation_ready",
                {"path": "/messaging/thread/2-policy-thread==/"}
                if outcome == "sent"
                else PlaywrightTimeoutError("same-node transition not observed"),
            )
            _script_confirmation_cleanup(page)

    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("send_message", "message"):
            result = await extractor.send_message(
                "ada-lovelace", message, confirm_send=True
            )
    page.assert_clean()
    arguments: dict[str, Any] = {"confirm_send": True, "submission_outcome": outcome}
    if message != "New text":
        arguments["message"] = message
    return recorder.trace({"method": "send_message", "arguments": arguments}, result)


async def _messaging_cancellation_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("send_message__confirmation_cancelled", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    _script_message_surface(page, states=(_VALID_COMPOSER, _VALID_COMPOSER))
    _script_message_owner(page)
    page.script("handle-1.evaluate:message_submit_ready", "ready")
    page.script("evaluate:message_confirmation_prepare", "confirmation-1")
    page.script("handle-1.evaluate:message_submit", "clicked")
    page.script(
        "wait_for_function:message_confirmation_ready", asyncio.CancelledError()
    )
    _script_confirmation_cleanup(page)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("send_message", "message"):
            try:
                await extractor.send_message(
                    "ada-lovelace", "New text", confirm_send=True
                )
            except asyncio.CancelledError:
                result = {"raised": "CancelledError"}
            else:
                raise AssertionError("message confirmation cancellation was swallowed")
    page.assert_clean()
    return recorder.trace(
        {
            "method": "send_message",
            "arguments": {"confirm_send": True, "cancelled_during": "confirmation"},
        },
        result,
    )


async def _invalid_message_scenario(message: str, label: str) -> dict[str, Any]:
    recorder = TraceRecorder(f"send_message__invalid_{label}", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("send_message", "message"):
            result = await extractor.send_message(
                "ada-lovelace",
                message,
                confirm_send=True,
                profile_urn="ACoAA-policy",
            )
    page.assert_clean()
    return recorder.trace(
        {
            "method": "send_message",
            "arguments": {
                "linkedin_username": "ada-lovelace",
                "message_case": label,
                "confirm_send": True,
            },
        },
        result,
    )


_REPLY_THREAD_ROUTE = "https://www.linkedin.com/messaging/thread/2-policy-thread==/"


async def _reply_scenario(outcome: str) -> dict[str, Any]:
    recorder = TraceRecorder(f"reply_to_conversation__{outcome}", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    if outcome == "other_thread":
        page.goto_landings.append(
            "https://www.linkedin.com/messaging/thread/2-other-thread/"
        )
    else:
        page.goto_landings.append(_REPLY_THREAD_ROUTE)
        page.script("wait_for_function:message_composer_ready", None)
        states = (_VALID_COMPOSER,) * (1 if outcome == "dry_run" else 2)
        page.script("evaluate:message_composer_state", *states)
        page.script("evaluate:thread_participant", "Ada Lovelace")
    if outcome == "sent":
        _script_message_owner(page)
        page.script("handle-1.evaluate:message_submit_ready", "ready")
        page.script("evaluate:message_confirmation_prepare", "confirmation-1")
        page.script("handle-1.evaluate:message_submit", "clicked")
        page.script(
            "wait_for_function:message_confirmation_ready",
            {"path": "/messaging/thread/2-policy-thread==/"},
        )
        _script_confirmation_cleanup(page)
    extractor = _extractor(page)
    arguments = {
        "thread_id": "2-policy-thread==",
        "message": "New text",
        "confirm_send": outcome == "sent",
    }
    async with boundaries(recorder, clock):
        with recorder.context("reply_to_conversation", "message"):
            result = await extractor.reply_to_conversation(
                arguments["thread_id"],
                arguments["message"],
                confirm_send=arguments["confirm_send"],
            )
    page.assert_clean()
    return recorder.trace(
        {"method": "reply_to_conversation", "arguments": arguments}, result
    )


async def _single_capture_facade_scenario(method: str) -> dict[str, Any]:
    name = f"{method}__baseline"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    # A posting is only whole with its description heading; the other
    # facades accept any text.
    text = "About the job\nResult content" if method == "read_job" else "Result content"
    page = _page(recorder).script("evaluate:root_content", _root(text))
    if method == "get_company_employees":
        _script_absent_show_more(page)
    extractor = _extractor(page)
    arguments: dict[str, Any]
    async with boundaries(recorder, clock):
        with recorder.context(method):
            if method == "get_company_employees":
                arguments = {"company_name": "analytical-engine", "keywords": "math"}
                result = await extractor.get_company_employees(**arguments)
            elif method == "read_job":
                arguments = {"job_id": "123"}
                result = await extractor.read_job(**arguments)
            elif method == "search_people":
                arguments = {"keywords": "analyst", "network": ["F"]}
                result = await extractor.search_people(**arguments)
            elif method == "search_companies":
                arguments = {"keywords": "engine"}
                result = await extractor.search_companies(**arguments)
            elif method == "search_posts":
                arguments = {"keywords": "mathematics", "max_pages": 2}
                result = await extractor.search_posts(**arguments)
            elif method == "get_post":
                arguments = {
                    "post_url": "urn:li:activity:1234567890123",
                    "max_scrolls": 4,
                }
                result = await extractor.get_post(**arguments)
            elif method == "get_post_analytics":
                arguments = {"post_url": "urn:li:activity:1234567890123"}
                result = await extractor.get_post_analytics(**arguments)
            else:
                raise AssertionError(method)
    page.assert_clean()
    return recorder.trace(
        {"method": method, "arguments": arguments},
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


async def _single_capture_error_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("read_job__capture_error", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script(
        "evaluate:root_content", RuntimeError("synthetic capture failure")
    )
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("read_job"):
            result = await extractor.read_job(**arguments)
    page.assert_clean()
    return recorder.trace(
        {"method": "read_job", "arguments": arguments},
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


async def _description_missing_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("read_job__description_missing", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    # The header and company details rendered, the description panel did not.
    page = _page(recorder).script("evaluate:root_content", _root("Result content"))
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("read_job"):
            result = await extractor.read_job(**arguments)
    page.assert_clean()
    return recorder.trace(
        {"method": "read_job", "arguments": arguments},
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


async def _job_apply_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("get_job_apply_url__easy_apply", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script(
        "evaluate:job_apply_signals",
        {"easy_apply": True, "external_link": None, "applied": False, "closed": False},
    )
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("get_job_apply_url"):
            result = await extractor.get_job_apply_url(**arguments)
    page.assert_clean()
    return recorder.trace(
        {"method": "get_job_apply_url", "arguments": arguments}, result
    )


async def _easy_apply_form_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("get_easy_apply_form__closed", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script(
        "evaluate:job_apply_signals",
        {"easy_apply": False, "external_link": None, "applied": False, "closed": True},
    )
    extractor = _extractor(page)
    arguments = {"job_id": "123"}
    async with boundaries(recorder, clock):
        with recorder.context("get_easy_apply_form"):
            result = await extractor.get_easy_apply_form(**arguments)
    page.assert_clean()
    return recorder.trace(
        {"method": "get_easy_apply_form", "arguments": arguments}, result
    )


async def _submit_easy_apply_scenario() -> dict[str, Any]:
    recorder = TraceRecorder("submit_easy_apply__closed", _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script(
        "evaluate:job_apply_signals",
        {"easy_apply": False, "external_link": None, "applied": False, "closed": True},
    )
    extractor = _extractor(page)
    arguments: dict[str, Any] = {
        "job_id": "123",
        "answers": {"First name": "Ada"},
    }
    async with boundaries(recorder, clock):
        with recorder.context("submit_easy_apply"):
            result = await extractor.submit_easy_apply(**arguments)
    page.assert_clean()
    return recorder.trace(
        {"method": "submit_easy_apply", "arguments": arguments}, result
    )


async def _get_my_profile_scenario() -> dict[str, Any]:
    name = "get_my_profile__baseline"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.append("https://www.linkedin.com/in/ada-lovelace/")
    page.script("evaluate:root_content", _root("Own profile"))
    # main page already loaded by the /in/me/ redirect: no tracker, the text
    # alone must hold still for 3 s (1 read + 6 polls)
    page.script("evaluate:settle_text_length", *([1500] * 7))
    _script_profile_target(page, profile_urn="ACoAA-self")
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("get_my_profile", "main_profile"):
            result = await extractor.get_my_profile()
    page.assert_clean()
    return recorder.trace(
        {"method": "get_my_profile", "arguments": {}},
        result,
    )


async def _my_posts_scenario() -> dict[str, Any]:
    recorder = TraceRecorder(
        "get_my_posts__baseline",
        _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
    )
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.goto_landings.append("https://www.linkedin.com/in/ada-lovelace/")
    page.script(
        "evaluate:root_content", _root("Own profile"), _root("Published post content")
    )
    page.script("evaluate:settle_text_length", *([1500] * 7))
    _script_profile_target(page, profile_urn="ACoAA-self")
    response = ScriptedResponse(
        recorder,
        "https://www.linkedin.com/in/ada-lovelace/recent-activity/posts/",
        b'{"entityUrn":"urn:li:activity:1234567890123"}',
        headers={"content-type": "application/json"},
    )
    page.script("goto", None, lambda: page.emit("response", response))
    extractor = _extractor(page)
    arguments = {"max_scrolls": 4}
    async with boundaries(recorder, clock):
        with recorder.context("get_my_posts"):
            result = await extractor.get_my_posts(**arguments)
    page.assert_clean()
    return recorder.trace({"method": "get_my_posts", "arguments": arguments}, result)


async def _scheduled_posts_scenario(*, operator_dialog: bool = False) -> dict[str, Any]:
    name = (
        "get_scheduled_posts__operator_dialog"
        if operator_dialog
        else "get_scheduled_posts__baseline"
    )
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder, url="https://www.linkedin.com/feed/")
    if operator_dialog:
        page.script(
            "evaluate:post_schedule_preflight",
            {"ok": False, "reason": "existing_dialog"},
        )
    else:
        page.script(
            "evaluate:post_schedule_preflight", {"ok": True}, {"ok": True}, {"ok": True}
        )
        page.declare_locator("html", "document_language")
        page.script("document_language.get_attribute", "en-US")
        page.declare_locator(
            'dialog[open]:visible, [role="dialog"]:visible', "schedule_dialog"
        )
        page.script("schedule_dialog.wait_for", None)
        loaded = {
            "ok": True,
            "ready": True,
            "empty": False,
            "entries": 1,
            "expected": 1,
            "at_end": True,
            "text": "Scheduled (1)\nPosting Monday at 9:15 AM\nSynthetic scheduled post.",
        }
        page.script(
            "evaluate:post_schedule_ui",
            {"ok": True},
            {"ok": True},
            {"ok": True},
            loaded,
            loaded,
            loaded,
        )
        page.script("evaluate:post_schedule_cleanup", True)
    extractor = _extractor(page)
    arguments = {"max_scrolls": 3}
    with patch.object(
        post_management_module.secrets,
        "token_urlsafe",
        return_value="synthetic-schedule-read",
    ):
        async with boundaries(recorder, clock):
            with recorder.context("get_scheduled_posts", "scheduled_posts"):
                try:
                    result = await extractor.get_scheduled_posts(**arguments)
                except ValueError as exc:
                    if not operator_dialog:
                        raise
                    result = {"raised": type(exc).__name__, "message": str(exc)}
    page.assert_clean()
    return recorder.trace(
        {"method": "get_scheduled_posts", "arguments": arguments}, result
    )


async def _connect_scenario() -> dict[str, Any]:
    name = "connect_with_person__self_profile"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.script("evaluate:root_content", _root("Own profile"))
    # the profile main page settles first (1 read + 9 polls, see person sections)
    page.script("evaluate:settle_text_length", *([1500] * 10))
    _script_profile_target(page, "unavailable")
    page.script(
        "evaluate:connection_action_signals",
        {
            "hasInvite": False,
            "hasComposeInActionRoot": False,
            "hasEditIntro": True,
            "hasLabeledActionButton": True,
            "hasLabeledActionAnchor": False,
            "hasIncomingActionRow": False,
        },
    )
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("connect_with_person", "main_profile"):
            result = await extractor.connect_with_person("ada-lovelace")
    page.assert_clean()
    return recorder.trace(
        {"method": "connect_with_person", "arguments": {"username": "ada-lovelace"}},
        result,
    )


async def _sidebar_scenario() -> dict[str, Any]:
    name = "get_sidebar_profiles__baseline"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder).script(
        "evaluate:sidebar_profiles", {"sections": {}, "showAllUrls": {}}
    )
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("get_sidebar_profiles", "sidebar"):
            result = await extractor.get_sidebar_profiles("ada-lovelace")
    page.assert_clean()
    return recorder.trace(
        {"method": "get_sidebar_profiles", "arguments": {"username": "ada-lovelace"}},
        result,
    )


# What the page reports for its zone: the zone message times are rendered in.
PAGE_TIME_ZONE = {"id": "Europe/Berlin", "offsetMinutes": 60}


async def _conversation_scenario(method: str) -> dict[str, Any]:
    name = f"{method}__baseline"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    if method != "search_conversations":
        scrolls = 3 if method == "get_conversation" else 1
        page.script("evaluate:scroll_main_region", *([True] * scrolls))
    page.script("evaluate:root_content", _root("Conversation content"))
    if method != "get_conversation":
        page.script(
            "wait_for_selector:conversation_rows",
            PlaywrightTimeoutError("no scripted rows"),
        )
    page.script("evaluate:page_time_zone", PAGE_TIME_ZONE)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context(method, "conversation"):
            if method == "get_inbox":
                arguments = {"limit": 10}
                result = await extractor.get_inbox(limit=10)
            elif method == "get_conversation":
                arguments = {"thread_id": "2-abc"}
                result = await extractor.get_conversation(thread_id="2-abc")
            elif method == "search_conversations":
                arguments = {"keywords": "engine", "limit": 10}
                result = await extractor.search_conversations("engine", limit=10)
            else:
                raise AssertionError(method)
    page.assert_clean()
    return recorder.trace(
        {"method": method, "arguments": arguments},
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


THREAD_OPTIONS = {
    "triggers": 1,
    "name": "Open the options list in your conversation with Ada Lovelace",
}


CONVERSATIONS_RESPONSE_URL = (
    "https://www.linkedin.com/voyager/api/voyagerMessagingGraphQL/graphql"
    "?queryId=messengerConversations.policy&variables=(conversationIds:List(2-abc))"
)


def _conversation_payload(*categories: str) -> bytes:
    """The conversations query's answer for thread ``2-abc`` in ``categories``."""
    conversation = {
        "_type": "com.linkedin.messenger.Conversation",
        "backendUrn": "urn:li:messagingThread:2-abc",
        "categories": list(categories),
    }
    return json.dumps(
        {"data": {"messengerConversationsByIds": [conversation]}}
    ).encode()


async def _archive_conversation_scenario(*, already: bool) -> dict[str, Any]:
    """Archive a thread, or find it archived and leave its menu untouched."""
    outcome = "already_archived" if already else "archived"
    recorder = TraceRecorder(
        f"archive_conversation__{outcome}",
        _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
    )
    clock = FakeClock(recorder)
    page = _page(recorder)
    thread = "https://www.linkedin.com/messaging/thread/2-abc/"
    folders = [("ARCHIVE",)] if already else [("INBOX", "PRIMARY_INBOX"), ("ARCHIVE",)]
    page.goto_landings.extend([thread] * len(folders))
    page.script(
        "goto",
        *(
            lambda folder=folder: page.emit(
                "response",
                ScriptedResponse(
                    recorder,
                    CONVERSATIONS_RESPONSE_URL,
                    _conversation_payload(*folder),
                ),
            )
            for folder in folders
        ),
    )
    page.script("evaluate:thread_options", THREAD_OPTIONS)
    if not already:
        page.declare_locator("main button[data-mcp-thread-options]", "thread_options")
        page.declare_locator("[data-mcp-thread-archive]", "thread_archive_item")
        page.script("evaluate:thread_menu_survey", {"seen": 0})
        page.script("thread_options.click", None)
        page.script("evaluate:thread_menu_items", {"archive": 1})
        page.script("thread_archive_item.click", None)
    extractor = _extractor(page)
    arguments = {"thread_id": "2-abc"}
    async with boundaries(recorder, clock):
        with recorder.context("archive_conversation"):
            result = await extractor.archive_conversation(**arguments)
    page.assert_clean()
    return recorder.trace(
        {"method": "archive_conversation", "arguments": arguments}, result
    )


ROW_CLICK_STOPPED_OUTCOME = {
    "rows": [
        {"ariaLabel": "Select conversation with Ada Lovelace", "threadId": "2-ada"}
    ],
    "stoppedAt": {"ariaLabel": "Select conversation with Bob Stall", "position": 1},
    "firstIndexGap": None,
    "startThreadId": None,
}


async def _conversation_row_resolution_scenario() -> dict[str, Any]:
    """`get_inbox` whose compose rows attach and whose second click stalls.

    The scripted page records the submitted row program without running it;
    the browser-DOM suite is what executes it.
    """
    name = "get_inbox__row_click_stopped"
    recorder = TraceRecorder(name, _COMMON_ALLOWED)
    clock = FakeClock(recorder)
    page = _page(recorder)
    page.script("evaluate:scroll_main_region", True, True)
    page.script("evaluate:root_content", _root("Conversation content"))
    page.script("wait_for_selector:conversation_rows", None)
    page.script("evaluate:conversation_thread_refs", ROW_CLICK_STOPPED_OUTCOME)
    page.script("evaluate:page_time_zone", PAGE_TIME_ZONE)
    extractor = _extractor(page)
    async with boundaries(recorder, clock):
        with recorder.context("get_inbox", "conversation"):
            result = await extractor.get_inbox(limit=10)
    page.assert_clean()
    return recorder.trace(
        {"method": "get_inbox", "arguments": {"limit": 10}},
        _complete_mapping_result(result, section_names=list(result["sections"])),
    )


async def _facade_contract_trace() -> dict[str, Any]:
    global _TOOL_SCHEMAS

    methods = {}
    for name in TOOL_FACADE_METHODS | COMPATIBILITY_METHODS:
        member = getattr(LinkedInExtractor, name)
        methods[name] = {
            "signature": str(inspect.signature(member)),
            "coroutine": inspect.iscoroutinefunction(member),
        }
    if _TOOL_SCHEMAS is None:
        tools = await create_mcp_server().list_tools()
        _TOOL_SCHEMAS = {
            tool.name: {
                "input": tool.parameters,
                "output": tool.output_schema,
            }
            for tool in sorted(tools, key=lambda item: item.name)
        }
    return {
        "schema_version": 1,
        "scenario": "facade_contract",
        "call": {"method": "LinkedInExtractor", "arguments": {"constructor": "Page"}},
        "events": [],
        "result": {
            "tool_methods": sorted(TOOL_FACADE_METHODS),
            "compatibility_methods": sorted(COMPATIBILITY_METHODS),
            "methods": methods,
            "tool_schemas": _TOOL_SCHEMAS,
        },
    }


TOOL_FACADE_METHODS = {
    "get_post",
    "get_my_posts",
    "get_post_analytics",
    "get_scheduled_posts",
    "connect_with_person",
    "dismiss_job",
    "extract_feed",
    "save_job",
    "extract_page",
    "get_company_employees",
    "get_conversation",
    "get_easy_apply_form",
    "get_inbox",
    "get_job_apply_url",
    "get_my_profile",
    "get_saved_jobs",
    "get_sidebar_profiles",
    "archive_job",
    "unsave_job",
    "read_company",
    "read_job",
    "read_person",
    "search_companies",
    "search_conversations",
    "archive_conversation",
    "search_jobs",
    "search_people",
    "search_posts",
    "submit_easy_apply",
    "send_message",
    "reply_to_conversation",
}
COMPATIBILITY_METHODS = {"get_page_text", "click_button_by_text"}


async def build_policy_traces() -> dict[str, dict[str, Any]]:
    traces = {
        "facade-contract.json": await _facade_contract_trace(),
        "generic-ordinary.json": await _generic_capture_scenario(
            "extract_page__ordinary", "https://www.linkedin.com/in/ada-lovelace/"
        ),
        "generic-activity.json": await _generic_capture_scenario(
            "extract_page__activity",
            "https://www.linkedin.com/in/ada-lovelace/recent-activity/all/",
        ),
        "generic-search.json": await _generic_capture_scenario(
            "extract_page__search",
            "https://www.linkedin.com/search/results/people/?keywords=ada",
        ),
        "generic-company-people.json": await _generic_capture_scenario(
            "extract_page__company_people",
            "https://www.linkedin.com/company/analytical-engine/people/",
            show_more_pager=True,
        ),
        "person-sections.json": await _person_sections_scenario(),
        "company-sections.json": await _company_sections_scenario(),
        "job-search.json": await _job_search_scenario(),
        "job-search-route-alias.json": await _job_search_scenario(
            "/jobs/search-results/"
        ),
        "job-search-metadata-upgrade.json": await _job_search_upgrade_scenario(),
        "saved-jobs.json": await _saved_jobs_scenario(),
        "unsave-job.json": await _unsave_job_scenario(),
        "archive-job.json": await _archive_job_scenario(),
        "dismiss-job.json": await _dismiss_job_scenario(),
        "save-job.json": await _save_job_scenario(already_saved=False),
        "save-job-already-saved.json": await _save_job_scenario(already_saved=True),
        "job-search-dismiss.json": await _job_search_dismiss_scenario(),
        "feed-stale.json": await _feed_stale_scenario(),
        "feed-response-success.json": await _feed_response_scenario(body_failure=False),
        "feed-response-failure.json": await _feed_response_scenario(body_failure=True),
        "message-target-unavailable.json": await _message_target_scenario(
            "unavailable"
        ),
        "message-target-unresolved.json": await _message_target_scenario("unresolved"),
        "message-dry-run.json": await _messaging_dry_run_scenario(),
        "message-composer-occupied.json": await _occupied_message_scenario(
            restored_during_write=False
        ),
        "message-composer-restored.json": await _occupied_message_scenario(
            restored_during_write=True
        ),
        "message-pre-submit-cleanup.json": await _messaging_submission_scenario(
            "pre_submit_cleanup"
        ),
        "message-submit-rejected.json": await _messaging_submission_scenario(
            "submission_rejected"
        ),
        "message-submit-interrupted.json": await _messaging_submission_scenario(
            "submission_interrupted"
        ),
        "message-unconfirmed.json": await _messaging_submission_scenario("unconfirmed"),
        "message-sent.json": await _messaging_submission_scenario("sent"),
        "message-multiline-sent.json": await _messaging_submission_scenario(
            "sent", "First\r\n \r\nSecond\n"
        ),
        "message-cancelled.json": await _messaging_cancellation_scenario(),
        "message-blank.json": await _invalid_message_scenario("   ", "blank"),
        "message-c0.json": await _invalid_message_scenario("before\tafter", "c0"),
        "message-del.json": await _invalid_message_scenario("text\x7f", "del"),
        "reply-dry-run.json": await _reply_scenario("dry_run"),
        "reply-sent.json": await _reply_scenario("sent"),
        "reply-other-thread.json": await _reply_scenario("other_thread"),
        "connect.json": await _connect_scenario(),
        "get-my-profile.json": await _get_my_profile_scenario(),
        "sidebar-profiles.json": await _sidebar_scenario(),
        "company-employees.json": await _single_capture_facade_scenario(
            "get_company_employees"
        ),
        "read-job.json": await _single_capture_facade_scenario("read_job"),
        "read-job-error.json": await _single_capture_error_scenario(),
        "read-job-description-missing.json": await _description_missing_scenario(),
        "job-apply-url.json": await _job_apply_scenario(),
        "easy-apply-form.json": await _easy_apply_form_scenario(),
        "submit-easy-apply.json": await _submit_easy_apply_scenario(),
        "search-people.json": await _single_capture_facade_scenario("search_people"),
        "search-companies.json": await _single_capture_facade_scenario(
            "search_companies"
        ),
        "search-posts.json": await _single_capture_facade_scenario("search_posts"),
        "get-post.json": await _single_capture_facade_scenario("get_post"),
        "post-analytics.json": await _single_capture_facade_scenario(
            "get_post_analytics"
        ),
        "my-posts.json": await _my_posts_scenario(),
        "scheduled-posts.json": await _scheduled_posts_scenario(),
        "scheduled-posts-operator-dialog.json": await _scheduled_posts_scenario(
            operator_dialog=True
        ),
        "inbox.json": await _conversation_scenario("get_inbox"),
        "conversation.json": await _conversation_scenario("get_conversation"),
        "search-conversations.json": await _conversation_scenario(
            "search_conversations"
        ),
        "conversation-row-resolution.json": (
            await _conversation_row_resolution_scenario()
        ),
        "archive-conversation.json": await _archive_conversation_scenario(
            already=False
        ),
        "archive-conversation-already.json": await _archive_conversation_scenario(
            already=True
        ),
    }
    return traces


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def policy_trace_diff(
    generated: dict[str, dict[str, Any]], trace_root: Path = TRACE_ROOT
) -> str:
    """Return one deterministic unified comparison against canonical traces."""

    generated_names = set(generated)
    fixture_names = {path.name for path in trace_root.glob("*.json")}
    chunks = [
        f"missing canonical trace: {trace_root / name}\n"
        for name in sorted(generated_names - fixture_names)
    ]
    chunks.extend(
        f"unexpected canonical trace: {trace_root / name}\n"
        for name in sorted(fixture_names - generated_names)
    )
    for name in sorted(generated_names & fixture_names):
        path = trace_root / name
        expected = path.read_text(encoding="utf-8")
        actual = canonical_json(generated[name])
        chunks.extend(
            unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=str(path),
                tofile=f"generated/{name}",
            )
        )
    return "".join(chunks)
