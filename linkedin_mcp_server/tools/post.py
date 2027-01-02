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
    POST_INTERRUPTED_WARNING,
    FilterValidationError,
    before_the_reply_deadline,
    invalid_image_path_reason,
    invalid_post_reason,
    post_action_result,
)
from linkedin_mcp_server.linkedin.posts import POST_COMPOSE_URL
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
        title="Create Post",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        tags={"post", "actions"},
    )
    @tool_errors
    async def create_post(
        text: str,
        ctx: Context,
        confirm_post: bool = False,
        image_path: str | None = None,
    ) -> dict[str, Any]:
        """
        Create and optionally publish a text or image post on LinkedIn.

        Validates the post body and optional image file before opening the
        browser (refuses empty strings, control characters other than line
        breaks, texts longer than 3000 characters, and missing or unsupported
        image files). Refuses an occupied composer without modifying an existing
        draft. When ``confirm_post`` is False (the default), verifies the
        composer is ready without publishing. Set ``confirm_post=True`` only
        after the user explicitly approves the text and media.

        Args:
            text: Post body text (up to 3000 characters). Line breaks are preserved.
            ctx: FastMCP context for progress reporting
            confirm_post: Must be True to click Post and publish (default False).
            image_path: Optional local path to an image (.jpg, .jpeg, .png, .gif, .webp) to attach.

        Returns:
            Dict with url, status (preview, posted, invalid_post,
            composer_unavailable, composer_occupied, post_failed, or
            outcome_unknown), message, posted, retry_safe, character_count, and
            has_image. ``retry_safe`` is false once submission is attempted;
            check LinkedIn before retrying when ``retry_safe`` is false.
        """
        if reason := invalid_post_reason(text):
            return post_action_result(
                POST_COMPOSE_URL,
                "invalid_post",
                reason,
                posted=False,
                retry_safe=True,
                character_count=0,
                has_image=image_path is not None,
            )

        if image_path is not None and (
            img_reason := invalid_image_path_reason(image_path)
        ):
            return post_action_result(
                POST_COMPOSE_URL,
                "invalid_post",
                img_reason,
                posted=False,
                retry_safe=True,
                character_count=0,
                has_image=True,
            )

        extractor = await get_ready_extractor(ctx, tool_name="create_post")
        logger.info(
            "Creating LinkedIn post (confirm_post=%s, has_image=%s)",
            confirm_post,
            image_path is not None,
        )

        await ctx.report_progress(
            progress=0, total=100, message="Opening LinkedIn post composer"
        )

        result = await extractor.create_post(
            text, confirm_post=confirm_post, image_path=image_path
        )

        try:
            # Same window as send_message: a deadline here would discard a
            # result that may say the post was submitted, so a stalling
            # progress notification gives up first.
            with before_the_reply_deadline():
                await ctx.report_progress(progress=100, total=100, message="Complete")
        except BaseException:
            if result.get("retry_safe") is False:
                logger.warning(POST_INTERRUPTED_WARNING)
            raise

        return result
