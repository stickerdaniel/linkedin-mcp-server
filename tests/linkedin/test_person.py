"""Tests for the person-profile workflow owner."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

import asyncio
import importlib.util

import pytest

from linkedin_mcp_server.callbacks import ProgressCallback
from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    InvalidReferenceError,
    LinkedInOperationError,
    ProxyConnectionError,
    RateLimitError,
)
from linkedin_mcp_server.linkedin import person as person_module
from linkedin_mcp_server.linkedin import text as text_module
from linkedin_mcp_server.linkedin.capture import CaptureMode, SectionCapture
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
    FilterValidationError,
    list_incomplete_section_error,
    unsettled_page_section_error,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.person import PersonReader
from linkedin_mcp_server.linkedin.profile_page import ProfilePageReader
from linkedin_mcp_server.linkedin.session import NAV_DELAY, PageSession


def _reader(page, *, message_target: Any = None) -> PersonReader:
    """Wire the person owner the way the facade does.

    The top-card read the profile URN comes from belongs to the facade until
    the message sender owns it, so the default here is what a page with no
    resolvable action answers: no target, and therefore no URN.
    """
    session = PageSession(page)
    navigator = PageNavigator(session)
    capture = SectionCapture(session, navigator, PageContentReader(session))

    async def read_message_target() -> Any:
        return SimpleNamespace(target=message_target)

    return PersonReader(
        session,
        navigator,
        capture,
        ProfilePageReader(session, read_message_target),
    )


def extracted(
    text: str,
    references: list[Reference] | None = None,
    error: dict | None = None,
) -> ExtractedSection:
    """Create an ExtractedSection for tests."""
    return ExtractedSection(text=text, references=references or [], error=error)


class TestReadPersonUrls:
    """Test that read_person visits the correct URLs per section set."""

    async def test_baseline_always_included(self, mock_page):
        """Passing only experience still visits main profile."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"experience"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert "main_profile" in result["sections"]
        assert any(u.endswith("/in/testuser/") for u in urls)
        assert any("/details/experience/" in u for u in urls)

    async def test_basic_info_only_visits_main_profile(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("profile text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"main_profile"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert len(urls) == 1
        assert urls[0].endswith("/in/testuser/")
        assert set(result["sections"]) == {"main_profile"}

    async def test_a_pasted_profile_link_reaches_the_canonical_profile_url(
        self, mock_page
    ):
        """A URL argument must be reduced before it becomes a path segment.

        Without this the navigation target is
        https://www.linkedin.com/in/https://de.linkedin.com/in/testuser, which
        LinkedIn does not serve, and the tool reports that page as a profile.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("profile text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person(
                "https://de.linkedin.com/in/testuser", {"main_profile"}
            )

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert urls == ["https://www.linkedin.com/in/testuser/"]
        assert result["url"] == "https://www.linkedin.com/in/testuser/"

    async def test_a_dot_segment_value_never_reaches_a_navigation(self, mock_page):
        # A browser resolves ../ away before the request, so this would open the
        # feed and return it as a profile.
        reader = _reader(mock_page)
        with patch.object(
            reader._capture, "capture", new_callable=AsyncMock
        ) as mock_extract:
            with pytest.raises(LinkedInOperationError):
                await reader.read_person("testuser/../../feed", {"main_profile"})
        mock_extract.assert_not_called()

    async def test_an_already_encoded_username_is_not_encoded_twice(self, mock_page):
        """get_my_profile hands over the username exactly this way.

        It reads the segment out of page.url after the /in/me/ redirect, and a
        browser reports that path percent-encoded. Escaping it again turns %D0
        into %25D0, which is a different profile path, so the own-profile read
        of any member with a non-ASCII vanity would navigate somewhere else.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("profile text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_person(
                "%D0%B0%D0%BD%D0%B4%D1%80%D0%B5%D0%B9", {"main_profile"}
            )

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert urls == [
            "https://www.linkedin.com/in/%D0%B0%D0%BD%D0%B4%D1%80%D0%B5%D0%B9/"
        ]

    async def test_read_person_returns_section_errors(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[
                    extracted("profile text"),
                    extracted("", error={"issue_template_path": "/tmp/issue.md"}),
                ],
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"posts"})

        assert result["sections"]["main_profile"] == "profile text"
        assert (
            result["section_errors"]["posts"]["issue_template_path"] == "/tmp/issue.md"
        )

    async def test_read_person_keeps_text_and_error_of_a_partial_list(self, mock_page):
        """A list cut off while loading returns its text and a warning (#590)."""
        reader = _reader(mock_page)
        warning = list_incomplete_section_error("Cut off.")
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[
                    extracted("profile text"),
                    extracted("Skills\nPython", error=warning),
                ],
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"skills"})

        assert result["sections"]["skills"] == "Skills\nPython"
        assert result["section_errors"] == {"skills": warning}

    async def test_read_person_keeps_text_and_error_of_a_page_still_loading(
        self, mock_page
    ):
        """A main page cut off while loading returns its text and a warning (#1563)."""
        reader = _reader(mock_page)
        warning = unsettled_page_section_error(15.0)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[extracted("profile text", error=warning)],
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", set())

        assert result["sections"]["main_profile"] == "profile text"
        assert result["section_errors"] == {"main_profile": warning}

    async def test_experience_education_visits_correct_urls(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person(
                "testuser", {"main_profile", "experience", "education"}
            )

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert len(urls) == 3
        assert any(u.endswith("/in/testuser/") for u in urls)
        assert any("/details/experience/" in u for u in urls)
        assert any("/details/education/" in u for u in urls)
        assert set(result["sections"]) == {"main_profile", "experience", "education"}

    async def test_all_sections_visit_all_urls(self, mock_page):
        reader = _reader(mock_page)
        all_sections = {
            "main_profile",
            "experience",
            "education",
            "interests",
            "honors",
            "volunteering",
            "languages",
            "certifications",
            "skills",
            "projects",
            "contact_info",
            "posts",
        }
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted("contact text"),
            ) as mock_overlay,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", all_sections)

        page_urls = [call.args[0] for call in mock_extract.call_args_list]
        overlay_urls = [call.args[0] for call in mock_overlay.call_args_list]
        all_urls = page_urls + overlay_urls
        # 11 full-page sections + 1 overlay (contact_info)
        assert len(page_urls) == 11
        assert len(overlay_urls) == 1
        assert [
            capture_call.kwargs["plan"].mode
            for capture_call in mock_extract.call_args_list
        ] == [
            CaptureMode.SETTLE,  # main page waits for its lazy cards (#1563)
            *([CaptureMode.DETAILS] * 7),
            CaptureMode.DETAILS | CaptureMode.WHEEL_LOAD,  # skills, issue #590
            CaptureMode.DETAILS,
            CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS,
        ]
        assert mock_overlay.call_args.kwargs["plan"].mode is CaptureMode.OVERLAY
        # Verify each expected suffix was navigated
        assert any(u.endswith("/in/testuser/") for u in all_urls)
        assert any("/details/experience/" in u for u in all_urls)
        assert any("/details/education/" in u for u in all_urls)
        assert any("/details/interests/" in u for u in all_urls)
        assert any("/details/honors/" in u for u in all_urls)
        assert any("/details/volunteering-experiences/" in u for u in all_urls)
        assert any("/details/languages/" in u for u in all_urls)
        assert any("/details/certifications/" in u for u in all_urls)
        assert any("/details/skills/" in u for u in all_urls)
        assert any("/details/projects/" in u for u in all_urls)
        assert any("/overlay/contact-info/" in u for u in overlay_urls)
        assert any("/recent-activity/all/" in u for u in all_urls)
        assert set(result["sections"]) == all_sections

    async def test_posts_visits_recent_activity(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("Post 1\nPost 2"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("test-user", {"posts"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert any("/recent-activity/all/" in url for url in urls)
        assert "posts" in result["sections"]

    async def test_certifications_visits_details_page(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("Python for Data Science\nIBM"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("test-user", {"certifications"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert any("/details/certifications/" in url for url in urls)
        assert "certifications" in result["sections"]

    async def test_volunteering_visits_details_page(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("Mentor\nCode for Portugal"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("test-user", {"volunteering"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert any("/details/volunteering-experiences/" in url for url in urls)
        assert "volunteering" in result["sections"]

    async def test_skills_visits_details_page(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("Python\nData Analysis"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("test-user", {"skills"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert any("/details/skills/" in url for url in urls)
        assert "skills" in result["sections"]

    async def test_projects_visits_details_page(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("Portfolio Website\nBuilt with React"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("test-user", {"projects"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert any("/details/projects/" in url for url in urls)
        assert "projects" in result["sections"]

    async def test_read_person_passes_max_scrolls(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_person("test-user", {"certifications"}, max_scrolls=15)

        assert [
            capture_call.kwargs["plan"].mode
            for capture_call in mock_extract.call_args_list
        ] == [CaptureMode.SETTLE, CaptureMode.DETAILS]
        for capture_call in mock_extract.call_args_list:
            assert capture_call.kwargs["plan"].max_scrolls == 15

    async def test_runtime_section_table_patch_controls_order_suffix_and_plans(
        self, mock_page
    ):
        table = {
            "main_profile": ("/patched-root/", False),
            "contact_info": ("/patched-overlay/", True),
            "experience": ("/patched-details/", False),
            "posts": ("/patched-activity/", False),
            "custom": ("/patched-custom/", False),
        }
        reader = _reader(mock_page)
        calls = []

        async def record_capture(url, section_name, plan):
            calls.append((url, section_name, plan))
            return extracted("page text")

        async def record_overlay(url, section_name, plan):
            calls.append((url, section_name, plan))
            return extracted("overlay text")

        with (
            patch.object(person_module, "PERSON_SECTIONS", table),
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=record_capture,
            ),
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                side_effect=record_overlay,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", set(table), max_scrolls=13)

        assert [section_name for _url, section_name, _plan in calls] == list(table)
        assert [
            url.removeprefix("https://www.linkedin.com/in/testuser")
            for url, _section_name, _plan in calls
        ] == [suffix for suffix, _is_overlay in table.values()]
        assert [plan.mode for _url, _section_name, plan in calls] == [
            CaptureMode.SETTLE,
            CaptureMode.OVERLAY,
            CaptureMode.DETAILS,
            CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS,
            CaptureMode.STANDARD,
        ]
        assert [plan.max_scrolls for _url, _section_name, plan in calls] == [
            13,
            13,
            13,
            13,
            13,
        ]
        assert list(result["sections"]) == list(table)


class TestReadPersonPacing:
    """The person-section walk paces gaps rather than individual captures."""

    async def test_selected_sections_are_paced_in_config_order(self, mock_page):
        reader = _reader(mock_page)
        events = []

        async def capture(_url, section_name, plan):
            events.append(("capture", section_name))
            return extracted(f"{section_name} text")

        async def overlay(_url, section_name, plan):
            events.append(("capture", section_name))
            return extracted(f"{section_name} text")

        async def delay(seconds):
            events.append(("delay", seconds))

        with (
            patch.object(reader._capture, "capture", side_effect=capture),
            patch.object(reader._capture, "_extract_overlay", side_effect=overlay),
            patch.object(PageSession, "delay", side_effect=delay),
        ):
            await reader.read_person(
                "testuser", {"main_profile", "experience", "contact_info"}
            )

        assert events == [
            ("capture", "main_profile"),
            ("delay", 2.0),
            ("capture", "experience"),
            ("delay", 2.0),
            ("capture", "contact_info"),
        ]

    @pytest.mark.parametrize(
        "requested",
        [{"main_profile"}, {"not_a_person_section"}],
        ids=["one-section", "no-recognized-section"],
    )
    async def test_a_single_selected_section_has_no_gap(self, mock_page, requested):
        reader = _reader(mock_page)
        events = []

        async def capture(_url, section_name, plan):
            events.append(("capture", section_name))
            return extracted("profile text")

        async def delay(seconds):
            events.append(("delay", seconds))

        with (
            patch.object(reader._capture, "capture", side_effect=capture),
            patch.object(PageSession, "delay", side_effect=delay),
        ):
            await reader.read_person("testuser", requested)

        assert events == [("capture", "main_profile")]

    async def test_rate_limit_stops_before_later_capture_and_gap(self, mock_page):
        reader = _reader(mock_page)
        events = []

        async def capture(_url, section_name, plan):
            events.append(("capture", section_name))
            if section_name == "experience":
                return extracted(RATE_LIMITED_SECTION_TEXT)
            return extracted(f"{section_name} text")

        async def delay(seconds):
            events.append(("delay", seconds))

        with (
            patch.object(reader._capture, "capture", side_effect=capture),
            patch.object(PageSession, "delay", side_effect=delay),
        ):
            result = await reader.read_person(
                "testuser", {"main_profile", "experience", "posts"}
            )

        assert events == [
            ("capture", "main_profile"),
            ("delay", 2.0),
            ("capture", "experience"),
        ]
        assert result["sections"] == {"main_profile": "main_profile text"}
        assert result["section_errors"]["experience"]["error_type"] == "rate_limit"

    async def test_reused_main_profile_leaves_one_gap_before_next_section(
        self, mock_page
    ):
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/in/testuser/"
        events = []

        async def reuse(_url, section_name, plan):
            events.append(("reuse", section_name))
            return extracted("profile text")

        async def capture(_url, section_name, plan):
            events.append(("capture", section_name))
            return extracted("experience text")

        async def delay(seconds):
            events.append(("delay", seconds))

        with (
            patch.object(reader._capture, "_extract_loaded_section", side_effect=reuse),
            patch.object(reader._capture, "capture", side_effect=capture),
            patch.object(PageSession, "delay", side_effect=delay),
            patch.object(
                reader._navigator, "_navigate_to_page", new_callable=AsyncMock
            ) as navigate,
        ):
            await reader.read_person(
                "testuser",
                {"main_profile", "experience"},
                main_profile_already_loaded=True,
            )

        assert events == [
            ("reuse", "main_profile"),
            ("delay", 2.0),
            ("capture", "experience"),
        ]
        navigate.assert_not_awaited()


class TestReadPersonSectionOutcomes:
    """What one section's result does to the walk and to the response."""

    async def test_references_are_grouped_by_section(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[
                    extracted(
                        "profile text",
                        [
                            {
                                "kind": "person",
                                "url": "/in/testuser/",
                                "text": "Test User",
                            }
                        ],
                    ),
                    extracted(
                        "post text",
                        [
                            {
                                "kind": "article",
                                "url": "/pulse/test-post/",
                                "text": "Test post",
                            }
                        ],
                    ),
                ],
            ),
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"posts"})

        assert result["references"] == {
            "main_profile": [
                {"kind": "person", "url": "/in/testuser/", "text": "Test User"}
            ],
            "posts": [
                {"kind": "article", "url": "/pulse/test-post/", "text": "Test post"}
            ],
        }

    async def test_error_isolation(self, mock_page):
        """One section failing doesn't block others."""

        async def extract_with_failure(url, *args, **kwargs):
            if "experience" in url:
                raise Exception("Simulated failure")
            return extracted(f"text for {url}")

        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                side_effect=extract_with_failure,
            ),
            patch(
                "linkedin_mcp_server.linkedin.person.build_issue_diagnostics",
                return_value={"issue_template_path": "/tmp/issue.md"},
            ),
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person(
                "testuser", {"main_profile", "experience", "education"}
            )

        # main_profile and education should have sections, experience should not
        assert "main_profile" in result["sections"]
        assert "education" in result["sections"]
        assert "experience" not in result["sections"]
        assert result["section_errors"]["experience"]["issue_template_path"] == (
            "/tmp/issue.md"
        )

    async def test_a_rate_limited_section_is_reported_and_stops_the_rest(
        self, mock_page
    ):
        """A throttled section is named as an error, and the walk stops there.

        Both halves matter. Returning the section as merely absent reads as
        "nothing to find" and invites the caller to try again, which is the
        opposite of what LinkedIn just asked for. And continuing to the
        remaining sections would be another navigation each, immediately after
        being told to slow down.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[
                    extracted(RATE_LIMITED_SECTION_TEXT),
                    extracted("Post text"),
                ],
            ) as mock_extract,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"posts"})

        assert "main_profile" not in result["sections"]
        assert result["section_errors"]["main_profile"]["error_type"] == "rate_limit"
        # The second section was never fetched, so its side effect is unused.
        assert mock_extract.await_count == 1
        assert "posts" not in result["sections"]

    async def test_a_failing_urn_read_cannot_bury_the_rate_limit(self, mock_page):
        """The URN read is skipped once throttled, so it cannot overwrite it.

        It runs after the section handling but inside the same try, so a
        failure there lands in the generic handler and replaces the entry with
        a diagnostic — losing the one thing this section had to report. There
        is nothing to read a URN from on a page with no content anyway.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted(RATE_LIMITED_SECTION_TEXT),
            ),
            patch.object(
                reader._profile_page,
                "_extract_profile_urn",
                new_callable=AsyncMock,
                side_effect=RuntimeError("execution context destroyed"),
            ) as mock_urn,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", set())

        mock_urn.assert_not_awaited()
        assert result["section_errors"]["main_profile"]["error_type"] == "rate_limit"

    async def test_earlier_sections_survive_a_later_rate_limit(self, mock_page):
        """Stopping early keeps what was already gathered."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[
                    extracted("Profile text"),
                    extracted(RATE_LIMITED_SECTION_TEXT),
                ],
            ),
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted(""),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"posts"})

        assert result["sections"]["main_profile"] == "Profile text"
        assert result["section_errors"]["posts"]["error_type"] == "rate_limit"


OVERLAY_ROOTS: tuple[str, ...] = ("dialog[open]", ".artdeco-modal__content")
MAIN_ROOT: tuple[str, ...] = ("main",)
# The main page's settle wait under the fake browser: no lazy component fetch
# ever starts, so it polls until _SETTLE_FIRST_FETCH (8 polls, the 8th already
# quiet), then one more quiet poll: 4.5 s in 0.5 s steps.
SETTLE_WAIT: list[tuple[str, Any]] = [("delay", 0.5)] * 9
# Main page already loaded (get_my_profile): no tracker, three quiet seconds.
SETTLE_WAIT_LOADED: list[tuple[str, Any]] = [("delay", 0.5)] * 6
NOISE_ONLY = (
    "More profiles for you\n\n"
    "You've approached your profile search limit\n\n"
    "About\nAccessibility\nTalent Solutions"
)
PROFILE_TEXT = "Ada Lovelace\nAnalyst at Engines Ltd"


def _root(text: str, href: str | None = None, *, source: str = "root") -> dict:
    """One answer of the shared root read, optionally with a single anchor."""
    references = []
    if href is not None:
        references.append(
            {
                "href": href,
                "text": "Linked profile",
                "aria_label": "",
                "title": "",
                "heading": "",
                "in_article": False,
                "in_nav": False,
                "in_footer": False,
            }
        )
    return {"source": source, "text": text, "references": references}


def _missing_root(overlay_url: str) -> dict[str, str]:
    return {
        "error_type": "OverlayRootNotFoundError",
        "error_message": (
            "No overlay root (dialog[open] or .artdeco-modal__content) matched "
            f"on {overlay_url}; no underlying-page text or links were returned "
            "for contact_info"
        ),
    }


class TestMissingContactOverlay:
    """A missing contact overlay through the real capture, with the browser mocked.

    Only navigation, the rate-limit read, scrolling and the root read are
    stood in for. Everything between them, the retry, the error conversion and
    the section walk, is the production path.
    """

    @staticmethod
    @contextmanager
    def browser(
        reader: PersonReader,
        mock_page,
        pages: dict[str, dict[tuple[str, ...], list[dict]]],
        events: list[tuple[str, Any]],
        redirects: dict[str, str] | None = None,
    ):
        """Answer each root read from the page last navigated to."""
        pages = {
            url: {k: list(v) for k, v in reads.items()} for url, reads in pages.items()
        }
        current = {"url": mock_page.url}

        async def navigate(url: str) -> None:
            events.append(("goto", url))
            current["url"] = (redirects or {}).get(url, url)

        async def evaluate(script, *args, **kwargs):
            if "MAX_REFERENCE_ANCHORS" not in script:
                return None
            selectors = tuple(args[0]["selectors"])
            return pages[current["url"]][selectors].pop(0)

        async def delay(seconds: float) -> None:
            events.append(("delay", seconds))

        mock_page.evaluate = AsyncMock(side_effect=evaluate)
        diagnostic_failure = PermissionError("diagnostic directory is unwritable")
        boundaries = (
            patch.object(reader._navigator, "_navigate_to_page", side_effect=navigate),
            patch.object(PageSession, "delay", side_effect=delay),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.capture.build_issue_diagnostics",
                side_effect=diagnostic_failure,
            ),
            patch(
                "linkedin_mcp_server.linkedin.person.build_issue_diagnostics",
                side_effect=diagnostic_failure,
            ),
        )
        with ExitStack() as stack:
            for boundary in boundaries:
                stack.enter_context(boundary)
            yield

    async def test_a_missing_overlay_is_reported_and_the_walk_continues(
        self, mock_page
    ):
        base = "https://www.linkedin.com/in/testuser"
        overlay = f"{base}/overlay/contact-info/"
        posts = f"{base}/recent-activity/all/"
        reader = _reader(mock_page)
        events: list[tuple[str, Any]] = []
        pages = {
            f"{base}/": {
                MAIN_ROOT: [
                    _root(PROFILE_TEXT, "https://www.linkedin.com/company/engines/")
                ]
            },
            overlay: {
                OVERLAY_ROOTS: [
                    _root(
                        PROFILE_TEXT,
                        "https://www.linkedin.com/in/someone-else/",
                        source="body",
                    )
                ],
                MAIN_ROOT: [
                    _root(PROFILE_TEXT, "https://www.linkedin.com/in/someone-else/")
                ],
            },
            posts: {MAIN_ROOT: [_root("Ada posted\nEngines are neat")]},
        }

        with self.browser(reader, mock_page, pages, events):
            result = await reader.read_person(
                "testuser", {"main_profile", "contact_info", "posts"}
            )

        assert events == [
            ("goto", f"{base}/"),
            *SETTLE_WAIT,
            ("delay", 2.0),
            ("goto", overlay),
            ("delay", 2.0),
            ("goto", posts),
        ]
        assert result["sections"] == {
            "main_profile": PROFILE_TEXT,
            "posts": "Ada posted\nEngines are neat",
        }
        assert "contact_info" not in result.get("references", {})
        assert result["section_errors"] == {"contact_info": _missing_root(overlay)}

    async def test_a_throttled_missing_overlay_still_stops_the_walk(self, mock_page):
        base = "https://www.linkedin.com/in/testuser"
        overlay = f"{base}/overlay/contact-info/"
        reader = _reader(mock_page)
        events: list[tuple[str, Any]] = []
        pages = {
            f"{base}/": {MAIN_ROOT: [_root(PROFILE_TEXT)]},
            overlay: {
                OVERLAY_ROOTS: [_root("Home\n" + NOISE_ONLY, source="body")] * 2,
                MAIN_ROOT: [_root(NOISE_ONLY)] * 2,
            },
            # Answered, so a walk that goes on fails on its events, not a stub.
            f"{base}/recent-activity/all/": {MAIN_ROOT: [_root("Ada posted")]},
        }

        with self.browser(reader, mock_page, pages, events):
            result = await reader.read_person(
                "testuser", {"main_profile", "contact_info", "posts"}
            )

        assert events == [
            ("goto", f"{base}/"),
            *SETTLE_WAIT,
            ("delay", 2.0),
            ("goto", overlay),
            ("delay", 5.0),
            ("goto", overlay),
        ]
        assert result["sections"] == {"main_profile": PROFILE_TEXT}
        assert "contact_info" not in result.get("references", {})
        assert result["section_errors"]["contact_info"]["error_type"] == "rate_limit"

    async def test_get_my_profile_reports_the_same_contact_error(self, mock_page):
        me = "https://www.linkedin.com/in/me/"
        profile = "https://www.linkedin.com/in/realuser/"
        overlay = "https://www.linkedin.com/in/realuser/overlay/contact-info/"
        mock_page.url = profile
        reader = _reader(mock_page)
        events: list[tuple[str, Any]] = []
        pages = {
            profile: {MAIN_ROOT: [_root(PROFILE_TEXT)]},
            overlay: {
                OVERLAY_ROOTS: [_root(PROFILE_TEXT, source="body")],
                MAIN_ROOT: [_root(PROFILE_TEXT)],
            },
        }

        with self.browser(reader, mock_page, pages, events, redirects={me: profile}):
            result = await reader.get_my_profile(sections={"contact_info"})

        assert events == [
            ("goto", me),
            *SETTLE_WAIT_LOADED,
            ("delay", 2.0),
            ("goto", overlay),
        ]
        assert result["url"] == profile
        assert result["sections"] == {"main_profile": PROFILE_TEXT}
        assert result["section_errors"] == {"contact_info": _missing_root(overlay)}


class TestReadPersonCallbacks:
    """Test that read_person invokes callbacks at each stage."""

    async def test_read_person_calls_callbacks(self, mock_page):
        reader = _reader(mock_page)
        cb = MagicMock(spec=ProgressCallback)
        cb.on_start = AsyncMock()
        cb.on_progress = AsyncMock()
        cb.on_complete = AsyncMock()
        cb.on_error = AsyncMock()

        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ),
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted("overlay text"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_person(
                "testuser", {"experience", "education"}, callbacks=cb
            )

        cb.on_start.assert_awaited_once()
        assert cb.on_start.call_args[0][0] == "person profile"

        # 3 sections: main_profile (always) + experience + education
        assert cb.on_progress.await_count == 3
        messages = [c.args[0] for c in cb.on_progress.call_args_list]
        assert messages == [
            "Read main_profile (1/3)",
            "Read experience (2/3)",
            "Read education (3/3)",
        ]
        # Last section should be at 95%
        assert cb.on_progress.call_args_list[-1].args[1] == 95

        cb.on_complete.assert_awaited_once()
        assert cb.on_complete.call_args[0][0] == "person profile"
        cb.on_error.assert_not_awaited()

    async def test_read_person_no_callbacks_by_default(self, mock_page):
        """Without callbacks, read_person works identically to before."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"main_profile"})

        assert "main_profile" in result["sections"]

    async def test_read_person_calls_on_error(self, mock_page):
        reader = _reader(mock_page)
        cb = MagicMock(spec=ProgressCallback)
        cb.on_start = AsyncMock()
        cb.on_progress = AsyncMock()
        cb.on_complete = AsyncMock()
        cb.on_error = AsyncMock()

        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=LinkedInOperationError("boom"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            with pytest.raises(LinkedInOperationError):
                await reader.read_person("testuser", {"main_profile"}, callbacks=cb)

        cb.on_start.assert_awaited_once()
        cb.on_error.assert_awaited_once()
        error_arg = cb.on_error.call_args[0][0]
        assert isinstance(error_arg, LinkedInOperationError)
        assert "boom" in str(error_arg)
        cb.on_complete.assert_not_awaited()


class TestMainProfileAlreadyLoaded:
    """Reuse path for read_person when get_my_profile already loaded the page."""

    async def test_get_my_profile_passes_already_loaded_flag(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/in/realuser/"
        with (
            patch.object(
                PageNavigator, "_navigate_to_page", new_callable=AsyncMock
            ) as nav,
            patch.object(
                reader,
                "read_person",
                new_callable=AsyncMock,
                return_value={"url": "...", "sections": {}},
            ) as read_person,
        ):
            await reader.get_my_profile(sections={"main_profile"})

        nav.assert_awaited_once_with("https://www.linkedin.com/in/me/")
        assert read_person.await_count == 1
        assert read_person.call_args.kwargs["main_profile_already_loaded"] is True

    async def test_read_person_already_loaded_skips_navigation(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/in/foo/"
        with (
            patch.object(
                reader._capture,
                "_extract_loaded_section",
                new_callable=AsyncMock,
                return_value=extracted("reused"),
            ) as loaded,
            patch.object(
                reader._capture, "capture", new_callable=AsyncMock
            ) as extract_page,
            patch.object(
                PageNavigator, "_navigate_to_page", new_callable=AsyncMock
            ) as nav,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_person(
                "foo", {"main_profile"}, main_profile_already_loaded=True
            )

        loaded.assert_awaited_once()
        extract_page.assert_not_awaited()
        nav.assert_not_awaited()

    async def test_read_person_already_loaded_url_mismatch_falls_back(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/feed/"
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("fallback"),
            ) as extract_page,
            patch.object(
                reader._capture,
                "_extract_loaded_section",
                new_callable=AsyncMock,
            ) as loaded,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_person(
                "foo", {"main_profile"}, main_profile_already_loaded=True
            )

        extract_page.assert_awaited_once()
        loaded.assert_not_awaited()

    async def test_read_person_already_loaded_rate_limit_falls_back(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = "https://www.linkedin.com/in/foo/"

        with (
            patch.object(
                reader._capture,
                "_extract_loaded_section",
                new_callable=AsyncMock,
                return_value=extracted(RATE_LIMITED_SECTION_TEXT),
            ) as loaded,
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("retry succeeded"),
            ) as extract_page,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person(
                "foo", {"main_profile"}, main_profile_already_loaded=True
            )

        loaded.assert_awaited_once()
        extract_page.assert_awaited_once()
        assert result["sections"]["main_profile"] == "retry succeeded"


class TestReadPersonProfileUrn:
    async def test_includes_profile_urn_in_result_when_found(self, mock_page):
        """read_person includes profile_urn in result when _extract_profile_urn returns a value."""
        urn = "ACoAAB1IelEBLEkqTkNbZ-a1D8mq5R-6C1ihSEk"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("profile text"),
            ),
            patch.object(
                reader._profile_page,
                "_extract_profile_urn",
                new_callable=AsyncMock,
                return_value=urn,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"main_profile"})

        assert result["profile_urn"] == urn

    async def test_omits_profile_urn_when_not_found(self, mock_page):
        """read_person omits profile_urn key when _extract_profile_urn returns None."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("profile text"),
            ),
            patch.object(
                reader._profile_page,
                "_extract_profile_urn",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_person("testuser", {"main_profile"})

        assert "profile_urn" not in result


class TestGetMyProfileAlias:
    async def test_survives_a_redirect_that_never_resolves_the_alias(self, mock_page):
        """The one caller allowed to hold "me".

        get_my_profile navigates to /in/me/ and reads the identifier back out of
        the redirect. When the redirect has not happened it still holds the
        alias, and refusing there would answer the tool that owns the alias with
        an instruction to call itself.
        """
        mock_page.url = "https://www.linkedin.com/in/me/"
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("profile text"),
            ) as mock_extract,
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_my_profile()

        # The alias survives normalization, and because the page is already on
        # it, the read reuses the loaded document instead of navigating again.
        assert result["url"] == "https://www.linkedin.com/in/me/"
        assert "main_profile" in result["sections"]
        mock_extract.assert_not_called()

    async def test_refuses_the_alias_from_an_ordinary_caller(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture, "capture", new_callable=AsyncMock
        ) as mock_extract:
            with pytest.raises(InvalidReferenceError):
                await reader.read_person("me", {"main_profile"})
        mock_extract.assert_not_called()


class TestGetSidebarProfiles:
    async def test_returns_sidebar_profiles_from_all_sections(self, mock_page):
        """Happy path: extracts profiles from all sections, merges Show all results."""
        sidebar_js_result = {
            "sections": {
                "more_profiles_for_you": ["/in/alice/", "/in/bob/"],
                "explore_premium_profiles": ["/in/carol/"],
                "people_you_may_know": ["/in/dave/"],
            },
            "showAllUrls": {
                "more_profiles_for_you": "https://www.linkedin.com/search/results/people/?keywords=test",
            },
        }
        show_all_js_result = ["/in/alice/", "/in/eve/", "/in/frank/"]

        mock_page.evaluate = AsyncMock(
            side_effect=[sidebar_js_result, show_all_js_result]
        )
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        reader = _reader(mock_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_sidebar_profiles("testuser")

        assert result["url"] == "https://www.linkedin.com/in/testuser/"
        mpfy = result["sidebar_profiles"]["more_profiles_for_you"]
        # sidebar links first, then show_all expansion, deduped
        assert mpfy == ["/in/alice/", "/in/bob/", "/in/eve/", "/in/frank/"]
        assert result["sidebar_profiles"]["explore_premium_profiles"] == ["/in/carol/"]
        assert result["sidebar_profiles"]["people_you_may_know"] == ["/in/dave/"]

    async def test_two_show_all_navigations_have_one_gap_before_the_second(
        self, mock_page
    ):
        first_url = "https://www.linkedin.com/search/results/people/?keywords=first"
        second_url = "https://www.linkedin.com/search/results/people/?keywords=second"
        sidebar_data = {
            "sections": {"first": [], "second": []},
            "showAllUrls": {"first": first_url, "second": second_url},
        }
        mock_page.evaluate = AsyncMock(
            side_effect=[sidebar_data, ["/in/alice/"], ["/in/bob/"]]
        )
        events = []

        async def navigate(url):
            events.append(("navigate", url))
            mock_page.url = url

        async def delay(seconds):
            events.append(("delay", seconds))

        reader = _reader(mock_page)
        with (
            patch.object(reader._navigator, "_navigate_to_page", side_effect=navigate),
            patch.object(PageSession, "delay", side_effect=delay),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await reader.get_sidebar_profiles("testuser")

        assert events == [
            ("navigate", "https://www.linkedin.com/in/testuser/"),
            ("navigate", first_url),
            ("delay", 2.0),
            ("navigate", second_url),
        ]

    async def test_literal_premium_url_does_not_consume_first_attempt_slot(
        self, mock_page
    ):
        useful_url = "https://www.linkedin.com/search/results/people/?keywords=useful"
        sidebar_data = {
            "sections": {"premium": ["/in/alice/"], "useful": []},
            "showAllUrls": {
                "premium": "https://www.linkedin.com/premium/products/",
                "useful": useful_url,
            },
        }
        mock_page.evaluate = AsyncMock(side_effect=[sidebar_data, ["/in/bob/"]])
        events = []

        async def navigate(url):
            events.append(("navigate", url))
            mock_page.url = url

        async def delay(seconds):
            events.append(("delay", seconds))

        reader = _reader(mock_page)
        with (
            patch.object(reader._navigator, "_navigate_to_page", side_effect=navigate),
            patch.object(PageSession, "delay", side_effect=delay),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await reader.get_sidebar_profiles("testuser")

        assert events == [
            ("navigate", "https://www.linkedin.com/in/testuser/"),
            ("navigate", useful_url),
        ]

    @pytest.mark.parametrize("first_outcome", ["failure", "premium-redirect"])
    async def test_unsuccessful_show_all_attempt_paces_the_next_one(
        self, mock_page, first_outcome
    ):
        first_url = "https://www.linkedin.com/search/results/people/?keywords=first"
        second_url = "https://www.linkedin.com/search/results/people/?keywords=second"
        sidebar_data = {
            "sections": {"first": ["/in/alice/"], "second": []},
            "showAllUrls": {"first": first_url, "second": second_url},
        }
        mock_page.evaluate = AsyncMock(side_effect=[sidebar_data, ["/in/bob/"]])
        events = []

        async def navigate(url):
            events.append(("navigate", url))
            if url == first_url:
                if first_outcome == "failure":
                    raise RuntimeError("navigation failed")
                mock_page.url = "https://www.linkedin.com/premium/products/"
                return
            mock_page.url = url

        async def delay(seconds):
            events.append(("delay", seconds))

        reader = _reader(mock_page)
        with (
            patch.object(reader._navigator, "_navigate_to_page", side_effect=navigate),
            patch.object(PageSession, "delay", side_effect=delay),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await reader.get_sidebar_profiles("testuser")

        assert events == [
            ("navigate", "https://www.linkedin.com/in/testuser/"),
            ("navigate", first_url),
            ("delay", 2.0),
            ("navigate", second_url),
        ]

    @pytest.mark.parametrize(
        ("error_type", "message"),
        [
            pytest.param(
                AuthenticationError,
                "Run with --login",
                id="authentication-error",
            ),
            pytest.param(
                ProxyConnectionError,
                "Proxy unavailable",
                id="proxy-connection-error",
            ),
        ],
    )
    async def test_operation_error_from_show_all_propagates(
        self,
        mock_page,
        error_type: type[LinkedInOperationError],
        message: str,
    ):
        sidebar_js_result = {
            "sections": {"more_profiles_for_you": ["/in/alice/"]},
            "showAllUrls": {
                "more_profiles_for_you": "https://www.linkedin.com/search/results/people/?keywords=test"
            },
        }
        mock_page.evaluate = AsyncMock(return_value=sidebar_js_result)
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        reader = _reader(mock_page)
        with (
            patch.object(
                PageNavigator,
                "_navigate_to_page",
                new_callable=AsyncMock,
                side_effect=[None, error_type(message)],
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(error_type, match=message),
        ):
            await reader.get_sidebar_profiles("testuser")

    async def test_raw_exception_from_show_all_keeps_inline_profiles(self, mock_page):
        show_all_url = "https://www.linkedin.com/search/results/people/?keywords=test"
        sidebar_js_result = {
            "sections": {"more_profiles_for_you": ["/in/alice/"]},
            "showAllUrls": {"more_profiles_for_you": show_all_url},
        }
        mock_page.evaluate = AsyncMock(return_value=sidebar_js_result)
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        reader = _reader(mock_page)
        with (
            patch.object(
                PageNavigator,
                "_navigate_to_page",
                new_callable=AsyncMock,
                side_effect=[None, RuntimeError("navigation failed")],
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch.object(person_module.logger, "debug") as debug_mock,
        ):
            result = await reader.get_sidebar_profiles("testuser")

        assert result == {
            "url": "https://www.linkedin.com/in/testuser/",
            "sidebar_profiles": {"more_profiles_for_you": ["/in/alice/"]},
        }
        debug_mock.assert_called_once_with(
            "Failed to navigate to Show all for section %s: %s",
            "more_profiles_for_you",
            show_all_url,
        )

    async def test_skips_show_all_when_url_contains_premium(self, mock_page):
        """Show all URL containing /premium is skipped without navigation."""
        sidebar_js_result = {
            "sections": {"explore_premium_profiles": ["/in/carol/"]},
            "showAllUrls": {
                "explore_premium_profiles": "https://www.linkedin.com/premium/products/"
            },
        }
        mock_page.evaluate = AsyncMock(return_value=sidebar_js_result)
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        reader = _reader(mock_page)
        navigate_mock = AsyncMock()
        with (
            patch.object(PageNavigator, "_navigate_to_page", navigate_mock),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await reader.get_sidebar_profiles("testuser")

        navigate_mock.assert_awaited_once()  # only the initial profile navigation
        mock_page.evaluate.assert_awaited_once()  # no show_all JS call
        assert result["sidebar_profiles"]["explore_premium_profiles"] == ["/in/carol/"]

    @pytest.mark.parametrize(
        "show_all_url",
        [
            "https://evil.example/in/alice/",
            "https://linkedin.com.evil.example/search/results/people/",
            "http://www.linkedin.com/search/results/people/",
            "javascript:alert(1)",
        ],
    )
    async def test_skips_show_all_that_is_not_a_linkedin_url(
        self, mock_page, show_all_url
    ):
        """A Show all href off LinkedIn is never navigated to."""
        sidebar_js_result = {
            "sections": {"more_profiles_for_you": ["/in/alice/"]},
            "showAllUrls": {"more_profiles_for_you": show_all_url},
        }
        mock_page.evaluate = AsyncMock(return_value=sidebar_js_result)
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        reader = _reader(mock_page)
        navigate_mock = AsyncMock()
        with (
            patch.object(PageNavigator, "_navigate_to_page", navigate_mock),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await reader.get_sidebar_profiles("testuser")

        navigate_mock.assert_awaited_once_with("https://www.linkedin.com/in/testuser/")
        assert result["sidebar_profiles"]["more_profiles_for_you"] == ["/in/alice/"]

    async def test_skips_show_all_when_page_redirects_to_premium(self, mock_page):
        """If navigating to Show all lands on a /premium URL, skip that section."""
        sidebar_js_result = {
            "sections": {"more_profiles_for_you": ["/in/alice/"]},
            "showAllUrls": {
                "more_profiles_for_you": "https://www.linkedin.com/search/results/people/?keywords=test"
            },
        }
        mock_page.evaluate = AsyncMock(return_value=sidebar_js_result)
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        navigate_call_count = 0

        async def fake_navigate(url: str) -> None:
            nonlocal navigate_call_count
            navigate_call_count += 1
            if navigate_call_count >= 2:
                mock_page.url = "https://www.linkedin.com/premium/grow-your-network/"

        reader = _reader(mock_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", side_effect=fake_navigate),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.get_sidebar_profiles("testuser")

        mock_page.evaluate.assert_awaited_once()  # sidebar JS only, no show_all expansion
        assert result["sidebar_profiles"]["more_profiles_for_you"] == ["/in/alice/"]

    async def test_returns_empty_sidebar_profiles_when_no_sections_found(
        self, mock_page
    ):
        """No matching sidebar headings -> empty sidebar_profiles dict."""
        mock_page.evaluate = AsyncMock(return_value={"sections": {}, "showAllUrls": {}})
        mock_page.url = "https://www.linkedin.com/in/testuser/"

        reader = _reader(mock_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await reader.get_sidebar_profiles("testuser")

        assert result == {
            "url": "https://www.linkedin.com/in/testuser/",
            "sidebar_profiles": {},
        }


class TestSidebarProgramText:
    """The program `get_sidebar_profiles` evaluates, as text."""

    def test_every_substituted_heading_carries_the_template_indent(self):
        # `",\n".join(...)` indents the first heading and nothing after it,
        # because only the first one lands on the template's own indented
        # line. Whitespace alone, and `program_digest` strips per-line
        # whitespace before fingerprinting, so the traces hold the claim
        # `_js_literal` makes about byte identity open on exactly this.
        block = ",\n".join(
            f'{" " * 20}"{heading}"'
            for heading in text_module.SIDEBAR_CHROME_EN.section_headings
        )

        assert f"const SIDEBAR_SECTIONS = [\n{block}\n" in (
            person_module._SIDEBAR_PROFILES_JS
        )
        assert not [
            line
            for line in person_module._SIDEBAR_PROFILES_JS.splitlines()[1:]
            if line and not line.startswith(" ")
        ]

    @pytest.mark.parametrize(
        ("value", "quote"),
        [("voir l'ensemble", "'"), ('the "all" list', '"'), ("back\\slash", "'")],
    )
    def test_an_unquotable_locale_label_is_refused(self, value, quote):
        with pytest.raises(ValueError, match="cannot be quoted"):
            person_module._js_literal(value, quote)

    def test_an_unquotable_locale_label_stops_the_import(self, monkeypatch):
        # The only call sites are module-level, so a table entry carrying an
        # apostrophe has to fail here rather than as a JavaScript
        # `SyntaxError` out of the unguarded `page.evaluate` below — which
        # surfaces against live LinkedIn only, and only once this table grows
        # the locale it exists to accept. Loaded as a throwaway copy, so the
        # module every other test holds is left alone.
        monkeypatch.setattr(
            text_module,
            "SIDEBAR_CHROME_EN",
            replace(
                text_module.SIDEBAR_CHROME_EN, show_all_prefixes=("voir l'ensemble",)
            ),
        )
        spec = importlib.util.spec_from_file_location(
            "person_locale_probe", person_module.__file__
        )
        assert spec is not None and spec.loader is not None
        probe = importlib.util.module_from_spec(spec)

        with pytest.raises(ValueError, match="cannot be quoted"):
            spec.loader.exec_module(probe)


class TestSearchPeople:
    async def test_search_people_omits_orphaned_references(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(
                "",
                [
                    {
                        "kind": "person",
                        "url": "/in/testuser/",
                        "text": "Test User",
                    }
                ],
            ),
        ) as capture:
            result = await reader.search_people("python")

        assert capture.call_args.args[2].mode is CaptureMode.SEARCH_RESULTS
        assert result["sections"] == {}
        assert "references" not in result

    async def test_search_people_network_filter_first_degree(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Jane Doe"),
        ):
            result = await reader.search_people("engineer", network=["F"])

        assert "network=%5B%22F%22%5D" in result["url"]

    async def test_search_people_network_filter_multi_degree(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Jane Doe"),
        ):
            result = await reader.search_people("engineer", network=["F", "S"])

        assert "network=%5B%22F%22%2C%22S%22%5D" in result["url"]

    async def test_search_people_current_company_filter(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Jane Doe"),
        ):
            result = await reader.search_people("engineer", current_company="1115")

        assert "currentCompany=%5B%221115%22%5D" in result["url"]

    async def test_search_people_invalid_network_token_raises(self, mock_page):
        reader = _reader(mock_page)
        with pytest.raises(ValueError, match="Invalid network token"):
            await reader.search_people("engineer", network=["X"])

        mock_page.goto.assert_not_awaited()

    async def test_search_people_rejects_plain_company_name(self, mock_page):
        reader = _reader(mock_page)
        with pytest.raises(ValueError, match="must be a numeric"):
            await reader.search_people("engineer", current_company="SAP")

        mock_page.goto.assert_not_awaited()

    async def test_search_people_rejects_unicode_digit_company(self, mock_page):
        """LinkedIn URN ids are ASCII decimal; reject Unicode digits even
        though ``str.isdigit()`` would accept them."""
        reader = _reader(mock_page)
        with pytest.raises(ValueError, match="must be a numeric"):
            await reader.search_people("engineer", current_company="١١١٥")

        mock_page.goto.assert_not_awaited()

    async def test_search_people_empty_current_company_is_noop(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Jane Doe"),
        ):
            result = await reader.search_people("engineer", current_company="")

        assert "currentCompany" not in result["url"]

    async def test_search_people_connection_of_filter(self, mock_page):
        reader = _reader(mock_page)
        profile_id = "ACoAADdZSNYBiaacxEw6je-wVIKjGkKp-it0gD8"
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("Jane Doe"),
        ):
            result = await reader.search_people(
                "", network=["F"], connection_of=profile_id
            )

        assert f"connectionOf=%5B%22{profile_id}%22%5D" in result["url"]
        assert "network=%5B%22F%22%5D" in result["url"]

    async def test_search_people_rejects_vanity_connection_of(self, mock_page):
        reader = _reader(mock_page)
        with pytest.raises(ValueError, match="LinkedIn profile id"):
            await reader.search_people("", connection_of="williamhgates")

        mock_page.goto.assert_not_awaited()

    async def test_search_people_combines_all_filters(self, mock_page):
        reader = _reader(mock_page)

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return extracted("Jane Doe")

        with patch.object(reader._capture, "capture", side_effect=capture_page):
            result = await reader.search_people(
                "engineer",
                location=["103644278", "101174742"],
                network=["F"],
                current_company=["1115", "1234"],
                past_company=["5678", "9012"],
            )

        assert parse_qs(urlsplit(result["url"]).query) == {
            "keywords": ["engineer"],
            "geoUrn": ['["103644278","101174742"]'],
            "network": ['["F"]'],
            "currentCompany": ['["1115","1234"]'],
            "pastCompany": ['["5678","9012"]'],
        }
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_page": 2,
            "reason": "max_pages",
        }

    @pytest.mark.parametrize(
        ("criteria", "message"),
        [({"past_company": ["42", "Name"]}, "past_company"), ({"page": 0}, "page")],
    )
    async def test_invalid_filters_and_pages_skip_capture(
        self, mock_page, criteria, message
    ):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture, "capture", new_callable=AsyncMock
        ) as capture:
            with pytest.raises(FilterValidationError, match=message):
                await reader.search_people("engineer", **criteria)

        capture.assert_not_awaited()

    async def test_resumed_search_paces_pages_and_caps_combined_references(
        self, mock_page
    ):
        reader = _reader(mock_page)
        people: list[Reference] = [
            {"kind": "person", "url": f"/in/person-{i}/"} for i in range(35)
        ]
        pages = iter(
            [
                extracted("Third page", people[:20]),
                extracted("Fourth page", people[20:]),
            ]
        )

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return next(pages)

        with (
            patch.object(
                reader._capture, "capture", side_effect=capture_page
            ) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock) as delay,
            patch.object(PageSession, "monotonic", return_value=10.0),
        ):
            result = await reader.search_people(
                "engineer", page=3, max_pages=2, tool_timeout=20.0
            )

        requests = capture.await_args_list
        url = "https://www.linkedin.com/search/results/people/?keywords=engineer"
        assert [request.args[0] for request in requests] == [
            f"{url}&page=3",
            f"{url}&page=4",
        ]
        assert [request.args[2].deadline for request in requests] == [27.0, 27.0]
        delay.assert_awaited_once_with(NAV_DELAY)
        assert result == {
            "url": f"{url}&page=3",
            "sections": {"search_results": "Third page\n\n---\n\nFourth page"},
            "references": {"search_results": [*people[:15], *people[20:]]},
            "pagination": {"pages_fetched": 2, "next_page": 5, "reason": "max_pages"},
        }

    async def test_dropped_facet_note_is_preserved_when_a_later_page_is_rate_limited(
        self, mock_page
    ):
        reader = _reader(mock_page)
        attempts = 0

        async def capture_page(url, _section, _plan):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                mock_page.url = (
                    "https://www.linkedin.com/search/results/people/?keywords=engineer"
                )
                return extracted(
                    "First page", [{"kind": "person", "url": "/in/alice/"}]
                )
            return extracted(RATE_LIMITED_SECTION_TEXT)

        with (
            patch.object(reader._capture, "capture", side_effect=capture_page),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            result = await reader.search_people(
                "engineer", current_company="1115", max_pages=2
            )

        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "rate_limit"
        assert error["resume_page"] == 2
        assert "LinkedIn did not keep currentCompany (" in error["error_message"]
        assert result["sections"] == {"search_results": "First page"}
        assert "pagination" not in result

    async def test_dropped_past_company_warns_and_keeps_pagination(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = (
            "https://www.linkedin.com/search/results/people/"
            "?keywords=engineer&network=%5B%22F%22%5D"
        )
        with patch.object(reader._capture, "capture", return_value=extracted("People")):
            result = await reader.search_people(
                "engineer", network=["F"], past_company=["1115"]
            )

        warning = result["section_errors"]["search_results"]
        assert warning["error_type"] == "filters_dropped"
        assert "LinkedIn did not keep pastCompany (" in warning["error_message"]
        assert result["sections"]["search_results"] == "People"
        assert result["pagination"]["reason"] == "max_pages"

    @pytest.mark.parametrize("landed_page", ["", "&page=4"])
    async def test_dropped_or_changed_page_preserves_earlier_people(
        self, mock_page, landed_page
    ):
        reader = _reader(mock_page)
        url = "https://www.linkedin.com/search/results/people/?keywords=engineer"
        captures = iter([extracted("First page"), extracted("Wrong page")])

        async def capture_page(requested_url, _section, _plan):
            mock_page.url = f"{url}{landed_page}" if requested_url != url else url
            return next(captures)

        with (
            patch.object(reader._capture, "capture", side_effect=capture_page),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            result = await reader.search_people("engineer", max_pages=3)

        assert result["sections"] == {"search_results": "First page"}
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "offset_dropped"
        assert error["resume_page"] == 2
        assert "resume from page=2" in error["error_message"]
        assert "pagination" not in result

    async def test_first_page_offset_drop_and_route_change_reject_results(
        self, mock_page
    ):
        reader = _reader(mock_page)
        mock_page.url = (
            "https://www.linkedin.com/search/results/people/?keywords=engineer"
        )
        with patch.object(
            reader._capture, "capture", return_value=extracted("Page 1 masquerading")
        ):
            result = await reader.search_people("engineer", page=5, max_pages=1)

        assert result["sections"] == {}
        assert (
            result["section_errors"]["search_results"]["error_type"] == "offset_dropped"
        )
        assert result["section_errors"]["search_results"]["resume_page"] == 5
        assert "pagination" not in result

        mock_page.url = "https://www.linkedin.com/feed/"
        with patch.object(
            reader._capture, "capture", return_value=extracted("Home feed")
        ):
            redirected = await reader.search_people("engineer", page=1, max_pages=1)

        assert redirected["sections"] == {}
        assert (
            redirected["section_errors"]["search_results"]["error_type"]
            == "route_changed"
        )
        assert "pagination" not in redirected

    async def test_page_two_facet_drop_and_raised_rate_limit_preserve_page_one(
        self, mock_page
    ):
        reader = _reader(mock_page)
        person1: Reference = {"kind": "person", "url": "/in/first/"}
        person2: Reference = {"kind": "person", "url": "/in/second/"}
        base = "https://www.linkedin.com/search/results/people/?keywords=engineer"

        async def drop_facet_on_page_2(requested_url, _section, _plan):
            if "page=2" in requested_url:
                mock_page.url = f"{base}&page=2"
                return extracted("Second page", [person2])
            mock_page.url = requested_url
            return extracted("First page", [person1])

        with (
            patch.object(reader._capture, "capture", side_effect=drop_facet_on_page_2),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            warned = await reader.search_people(
                "engineer", current_company=["1115"], max_pages=2
            )

        assert (
            warned["section_errors"]["search_results"]["error_type"]
            == "filters_dropped"
        )
        assert (
            "currentCompany"
            in warned["section_errors"]["search_results"]["error_message"]
        )

        async def raise_on_page_2(requested_url, _section, _plan):
            if "page=2" in requested_url:
                raise RateLimitError("throttled")
            mock_page.url = requested_url
            return extracted("First page", [person1])

        with (
            patch.object(reader._capture, "capture", side_effect=raise_on_page_2),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            partial = await reader.search_people("engineer", max_pages=2)

        assert partial["sections"] == {"search_results": "First page"}
        assert partial["references"] == {"search_results": [person1]}
        assert partial["section_errors"]["search_results"]["error_type"] == "rate_limit"
        assert partial["section_errors"]["search_results"]["resume_page"] == 2
        assert "pagination" not in partial

    async def test_proxy_failure_preserves_earlier_pages_and_raises_on_first_page(
        self, mock_page
    ):
        from linkedin_mcp_server.core.exceptions import ProxyConnectionError

        reader = _reader(mock_page)
        person1: Reference = {"kind": "person", "url": "/in/first/"}

        async def fail_on_page_2(requested_url, _section, _plan):
            if "page=2" in requested_url:
                raise ProxyConnectionError("proxy tunnel refused")
            mock_page.url = requested_url
            return extracted("First page", [person1])

        with (
            patch.object(reader._capture, "capture", side_effect=fail_on_page_2),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            partial = await reader.search_people("engineer", max_pages=2)

        assert partial["sections"] == {"search_results": "First page"}
        assert partial["references"] == {"search_results": [person1]}
        assert partial["section_errors"]["search_results"] == {
            "error_type": "ProxyConnectionError",
            "error_message": "proxy tunnel refused",
            "resume_page": 2,
        }
        assert "pagination" not in partial

        with (
            patch.object(
                reader._capture,
                "capture",
                side_effect=ProxyConnectionError("proxy tunnel refused"),
            ),
            pytest.raises(ProxyConnectionError),
        ):
            await reader.search_people("engineer", max_pages=2)

    async def test_page_100_omits_next_page_beyond_schema_bound(self, mock_page):
        reader = _reader(mock_page)

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return extracted("Last page", [{"kind": "person", "url": "/in/last/"}])

        with patch.object(reader._capture, "capture", side_effect=capture_page):
            result = await reader.search_people("engineer", page=100, max_pages=1)

        assert result["pagination"] == {"pages_fetched": 1, "reason": "complete"}
        assert "next_page" not in result["pagination"]

    @pytest.mark.parametrize(
        ("failure", "error_type"),
        [
            (extracted(RATE_LIMITED_SECTION_TEXT), "rate_limit"),
            (
                extracted(
                    "",
                    error={
                        "error_type": "navigation_error",
                        "error_message": "timeout",
                    },
                ),
                "navigation_error",
            ),
            (
                extracted(
                    "Partial page 2",
                    error={
                        "error_type": "list_incomplete",
                        "error_message": "partial error",
                    },
                ),
                "list_incomplete",
            ),
        ],
    )
    async def test_failed_page_returns_people_and_resume_page(
        self, mock_page, failure, error_type
    ):
        reader = _reader(mock_page)
        person: Reference = {"kind": "person", "url": "/in/first/"}
        responses = iter([extracted("First page", [person]), failure])

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return next(responses)

        with (
            patch.object(
                reader._capture,
                "capture",
                side_effect=capture_page,
            ) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            result = await reader.search_people("engineer", page=5, max_pages=3)

        assert capture.await_count == 2
        assert result["sections"] == {"search_results": "First page"}
        assert result["references"] == {"search_results": [person]}
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == error_type
        assert error["resume_page"] == 6
        if failure.error:
            assert error == {**failure.error, "resume_page": 6}
        assert "pagination" not in result

    @pytest.mark.parametrize(
        ("text", "person_refs", "reason"),
        [
            ("", [{"kind": "person", "url": "/in/second/"}], "complete"),
            (
                "Repeated person",
                [{"kind": "person", "url": "/in/first/"}],
                "no_new_ids",
            ),
            ("No matching entity links", [], "no_new_ids"),
        ],
    )
    async def test_stops_on_empty_or_repeated_page(
        self, mock_page, text, person_refs, reason
    ):
        reader = _reader(mock_page)
        person: Reference = {"kind": "person", "url": "/in/first/"}
        pages = iter(
            [
                extracted("First page", [person]),
                extracted(text, person_refs),
            ]
        )

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return next(pages)

        with (
            patch.object(
                reader._capture, "capture", side_effect=capture_page
            ) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            result = await reader.search_people("engineer", max_pages=3)

        assert capture.await_count == 2
        assert result["sections"] == {"search_results": "First page"}
        assert result["references"] == {"search_results": [person]}
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_page": 2,
            "reason": reason,
        }

    async def test_repeated_text_with_new_ids_continues_paging(self, mock_page):
        reader = _reader(mock_page)
        p1: Reference = {"kind": "person", "url": "/in/first/"}
        p2: Reference = {"kind": "person", "url": "/in/second/"}
        pages = iter([extracted("Same text", [p1]), extracted("Same text", [p2])])

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return next(pages)

        with (
            patch.object(reader._capture, "capture", side_effect=capture_page),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            result = await reader.search_people("engineer", max_pages=2)

        assert result["pagination"] == {
            "pages_fetched": 2,
            "next_page": 3,
            "reason": "max_pages",
        }
        assert result["references"] == {"search_results": [p1, p2]}

    @pytest.mark.parametrize(
        ("tool_timeout", "page_duration", "expected_deadline"),
        [(180.0, 44.5, 100.0), (300.0, 44.5, 100.0), (20.0, 8.0, 27.0)],
    )
    async def test_budget_stops_before_pacing_for_another_page(
        self, mock_page, tool_timeout, page_duration, expected_deadline
    ):
        reader = _reader(mock_page)
        now = 10.0

        async def capture_page(url, _section, _plan):
            nonlocal now
            now += page_duration
            mock_page.url = url
            return extracted("First page")

        with (
            patch.object(
                reader._capture, "capture", side_effect=capture_page
            ) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock) as delay,
            patch.object(PageSession, "monotonic", side_effect=lambda: now),
        ):
            result = await reader.search_people(
                "engineer", max_pages=2, tool_timeout=tool_timeout
            )

        capture.assert_awaited_once()
        assert capture.await_args is not None
        assert capture.await_args.args[2].deadline == expected_deadline
        delay.assert_not_awaited()
        assert result["sections"] == {"search_results": "First page"}
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_page": 2,
            "reason": "time_budget",
        }

    async def test_page_one_offset_drop_and_page_hundred_cap(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = (
            "https://www.linkedin.com/search/results/people/?keywords=engineer&page=2"
        )
        with patch.object(reader._capture, "capture", return_value=extracted("Page 2")):
            wrong = await reader.search_people("engineer", page=1, max_pages=1)

        assert wrong["sections"] == {}
        assert (
            wrong["section_errors"]["search_results"]["error_type"] == "offset_dropped"
        )
        assert wrong["section_errors"]["search_results"]["resume_page"] == 1
        assert "pagination" not in wrong

        async def capture_hundred(url, _section, _plan):
            mock_page.url = url
            return extracted("Page 100")

        with (
            patch.object(
                reader._capture, "capture", side_effect=capture_hundred
            ) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            capped = await reader.search_people("engineer", page=100, max_pages=2)

        capture.assert_awaited_once()
        assert capped["pagination"] == {"pages_fetched": 1, "reason": "complete"}

    async def test_slow_later_page_returns_earlier_results_when_deadline_expires(
        self, mock_page
    ):
        reader = _reader(mock_page)
        nav_count = 0

        async def navigate(url, *, deadline=None):
            nonlocal nav_count
            nav_count += 1
            mock_page.url = url

        async def wait_for_function(*args, **kwargs):
            if nav_count >= 2:
                await asyncio.sleep(5.0)

        mock_page.wait_for_selector = AsyncMock()
        mock_page.wait_for_function = AsyncMock(side_effect=wait_for_function)
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "First page",
                "references": [
                    {"href": "https://www.linkedin.com/in/first/", "text": "First"}
                ],
            }
        )

        with (
            patch("linkedin_mcp_server.linkedin.capture.NAV_DELAY", 0.0),
            patch.object(
                reader._capture._navigator,
                "_navigate_to_page",
                side_effect=navigate,
            ),
            patch.object(PageSession, "delay", new_callable=AsyncMock),
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await reader.search_people(
                "engineer", max_pages=2, tool_timeout=0.2
            )

        assert nav_count == 2
        assert result["sections"] == {"search_results": "First page"}
        assert result["references"]["search_results"][0]["url"] == "/in/first/"
        assert "section_errors" not in result
        assert result["pagination"] == {
            "pages_fetched": 1,
            "next_page": 2,
            "reason": "time_budget",
        }
