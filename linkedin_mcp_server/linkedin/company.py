"""Company profile, employee-list and company-search workflows."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

import logging

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.core.exceptions import LinkedInOperationError
from linkedin_mcp_server.error_diagnostics import build_issue_diagnostics
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
    deep_scroll_budget,
)
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    rate_limited_section_error,
    validate_date_range,
)
from linkedin_mcp_server.linkedin.feed_payload import (
    filter_post_references,
    post_reference_stats,
)
from linkedin_mcp_server.linkedin.fields import COMPANY_SECTIONS, _company_section_specs
from linkedin_mcp_server.linkedin.identifiers import (
    company_page_url,
    normalize_company_identifier,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.search_urls import build_company_search_url
from linkedin_mcp_server.linkedin.session import NAV_DELAY, PageSession

if TYPE_CHECKING:
    from linkedin_mcp_server.callbacks import ProgressCallback

logger = logging.getLogger(__name__)


class CompanyReader:
    """Own every workflow whose subject is a LinkedIn company page."""

    def __init__(self, session: PageSession, capture: SectionCapture):
        self._session = session
        self._capture = capture

    async def read_company(
        self,
        company_name: str,
        requested: set[str],
        callbacks: ProgressCallback | None = None,
        max_scrolls: int | None = None,
    ) -> dict[str, Any]:
        """Read a company profile with configurable sections.

        Returns:
            {url, sections: {name: text}}
        """
        requested = requested | {"about"}
        company_name = normalize_company_identifier(company_name)
        base_url = company_page_url(company_name)
        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        rate_limited = False

        requested_ordered = [
            spec
            for spec in _company_section_specs(COMPANY_SECTIONS, max_scrolls)
            if spec.name in requested
        ]
        total = len(requested_ordered)

        if callbacks:
            await callbacks.on_start("company profile", base_url)

        try:
            for i, spec in enumerate(requested_ordered):
                if i > 0:
                    await self._session.delay(NAV_DELAY)

                section_name = spec.name
                url = base_url + spec.suffix
                try:
                    if CaptureMode.OVERLAY in spec.plan.mode:
                        extracted = await self._capture._extract_overlay(
                            url,
                            section_name,
                            plan=spec.plan,
                        )
                    else:
                        extracted = await self._capture.capture(
                            url, section_name, spec.plan
                        )

                    if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
                        sections[section_name] = extracted.text
                        if extracted.references:
                            references[section_name] = extracted.references
                    elif extracted.text == RATE_LIMITED_SECTION_TEXT:
                        section_errors[section_name] = rate_limited_section_error()
                        rate_limited = True
                    elif extracted.error:
                        section_errors[section_name] = extracted.error
                except LinkedInOperationError:
                    raise
                except Exception as e:  # noqa: BLE001
                    logger.warning("Error reading section %s: %s", section_name, e)
                    section_errors[section_name] = build_issue_diagnostics(
                        e,
                        context="read_company",
                        target_url=url,
                        section_name=section_name,
                    )

                # "Read" = processed/attempted, not necessarily successful.
                # Per-section failures are captured in section_errors.
                if callbacks:
                    percent = round((i + 1) / total * 95)
                    await callbacks.on_progress(
                        f"Read {section_name} ({i + 1}/{total})", percent
                    )

                if rate_limited:
                    break
        except LinkedInOperationError as e:
            if callbacks:
                await callbacks.on_error(e)
            raise

        result: dict[str, Any] = {
            "url": f"{base_url}/",
            "sections": sections,
        }
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors

        if callbacks:
            await callbacks.on_complete("company profile", result)

        return result

    async def get_company_employees(
        self,
        company_name: str,
        keywords: str | None = None,
        max_scrolls: int | None = None,
    ) -> dict[str, Any]:
        """List employees at a company from the /people/ page.

        Returns:
            {url, sections: {employees: text}, references: {employees: [...]}},
            plus section_errors: {employees: ...} when the list was cut off
            before its end (kept beside the text) or could not be read.
        """
        company_name = normalize_company_identifier(company_name)
        url = company_page_url(company_name, "/people/")
        if keywords:
            url += f"?keywords={quote_plus(keywords)}"
        extracted = await self._capture.capture(
            url,
            "employees",
            CapturePlan(CaptureMode.COMPANY_PEOPLE, max_scrolls),
        )

        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
            sections["employees"] = extracted.text
            if extracted.references:
                references["employees"] = extracted.references
            # Text with an error is a list cut off before its end: keep both,
            # so the caller can tell.
            if extracted.error:
                section_errors["employees"] = extracted.error
        elif extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_errors["employees"] = rate_limited_section_error()
        elif extracted.error:
            section_errors["employees"] = extracted.error

        result: dict[str, Any] = {
            "url": url,
            "sections": sections,
        }
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors
        return result

    async def get_company_posts(
        self,
        company_name: str,
        max_posts: int | None = None,
        max_scrolls: int | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
        tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Read posts from a company's feed with optional date bounds."""
        company_name = normalize_company_identifier(company_name)
        since, until = validate_date_range(since_date, until_date)
        url = company_page_url(company_name, "/posts/")
        effective_scrolls = max_scrolls
        if effective_scrolls is None:
            effective_scrolls = 30 if since or (max_posts and max_posts > 30) else 10

        permalink_cap = (
            200 if max_posts or since or (max_scrolls and max_scrolls > 10) else 50
        )
        extracted = await self._capture.capture(
            url,
            "posts",
            CapturePlan(
                CaptureMode.ACTIVITY
                | CaptureMode.POST_PERMALINKS
                | CaptureMode.DEEP_SCROLL,
                max_scrolls=effective_scrolls,
                permalink_cap=permalink_cap,
                include_published_at=True,
                max_posts=max_posts,
                since_date=since,
                until_date=until,
                stop_on_since_date=True,
                deadline=self._session.monotonic() + deep_scroll_budget(tool_timeout),
            ),
        )

        result: dict[str, Any] = {"url": url, "sections": {}}
        if extracted.text == RATE_LIMITED_SECTION_TEXT:
            result["section_errors"] = {"posts": rate_limited_section_error()}
            return result

        references = []
        if extracted.text:
            result["sections"]["posts"] = extracted.text
            references = filter_post_references(extracted.references, until)
            if references:
                result["references"] = {"posts": references}

        metadata = extracted.metadata
        if extracted.error:
            result["section_errors"] = {"posts": extracted.error}
        elif metadata:
            if metadata.get("throttled"):
                result["section_errors"] = {"posts": rate_limited_section_error()}
            else:
                result["pagination"] = {
                    key: metadata[key]
                    for key in (
                        "scrolls_done",
                        "posts_found",
                        "oldest_date",
                        "newest_date",
                        "reason",
                    )
                }
                if len(references) != len(extracted.references):
                    result["pagination"].update(post_reference_stats(references))
        return result

    async def search_companies(
        self,
        keywords: str,
    ) -> dict[str, Any]:
        """Search for companies and extract the results page.

        Returns:
            {url, sections: {search_results: text}}
        """
        url = build_company_search_url(keywords)
        extracted = await self._capture.capture(
            url,
            "search_results",
            CapturePlan(CaptureMode.SEARCH_RESULTS),
        )

        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
            sections["search_results"] = extracted.text
            if extracted.references:
                references["search_results"] = extracted.references
        elif extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_errors["search_results"] = rate_limited_section_error()
        elif extracted.error:
            section_errors["search_results"] = extracted.error

        result: dict[str, Any] = {
            "url": url,
            "sections": sections,
        }
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors
        return result
