"""
LinkedIn company profile reading tools.

Uses innerText extraction for resilient company data capture
with configurable section selection.
"""

import logging
import time
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.callbacks import MCPContextProgressCallback
from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode
from linkedin_mcp_server.linkedin import parse_company_sections
from linkedin_mcp_server.linkedin.contracts import (
    FilterValidationError,
    validate_date_range,
)
from linkedin_mcp_server.linkedin.identifiers import normalize_company_identifier

logger = logging.getLogger(__name__)


def register_company_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register all company-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Company Profile",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"company"},
    )
    @tool_errors
    async def get_company_profile(
        company_name: str,
        ctx: Context,
        sections: str | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=50)] | None = None,
    ) -> dict[str, Any]:
        """
        Get a specific company's LinkedIn profile.

        Args:
            company_name: LinkedIn company name (e.g., "docker", "anthropic", "microsoft"). A full company URL is accepted too and is reduced to the slug.
            ctx: FastMCP context for progress reporting
            sections: Comma-separated list of extra sections to read.
                The about page is always included.
                Available sections: posts, jobs
                Examples: "posts", "posts,jobs"
                Default (None) reads only the about page.
            max_scrolls: Maximum scroll-to-bottom iterations per section to load
                more content. Applies to every section in this call. Default
                (None) uses 10 for posts and 5 for the about and jobs pages.
                Increase to read further back in the posts feed.

        Returns:
            Dict with url, sections (name -> raw text), and optional references.
            Includes unknown_sections list when unrecognised names are passed.
            The LLM should parse the raw text in each section.

            When the about section is included, references["about"] may
            include a {kind: "company_urn", value: "<numeric-id>"} entry —
            present whenever the page exposes the "See all employees" link
            (typically all but the smallest companies). The value is the
            numeric id LinkedIn's people-search uses in its currentCompany
            URL facet; plain-text company names are silently ignored by
            that facet.

            When the posts section is included, references["posts"] may carry kind "feed_post" permalinks read
            from the page's payload responses (/feed/update/<urn>/ or
            /posts/<slug>, both valid permalinks). They are not aligned to
            post order and may include posts quoted or reshared on the page.
        """
        # Validate before starting the browser; the reader normalizes the original reference.
        normalize_company_identifier(company_name)
        extractor = await get_ready_extractor(ctx, tool_name="get_company_profile")
        requested, unknown = parse_company_sections(sections)

        logger.info(
            "Reading company: %s (sections=%s)",
            company_name,
            sections,
        )

        cb = MCPContextProgressCallback(ctx)
        result = await extractor.read_company(
            company_name, requested, callbacks=cb, max_scrolls=max_scrolls
        )

        if unknown:
            result["unknown_sections"] = unknown

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Company Posts",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"company"},
    )
    @tool_errors
    async def get_company_posts(
        company_name: str,
        ctx: Context,
        max_scrolls: Annotated[int, Field(ge=1, le=200)] | None = None,
        max_posts: Annotated[int, Field(ge=1, le=200)] | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
    ) -> dict[str, Any]:
        """Read posts from a company's LinkedIn feed.

        Args:
            company_name: LinkedIn company name (e.g., "docker", "anthropic",
                "microsoft"). A full company URL is accepted too and is reduced
                to the slug.
            ctx: FastMCP context for progress reporting.
            max_scrolls: Maximum scrolls to load more posts. Defaults to 10,
                or 30 when since_date is set or max_posts exceeds 30.
            max_posts: Stop scrolling once this many eligible post links are found.
            since_date: Scroll back to this date (YYYY-MM-DD).
            until_date: Exclude post links dated after this date (YYYY-MM-DD).

        Returns:
            Raw post text and optional permalink references and scroll metadata.
            Captured permalinks are not aligned to post order and may include
            posts quoted or reshared on the page; links with known dates
            include published_at. Date bounds can leave some out-of-range posts
            in the raw text.
        """
        started = time.monotonic()
        normalize_company_identifier(company_name)
        try:
            since, until = validate_date_range(since_date, until_date)
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        extractor = await get_ready_extractor(ctx, tool_name="get_company_posts")
        logger.info("Reading company posts: %s", company_name)

        await ctx.report_progress(
            progress=0, total=100, message="Reading company posts"
        )

        result = await extractor.get_company_posts(
            company_name,
            max_posts=max_posts,
            max_scrolls=max_scrolls,
            since_date=since,
            until_date=until,
            tool_timeout=max(0.0, tool_timeout - (time.monotonic() - started)),
        )

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Search Companies",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"company", "search"},
    )
    @tool_errors
    async def search_companies(
        keywords: str,
        ctx: Context,
    ) -> dict[str, Any]:
        """
        Search for companies on LinkedIn.

        Args:
            keywords: Search keywords (e.g., "fintech", "anthropic", "electric vehicles")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url, sections (search_results -> raw text), and optional references.
            The LLM should parse the raw text to extract individual companies and their pages.
        """
        extractor = await get_ready_extractor(ctx, tool_name="search_companies")
        logger.info("Searching companies: keywords='%s'", keywords)

        await ctx.report_progress(
            progress=0, total=100, message="Starting company search"
        )

        result = await extractor.search_companies(keywords)

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Company Employees",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"company"},
    )
    @tool_errors
    async def get_company_employees(
        company_name: str,
        ctx: Context,
        keywords: str | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=20)] | None = None,
    ) -> dict[str, Any]:
        """
        List employees at a company from the LinkedIn /people/ page, including
        the demographics aggregate that this view exposes: where employees
        live, where they studied, and a function breakdown (Engineering, Sales,
        Operations, etc.). The demographics are unique to this tool.

        For filtered search by network degree (1st/2nd/3rd) or location, prefer
        search_people with current_company set to the company URN id. That path
        also returns more result pages than the /people/ tab.

        The optional keywords filter narrows results by name, title, or skill.

        company_name must be the exact LinkedIn URL slug (the path segment after
        /company/), not the display name. LinkedIn assigns unique slugs and the
        display name often does not match. For example, the AI lab Anthropic
        lives at /company/anthropicresearch/, not /company/anthropic/. If you
        are unsure of the slug, call search_companies first and pick the slug
        from the returned references.

        Args:
            company_name: LinkedIn company URL slug (e.g., "docker", "anthropicresearch", "microsoft"). A full company URL is accepted too and is reduced to the slug.
            ctx: FastMCP context for progress reporting
            keywords: Optional filter by name, job title, or skill (e.g., "engineer", "sales")
            max_scrolls: Maximum "Show more results" clicks, and scroll-to-bottom
                iterations, to load more of the employee list (1-20). Default
                (None) uses 5. Each click can take a few seconds, so the cap
                keeps the call inside its timeout. When the cap ends the read
                first, section_errors["employees"] says the list is incomplete.

        Returns:
            Dict with url, sections (employees -> raw text), and optional references.
            References include /in/ profile paths for listed employees.
            section_errors["employees"] is present when the list was cut off
            before its end, beside the text that loaded.
        """
        # Preserve the reference for the reader's single normalization pass.
        normalize_company_identifier(company_name)
        extractor = await get_ready_extractor(ctx, tool_name="get_company_employees")
        logger.info(
            "Reading company employees: %s (keywords=%s, max_scrolls=%s)",
            company_name,
            keywords,
            max_scrolls,
        )

        await ctx.report_progress(
            progress=0, total=100, message="Loading company employees"
        )

        result = await extractor.get_company_employees(
            company_name, keywords=keywords, max_scrolls=max_scrolls
        )

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result
