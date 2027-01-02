"""Tests for the job posting, job search and saved-job list owner."""

from __future__ import annotations

from contextlib import contextmanager
from itertools import count
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import asyncio
import time

import pytest
from patchright.async_api import Error as PatchrightError
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    InvalidAnswerError,
    InvalidReferenceError,
    LinkedInOperationError,
)
from linkedin_mcp_server.linkedin import jobs as jobs_module
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
)
from linkedin_mcp_server.linkedin.job_pages import (
    EasyApplyDraftLeftError,
    EasyApplyFormRead,
    EasyApplySubmitRead,
    JobApplyRead,
    JobPageCapture,
    JobPageReader,
    TrackerCardAction,
    TrackerListing,
)
from linkedin_mcp_server.linkedin.job_policy import easy_apply_draft_section_error
from linkedin_mcp_server.linkedin.jobs import JobReader
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.linkedin.text import (
    JOB_APPLY_EN_US,
    JOB_SAVE_EN_US,
    JOB_TRACKER_EN_US,
)
from linkedin.support.navigation import navigate


def _reader(page) -> JobReader:
    """Wire the job owner the way the facade does."""
    session = PageSession(page)
    navigator = PageNavigator(session)
    content = PageContentReader(session)
    return JobReader(
        navigator,
        SectionCapture(session, navigator, content),
        JobPageReader(session, navigator, content),
    )


def extracted(
    text: str,
    references: list[Reference] | None = None,
    error: dict | None = None,
) -> ExtractedSection:
    """Create an ExtractedSection for tests."""
    return ExtractedSection(text=text, references=references or [], error=error)


def captured(
    page,
    section: ExtractedSection,
    *,
    scroll_seconds: float = 0.0,
) -> JobPageCapture:
    """One page read, landing wherever the page double already sits.

    Built against the page rather than a literal address: the offset and route
    guards read the capture, so a fixed URL here would answer them with the
    test's own assumption instead of with what the navigation did.
    """
    return JobPageCapture(
        section=section,
        landed_url=page.url,
        scroll_seconds=scroll_seconds,
    )


class TestReadJob:
    async def test_read_job(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Job: Software Engineer"),
        ) as capture:
            result = await reader.read_job("12345")

        capture.assert_awaited_once_with(
            "https://www.linkedin.com/jobs/view/12345/",
            section_name="job_posting",
            plan=CapturePlan(CaptureMode.JOB_POSTING),
        )
        assert result["url"] == "https://www.linkedin.com/jobs/view/12345/"
        assert "job_posting" in result["sections"]
        assert "pages_visited" not in result
        assert "sections_requested" not in result

    async def test_read_job_omits_rate_limited_sentinel(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(RATE_LIMITED_SECTION_TEXT),
        ):
            result = await reader.read_job("12345")

        assert result["sections"] == {}
        assert result["section_errors"]["job_posting"]["error_type"] == "rate_limit"

    async def test_read_job_omits_orphaned_references_when_text_empty(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(
                "",
                [{"kind": "job", "url": "/jobs/view/12345/", "text": "Engineer"}],
            ),
        ):
            result = await reader.read_job("12345")

        assert result["sections"] == {}
        assert "references" not in result

    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            ("Application status\nApplication submitted\n2 days ago", "applied"),
            ("Applied 3 days ago", "applied"),
            ("No longer accepting applications", "closed"),
            ("Not currently accepting applications", "closed"),
        ],
    )
    async def test_a_posting_state_is_read_above_the_description(
        self, mock_page, state, expected
    ):
        reader = _reader(mock_page)
        text = f"Applied AI Engineer\nAcme\n{state}\nAbout the job\nBuild agents."
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(text),
        ):
            result = await reader.read_job("12345")

        assert result["apply"] == {"type": expected}
        assert result["sections"]["job_posting"] == text

    @pytest.mark.parametrize(
        "text",
        [
            # Open: the title opens with "Applied", which is not a state line.
            "Applied AI Engineer\nAcme\nApply\nAbout the job\nBuild agents.",
            # The same words below the heading belong to the description or to
            # a "More jobs" card.
            "Engineer\nAbout the job\nApplied 3 days ago\n"
            "No longer accepting applications",
            # No heading, so no boundary to trust a line above.
            "Engineer\nNo longer accepting applications\nBuild agents.",
        ],
    )
    async def test_no_posting_state_is_claimed_without_one(self, mock_page, text):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(text),
        ):
            result = await reader.read_job("12345")

        assert "apply" not in result

    async def test_jobs_a_posting_links_to_are_labelled_similar(self, mock_page):
        """The posting's own link and its "More jobs" cards are both jobs.

        Only the context tells a caller which one is the posting it asked for.
        """
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(
                "Job: Software Engineer\nMore jobs\nData Engineer",
                [
                    {
                        "kind": "job",
                        "url": "/jobs/view/12345/",
                        "text": "Easy Apply",
                        "context": "job posting",
                    },
                    {
                        "kind": "job",
                        "url": "/jobs/view/67890/",
                        "context": "job posting",
                    },
                ],
            ),
        ):
            result = await reader.read_job("12345")

        assert [ref.get("context") for ref in result["references"]["job_posting"]] == [
            "job posting",
            "similar job",
        ]

    async def test_read_job_reports_a_posting_without_its_description(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Software Engineer\nAcme\nEasy Apply"),
        ):
            result = await reader.read_job("12345")

        assert result["sections"] == {
            "job_posting": "Software Engineer\nAcme\nEasy Apply"
        }
        error = result["section_errors"]["job_posting"]
        assert error["error_type"] == "description_missing"

    async def test_read_job_with_its_description_reports_nothing(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Software Engineer\nAbout the job\nBuild agents"),
        ):
            result = await reader.read_job("12345")

        assert "job_posting" in result["sections"]
        assert "section_errors" not in result


class TestGetJobApplyUrl:
    URL = "https://www.linkedin.com/jobs/view/12345/"

    @staticmethod
    def _reading(reader, **kwargs):
        return patch.object(
            reader._pages, "read_apply_link", new_callable=AsyncMock, **kwargs
        )

    async def test_an_external_posting_answers_with_the_employer_link(self, mock_page):
        reader = _reader(mock_page)
        read = JobApplyRead("external", "https://jobs.example.com/1")
        with self._reading(reader, return_value=read) as read_apply_link:
            result = await reader.get_job_apply_url("12345")

        read_apply_link.assert_awaited_once_with(self.URL, "12345", JOB_APPLY_EN_US)
        assert result == {
            "url": self.URL,
            "apply": {"type": "external", "url": "https://jobs.example.com/1"},
        }

    async def test_a_posting_without_a_link_carries_its_type_alone(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, return_value=JobApplyRead("easy_apply")):
            result = await reader.get_job_apply_url("12345")

        assert result == {"url": self.URL, "apply": {"type": "easy_apply"}}

    async def test_an_external_apply_that_led_nowhere_says_so(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, return_value=JobApplyRead("external")):
            result = await reader.get_job_apply_url("12345")

        assert result["apply"] == {"type": "external"}
        assert result["section_errors"]["apply"]["error_type"] == "apply_link_missing"

    async def test_a_failed_read_is_a_section_error_and_no_type(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, side_effect=RuntimeError("context destroyed")):
            result = await reader.get_job_apply_url("12345")

        assert "apply" not in result
        assert "apply" in result["section_errors"]

    async def test_an_expired_session_reaches_the_relogin_path(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, side_effect=AuthenticationError("expired")):
            with pytest.raises(AuthenticationError):
                await reader.get_job_apply_url("12345")


class TestGetEasyApplyForm:
    URL = "https://www.linkedin.com/jobs/view/12345/"
    STEP = {
        "heading": "Contact info",
        "progress": 0,
        "fields": [{"label": "First name", "type": "text", "required": True}],
    }

    @staticmethod
    def _reading(reader, **kwargs):
        return patch.object(
            reader._pages, "read_easy_apply_form", new_callable=AsyncMock, **kwargs
        )

    async def test_an_easy_apply_posting_answers_with_its_steps(self, mock_page):
        reader = _reader(mock_page)
        read = EasyApplyFormRead("easy_apply", (self.STEP,), complete=False)
        with self._reading(reader, return_value=read) as read_form:
            result = await reader.get_easy_apply_form("12345")

        read_form.assert_awaited_once_with(self.URL, "12345", JOB_APPLY_EN_US)
        assert result == {
            "url": self.URL,
            "apply": {"type": "easy_apply"},
            "form": {"steps": [self.STEP], "complete": False},
        }

    async def test_any_other_posting_carries_its_type_alone(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, return_value=EasyApplyFormRead("closed")):
            result = await reader.get_easy_apply_form("12345")

        assert result == {"url": self.URL, "apply": {"type": "closed"}}

    async def test_a_draft_left_behind_is_reported_beside_the_form(self, mock_page):
        reader = _reader(mock_page)
        read = EasyApplyFormRead("easy_apply", (self.STEP,), True, discarded=False)
        with self._reading(reader, return_value=read):
            result = await reader.get_easy_apply_form("12345")

        assert result["form"]["steps"] == [self.STEP]
        assert result["section_errors"]["form"]["error_type"] == "easy_apply_draft_left"

    async def test_a_failed_read_is_a_section_error_and_no_form(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, side_effect=RuntimeError("dialog did not open")):
            result = await reader.get_easy_apply_form("12345")

        assert "form" not in result and "apply" not in result
        assert "form" in result["section_errors"]

    async def test_a_failed_read_that_leaves_a_draft_says_so(self, mock_page):
        reader = _reader(mock_page)
        error = EasyApplyDraftLeftError("draft left")
        error.__cause__ = RuntimeError("dialog closed while it was read")
        with self._reading(reader, side_effect=error):
            result = await reader.get_easy_apply_form("12345")

        assert "form" not in result and "apply" not in result
        assert result["section_errors"] == {"form": easy_apply_draft_section_error()}

    async def test_an_expired_session_reaches_the_relogin_path(self, mock_page):
        reader = _reader(mock_page)
        with self._reading(reader, side_effect=AuthenticationError("expired")):
            with pytest.raises(AuthenticationError):
                await reader.get_easy_apply_form("12345")


class TestSubmitEasyApply:
    URL = "https://www.linkedin.com/jobs/view/12345/"
    STEP = {
        "heading": "Contact info",
        "progress": 0,
        "fields": [
            {"label": "First name", "type": "text", "required": True, "value": "Noor"}
        ],
    }
    ANSWERS = {"First name": "Noor"}

    @staticmethod
    def _walking(reader, **kwargs):
        return patch.object(
            reader._pages, "submit_easy_apply", new_callable=AsyncMock, **kwargs
        )

    async def test_a_sent_application_carries_what_linkedin_showed(self, mock_page):
        reader = _reader(mock_page)
        read = EasyApplySubmitRead(
            "easy_apply",
            (self.STEP,),
            complete=True,
            submitted=True,
            follow=False,
            confirmation="Your application was sent",
        )
        with self._walking(reader, return_value=read) as walk:
            result = await reader.submit_easy_apply(
                "12345", self.ANSWERS, confirm_submit=True
            )

        walk.assert_awaited_once_with(
            self.URL,
            "12345",
            JOB_APPLY_EN_US,
            self.ANSWERS,
            confirm_submit=True,
            follow_company=False,
        )
        assert result == {
            "url": self.URL,
            "apply": {"type": "easy_apply"},
            "submitted": True,
            "form": {"steps": [self.STEP], "complete": True},
            "follow": False,
            "confirmation": "Your application was sent",
        }

    async def test_a_submit_neither_surface_narrated_carries_no_confirmation(
        self, mock_page
    ):
        """An empty string is not an account of anything, so it is not offered.

        Absent says the same thing without inviting a caller to read it, and
        `submitted` is what answers whether the application was sent.
        """
        reader = _reader(mock_page)
        read = EasyApplySubmitRead(
            "easy_apply", (self.STEP,), complete=True, submitted=True, confirmation=""
        )
        with self._walking(reader, return_value=read):
            result = await reader.submit_easy_apply(
                "12345", self.ANSWERS, confirm_submit=True
            )

        assert result["submitted"] is True
        assert "confirmation" not in result

    async def test_a_rehearsal_answers_with_the_form_it_would_have_sent(
        self, mock_page
    ):
        reader = _reader(mock_page)
        read = EasyApplySubmitRead("easy_apply", (self.STEP,), complete=True)
        with self._walking(reader, return_value=read):
            result = await reader.submit_easy_apply("12345", self.ANSWERS)

        assert result["submitted"] is False
        assert result["form"] == {"steps": [self.STEP], "complete": True}
        assert "confirmation" not in result and "follow" not in result

    async def test_a_refused_answer_reaches_the_caller(self, mock_page):
        reader = _reader(mock_page)
        refusal = InvalidAnswerError("No option is labelled 'Maybe'.")
        with self._walking(reader, side_effect=refusal):
            with pytest.raises(InvalidAnswerError, match="Maybe"):
                await reader.submit_easy_apply("12345", self.ANSWERS)

    async def test_a_walk_that_failed_is_a_section_error_and_nothing_sent(
        self, mock_page
    ):
        reader = _reader(mock_page)
        with self._walking(reader, side_effect=RuntimeError("dialog did not open")):
            result = await reader.submit_easy_apply("12345", self.ANSWERS)

        assert result["submitted"] is False
        assert "form" not in result and "apply" not in result
        assert "form" in result["section_errors"]

    async def test_a_failed_walk_that_leaves_a_draft_says_so(self, mock_page):
        reader = _reader(mock_page)
        error = EasyApplyDraftLeftError("draft left")
        error.__cause__ = RuntimeError("The Easy Apply dialog did not open")
        with self._walking(reader, side_effect=error):
            result = await reader.submit_easy_apply("12345", self.ANSWERS)

        assert result == {
            "url": self.URL,
            "submitted": False,
            "section_errors": {"form": easy_apply_draft_section_error()},
        }

    async def test_a_draft_left_behind_is_reported_beside_the_form(self, mock_page):
        reader = _reader(mock_page)
        read = EasyApplySubmitRead("easy_apply", (self.STEP,), discarded=False)
        with self._walking(reader, return_value=read):
            result = await reader.submit_easy_apply("12345", self.ANSWERS)

        assert result["section_errors"]["form"]["error_type"] == "easy_apply_draft_left"

    async def test_any_other_posting_carries_its_type_alone(self, mock_page):
        reader = _reader(mock_page)
        with self._walking(reader, return_value=EasyApplySubmitRead("applied")):
            result = await reader.submit_easy_apply("12345", self.ANSWERS)

        assert result == {
            "url": self.URL,
            "apply": {"type": "applied"},
            "submitted": False,
        }


class TestSearchJobs:
    """Tests for search_jobs with job ID extraction and pagination."""

    @pytest.fixture(autouse=True)
    def _set_search_url(self, mock_page):
        mock_page.url = "https://www.linkedin.com/jobs/search/?keywords=python"

    @staticmethod
    def _navigating(mock_page, texts, *, lands_on=None, clock=None, cost=0.0):
        """A page double that moves `page.url` the way a navigation does.

        Left fixed, `page.url` keeps the offset of whichever page the test set
        up last, so the loop reads its own `start` back unchanged and every
        multi-page assertion holds for a reason the browser does not supply.
        `lands_on` is the address LinkedIn answers with, for a navigation that
        does not keep the offset.
        """
        supply = iter(texts) if not callable(texts) else None

        async def navigate_page(url, *args, **kwargs):
            navigate(mock_page, lands_on or url)
            if clock is not None:
                clock.now += cost
            section = texts(url) if supply is None else next(supply)
            # Sealed after the navigation, the way the reader seals it: a
            # capture built from the address the test set up beforehand would
            # answer the route and offset guards with the test's own
            # assumption.
            return captured(mock_page, section)

        return navigate_page

    async def test_returns_job_ids(self, mock_page):
        """search_jobs should return a job_ids list extracted from hrefs."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Job 1\nJob 2\nJob 3")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111", "222", "333"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == ["111", "222", "333"]
        assert "search_results" in result["sections"]

    async def test_returns_references(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(
                    mock_page,
                    extracted(
                        "Job 1",
                        [{"kind": "job", "url": "/jobs/view/111/", "text": "Job 1"}],
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["references"] == {
            "search_results": [
                {"kind": "job", "url": "/jobs/view/111/", "text": "Job 1"}
            ]
        }

    async def test_componentkey_jobs_without_anchors_get_fallback_references(
        self, mock_page
    ):
        reader = _reader(mock_page)
        page = extracted(
            "Redesigned job cards",
            [
                {
                    "kind": "company",
                    "url": "/company/acme/",
                    "text": "Acme",
                    "context": "search result",
                }
            ],
        )

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [page]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["222", "111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == ["222", "111"]
        assert result["references"]["search_results"] == [
            {
                "kind": "company",
                "url": "/company/acme/",
                "text": "Acme",
                "context": "search result",
            },
            {"kind": "job", "url": "/jobs/view/222/"},
            {"kind": "job", "url": "/jobs/view/111/"},
        ]

    async def test_reconciles_uncapped_raw_references_in_dom_order(self, mock_page):
        """Rail jobs survive the page cap without losing DOM interleaving."""
        reader = _reader(mock_page)
        ancillary = [
            {
                "href": f"https://www.linkedin.com/company/company-{index}/",
                "text": f"Company {index}",
            }
            for index in range(13)
        ]
        raw_references = [
            {
                "href": "https://www.linkedin.com/jobs/view/999/",
                "text": "Detail pane job",
            },
            ancillary[0],
            {
                "href": "https://www.linkedin.com/jobs/view/111/",
                "text": "Rail job 111",
            },
            ancillary[1],
            ancillary[2],
            {
                "href": "https://www.linkedin.com/jobs/view/222/",
                "text": "Rail job 222",
            },
            *ancillary[3:12],
            {
                "href": "https://www.linkedin.com/jobs/view/333/",
                "text": "Rail job 333 after the old cap",
            },
            ancillary[12],
        ]
        raw_page = {
            "source": "root",
            "text": "Job results",
            "references": raw_references,
        }

        async def navigate_page(url, *args, **kwargs):
            navigate(mock_page, url)

        with (
            patch.object(PageNavigator, "_navigate_to_page", side_effect=navigate_page),
            patch.object(
                PageContentReader,
                "_extract_root_content",
                new_callable=AsyncMock,
                return_value=raw_page,
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111", "222", "111", "333"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.scroll_job_sidebar",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == ["111", "222", "333"]
        assert result["references"]["search_results"] == [
            {
                "kind": "company",
                "url": "/company/company-0/",
                "text": "Company 0",
                "context": "search result",
            },
            {
                "kind": "job",
                "url": "/jobs/view/111/",
                "text": "Rail job 111",
                "context": "job result",
            },
            {
                "kind": "company",
                "url": "/company/company-1/",
                "text": "Company 1",
                "context": "search result",
            },
            {
                "kind": "company",
                "url": "/company/company-2/",
                "text": "Company 2",
                "context": "search result",
            },
            {
                "kind": "job",
                "url": "/jobs/view/222/",
                "text": "Rail job 222",
                "context": "job result",
            },
            *[
                {
                    "kind": "company",
                    "url": f"/company/company-{index}/",
                    "text": f"Company {index}",
                    "context": "search result",
                }
                for index in range(3, 12)
            ],
            {
                "kind": "job",
                "url": "/jobs/view/333/",
                "text": "Rail job 333 after the old cap",
                "context": "job result",
            },
        ]

    async def test_a_slashless_search_url_still_yields_job_ids(self, mock_page):
        """`/jobs/search?keywords=x` is the same route as `/jobs/search/`.

        The `?` sits where a prefix test wants the slash, so the guard read a
        healthy page as a redirect: it kept the page text, skipped extraction
        and ended pagination, and the search came back with `job_ids: []` and
        no `section_errors` to say why. The redirect check a few lines above
        already compares parsed paths and calls the same URL healthy, so the
        two disagreed about exactly one address.
        """
        mock_page.url = "https://www.linkedin.com/jobs/search?keywords=python"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Job 1")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == ["111"]

    async def test_a_foreign_host_still_skips_job_ids(self, mock_page):
        """Only the path is normalized; the host still has to be LinkedIn.

        Comparing paths alone would accept any origin serving a
        `/jobs/search` path, which is what an interstitial or a proxied error
        page can look like.
        """
        mock_page.url = "https://example.com/jobs/search?keywords=python"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Job 1")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == []
        ids.assert_not_called()

    async def test_pagination_follows_what_the_page_rendered(self, mock_page):
        """&start= advances by the cards found, not by LinkedIn's stride.

        A live search rendered 11 cards per navigation while advertising 25
        per page, so a fixed stride skipped 13 of every 24 jobs.
        """
        reader = _reader(mock_page)
        page1_ids = ["100", "200", "300"]
        page2_ids = ["400", "500"]
        id_pages = iter([page1_ids, page2_ids])
        text_pages = iter(["Page 1 text", "Page 2 text"])
        urls_visited: list[str] = []

        navigate_page = self._navigating(
            mock_page, lambda _url: extracted(next(text_pages))
        )

        async def mock_extract(url, *args, **kwargs):
            urls_visited.append(url)
            return await navigate_page(url)

        with (
            patch.object(
                reader._pages, "_extract_search_page", side_effect=mock_extract
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert result["job_ids"] == ["100", "200", "300", "400", "500"]
        assert len(urls_visited) == 2
        # The offset advances by what this returns, so an unscoped read counts
        # the detail pane's own permalink and whatever it has loaded as
        # rendered results and skips jobs the rail never showed. The double
        # answers every call the same, so only the argument says which one
        # the search asked for.
        assert all(c.kwargs.get("scoped") is True for c in mock_ids.await_args_list)
        # Parsed, not matched as a substring: "&start=3" also passes for
        # start=30, which is exactly what a stride regression would produce.
        page2 = parse_qs(urlparse(urls_visited[1]).query)
        assert page2["start"] == ["3"]  # page 1 rendered three cards
        assert result["pagination"] == {
            "pages_fetched": 2,
            "next_offset": 5,
            "reason": "max_pages",
        }

    async def test_a_search_resumes_from_the_offset_it_is_given(self, mock_page):
        """`start` takes over where `pagination.next_offset` left off.

        Both pages are asked for by address, the first included: a first
        page built without the offset serves results the previous call has
        already returned.
        """
        reader = _reader(mock_page)
        id_pages = iter([["600", "700"], ["800"]])
        urls_visited: list[str] = []

        navigate_page = self._navigating(
            mock_page, [extracted("Page 3 text"), extracted("Page 4 text")]
        )

        async def mock_extract(url, *args, **kwargs):
            urls_visited.append(url)
            return await navigate_page(url)

        with (
            patch.object(
                reader._pages, "_extract_search_page", side_effect=mock_extract
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2, start=50)

        starts = [parse_qs(urlparse(url).query)["start"] for url in urls_visited]
        assert starts == [["50"], ["52"]]
        assert result["url"] == urls_visited[0]
        assert result["job_ids"] == ["600", "700", "800"]
        assert result["pagination"] == {
            "pages_fetched": 2,
            "next_offset": 53,
            "reason": "max_pages",
        }

    async def test_a_resumed_search_that_lost_its_offset_stops(self, mock_page):
        """A first page served without `start` repeats the previous call.

        Its ids are real results of the same search, so nothing else would
        tell the caller they were already returned.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("Page 1 text")],
                    lands_on="https://www.linkedin.com/jobs/search/?keywords=python",
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100", "200"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1, start=25)

        assert result["job_ids"] == []
        assert (
            result["section_errors"]["search_results"]["error_type"]
            == "pagination_stopped"
        )
        mock_ids.assert_not_awaited()
        assert "pagination" not in result

    async def test_a_resumed_search_past_its_last_result_is_complete(self, mock_page):
        """Recommendations after a resume end the list; they are not a no-match.

        The offset came from a call that did find results, so reporting that
        nothing matches the keywords would contradict it.
        """
        reader = _reader(mock_page)
        recommendations = extracted(
            "Jobs you may be interested in\nMLOps Engineer (H/F/X)"
        )
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [recommendations]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["4458422026"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=3, start=40)

        assert result["job_ids"] == []
        assert "section_errors" not in result
        mock_ids.assert_not_awaited()
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_offset": 40,
            "reason": "complete",
        }

    async def test_references_keep_all_jobs_beyond_the_per_section_cap(self, mock_page):
        reader = _reader(mock_page)
        id_pages = [
            [str(1000 + index) for index in range(11)],
            [str(2000 + index) for index in range(11)],
        ]
        raw_pages = [
            {
                "source": "root",
                "text": f"Page {page_number}",
                "references": [
                    {
                        "href": f"https://www.linkedin.com/jobs/view/{job_id}/",
                        "text": f"Job {job_id}",
                    }
                    for job_id in page_ids
                ]
                + [
                    {
                        "href": (
                            "https://www.linkedin.com/company/"
                            f"page-{page_number}-{index}/"
                        ),
                        "text": f"Company {page_number}-{index}",
                    }
                    for index in range(6)
                ],
            }
            for page_number, page_ids in enumerate(id_pages, start=1)
        ]

        async def navigate_page(url, *args, **kwargs):
            navigate(mock_page, url)

        with (
            patch.object(PageNavigator, "_navigate_to_page", side_effect=navigate_page),
            patch.object(
                PageContentReader,
                "_extract_root_content",
                new_callable=AsyncMock,
                side_effect=raw_pages,
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=id_pages,
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.scroll_job_sidebar",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        expected_ids = [job_id for page_ids in id_pages for job_id in page_ids]
        references = result["references"]["search_results"]
        job_references = [ref for ref in references if ref["kind"] == "job"]
        ancillary = [ref for ref in references if ref["kind"] != "job"]

        assert result["job_ids"] == expected_ids
        assert [ref["url"] for ref in job_references] == [
            f"/jobs/view/{job_id}/" for job_id in expected_ids
        ]
        assert len(job_references) == 22
        assert len(ancillary) == 8
        assert len(references) == 30

    async def test_deduplication_across_pages(self, mock_page):
        """Duplicate job IDs across pages should be deduplicated."""
        reader = _reader(mock_page)
        id_pages = iter([["100", "200"], ["200", "300"]])
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [extracted("text")] * 2),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert result["job_ids"] == ["100", "200", "300"]
        assert mock_extract.await_count == 2

    async def test_a_dropped_location_is_reported_and_the_results_kept(self, mock_page):
        """A filter LinkedIn drops costs relevance, not correctness.

        The results are still about the keywords that were asked for, only
        broader, so stopping would return nothing where something useful is
        in hand. Saying nothing is the part that cannot be defended: a search
        for Python in Berlin comes back as Python anywhere and reads as
        though Berlin had none.
        """
        reader = _reader(mock_page)

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("python jobs")],
                    lands_on=("https://www.linkedin.com/jobs/search/?keywords=python"),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["901"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", location="Berlin", max_pages=1)

        assert result["job_ids"] == ["901"]
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "filters_dropped"
        assert "location" in error["error_message"]
        # A warning about the results kept, not a failure: the search still
        # says why it stopped.
        assert result["pagination"]["reason"] == "max_pages"

    @pytest.mark.parametrize(
        "lands_on,expected_dropped",
        [
            (None, False),
            (
                "https://www.linkedin.com/jobs/search/?keywords=python&f_AL=true",
                True,
            ),
        ],
    )
    async def test_encoded_facet_is_one_filter_and_drop_detection_keeps_it(
        self, mock_page, lands_on: str | None, expected_dropped: bool
    ):
        reader = _reader(mock_page)

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("python jobs")],
                    lands_on=lands_on,
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["901"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs(
                "python",
                job_type="x&f_AL=true",
                easy_apply=True,
                max_pages=1,
            )

        assert result["url"] == (
            "https://www.linkedin.com/jobs/search/"
            "?keywords=python&f_JT=x%26f_AL%3Dtrue&f_AL=true"
        )
        assert result["job_ids"] == ["901"]
        if expected_dropped:
            error = result["section_errors"]["search_results"]
            assert error["error_type"] == "filters_dropped"
            assert "f_JT" in error["error_message"]
            assert "did not keep f_AL" not in error["error_message"]
        else:
            assert "section_errors" not in result

    async def test_a_dropped_filter_survives_whatever_stops_the_loop(self, mock_page):
        """The warning describes the results, and the results are returned.

        One slot holds both, so a rate limit on page two used to replace the
        note saying page one had come back unfiltered. Those results are
        still in the response, and a caller reading only the stop reason acts
        on Berlin jobs that are not from Berlin.
        """
        reader = _reader(mock_page)
        pages = iter(
            [
                extracted("python jobs"),
                extracted(RATE_LIMITED_SECTION_TEXT),
            ]
        )
        urls = iter(
            [
                "https://www.linkedin.com/jobs/search/?keywords=python",
                "https://www.linkedin.com/jobs/search/?keywords=python&start=1",
            ]
        )

        async def land(url, *args, **kwargs):
            mock_page.url = next(urls)
            return captured(mock_page, next(pages))

        with (
            patch.object(reader._pages, "_extract_search_page", side_effect=land),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["901"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", location="Berlin", max_pages=2)

        assert result["job_ids"] == ["901"]
        message = result["section_errors"]["search_results"]["error_message"]
        assert "location" in message
        assert RATE_LIMITED_SECTION_TEXT in message
        # Page one was kept, and the list still ends on a failure.
        assert "pagination" not in result

    async def test_a_search_answered_for_something_else_stops_the_loop(self, mock_page):
        """The route can be right and the offset right while the query is gone.

        A redirect to the bare search page keeps host, path and `start=0`, so
        the first navigation passes every check and generic recommendations
        come back as a search for Python in Berlin. The keywords are compared
        by value and not by presence, because the same shape covers LinkedIn
        answering a different question rather than none.
        """
        reader = _reader(mock_page)

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("recommended for you")],
                    lands_on="https://www.linkedin.com/jobs/search/",
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["901"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", location="Berlin")

        assert result["job_ids"] == []
        assert mock_ids.await_count == 0
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "search_replaced"
        # Both sides named, so a LinkedIn re-encoding rather than a different
        # search is diagnosable from the response itself.
        assert "python" in error["error_message"]

    async def test_the_redesigned_search_route_still_yields_ids(self, mock_page):
        """LinkedIn 302s `/jobs/search/` to its redesigned results route.

        The guard accepted only the route the URL builder produces, so every
        account already moved over ended the search on the first page with
        `job_ids: []` while `search_results` listed real jobs. The redirect
        keeps the query and honours `start`, so the destination is the search
        and not a replacement of it.
        """
        reader = _reader(mock_page)

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("Job 1\nJob 2")],
                    lands_on=(
                        "https://www.linkedin.com/jobs/search-results/?keywords=python"
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111", "222"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == ["111", "222"]
        assert mock_ids.await_count == 1
        assert "search_results" not in result.get("section_errors", {})

    async def test_the_redesigned_route_still_reports_a_dropped_filter(self, mock_page):
        """Reaching the guard is what lets the filter check run at all.

        The redesigned route drops `location`, and the results then come back
        for whatever place the account defaults to. That is reported rather
        than retried, the way every other dropped filter is; before the guard
        accepted this route the search raised first and said nothing about
        the location.
        """
        reader = _reader(mock_page)

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("Job 1")],
                    lands_on=(
                        "https://www.linkedin.com/jobs/search-results/?keywords=python"
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", location="Berlin", max_pages=1)

        assert result["job_ids"] == ["111"]
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "filters_dropped"
        assert "location" in error["error_message"]

    async def test_a_pane_job_is_not_a_search_result(self, mock_page):
        """The ids come from the rail and the references from the whole page.

        A job the detail pane had loaded was emitted as a search result while
        `job_ids` correctly left it out, so a caller following the references
        acts on a job this search never returned.
        """
        reader = _reader(mock_page)
        page = extracted(
            "Job results",
            [
                {"kind": "job", "url": "/jobs/view/111/", "text": "In the rail"},
                {"kind": "job", "url": "/jobs/view/999/", "text": "In the pane"},
                {"kind": "company", "url": "/company/acme/", "text": "Acme"},
            ],
        )

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [page]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        # The exclusion is the rail scope, and the double answers the same
        # ids either way, so asking for it is the only thing that can fail
        # when the search stops scoping the read.
        mock_ids.assert_awaited_once_with(scoped=True)
        urls = [r["url"] for r in result["references"]["search_results"]]
        assert "/jobs/view/111/" in urls
        assert "/jobs/view/999/" not in urls
        # Everything that is not a job is untouched by which rail was picked.
        assert "/company/acme/" in urls

    async def test_a_dropped_search_offset_stops_the_loop(self, mock_page):
        """The route can be right while the offset is gone.

        A navigation canonicalised back to the bare search URL serves the
        first page again. Host and path both pass, so the loop reads it a
        second time, appends its text to itself under `search_results`, and
        stops on the repeated ids with nothing to say why. The saved list
        does exactly this since LinkedIn moved it.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("the first page")] * 3,
                    lands_on="https://www.linkedin.com/jobs/search/?keywords=python",
                ),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["101", "102"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=3)

        assert result["job_ids"] == ["101", "102"]
        assert result["sections"]["search_results"] == "the first page"
        assert mock_extract.await_count == 2
        # Stopping quietly is what an exhausted search does too, so a caller
        # reading a short list has no way to tell the two apart.
        assert (
            result["section_errors"]["search_results"]["error_type"]
            == "pagination_stopped"
        )
        assert "pagination" not in result

    async def test_no_new_id_page_can_upgrade_duplicate_metadata(self, mock_page):
        """The stopping page still contributes richer duplicate metadata."""
        reader = _reader(mock_page)
        id_pages = iter([["100", "200"], ["100", "200"]])
        extract_call_count = 0

        navigate_page = self._navigating(mock_page, lambda _url: None)

        async def mock_extract(url, *args, **kwargs):
            nonlocal extract_call_count
            await navigate_page(url)
            extract_call_count += 1
            if extract_call_count == 1:
                return captured(
                    mock_page,
                    extracted(
                        "text",
                        [
                            {
                                "kind": "job",
                                "url": "/jobs/view/100/",
                                "text": "Job 100",
                            },
                            {
                                "kind": "job",
                                "url": "/jobs/view/200/",
                                "text": "Job",
                            },
                        ],
                    ),
                )
            return captured(
                mock_page,
                extracted(
                    "text",
                    [
                        {
                            "kind": "job",
                            "url": "/jobs/view/200/",
                            "text": "Senior Software Engineer",
                            "context": "job result",
                        }
                    ],
                ),
            )

        with (
            patch.object(
                reader._pages, "_extract_search_page", side_effect=mock_extract
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=5)

        assert result["job_ids"] == ["100", "200"]
        assert extract_call_count == 2
        assert result["references"] == {
            "search_results": [
                {"kind": "job", "url": "/jobs/view/100/", "text": "Job 100"},
                {
                    "kind": "job",
                    "url": "/jobs/view/200/",
                    "text": "Senior Software Engineer",
                    "context": "job result",
                },
            ]
        }
        assert result["pagination"] == {
            "pages_fetched": 2,
            "next_offset": 4,
            "reason": "no_new_ids",
        }

    async def test_stops_once_past_the_advertised_results(self, mock_page):
        """Stop when the offset passes the last result LinkedIn advertises.

        The bound is a result count, not a page count: the offset advances by
        rendered cards, so comparing it to a page index would never trigger.
        """
        reader = _reader(mock_page)
        # One advertised page is 25 results and the first navigation renders
        # exactly 25, which is the boundary: the offset reaches the end
        # without passing it. Rendering more would clear `>=` and `>` alike
        # and leave the comparison untested.
        id_pages = iter([[str(i) for i in range(25)], ["900"]])
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("text")),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=1,
            ) as mock_total_pages,
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=10)

        # One navigation despite max_pages=10
        assert mock_extract.await_count == 1
        assert mock_total_pages.await_count == 1
        assert result["job_ids"] == [str(i) for i in range(25)]
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_offset": 25,
            "reason": "complete",
        }

    async def test_the_scroll_budget_is_spent_and_not_divided(self, mock_page):
        """Asking for more pages must not shorten the first one.

        Divided up front, ten navigations got 6s each and a page whose first
        card takes 4.5s had nothing left for the batch behind it, so the
        larger request came back with fewer jobs than the smaller one. Each
        page now takes the per-page cap or the remainder, whichever is
        smaller, and the total is unchanged.
        """

        class Clock:
            def __init__(self) -> None:
                self.now = 0.0

            def monotonic(self) -> float:
                return self.now

        clock = Clock()
        reader = _reader(mock_page)
        seen: list[float | None] = []

        async def read_page(url, section_name, scroll_deadline=None, **kwargs):
            seen.append(scroll_deadline)
            navigate(mock_page, url)
            # A real page reports what its scroll spent, and only that. Twelve
            # seconds of navigation with no scrolling would leave the budget
            # untouched, which is the case this replaced.
            clock.now += 12.0
            return captured(mock_page, extracted("Job results"), scroll_seconds=12.0)

        async def sleep(seconds: float) -> None:
            clock.now += seconds

        # Fresh ids every call, or the search stops after two navigations and
        # the budget is never spent over the ten this is named for.
        pages = [[str(100 + p * 10 + i) for i in range(10)] for p in range(10)]

        with (
            patch.object(jobs_module, "time", clock),
            patch.object(reader._pages, "_extract_search_page", side_effect=read_page),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=pages,
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                side_effect=sleep,
            ),
        ):
            await reader.search_jobs("python", max_pages=10, tool_timeout=100000)

        assert len(seen) == 10
        assert seen[0] == 12.0  # the per-page cap, whatever max_pages says
        assert seen == [12.0] * 5 + [0.0] * 5  # 60s, spent five pages in
        assert sum(s for s in seen if s is not None) <= 60.0

    async def test_a_slow_navigation_does_not_spend_the_scroll_budget(self, mock_page):
        """The budget bounds scrolling, so only scrolling may spend it.

        Charging the page charged navigation and waiting for `<main>` too, so
        five slow navigations whose rails scrolled instantly still left every
        page behind them with nothing.
        """

        class Clock:
            def __init__(self) -> None:
                self.now = 0.0

            def monotonic(self) -> float:
                return self.now

        clock = Clock()
        reader = _reader(mock_page)
        seen: list[float | None] = []

        async def read_page(url, section_name, scroll_deadline=None, **kwargs):
            seen.append(scroll_deadline)
            navigate(mock_page, url)
            # All navigation, no scrolling.
            clock.now += 12.0
            return captured(mock_page, extracted("Job results"))

        async def sleep(seconds: float) -> None:
            clock.now += seconds

        pages = [[str(100 + p * 10 + i) for i in range(10)] for p in range(10)]

        with (
            patch.object(jobs_module, "time", clock),
            patch.object(reader._pages, "_extract_search_page", side_effect=read_page),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=pages,
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                side_effect=sleep,
            ),
        ):
            await reader.search_jobs("python", max_pages=10, tool_timeout=100000)

        assert seen == [12.0] * 10

    async def test_a_slow_search_stops_before_the_tool_timeout(self, mock_page):
        """A cancelled tool returns nothing, so the loop has to stop itself.

        Measured live, ten navigations of a Paris developer search take 83s
        against a 180s default, so the guard never fires on a healthy run and
        this drives it with navigations slow enough to reach the budget.

        The page cost is chosen to land between the two arithmetics. Against a
        144s budget, six pages of 18.7s plus five delays of 2s reach 122.2s, and
        a seventh costs 20.7s and finishes at 142.9s. Charging the delay once
        admits it; charging it twice predicts 144.9s and drops a page the run
        had time for. The fake sleep therefore has to move the clock, or the
        delay never enters the sum at all and neither does the defect.
        """

        class Clock:
            """A monotonic clock the navigations move, so the guard is testable."""

            def __init__(self) -> None:
                self.now = 0.0

            def monotonic(self) -> float:
                return self.now

        clock = Clock()
        reader = _reader(mock_page)
        seen: list[float | None] = []

        async def read_page(url, section_name, scroll_deadline=None, **kwargs):
            seen.append(scroll_deadline)
            navigate(mock_page, url)
            clock.now += 18.7
            return captured(mock_page, extracted("Job results"))

        async def sleep(seconds: float) -> None:
            """The inter-page delay costs wall clock, the same as a navigation."""
            clock.now += seconds

        pages = [[str(100 + p * 10 + i) for i in range(10)] for p in range(10)]

        with (
            patch.object(jobs_module, "time", clock),
            patch.object(reader._pages, "_extract_search_page", side_effect=read_page),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=pages,
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                side_effect=sleep,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=10)

        # Seven pages end at 142.9s; an eighth would need 163.6s.
        assert len(seen) == 7
        assert result["job_ids"] == [jid for page in pages[:7] for jid in page]
        assert result["pagination"] == {
            "pages_fetched": 7,
            "next_offset": 70,
            "reason": "time_budget",
        }

    async def test_the_next_navigation_delay_is_part_of_the_prediction(self, mock_page):
        """The guard budgets the delay before a page, not just the page.

        The test above cannot see this: at a 144s budget the run stops after
        seven pages whether or not the prediction counts ``_NAV_DELAY``, so
        dropping it from the sum stays green. This budget is chosen to sit
        between the two arithmetics instead. Six pages reach 122.2s; a seventh
        costs 2s of delay plus 18.7s of navigation and would end at 142.9s,
        past the 141s budget, while the same sum without the delay predicts
        140.9s and admits a page the run cannot pay for.
        """

        class Clock:
            def __init__(self) -> None:
                self.now = 0.0

            def monotonic(self) -> float:
                return self.now

        clock = Clock()
        reader = _reader(mock_page)
        seen: list[float | None] = []

        async def read_page(url, section_name, scroll_deadline=None, **kwargs):
            seen.append(scroll_deadline)
            navigate(mock_page, url)
            clock.now += 18.7
            return captured(mock_page, extracted("Job results"))

        async def sleep(seconds: float) -> None:
            clock.now += seconds

        pages = [[str(100 + p * 10 + i) for i in range(10)] for p in range(10)]

        with (
            patch.object(jobs_module, "time", clock),
            patch.object(reader._pages, "_extract_search_page", side_effect=read_page),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=pages,
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                side_effect=sleep,
            ),
        ):
            # 176.25 * _SEARCH_TIMEOUT_FRACTION is a 141s budget.
            result = await reader.search_jobs(
                "python", max_pages=10, tool_timeout=176.25
            )

        assert len(seen) == 6
        assert result["job_ids"] == [jid for page in pages[:6] for jid in page]

    async def test_every_page_is_handed_the_end_of_the_budget(self, mock_page):
        """The prediction admits a page; the deadline is what bounds it.

        An admitted page otherwise runs to its own timeouts, `goto` alone 30s,
        and a page that overruns the reserve has the tool cancelled with every
        page before it discarded. The same absolute end for every page, taken
        from when the search started rather than when the page did.
        """

        class Clock:
            def __init__(self) -> None:
                self.now = 7.0

            def monotonic(self) -> float:
                return self.now

        clock = Clock()
        reader = _reader(mock_page)
        seen: list[float | None] = []

        async def read_page(url, section_name, page_deadline=None, **kwargs):
            seen.append(page_deadline)
            navigate(mock_page, url)
            clock.now += 6.5
            return captured(mock_page, extracted("Job results"))

        with (
            patch.object(jobs_module, "time", clock),
            patch.object(reader._pages, "_extract_search_page", side_effect=read_page),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=[["1", "2"], ["3", "4"]],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            # A 40s budget from t=7.
            await reader.search_jobs("python", max_pages=2, tool_timeout=50)

        assert seen == [47.0, 47.0]

    async def test_zero_max_pages_fetches_nothing(self, mock_page):
        """max_pages=0 should fetch zero pages (validation at tool boundary)."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("text")),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=0)

        assert result["job_ids"] == []
        assert mock_extract.await_count == 0
        assert result["pagination"] == {
            "pages_fetched": 0,
            "next_offset": 0,
            "reason": "max_pages",
        }

    async def test_single_page(self, mock_page):
        """max_pages=1 should only visit one page; filters appear in URL."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Job posting text")),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["42"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs(
                "python",
                "Remote",
                max_pages=1,
                date_posted="past_week",
                work_type="remote",
                easy_apply=True,
            )

        assert result["job_ids"] == ["42"]
        assert "keywords=python" in result["url"]
        assert "location=Remote" in result["url"]
        assert "f_TPR=r604800" in result["url"]
        assert "f_WT=2" in result["url"]
        assert "f_AL=true" in result["url"]
        assert "f_EA" not in result["url"]
        assert mock_extract.await_count == 1

    async def test_page_texts_joined_with_separator(self, mock_page):
        """Multiple pages should join text with --- separator."""
        reader = _reader(mock_page)
        text_pages = iter(["Page 1 content", "Page 2 content"])
        id_pages = iter([["100"], ["200"]])
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                side_effect=self._navigating(
                    mock_page, lambda _url: extracted(next(text_pages))
                ),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert "\n---\n" in result["sections"]["search_results"]
        assert "Page 1 content" in result["sections"]["search_results"]
        assert "Page 2 content" in result["sections"]["search_results"]
        assert mock_extract.await_count == 2

    async def test_empty_results(self, mock_page):
        """Should handle empty results gracefully and skip ID extraction."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [extracted("")]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("nonexistent_xyz")

        assert result["job_ids"] == []
        assert result["sections"] == {}
        # Empty text should skip ID extraction to avoid stale DOM
        mock_ids.assert_not_awaited()
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_offset": 0,
            "reason": "complete",
        }

    async def test_empty_redesign_page_reports_dropped_keywords(self, mock_page):
        """An empty destination must still prove it answered the question.

        `/jobs/search-results/` without the query can be a blank replacement
        page. Accepting its empty text before comparing keywords reports a
        successful search with no jobs, although LinkedIn answered no search
        at all.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("")],
                    lands_on="https://www.linkedin.com/jobs/search-results/",
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == []
        assert result["sections"] == {}
        assert result["section_errors"]["search_results"]["error_type"] == (
            "search_replaced"
        )
        mock_ids.assert_not_awaited()

    async def test_empty_redesign_page_reports_a_dropped_filter(self, mock_page):
        """A clean empty result cannot hide a location the redirect dropped."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("")],
                    lands_on=(
                        "https://www.linkedin.com/jobs/search-results/?keywords=python"
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", location="Berlin", max_pages=1)

        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "filters_dropped"
        assert "location" in error["error_message"]
        mock_ids.assert_not_awaited()

    async def test_empty_later_page_reports_a_dropped_offset(self, mock_page):
        """A blank first page repeated later must not truncate pagination.

        The first navigation yields one job. The second lands on a bare
        redesign URL with no `start`; without validating before the empty
        short-circuit, the search silently stops and presents page one as the
        complete answer.
        """
        reader = _reader(mock_page)
        pages = iter([extracted("Page 1"), extracted("")])
        calls = 0

        async def navigate_page(url, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                navigate(mock_page, url)
            else:
                navigate(
                    mock_page,
                    "https://www.linkedin.com/jobs/search-results/?keywords=python",
                )
            return captured(mock_page, next(pages))

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=navigate_page,
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert result["job_ids"] == ["111"]
        assert result["sections"]["search_results"] == "Page 1"
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "pagination_stopped"
        assert mock_ids.await_count == 1

    async def test_no_ids_on_first_page_captures_text(self, mock_page):
        """Non-empty text with zero job IDs should be returned in sections."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                # Navigating, or the page keeps the fixture's `keywords=python`
                # while the search asks for something else, and the check that
                # the answer is about the question stops the loop.
                side_effect=self._navigating(
                    mock_page, [extracted("No matching jobs found")]
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("xyzzy123", max_pages=1)

        assert result["job_ids"] == []
        assert result["sections"]["search_results"] == "No matching jobs found"

    async def test_recommendations_in_place_of_results_are_not_results(self, mock_page):
        """A search matching nothing gets unrelated postings on the same URL.

        Route, keywords and offset all survive, and the cards are real job
        links, so the postings came back as `job_ids` with nothing to say
        they were not matches, and a second page repeated them.
        """
        reader = _reader(mock_page)
        recommendations = extracted(
            "Jobs you may be interested in\nJump to active job details\n"
            "MLOps Engineer (H/F/X)\nShadow"
        )
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [recommendations] * 2),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["4458422026", "4458003726"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("founder's associate", max_pages=2)

        assert result["job_ids"] == []
        assert result["sections"] == {}
        assert "references" not in result
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "no_matching_jobs"
        assert "founder's associate" in error["error_message"]
        mock_ids.assert_not_awaited()
        assert mock_extract.await_count == 1
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_offset": 0,
            "reason": "complete",
        }

    _NOTICE = (
        "We found more results related to your search that may not be exact "
        "matches, but could still be a great fit."
    )

    async def _search_redesigned(self, mock_page, organic):
        """One redesigned page holding the notice, with `organic` above it.

        `organic` is what the DOM read answers, or an exception it raises.
        """
        reader = _reader(mock_page)
        page = extracted(
            f"99+ results\nParis (80 km)\nTransformation Success Engineer\n"
            f"Promoted\n{self._NOTICE}\nData Engineer - F/H"
        )
        count_kwargs = (
            {"side_effect": organic}
            if isinstance(organic, Exception)
            else {"return_value": organic}
        )
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [page] * 2),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_count_organic_before_notice",
                new_callable=AsyncMock,
                **count_kwargs,
            ) as mock_count,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["4458422026", "4458003726"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("qzxvwk plorbnaut", max_pages=1)
        mock_count.assert_awaited_with(self._NOTICE, "Promoted")
        return result, mock_extract, mock_ids

    async def test_nothing_but_ads_above_the_notice_is_no_match(self, mock_page):
        """The redesigned search's answer to a query matching nothing.

        It has no no-match page: the promoted cards, the notice, then a page
        of unrelated postings under "99+ results". Read as a result page, they
        came back as `job_ids` with nothing to say they were not matches.
        """
        result, mock_extract, mock_ids = await self._search_redesigned(mock_page, 0)

        assert result["job_ids"] == []
        assert result["sections"] == {}
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "no_matching_jobs"
        assert "qzxvwk plorbnaut" in error["error_message"]
        mock_ids.assert_not_awaited()
        assert mock_extract.await_count == 1

    async def test_matches_above_the_notice_keep_the_page(self, mock_page):
        """The notice also ends a short list of real matches."""
        result, _, mock_ids = await self._search_redesigned(mock_page, 24)

        assert result["job_ids"] == ["4458422026", "4458003726"]
        assert "section_errors" not in result
        mock_ids.assert_awaited()

    async def test_a_failed_read_above_the_notice_keeps_the_page(self, mock_page):
        """Zero would discard real matches, so a failed read is not zero."""
        result, _, _ = await self._search_redesigned(
            mock_page, TypeError("Organic results read returned str")
        )

        assert result["job_ids"] == ["4458422026", "4458003726"]
        assert "section_errors" not in result

    async def test_recommendations_after_real_results_end_the_list(self, mock_page):
        """Past a page of matches, the substitute page is just the end.

        The matches already read are the whole answer, so they are returned
        without an error, and the recommendations are not appended to them.
        """
        reader = _reader(mock_page)
        pages = [
            extracted("python in France\n1 result\nPython Developer"),
            extracted("Jobs you may be interested in\nMLOps Engineer (H/F/X)"),
        ]
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, pages),
            ) as mock_extract,
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=3)

        assert result["job_ids"] == ["111"]
        assert result["sections"]["search_results"] == (
            "python in France\n1 result\nPython Developer"
        )
        assert "section_errors" not in result
        assert mock_ids.await_count == 1
        assert mock_extract.await_count == 2
        assert result["pagination"] == {
            "pages_fetched": 2,
            "next_offset": 1,
            "reason": "complete",
        }

    async def test_discarded_recommendations_do_not_warn_about_filters(self, mock_page):
        """A dropped filter on the discarded substitute page changes no result."""
        reader = _reader(mock_page)
        pages = iter(
            [
                extracted("python in Berlin\n1 result\nPython Developer"),
                extracted("Jobs you may be interested in\nMLOps Engineer (H/F/X)"),
            ]
        )
        calls = 0

        async def navigate_page(url, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                navigate(mock_page, url)
            else:
                navigate(
                    mock_page,
                    "https://www.linkedin.com/jobs/search/?keywords=python&start=1",
                )
            return captured(mock_page, next(pages))

        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=navigate_page,
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", location="Berlin", max_pages=2)

        assert result["job_ids"] == ["111"]
        assert result["sections"]["search_results"] == (
            "python in Berlin\n1 result\nPython Developer"
        )
        assert "section_errors" not in result
        assert mock_ids.await_count == 1

    async def test_the_advertised_total_comes_from_the_first_page(self, mock_page):
        """Every page prints a count, and only the first answers the search.

        LinkedIn's "500+" is a lower bound, so it is reported as one.
        """
        reader = _reader(mock_page)
        pages = [
            extracted("python in France\n500+ results\nPython Developer"),
            extracted("python in France\n28 results\nData Engineer"),
        ]
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, pages),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=[["111"], ["222"]],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert result["job_ids"] == ["111", "222"]
        assert result["total"] == {"count": 500, "exact": False}

    async def test_a_page_without_a_count_reports_no_total(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [extracted("Job 1")]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert "total" not in result

    async def test_promoted_ids_are_the_flagged_results_in_order(self, mock_page):
        """Only ids the search returned, whatever else the read reports."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page, [extracted("Page 1"), extracted("Page 2")]
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=[["111", "333"], ["222"]],
            ),
            patch.object(
                reader._pages,
                "_extract_promoted_job_ids",
                new_callable=AsyncMock,
                side_effect=[["999", "111"], ["222"]],
            ) as mock_promoted,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert result["job_ids"] == ["111", "333", "222"]
        assert result["promoted_job_ids"] == ["111", "222"]
        mock_promoted.assert_awaited_with("Promoted")

    async def test_no_promoted_results_is_an_empty_list(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [extracted("Page 1")]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_extract_promoted_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["promoted_job_ids"] == []

    async def test_a_failed_promoted_read_keeps_the_results(self, mock_page):
        """An empty list would claim nothing was promoted, so the key goes."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [extracted("Page 1")]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_extract_promoted_job_ids",
                new_callable=AsyncMock,
                side_effect=PatchrightError("Execution context was destroyed"),
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == ["111"]
        assert result["sections"]["search_results"] == "Page 1"
        assert "promoted_job_ids" not in result

    async def test_a_failed_promoted_read_on_a_later_page_drops_the_key(
        self, mock_page
    ):
        """A list covering only the pages that answered reads as complete.

        The failed page's jobs would then pass for jobs nobody promoted.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page, [extracted("Page 1"), extracted("Page 2")]
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=[["111"], ["222"]],
            ),
            patch.object(
                reader._pages,
                "_extract_promoted_job_ids",
                new_callable=AsyncMock,
                side_effect=[
                    ["111"],
                    PatchrightError("Execution context was destroyed"),
                ],
            ) as mock_promoted,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        assert result["job_ids"] == ["111", "222"]
        assert mock_promoted.await_count == 2
        assert "promoted_job_ids" not in result

    async def test_reads_the_requested_stage(self, mock_page):
        reader = _reader(mock_page)
        urls_visited: list[str] = []
        navigate = self._navigating(mock_page, [extracted("Applied Job 1")])

        async def mock_extract(url, *args, **kwargs):
            urls_visited.append(url)
            return await navigate(url)

        with (
            patch.object(
                reader._pages, "_extract_saved_jobs_page", side_effect=mock_extract
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1, stage="applied")

        assert urls_visited == ["https://www.linkedin.com/jobs-tracker/?stage=applied"]
        assert result["job_ids"] == ["111"]

    async def test_a_dropped_stage_is_reported_not_returned(self, mock_page):
        """A tracker that lost ``?stage=`` shows the saved tab.

        Returning it would hand saved jobs back as applied ones.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("Saved Job 1")],
                    lands_on="https://www.linkedin.com/jobs-tracker/",
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch.object(
                reader._navigator, "_raise_if_auth_barrier", new_callable=AsyncMock
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1, stage="applied")

        assert result["job_ids"] == []
        assert result["sections"] == {}
        assert "saved_jobs" in result["section_errors"]
        mock_ids.assert_not_awaited()

    async def test_a_stage_lost_while_counting_pages_is_not_returned(self, mock_page):
        """The page count is read after the landing check, and can move the page.

        On page one there is no ``start`` for the offset check to fail on, so
        only the stage says the saved tab is now the one being read.
        """
        reader = _reader(mock_page)

        async def count_pages_and_move():
            mock_page.url = "https://www.linkedin.com/jobs-tracker/"
            return None

        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                side_effect=self._navigating(mock_page, [extracted("Applied Job 1")]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                side_effect=count_pages_and_move,
            ),
            patch.object(
                reader._navigator, "_raise_if_auth_barrier", new_callable=AsyncMock
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1, stage="applied")

        assert result["job_ids"] == []
        assert result["sections"] == {}
        assert "saved_jobs" in result["section_errors"]
        mock_ids.assert_not_awaited()

    async def test_a_login_redirect_raises_an_auth_error(self, mock_page):
        """A login wall reached mid-search is an expired session.

        Its text used to come back under `search_results`, with the login
        page's own references beside it, so the caller could not tell it from
        a search that found those words. A section error is not enough
        either: only the auth error starts the relogin the tool has.
        """
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/uas/login"
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(
                    mock_page,
                    extracted(
                        "Login page content",
                        [
                            {
                                "kind": "person",
                                "url": "/in/testuser/",
                                "text": "Test User",
                            }
                        ],
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            with pytest.raises(AuthenticationError, match="--login"):
                await reader.search_jobs("python", max_pages=2)

        mock_ids.assert_not_awaited()

    async def test_a_plain_redirect_is_reported_not_returned(self, mock_page):
        """Anything else that is not the search page is dropped and diagnosed.

        Keeping the landing page's text and references handed a page that is
        not the search back under `search_results`, carrying whatever links
        it held. An empty result with nothing beside it is not an option
        either: that is what an exhausted search looks like.
        """
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/feed/"
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(
                    mock_page,
                    extracted(
                        "Feed content",
                        [
                            {
                                "kind": "person",
                                "url": "/in/testuser/",
                                "text": "Test User",
                            }
                        ],
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=2)

        mock_ids.assert_not_awaited()
        assert result["job_ids"] == []
        assert "search_results" not in result["sections"]
        assert "references" not in result
        assert "search_results" in result["section_errors"]
        assert "pagination" not in result

    async def test_rate_limited_skips_ids_and_text(self, mock_page):
        """Rate-limited pages should yield no IDs or text."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted(RATE_LIMITED_SECTION_TEXT)),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["job_ids"] == []
        assert result["sections"] == {}
        assert result["section_errors"]["search_results"]["error_type"] == "rate_limit"
        mock_ids.assert_not_awaited()
        assert "pagination" not in result

    async def test_rate_limit_wins_over_an_unexpected_landing(self, mock_page):
        """The specific diagnosis survives a simultaneous route failure."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted(RATE_LIMITED_SECTION_TEXT)],
                    lands_on="https://www.linkedin.com/feed/",
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100"],
            ) as mock_ids,
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["section_errors"]["search_results"]["error_type"] == (
            "rate_limit"
        )
        mock_ids.assert_not_awaited()

    async def test_extraction_error_wins_over_a_dropped_query(self, mock_page):
        """A classified extraction failure must not become a route warning."""
        failure = {
            "error_type": "navigation_error",
            "error_message": "the search page did not load",
        }
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(
                    mock_page,
                    [extracted("", error=failure)],
                    lands_on="https://www.linkedin.com/jobs/search-results/",
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100"],
            ) as mock_ids,
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        assert result["section_errors"]["search_results"] == failure
        mock_ids.assert_not_awaited()

    async def test_every_returned_id_carries_exactly_one_job_reference(self, mock_page):
        """One canonical reference per id, whichever way the DOM described it.

        The rail names four jobs. Two arrive with anchors, one of those twice
        under different labels, and two arrive with none at all. The answer
        has to be four job references in rail order, so a lost synthesis, a
        surviving duplicate or a pane job leaking in all show up here rather
        than as a reference count that happens to match.
        """
        reader = _reader(mock_page)
        page = extracted(
            "Job results",
            [
                {"kind": "job", "url": "/jobs/view/222/", "text": "Two"},
                {"kind": "job", "url": "/jobs/view/111/", "text": "One"},
                {"kind": "job", "url": "/jobs/view/222/", "text": "Two again"},
                {"kind": "job", "url": "/jobs/view/999/", "text": "Detail pane"},
            ],
        )
        with (
            patch.object(
                reader._pages,
                "_extract_search_page",
                side_effect=self._navigating(mock_page, [page]),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111", "222", "333", "444"],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.search_jobs("python", max_pages=1)

        references = result["references"]["search_results"]
        jobs = [reference for reference in references if reference["kind"] == "job"]
        assert result["job_ids"] == ["111", "222", "333", "444"]
        assert [reference["url"] for reference in jobs] == [
            "/jobs/view/222/",
            "/jobs/view/111/",
            "/jobs/view/333/",
            "/jobs/view/444/",
        ]
        # The first anchor for an id is the one kept. Asserted on the label
        # because the final dedupe would collapse a second emission anyway,
        # and collapsing prefers the *longer* text: without the per-page
        # guard this reads "Two again" while the count still says four.
        assert jobs[0]["text"] == "Two"
        assert jobs[2] == {"kind": "job", "url": "/jobs/view/333/"}


class TestSearchJobsDismiss:
    """search_jobs dismissing the `dismiss_ids` cards it meets, in place."""

    @pytest.fixture(autouse=True)
    def _set_search_url(self, mock_page):
        mock_page.url = "https://www.linkedin.com/jobs/search/?keywords=python"

    @staticmethod
    async def _search(mock_page, pages, outcomes, *, events=None, sleep=None, **kwargs):
        """Run a search over ``pages`` of ids, answering dismissals from
        ``outcomes`` (a job id to an outcome or an exception to raise).

        ``pages`` is a list of each page's ids, or a function answering a
        page's ids from its URL and the events so far, which then asks for
        ``max_pages`` too. ``events`` receives each page navigation and each
        dismissal in order.
        """
        reader = _reader(mock_page)
        events = [] if events is None else events
        if callable(pages):
            listing = pages
            ids = iter(lambda: listing(mock_page.url, events), None)
        else:
            ids = iter(pages)
            kwargs.setdefault("max_pages", len(pages))
        page_count = count(1)

        async def page_read(url, *args, **kw):
            navigate(mock_page, url)
            events.append(("page", url))
            return captured(mock_page, extracted(f"Page {next(page_count)}"))

        async def dismiss(job_id, deadline=None):
            events.append(("dismiss", job_id))
            outcome = outcomes.get(job_id, "dismissed")
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with (
            patch.object(reader._pages, "_extract_search_page", side_effect=page_read),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(ids),
            ),
            patch.object(
                reader._pages,
                "_extract_promoted_job_ids",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch.object(
                reader._pages,
                "_get_total_search_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch.object(
                reader._pages, "dismiss_listed_card", side_effect=dismiss
            ) as dismiss_mock,
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new=sleep or AsyncMock(),
            ),
        ):
            result = await reader.search_jobs("python", **kwargs)
        return result, dismiss_mock

    async def test_known_jobs_are_dismissed_on_the_page_they_are_read_from(
        self, mock_page
    ):
        events: list = []
        result, _ = await self._search(
            mock_page,
            [["111", "222"], ["333", "444"]],
            {"444": "already_dismissed"},
            events=events,
            dismiss_ids=["/jobs/view/222/", "444", "999"],
        )

        assert [e[0] if e[0] == "page" else e for e in events] == [
            "page",
            ("dismiss", "222"),
            "page",
            ("dismiss", "444"),
        ]
        assert result["dismissed"] == {"222": "dismissed", "444": "already_dismissed"}
        # The dismissed cards stay in place, so the ids read from the pages
        # stand; the next load leaves both out, so the offset is two lower.
        assert result["job_ids"] == ["111", "222", "333", "444"]
        assert result["pagination"]["next_offset"] == 2

    @pytest.mark.parametrize("outcome", ["dismissed", "not_dismissed"])
    async def test_no_job_is_lost_behind_a_dismissed_one(self, mock_page, outcome):
        """LinkedIn leaves a dismissed job out of every later load.

        A fake search of nine jobs, three a page, that leaves out every job
        clicked before a load, including one whose undo state never showed.
        The next page and the offset a later call resumes from both step back
        over what left the list, so the two calls between them read every job.
        """
        listing = [str(100 + n) for n in range(9)]
        events: list = []

        def page_ids(url, events):
            gone = {e[1] for e in events if e[0] == "dismiss"}
            start = int(parse_qs(urlparse(url).query).get("start", ["0"])[0])
            return [jid for jid in listing if jid not in gone][start : start + 3]

        first, _ = await self._search(
            mock_page,
            page_ids,
            {"100": outcome, "101": outcome},
            events=events,
            max_pages=2,
            dismiss_ids=["100", "101", "104"],
        )
        rest, _ = await self._search(
            mock_page,
            page_ids,
            {},
            events=events,
            max_pages=5,
            start=first["pagination"]["next_offset"],
        )

        assert first["job_ids"] == ["100", "101", "102", "103", "104", "105"]
        assert first["dismissed"] == {
            "100": outcome,
            "101": outcome,
            "104": "dismissed",
        }
        assert first["pagination"]["next_offset"] == 3
        assert rest["job_ids"] == ["106", "107", "108"]

    async def test_a_page_of_failed_dismissals_does_not_end_the_search(self, mock_page):
        """Every click on a full page failed, and the jobs stayed listed.

        The offset steps back over all of them, so the next load repeats the
        page. That repeat is passed, not read as the list's end, and the
        search reaches the jobs behind it; a page repeating with no
        step-back still stops.
        """
        listing = [str(100 + n) for n in range(9)]

        def page_ids(url, events):
            start = int(parse_qs(urlparse(url).query).get("start", ["0"])[0])
            return listing[start : start + 3]

        first = listing[:3]
        result, dismiss = await self._search(
            mock_page,
            page_ids,
            dict.fromkeys(first, "not_dismissed"),
            max_pages=4,
            dismiss_ids=first,
        )

        assert dismiss.await_count == 3
        assert result["job_ids"] == listing
        assert result["pagination"] == {
            "pages_fetched": 4,
            "next_offset": 9,
            "reason": "max_pages",
        }

        # Only one repeat is passed: past it, a list that has ended still ends.
        result, _ = await self._search(
            mock_page,
            page_ids,
            dict.fromkeys(listing[6:], "not_dismissed"),
            max_pages=7,
            dismiss_ids=listing[6:],
        )
        assert result["job_ids"] == listing
        assert result["pagination"]["reason"] == "no_new_ids"
        assert result["pagination"]["pages_fetched"] == 5

        result, _ = await self._search(
            mock_page,
            lambda url, events: listing[:3],
            {},
            max_pages=3,
        )
        assert result["pagination"]["reason"] == "no_new_ids"
        assert result["pagination"]["pages_fetched"] == 2

    async def test_without_dismiss_ids_nothing_is_dismissed_or_reported(
        self, mock_page
    ):
        result, dismiss = await self._search(mock_page, [["111"]], {})

        dismiss.assert_not_awaited()
        assert "dismissed" not in result

    async def test_no_known_job_met_is_an_empty_report(self, mock_page):
        result, dismiss = await self._search(
            mock_page, [["111"]], {}, dismiss_ids=["999"]
        )

        dismiss.assert_not_awaited()
        assert result["dismissed"] == {}

    async def test_a_job_met_twice_is_dismissed_once(self, mock_page):
        result, dismiss = await self._search(
            mock_page, [["111", "222"], ["222", "333"]], {}, dismiss_ids=["222"]
        )

        assert dismiss.await_count == 1
        assert result["dismissed"] == {"222": "dismissed"}

    async def test_clicks_past_the_cap_are_skipped(self, mock_page):
        """Only clicks count: a card already dismissed costs none."""
        ids = [str(100 + n) for n in range(13)]
        result, dismiss = await self._search(
            mock_page,
            [ids],
            {"100": "already_dismissed", "101": "no_button", "102": "not_dismissed"},
            dismiss_ids=ids,
        )

        assert dismiss.await_count == 12
        assert [result["dismissed"][jid] for jid in ids[:3]] == [
            "already_dismissed",
            "no_button",
            "not_dismissed",
        ]
        assert set(result["dismissed"][jid] for jid in ids[3:11]) == {"dismissed"}
        assert result["dismissed"]["111"] == "dismissed"
        assert result["dismissed"]["112"] == "skipped_cap"

    async def test_clicks_are_spaced_by_the_navigation_delay(self, mock_page):
        sleep = AsyncMock()
        await self._search(
            mock_page,
            [["111", "222", "333"]],
            {"111": "already_dismissed"},
            sleep=sleep,
            dismiss_ids=["111", "222", "333"],
        )

        # 111 clicked nothing, so only the click after 222's waits.
        assert sleep.await_args_list == [((jobs_module.NAV_DELAY,),)]

    async def test_a_spent_budget_skips_the_dismissals(self, mock_page):
        result, dismiss = await self._search(
            mock_page, [["111"]], {}, dismiss_ids=["111"], tool_timeout=0.0
        )

        dismiss.assert_not_awaited()
        assert result["job_ids"] == ["111"]
        assert result["dismissed"] == {"111": "skipped_time_budget"}

    async def test_every_dismissal_ends_at_the_search_budget(self, mock_page):
        """The tool timeout must not land inside a dismissal and take the
        pages already gathered, so each one is handed the budget's end."""
        before = time.monotonic()
        result, dismiss = await self._search(
            mock_page, [["111"]], {}, dismiss_ids=["111"], tool_timeout=10.0
        )
        after = time.monotonic()

        (job_id, deadline), _ = dismiss.await_args
        assert job_id == "111"
        budget = 10.0 * jobs_module.SEARCH_TIMEOUT_FRACTION
        assert before + budget <= deadline <= after + budget
        assert result["dismissed"] == {"111": "dismissed"}

    async def test_a_dismissal_with_no_room_for_its_spacing_is_skipped(self, mock_page):
        """The first click fits the budget; the second also needs the
        navigation delay before it, which the budget no longer holds."""
        timeout = (
            jobs_module.DISMISS_CLICK_RESERVE + jobs_module.NAV_DELAY / 2
        ) / jobs_module.SEARCH_TIMEOUT_FRACTION
        sleep = AsyncMock()
        result, dismiss = await self._search(
            mock_page,
            [["111", "222"]],
            {},
            sleep=sleep,
            dismiss_ids=["111", "222"],
            tool_timeout=timeout,
        )

        assert dismiss.await_count == 1
        sleep.assert_not_awaited()
        assert result["dismissed"] == {"111": "dismissed", "222": "skipped_time_budget"}

    async def test_a_card_the_deadline_left_no_time_for_is_skipped(self, mock_page):
        result, _ = await self._search(
            mock_page, [["111"]], {"111": "out_of_time"}, dismiss_ids=["111"]
        )

        assert result["dismissed"] == {"111": "skipped_time_budget"}
        # Nothing was clicked, so the next page keeps its offset.
        assert result["pagination"]["next_offset"] == 1

    async def test_a_card_not_found_reports_no_button(self, mock_page):
        result, _ = await self._search(
            mock_page, [["111"]], {"111": "absent"}, dismiss_ids=["111"]
        )

        assert result["dismissed"] == {"111": "no_button"}

    async def test_a_failed_dismissal_keeps_the_search(self, mock_page):
        result, _ = await self._search(
            mock_page,
            [["111", "222"], ["333"]],
            {"111": PlaywrightTimeoutError("click timed out")},
            dismiss_ids=["111", "222"],
        )

        assert result["dismissed"] == {"111": "not_dismissed", "222": "dismissed"}
        assert result["job_ids"] == ["111", "222", "333"]
        assert "section_errors" not in result

    async def test_an_auth_barrier_while_dismissing_raises(self, mock_page):
        with pytest.raises(AuthenticationError):
            await self._search(
                mock_page,
                [["111"]],
                {"111": AuthenticationError("signed out")},
                dismiss_ids=["111"],
            )

    async def test_an_invalid_id_is_refused_before_any_page(self, mock_page):
        events: list = []
        with pytest.raises(LinkedInOperationError):
            await self._search(
                mock_page, [["111"]], {}, events=events, dismiss_ids=["nope"]
            )
        assert events == []


class TestGetSavedJobs:
    """Tests for get_saved_jobs with job ID extraction and pagination."""

    @pytest.fixture(autouse=True)
    def _set_saved_jobs_url(self, mock_page):
        mock_page.url = "https://www.linkedin.com/jobs-tracker/?stage=saved"

    @staticmethod
    def _navigating(mock_page, texts, *, lands_on=None):
        """A page double that moves `page.url` the way a navigation does.

        Leaving it fixed makes every page look like the first one, which the
        route guard reads. `lands_on` is the address LinkedIn answers with,
        for a redirect somewhere else.
        """
        supply = iter(texts)

        async def navigate(url, *args, **kwargs):
            mock_page.url = lands_on or url
            return captured(mock_page, next(supply))

        return navigate

    @staticmethod
    @contextmanager
    def _paged(reader, mock_page, pages, *, moves=None, lands_on=None):
        """Serve ``pages``: the first by address, the rest through the pager.

        The tracker has no address for a later page, so every page after the
        first is a pager click followed by a read of the page it left behind.
        ``moves`` is what the pager answers, one per later page by default.
        """
        later = iter(pages[1:])
        answers = iter(moves if moves is not None else ["advanced"] * (len(pages) - 1))

        async def shown(*args, **kwargs):
            return captured(mock_page, next(later))

        async def advance(page_number):
            return next(answers, "exhausted")

        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                side_effect=TestGetSavedJobs._navigating(
                    mock_page, pages[:1], lands_on=lands_on
                ),
            ) as navigated,
            patch.object(
                reader._pages, "advance_tracker_page", side_effect=advance
            ) as advanced,
            patch.object(reader._pages, "read_shown_tracker_page", side_effect=shown),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            yield navigated, advanced

    async def test_returns_job_ids(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Saved Job 1\nSaved Job 2")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111", "222"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1)

        assert result["job_ids"] == ["111", "222"]
        assert "saved_jobs" in result["sections"]
        assert result["url"] == "https://www.linkedin.com/jobs-tracker/?stage=saved"

    async def test_a_foreign_host_is_not_the_saved_jobs_list(self, mock_page):
        """A substring test accepts any origin serving this path.

        An interstitial or captive portal carrying a single `/jobs/view/`
        anchor would then come back as the account's saved jobs, with no
        `section_errors` to say otherwise, which is a stranger's page
        presented as the user's own list.
        """
        mock_page.url = "https://interstitial.example/my-items/saved-jobs/"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Captive portal")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["999"],
            ) as ids,
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1)

        assert result["job_ids"] == []
        assert "saved_jobs" not in result["sections"]
        assert "references" not in result
        assert "saved_jobs" in result["section_errors"]
        ids.assert_not_called()

    async def test_returns_references(self, mock_page):
        """References are keyed by the section name, per the return contract."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(
                    mock_page,
                    extracted(
                        "Job 1",
                        [{"kind": "job", "url": "/jobs/view/111/", "text": "Job 1"}],
                    ),
                ),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1)

        assert result["references"] == {
            "saved_jobs": [{"kind": "job", "url": "/jobs/view/111/", "text": "Job 1"}]
        }

    async def test_page_texts_joined_with_separator(self, mock_page):
        """Multi-page text is joined so the caller can tell pages apart."""
        reader = _reader(mock_page)
        id_pages = iter([["100"], ["200"]])
        with (
            self._paged(
                reader, mock_page, [extracted("page one"), extracted("page two")]
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=2,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=2)

        assert result["sections"]["saved_jobs"] == "page one\n---\npage two"

    async def test_later_pages_are_clicked_out_of_the_pager(self, mock_page):
        """The tab is opened once, and its pager serves every page after it.

        `/jobs-tracker/?start=10` lands on `/jobs-tracker/` (measured
        2026-08-21), so an address cannot ask for a later page and the
        numbered buttons under the list are what reaches one.
        """
        reader = _reader(mock_page)
        id_pages = iter([["100", "200"], ["300"], ["400"]])
        with (
            self._paged(reader, mock_page, [extracted("page text")] * 3) as (
                navigated,
                advanced,
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=3)

        assert result["job_ids"] == ["100", "200", "300", "400"]
        assert [call.args[0] for call in navigated.await_args_list] == [
            "https://www.linkedin.com/jobs-tracker/?stage=saved"
        ]
        assert [call.args[0] for call in advanced.await_args_list] == [2, 3]

    async def test_early_stop_no_new_ids(self, mock_page):
        reader = _reader(mock_page)
        id_pages = iter([["100"], ["100"]])
        with (
            self._paged(reader, mock_page, [extracted("text")] * 2) as (_, advanced),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=5)

        assert result["job_ids"] == ["100"]
        # Stops on the repeat page rather than exhausting max_pages
        assert advanced.await_count == 1

    async def test_a_picker_without_main_is_an_auth_error(self, mock_page):
        """The picker keeps the list's address, so the route guard clears it.

        Served in place of the list it carries that page's URL and its title,
        and the guard below compares exactly those. Missing `<main>` is what
        is left, and an emptied list has none either, so the barrier check has
        to decide it.
        """
        mock_page.url = "https://www.linkedin.com/jobs-tracker/"
        mock_page.wait_for_selector = AsyncMock(
            side_effect=PlaywrightTimeoutError("no main")
        )
        reader = _reader(mock_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value="account picker: #rememberme-div",
            ),
            pytest.raises(AuthenticationError, match="--login"),
        ):
            await reader.get_saved_jobs(max_pages=1)

    async def test_a_redirect_while_scrolling_the_list_is_an_auth_error(
        self, mock_page
    ):
        """A navigation destroys the scroll's context, and that error is generic.

        Turned straight into a section diagnostic it hands the caller an empty
        list, leaves the browser registered and offers no relogin, so the next
        call meets the same checkpoint.
        """
        mock_page.url = "https://www.linkedin.com/jobs-tracker/"

        async def redirect(page, **kwargs):
            # The address lands after the raise, which is what `page.url` does:
            # measured 20 times out of 20, the URL sampled the moment an
            # evaluate is destroyed is still the page that was left.
            async def land() -> None:
                await asyncio.sleep(0.05)
                navigate(mock_page, "https://www.linkedin.com/checkpoint/challenge/")

            asyncio.get_running_loop().create_task(land())
            # The class patchright raises for this, measured: an `Error`,
            # not a `RuntimeError`. Keeping the double on the real one stops
            # a handler from being narrowed to a class that never arrives.
            raise PatchrightError(
                "Page.evaluate: Execution context was destroyed, "
                "most likely because of a navigation."
            )

        reader = _reader(mock_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.job_pages.scroll_to_bottom",
                side_effect=redirect,
            ),
            pytest.raises(AuthenticationError, match="--login"),
        ):
            await reader.get_saved_jobs(max_pages=1)

    async def test_a_blank_foreign_page_is_not_an_empty_list(self, mock_page):
        """An empty page returned before the route is judged says nothing.

        A captive portal or interstitial that renders no text broke the loop
        ahead of the guard, so the call came back with no sections, no ids and
        no `section_errors`, which is exactly what an account with nothing
        saved looks like.
        """
        mock_page.url = "https://interstitial.example/blank"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("")),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1)

        assert result["job_ids"] == []
        assert "saved_jobs" in result["section_errors"]

    async def test_an_empty_list_is_still_an_empty_list(self, mock_page):
        """An account with nothing saved renders nothing, and that is not an error."""
        mock_page.url = "https://www.linkedin.com/jobs-tracker/"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("")),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1)

        assert result["job_ids"] == []
        assert "section_errors" not in result

    async def test_a_pager_that_will_not_move_stops_the_list(self, mock_page):
        """A page the pager would not show ends the list, and says so.

        The tab has more jobs than the pages read, and nothing in a short
        list says that by itself: an account with eleven saved jobs would get
        ten back and read as an account with ten.
        """
        reader = _reader(mock_page)
        with (
            self._paged(
                reader, mock_page, [extracted("the list")], moves=["stalled"]
            ) as (_, advanced),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[str(100 + index) for index in range(10)],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=3)

        assert result["sections"]["saved_jobs"] == "the list"
        assert advanced.await_count == 1
        assert (
            result["section_errors"]["saved_jobs"]["error_type"] == "pagination_stopped"
        )

    async def test_a_tab_of_one_page_ends_without_an_error(self, mock_page):
        """A tab that fits on one page renders no pager, and that is the end."""
        reader = _reader(mock_page)
        with (
            self._paged(reader, mock_page, [extracted("the list")], moves=["unpaged"]),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100", "200"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=3)

        assert result["job_ids"] == ["100", "200"]
        assert "section_errors" not in result

    async def test_a_full_page_with_no_pager_is_reported(self, mock_page):
        """Ten jobs and no pager is a pager that was not read, not an end.

        LinkedIn shows one whenever the tab holds more than a page, so its
        absence under a full page is the reader missing it.
        """
        reader = _reader(mock_page)
        with (
            self._paged(reader, mock_page, [extracted("the list")], moves=["unpaged"]),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[str(100 + index) for index in range(10)],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=3)

        assert (
            result["section_errors"]["saved_jobs"]["error_type"] == "pagination_stopped"
        )

    async def test_a_full_page_the_tab_count_covers_ends_quietly(self, mock_page):
        """Ten jobs, no pager and a tab reading "Applied · 10" is the whole tab."""
        reader = _reader(mock_page)
        with (
            self._paged(
                reader,
                mock_page,
                [extracted("Saved · 0\nApplied · 10\nthe list")],
                moves=["unpaged"],
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=[str(100 + index) for index in range(10)],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=3, stage="applied")

        assert len(result["job_ids"]) == 10
        assert "section_errors" not in result

    async def test_a_tab_that_runs_out_of_pages_ends_quietly(self, mock_page):
        """The pager offering no page three is the whole tab, read."""
        reader = _reader(mock_page)
        id_pages = iter([["100"], ["200"]])
        with (
            self._paged(
                reader,
                mock_page,
                [extracted("page one"), extracted("page two")],
                moves=["advanced", "exhausted"],
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=5)

        assert result["job_ids"] == ["100", "200"]
        assert "section_errors" not in result

    async def test_stops_at_total_pages(self, mock_page):
        """The pager's page count caps pagination below max_pages."""
        reader = _reader(mock_page)
        id_pages = iter([["100"], ["200"], ["300"]])
        with (
            self._paged(reader, mock_page, [extracted("text")] * 3) as (_, advanced),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=2,
            ) as mock_total_pages,
        ):
            result = await reader.get_saved_jobs(max_pages=10)

        # Both pages the pager reports, and no more.
        assert advanced.await_count == 1
        assert mock_total_pages.await_count == 1
        assert result["job_ids"] == ["100", "200"]

    async def test_rate_limited_page_keeps_earlier_pages(self, mock_page):
        """A rate-limited later page stops pagination without losing page 1.

        Matches the sibling behaviour of ``search_jobs``: the sentinel page
        contributes no text, and the reason pagination stopped is reported so
        the caller can tell "LinkedIn asked us to slow down" apart from "there
        were no more pages" — which look identical otherwise.
        """
        reader = _reader(mock_page)
        with (
            self._paged(
                reader,
                mock_page,
                [extracted("first page"), extracted(RATE_LIMITED_SECTION_TEXT)],
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=3)

        assert result["job_ids"] == ["100"]
        # The blocked page contributes nothing; page 1 survives intact.
        assert result["sections"]["saved_jobs"] == "first page"
        assert result["section_errors"]["saved_jobs"]["error_type"] == "rate_limit"

    async def test_the_tracker_without_a_stage_is_the_saved_list(self, mock_page):
        """``/jobs-tracker/`` with no ``?stage=`` shows the saved tab.

        Refusing it would return an empty list whenever LinkedIn drops the
        parameter, which reads as having nothing saved.
        """
        mock_page.url = "https://www.linkedin.com/jobs-tracker/"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Saved Job 1")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["111"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=1)

        assert result["job_ids"] == ["111"]
        assert result["sections"]["saved_jobs"] == "Saved Job 1"

    async def test_a_login_redirect_raises_an_auth_error(self, mock_page):
        """A redirect to the login wall is an expired session, not a result.

        Mirrors ``search_jobs``. Returning the login page's text under
        `saved_jobs` left the dead browser registered and offered no
        relogin, so the next call walked into the same wall.
        """
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/uas/login"
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Login page content")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["999"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            with pytest.raises(AuthenticationError, match="--login"):
                await reader.get_saved_jobs(max_pages=2)

        # Never mine IDs off a page that is not the saved-jobs list.
        mock_ids.assert_not_awaited()

    async def test_a_plain_redirect_is_reported_not_returned(self, mock_page):
        """Anything else that is not the list is dropped and diagnosed.

        Keeping the landing page's text and its references handed a
        stranger's page back under `saved_jobs`, carrying whatever job links
        it happened to hold. An empty result with nothing beside it is not
        an option either: that is what an account with nothing saved looks
        like.
        """
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/feed/"
        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                new_callable=AsyncMock,
                return_value=captured(mock_page, extracted("Some other page")),
            ),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["999"],
            ) as mock_ids,
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=2)

        mock_ids.assert_not_awaited()
        assert result["job_ids"] == []
        assert "saved_jobs" not in result["sections"]
        assert "references" not in result
        assert "saved_jobs" in result["section_errors"]

    async def test_a_later_page_that_is_not_the_tab_is_dropped(self, mock_page):
        """The route guard judges a clicked page too, not just a navigated one.

        A pager click is a page change without a navigation, so the address
        is read where the click left it. A tab that answered with something
        else keeps its earlier pages and says why it stopped.
        """
        reader = _reader(mock_page)
        pages = [extracted("first page"), extracted("somewhere else")]

        async def shown(*args, **kwargs):
            mock_page.url = "https://www.linkedin.com/feed/"
            return captured(mock_page, pages[1])

        with (
            patch.object(
                reader._pages,
                "_extract_saved_jobs_page",
                side_effect=self._navigating(mock_page, pages[:1]),
            ),
            patch.object(
                reader._pages,
                "advance_tracker_page",
                new_callable=AsyncMock,
                return_value="advanced",
            ),
            patch.object(reader._pages, "read_shown_tracker_page", side_effect=shown),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                return_value=["100"],
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.jobs.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=2)

        assert result["job_ids"] == ["100"]
        assert result["sections"]["saved_jobs"] == "first page"
        assert "saved_jobs" in result["section_errors"]

    async def test_saved_references_are_capped_at_fifteen_across_pages(self, mock_page):
        """Two pages of twelve unique jobs each, and fifteen come back.

        The per-page cap is the page reader's and is proved there; this is
        the cap over the joined list, which is the only thing standing
        between a ten-page walk and a hundred references in one section.
        """
        reader = _reader(mock_page)
        pages = [
            extracted(
                f"page {page}",
                [
                    {
                        "kind": "job",
                        "url": f"/jobs/view/{page * 100 + index}/",
                        "text": f"Job {page}-{index}",
                    }
                    for index in range(12)
                ],
            )
            for page in (1, 2)
        ]
        id_pages = iter(
            [
                [str(100 + index) for index in range(12)],
                [str(200 + index) for index in range(12)],
            ]
        )
        with (
            self._paged(reader, mock_page, pages),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda *a, **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=2)

        references = result["references"]["saved_jobs"]
        assert len(references) == 15
        assert references[0]["url"] == "/jobs/view/100/"
        assert references[-1]["url"] == "/jobs/view/202/"

    async def test_a_later_page_upgrades_a_bare_saved_reference(self, mock_page):
        """The same job twice keeps the richer of the two descriptions.

        Page one names it with nothing but a URL; page two carries the label
        and the context. Deduplicating on first sight would keep the bare one
        and the whole list would read as unlabelled, which is what the caller
        gets no other signal about.
        """
        reader = _reader(mock_page)
        pages = [
            extracted("page 1", [{"kind": "job", "url": "/jobs/view/100/"}]),
            extracted(
                "page 2",
                [
                    {
                        "kind": "job",
                        "url": "/jobs/view/100/",
                        "text": "Staff Engineer",
                        "context": "saved job",
                    },
                    {"kind": "job", "url": "/jobs/view/200/", "text": "Two"},
                ],
            ),
        ]
        id_pages = iter([["100"], ["200"]])
        with (
            self._paged(reader, mock_page, pages),
            patch.object(
                reader._pages,
                "_extract_job_ids",
                new_callable=AsyncMock,
                side_effect=lambda *a, **kw: next(id_pages),
            ),
            patch.object(
                reader._pages,
                "_get_total_list_pages",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await reader.get_saved_jobs(max_pages=2)

        assert result["references"]["saved_jobs"] == [
            {
                "kind": "job",
                "url": "/jobs/view/100/",
                "text": "Staff Engineer",
                "context": "saved job",
            },
            {"kind": "job", "url": "/jobs/view/200/", "text": "Two"},
        ]


class TestDismissJob:
    """dismiss_job, over a stubbed posting and search page reader."""

    URL = (
        "https://www.linkedin.com/jobs/search/"
        "?keywords=Applied+AI+Engineer+Acme&geoId=92000000"
    )

    @staticmethod
    def _stub(reader, outcome, *listed, posting=("Applied AI Engineer", "Acme")):
        title = patch.object(
            reader._pages,
            "read_posting_title",
            new_callable=AsyncMock,
            return_value=posting,
        )
        act = patch.object(
            reader._pages,
            "dismiss_search_card",
            new_callable=AsyncMock,
            return_value=(outcome, 25),
        )
        read = patch.object(
            reader._pages,
            "search_lists_job",
            new_callable=AsyncMock,
            side_effect=list(listed),
        )
        sleep = patch(
            "linkedin_mcp_server.linkedin.jobs.asyncio.sleep", new_callable=AsyncMock
        )
        return title, act, read, sleep

    async def test_dismisses_from_a_worldwide_search_for_the_posting_and_rechecks(
        self, mock_page
    ):
        reader = _reader(mock_page)
        title, act, read, sleep = self._stub(reader, "dismissed", False)
        with title as titling, act as acting, read as reading, sleep:
            result = await reader.dismiss_job("/jobs/view/4400000201/")

        titling.assert_awaited_once_with("4400000201")
        acting.assert_awaited_once_with(self.URL, "4400000201")
        reading.assert_awaited_once_with(self.URL, "4400000201", 24)
        assert result == {
            "url": self.URL,
            "job_id": "4400000201",
            "keywords": "Applied AI Engineer Acme",
            "dismissed": True,
            "already_dismissed": False,
        }

    async def test_a_card_already_in_its_undo_state_is_already_dismissed(
        self, mock_page
    ):
        reader = _reader(mock_page)
        title, act, read, sleep = self._stub(reader, "already_dismissed")
        with title, act, read as reading, sleep:
            result = await reader.dismiss_job("123")

        reading.assert_not_awaited()
        assert result["already_dismissed"] is True

    async def test_a_job_back_after_a_reload_is_an_error(self, mock_page):
        reader = _reader(mock_page)
        title, act, read, sleep = self._stub(reader, "dismissed", True)
        with title, act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="back in the search"):
                await reader.dismiss_job("123")

    async def test_an_absent_job_names_the_search_it_ran(self, mock_page):
        reader = _reader(mock_page)
        title, act, read, sleep = self._stub(
            reader, "absent", posting=("Backend Engineer", "Globex")
        )
        with title, act, read, sleep:
            with pytest.raises(LinkedInOperationError) as raised:
                await reader.dismiss_job("4400000202")

        message = str(raised.value)
        assert "worldwide search for 'Backend Engineer Globex'" in message
        assert "already dismissed" in message
        assert "first page" in message

    @pytest.mark.parametrize(
        ("outcome", "message"),
        [
            ("no_button", "dismiss button could not be found"),
            ("not_dismissed", "did not change"),
        ],
    )
    async def test_a_dismissal_that_did_not_happen_is_an_error(
        self, mock_page, outcome, message
    ):
        reader = _reader(mock_page)
        title, act, read, sleep = self._stub(reader, outcome)
        with title, act, read as reading, sleep:
            with pytest.raises(LinkedInOperationError, match=message):
                await reader.dismiss_job("123")

        reading.assert_not_awaited()

    async def test_an_unreadable_posting_stops_before_any_search(self, mock_page):
        reader = _reader(mock_page)
        title, act, read, sleep = self._stub(reader, "dismissed", False)
        with title as titling, act as acting, read, sleep:
            titling.side_effect = LinkedInOperationError("never named")
            with pytest.raises(LinkedInOperationError, match="never named"):
                await reader.dismiss_job("123")

        acting.assert_not_awaited()


class TestSaveJob:
    """save_job, over a stubbed posting reader."""

    URL = "https://www.linkedin.com/jobs/view/4400000201/"

    @staticmethod
    def _stub(reader, *states, turned=True):
        read = patch.object(
            reader._pages,
            "read_save_control",
            new_callable=AsyncMock,
            side_effect=list(states),
        )
        click = patch.object(
            reader._pages,
            "click_save_control",
            new_callable=AsyncMock,
            return_value=turned,
        )
        sleep = patch(
            "linkedin_mcp_server.linkedin.jobs.asyncio.sleep", new_callable=AsyncMock
        )
        return read, click, sleep

    async def test_saves_from_the_posting_and_rechecks_after_a_reload(self, mock_page):
        reader = _reader(mock_page)
        read, click, sleep = self._stub(reader, "unsaved", "saved")
        with read as reading, click as clicking, sleep:
            result = await reader.save_job("/jobs/view/4400000201/")

        assert reading.await_count == 2
        reading.assert_awaited_with("4400000201", JOB_SAVE_EN_US)
        clicking.assert_awaited_once_with(JOB_SAVE_EN_US)
        assert result == {
            "url": self.URL,
            "job_id": "4400000201",
            "saved": True,
            "already_saved": False,
        }

    async def test_a_saved_posting_is_left_alone(self, mock_page):
        reader = _reader(mock_page)
        read, click, sleep = self._stub(reader, "saved")
        with read as reading, click as clicking, sleep:
            result = await reader.save_job("4400000201")

        reading.assert_awaited_once()
        clicking.assert_not_awaited()
        assert result == {
            "url": self.URL,
            "job_id": "4400000201",
            "saved": True,
            "already_saved": True,
        }

    async def test_a_control_that_did_not_turn_is_an_error(self, mock_page):
        reader = _reader(mock_page)
        read, click, sleep = self._stub(reader, "unsaved", turned=False)
        with read as reading, click, sleep:
            with pytest.raises(LinkedInOperationError, match="did not turn to Saved"):
                await reader.save_job("123")

        reading.assert_awaited_once()

    @pytest.mark.parametrize("after", ["unsaved", "absent", "ambiguous"])
    async def test_a_save_the_reload_does_not_show_is_an_error(self, mock_page, after):
        reader = _reader(mock_page)
        read, click, sleep = self._stub(reader, "unsaved", after)
        with read, click, sleep:
            with pytest.raises(LinkedInOperationError, match="after a reload"):
                await reader.save_job("123")

    @pytest.mark.parametrize(
        ("state", "message"),
        [
            ("applied", "has been applied to"),
            ("closed", "no longer accepts applications"),
            ("ambiguous", "more than one Save control"),
            ("absent", "shows no Save control"),
            ("unreadable_language", "not in English"),
        ],
    )
    async def test_a_posting_without_a_lone_save_control_is_an_error(
        self, mock_page, state, message
    ):
        reader = _reader(mock_page)
        read, click, sleep = self._stub(reader, state)
        with read, click as clicking, sleep:
            with pytest.raises(LinkedInOperationError, match=message) as raised:
                await reader.save_job("123")

        clicking.assert_not_awaited()
        assert "123" in str(raised.value)


class TestTrackerActions:
    """unsave_job and archive_job, over a stubbed tracker page reader."""

    @staticmethod
    def _stub(reader, outcome, *listings, pages_read=1):
        act = patch.object(
            reader._pages,
            "act_on_tracker_card",
            new_callable=AsyncMock,
            return_value=TrackerCardAction(outcome, pages_read),
        )
        read = patch.object(
            reader._pages,
            "read_tracker_listing",
            new_callable=AsyncMock,
            side_effect=list(listings),
        )
        sleep = patch(
            "linkedin_mcp_server.linkedin.jobs.asyncio.sleep", new_callable=AsyncMock
        )
        return act, read, sleep

    async def test_unsave_chooses_unsave_on_the_saved_tab_and_rechecks(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed", TrackerListing(False, 2))
        with act as acting, read as reading, sleep:
            result = await reader.unsave_job("/jobs/view/4400000101/")

        acting.assert_awaited_once_with(
            "saved",
            "4400000101",
            JOB_TRACKER_EN_US.unsave_item,
            JOB_TRACKER_EN_US,
            into=None,
        )
        reading.assert_awaited_once_with(
            "saved", "4400000101", JOB_TRACKER_EN_US, max_pages=1
        )
        assert result == {
            "url": "https://www.linkedin.com/jobs-tracker/?stage=saved",
            "job_id": "4400000101",
            "saved": False,
            "already_unsaved": False,
        }

    async def test_a_job_the_saved_tab_lacks_is_already_unsaved(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "absent")
        with act, read as reading, sleep:
            result = await reader.unsave_job("123")

        reading.assert_not_awaited()
        assert result["already_unsaved"] is True

    async def test_a_removal_undone_by_a_reload_is_an_error(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed", TrackerListing(True, 3))
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="back after a reload"):
                await reader.unsave_job("123")

    async def test_a_recheck_reads_as_far_as_the_action_walked(self, mock_page):
        """A card found on page three is rechecked over three pages, not ten."""
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "removed", TrackerListing(False, 30), pages_read=3
        )
        with act, read as reading, sleep:
            await reader.unsave_job("123")

        reading.assert_awaited_once_with("saved", "123", JOB_TRACKER_EN_US, max_pages=3)

    async def test_a_recheck_the_pager_cut_short_does_not_confirm_a_removal(
        self, mock_page
    ):
        """A job back on page three is not disproven by a walk stuck on page one."""
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader,
            "removed",
            TrackerListing(False, 10, pages_read=1, ended=False),
            pages_read=3,
        )
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="stopped at page 1"):
                await reader.unsave_job("123")

    async def test_a_recheck_of_a_tab_that_shrank_confirms_a_removal(self, mock_page):
        """The job was the only one on page three; the reload has two pages."""
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "removed", TrackerListing(False, 20, pages_read=2), pages_read=3
        )
        with act, read, sleep:
            result = await reader.unsave_job("123")

        assert result["already_unsaved"] is False

    async def test_an_archived_tab_the_pager_cut_short_is_not_neither_tab(
        self, mock_page
    ):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "absent", TrackerListing(False, 10, pages_read=1, ended=False)
        )
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="past page 1") as raised:
                await reader.archive_job("123")

        assert not isinstance(raised.value, InvalidReferenceError)

    @pytest.mark.parametrize(
        ("outcome", "message"),
        [
            ("beyond_first_page", "pager stopped"),
            ("no_menu", "menu could not be found"),
            ("no_item", "has no 'Unsave' item"),
            ("not_removed", "stayed in"),
        ],
    )
    async def test_an_action_that_did_not_happen_is_an_error(
        self, mock_page, outcome, message
    ):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, outcome)
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match=message):
                await reader.unsave_job("123")

    async def test_archive_chooses_archive_on_the_named_tab(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed", TrackerListing(False, 9))
        with act as acting, read as reading, sleep:
            result = await reader.archive_job("123")

        acting.assert_awaited_once_with(
            "applied",
            "123",
            JOB_TRACKER_EN_US.archive_item,
            JOB_TRACKER_EN_US,
            into=None,
        )
        reading.assert_awaited_once_with(
            "applied", "123", JOB_TRACKER_EN_US, max_pages=1
        )
        assert result == {
            "url": "https://www.linkedin.com/jobs-tracker/?stage=archived",
            "job_id": "123",
            "stage": "applied",
            "archived": True,
            "already_archived": False,
        }

    async def test_a_job_already_archived_is_found_there(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "absent", TrackerListing(True, 1))
        with act, read as reading, sleep:
            result = await reader.archive_job("123", stage="saved")

        reading.assert_awaited_once_with("archived", "123", JOB_TRACKER_EN_US)
        assert result["already_archived"] is True

    async def test_a_job_in_neither_tab_is_an_error(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "absent", TrackerListing(False, 4))
        with act, read, sleep:
            with pytest.raises(InvalidReferenceError, match="neither.*as stage"):
                await reader.archive_job("123")

    async def test_archiving_from_the_archived_tab_is_refused(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "absent")
        with act as acting, read, sleep:
            with pytest.raises(ValueError):
                await reader.archive_job("123", stage="archived")

        acting.assert_not_awaited()

    async def test_set_stage_moves_the_job_and_finds_it_in_its_new_tab(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed", TrackerListing(True, 10))
        with act as acting, read as reading, sleep:
            result = await reader.set_job_stage("/jobs/view/123/", "applied")

        acting.assert_awaited_once_with(
            "saved", "123", "Change stage", JOB_TRACKER_EN_US, into="applied"
        )
        reading.assert_awaited_once_with("applied", "123", JOB_TRACKER_EN_US)
        assert result == {
            "url": "https://www.linkedin.com/jobs-tracker/?stage=applied",
            "job_id": "123",
            "stage": "applied",
            "already_in_stage": False,
        }

    async def test_a_job_already_in_the_stage_is_found_there(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "absent", TrackerListing(True, 1))
        with act, read, sleep:
            result = await reader.set_job_stage("123", "interview", "applied")

        assert result["already_in_stage"] is True

    async def test_a_moved_job_its_new_tab_lacks_is_unconfirmed(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed", TrackerListing(False, 4))
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="not be confirmed"):
                await reader.set_job_stage("123", "applied")

    async def test_a_new_tab_that_rendered_nothing_is_read_once_more(self, mock_page):
        reader = _reader(mock_page)
        unloaded = TrackerListing(False, 0, loaded=False, ended=False)
        act, read, sleep = self._stub(
            reader, "removed", unloaded, TrackerListing(True, 1)
        )
        with act as acting, read, sleep:
            result = await reader.set_job_stage("123", "applied")

        acting.assert_awaited_once()
        assert result["already_in_stage"] is False

    async def test_a_job_in_neither_stage_names_the_argument_to_change(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "absent", TrackerListing(False, 4))
        with act, read, sleep:
            with pytest.raises(InvalidReferenceError, match="as from_stage"):
                await reader.set_job_stage("123", "applied")

    async def test_a_stage_the_dialog_did_not_take_changed_nothing(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "no_stage")
        with act, read as reading, sleep:
            with pytest.raises(LinkedInOperationError, match="Nothing was changed"):
                await reader.set_job_stage("123", "applied")

        reading.assert_not_awaited()

    async def test_a_move_to_the_stage_it_starts_from_is_refused(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed")
        with act as acting, read, sleep:
            with pytest.raises(InvalidReferenceError, match="from_stage"):
                await reader.set_job_stage("123", "saved")

        acting.assert_not_awaited()

    async def test_a_tab_the_walk_could_not_finish_asks_the_archived_tab(
        self, mock_page
    ):
        """A job already archived is gone from the tab it was archived from."""
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "beyond_first_page", TrackerListing(True, 2)
        )
        with act, read as reading, sleep:
            result = await reader.archive_job("123")

        reading.assert_awaited_once_with("archived", "123", JOB_TRACKER_EN_US)
        assert result["already_archived"] is True

    async def test_a_full_tab_and_no_archived_job_is_the_paging_error(self, mock_page):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "beyond_first_page", TrackerListing(False, 2)
        )
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="pager stopped"):
                await reader.archive_job("123")

    async def test_an_unloaded_tab_is_an_error_and_nothing_is_rechecked(
        self, mock_page
    ):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "unloaded")
        with act, read as reading, sleep:
            with pytest.raises(LinkedInOperationError, match="not have finished"):
                await reader.unsave_job("123")

        reading.assert_not_awaited()

    async def test_a_reload_that_shows_nothing_does_not_confirm_a_removal(
        self, mock_page
    ):
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "removed", TrackerListing(False, 0, loaded=False)
        )
        with act, read, sleep:
            with pytest.raises(LinkedInOperationError, match="could not be confirmed"):
                await reader.unsave_job("123")

    async def test_a_reload_proven_empty_confirms_a_removal(self, mock_page):
        """Removing the last saved job leaves a tab that counts zero."""
        reader = _reader(mock_page)
        act, read, sleep = self._stub(reader, "removed", TrackerListing(False, 0))
        with act, read, sleep:
            result = await reader.unsave_job("123")

        assert result["already_unsaved"] is False

    async def test_an_archived_tab_that_showed_nothing_is_not_neither_tab(
        self, mock_page
    ):
        """The archived tab has no count, so an empty read of it proves nothing."""
        reader = _reader(mock_page)
        act, read, sleep = self._stub(
            reader, "absent", TrackerListing(False, 0, loaded=False)
        )
        with act, read, sleep:
            with pytest.raises(
                LinkedInOperationError, match="could not be told"
            ) as raised:
                await reader.archive_job("123")

        assert not isinstance(raised.value, InvalidReferenceError)
