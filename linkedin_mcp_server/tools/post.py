"""Tools for LinkedIn content search and personal post activity."""

import logging
import time
from typing import Annotated, Any, Literal

from fastmcp import Context, FastMCP
from pydantic import BeforeValidator, Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode
from linkedin_mcp_server.linkedin.contracts import (
    FilterValidationError,
    validate_date_range,
)
from linkedin_mcp_server.linkedin.identifiers import normalize_person_identifier
from linkedin_mcp_server.linkedin.search_urls import build_content_search_url
from linkedin_mcp_server.tools.person import _coerce_str_list

logger = logging.getLogger(__name__)


def register_post_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register the post tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Search Posts",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"post", "search"},
    )
    @tool_errors
    async def search_posts(
        keywords: str,
        ctx: Context,
        date_posted: str | None = None,
        max_pages: Annotated[int, Field(ge=1, le=20)] = 3,
        content_type: str | None = None,
        sort_by: str | None = None,
        from_member: Annotated[list[str] | str, BeforeValidator(_coerce_str_list)]
        | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
        max_posts: Annotated[int, Field(ge=1, le=200)] | None = None,
    ) -> dict[str, Any]:
        """
        Search LinkedIn posts/content globally by keyword (the "Posts" tab).

        Use this to catch informal hiring posts ("we're hiring", "Buscamos
        ...", "estamos contratando", "join our team") that often appear before
        a formal job listing exists. This is global content search, distinct
        from get_feed (your own home feed) and get_company_posts (one
        company's page).

        Args:
            keywords: Search keywords (e.g., "Buscamos Unity", "AI automation hiring")
            ctx: FastMCP context for progress reporting
            date_posted: Optional recency filter. One of "past-24h",
                "past-week", "past-month"; the "past_24_hours" / "past_week" /
                "past_month" spellings used by search_jobs are accepted too.
                Omit for any time.
            content_type: Optional "Content type" filter. One of
                "documents" (PDFs and slide decks people upload), "images",
                "videos", "live_videos", "job_posts". Omit for all posts.
            sort_by: Optional ``date`` for Latest,
                ``relevance`` for Top match. Omit or leave blank to keep
                LinkedIn's default ordering.
            max_pages: Scroll budget in groups of five scrolls (1-20, default 3).
            from_member: LinkedIn profile IDs starting with "ACoA", or full
                "urn:li:fsd_profile:" URNs.
            since_date: Stop scrolling once consecutive older posts appear
                (when sort_by="date"). Use YYYY-MM-DD.
            until_date: Omit dated post references newer than this YYYY-MM-DD
                date. The raw text still covers the captured page.
            max_posts: Stop scrolling once this many eligible post permalinks
                are found.

        Returns:
            The URL and raw text under sections["search_results"]. Optional
            references include unordered candidate post permalinks (not aligned
            to result order and may include quoted or reshared posts) with
            ISO-8601 UTC published_at timestamps when available. Pagination
            describes where scrolling stopped. If LinkedIn drops or changes the
            sort or author filter in the results URL, section_errors reports
            filters_dropped and the results are kept.
        """
        try:
            build_content_search_url(
                keywords,
                date_posted=date_posted,
                content_type=content_type,
                sort_by=sort_by,
                from_member=from_member,
            )
            validate_date_range(since_date, until_date)
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        started = time.monotonic()
        extractor = await get_ready_extractor(ctx, tool_name="search_posts")
        logger.info(
            "Searching posts: keywords='%s', date_posted='%s', content_type='%s', sort_by='%s', "
            "max_pages=%d",
            keywords,
            date_posted,
            content_type,
            sort_by,
            max_pages,
        )

        await ctx.report_progress(progress=0, total=100, message="Starting post search")

        try:
            result = await extractor.search_posts(
                keywords,
                date_posted=date_posted,
                content_type=content_type,
                max_pages=max_pages,
                sort_by=sort_by,
                from_member=from_member,
                since_date=since_date,
                until_date=until_date,
                max_posts=max_posts,
                tool_timeout=max(0.0, tool_timeout - (time.monotonic() - started)),
            )
        except FilterValidationError as e:
            # Validation messages carry actionable detail; surface them as
            # ToolError so mask_error_details doesn't reduce them to a
            # generic "Error calling tool 'search_posts'".
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Person Posts",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"post", "person"},
    )
    @tool_errors
    async def get_person_posts(
        linkedin_username: str,
        ctx: Context,
        activity_type: Literal["all", "posts", "comments", "reactions"] = "all",
        max_posts: Annotated[int, Field(ge=1, le=200)] | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=200)] | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
    ) -> dict[str, Any]:
        """Read one activity tab on a LinkedIn profile.

        Rendered dates on /comments/ and /reactions/ reflect when the person
        commented or reacted, while permalink timestamps and the since_date /
        until_date bounds compare each referenced post's URN creation date.

        Args:
            linkedin_username: The public /in/ identifier or full profile URL.
            activity_type: Read all activity, posts, comments, or reactions.
            max_posts: Stop scrolling once this many eligible post permalinks
                are found.
            max_scrolls: Maximum number of scrolls.
            since_date: Stop scrolling once consecutive posts older than this
                YYYY-MM-DD date appear (when activity_type="posts").
            until_date: Omit dated post references newer than this YYYY-MM-DD
                date. The raw text still covers the captured page.

        Returns:
            The URL and activity text under sections["posts"]. Entries in
            references["posts"] are not aligned to post order, may include
            quoted or reshared posts, and can carry published_at as an
            ISO-8601 UTC timestamp. Pagination describes where scrolling
            stopped when the read completes without an extraction error or
            throttle.
        """
        # Validate before acquiring the browser. The workflow normalizes the input.
        normalize_person_identifier(linkedin_username)
        try:
            validate_date_range(since_date, until_date)
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        started = time.monotonic()
        extractor = await get_ready_extractor(ctx, tool_name="get_person_posts")
        return await extractor.get_person_posts(
            linkedin_username,
            activity_type=activity_type,
            max_posts=max_posts,
            max_scrolls=max_scrolls,
            since_date=since_date,
            until_date=until_date,
            tool_timeout=max(0.0, tool_timeout - (time.monotonic() - started)),
        )
