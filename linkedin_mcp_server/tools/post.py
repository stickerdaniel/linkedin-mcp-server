"""
LinkedIn post/content search tool.

Performs LinkedIn's global content search (the "Posts" results tab) using
innerText extraction, so informal "we're hiring" / "Buscamos ..." posts can
be found before a formal job listing is published. Mirrors search_people:
build a /search/results/content/ URL, scroll to load results, and return the
raw innerText for the LLM to parse, plus post-permalink references.
"""

import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode
from linkedin_mcp_server.linkedin.contracts import (
    FilterValidationError,
    comment_action_result,
    invalid_comment_reason,
)
from linkedin_mcp_server.linkedin.posts import normalize_post_url
from linkedin_mcp_server.linkedin.search_urls import build_content_search_url

logger = logging.getLogger(__name__)


def register_post_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register post/content-search tools with the MCP server."""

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
        max_pages: Annotated[int, Field(ge=1, le=10)] = 3,
        content_type: str | None = None,
        sort_by: str | None = None,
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
            max_pages: Scroll depth as result "pages" of ~5 scrolls each
                (1-10, default 3). Content search is an infinite scroll, so
                this caps how far the page is scrolled rather than fetching
                discrete pages.

        Returns:
            Dict with url, sections (search_results -> raw text), and optional
            references (post authors, companies, linked jobs, and kind
            "feed_post" permalinks read from the page's payload responses —
            /feed/update/<urn>/ or /posts/<slug>, both valid permalinks) and
            section_errors. The DOM carries no per-post permalink anchors;
            captured permalinks are not aligned to result order. The LLM
            should parse the raw text to extract each post's author,
            headline/role, company, body, posted date, and reaction/comment
            counts.
            An explicit sort dropped or changed in the settled URL is reported
            as a ``filters_dropped`` section error; the results are retained.
        """
        try:
            # Refused before the browser, as in search_people.
            build_content_search_url(
                keywords,
                date_posted=date_posted,
                content_type=content_type,
                sort_by=sort_by,
            )
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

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
        title="Comment on Post",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        tags={"post", "actions"},
    )
    @tool_errors
    async def comment_on_post(
        post_url: str,
        text: str,
        ctx: Context,
        confirm_comment: bool = False,
    ) -> dict[str, Any]:
        """
        Add a comment to a LinkedIn post.

        Validates the post URL/URN and comment body before opening the browser
        (refuses empty strings, control characters other than line breaks, and
        texts longer than 1250 characters). When ``confirm_comment`` is False
        (the default), verifies the comment editor is ready without submitting.
        Set ``confirm_comment=True`` only after the user explicitly approves
        the comment text.

        Args:
            post_url: LinkedIn post URL (/feed/update/... or /posts/...) or post URN (urn:li:activity:...).
            text: Comment text (up to 1250 characters). Line breaks are preserved.
            ctx: FastMCP context for progress reporting
            confirm_comment: Must be True to submit the comment (default False).

        Returns:
            Dict with url, status (preview, commented, invalid_comment,
            composer_unavailable, comment_failed, or outcome_unknown), message,
            commented, retry_safe, and character_count.
        """
        try:
            canonical_url = normalize_post_url(post_url)
        except ValueError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        if reason := invalid_comment_reason(text):
            return comment_action_result(
                canonical_url,
                "invalid_comment",
                reason,
                commented=False,
                retry_safe=True,
                character_count=0,
            )

        extractor = await get_ready_extractor(ctx, tool_name="comment_on_post")
        logger.info(
            "Commenting on LinkedIn post %s (confirm_comment=%s)",
            canonical_url,
            confirm_comment,
        )

        await ctx.report_progress(
            progress=0, total=100, message="Opening LinkedIn post"
        )

        result = await extractor.comment_on_post(
            canonical_url, text, confirm_comment=confirm_comment
        )

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result
