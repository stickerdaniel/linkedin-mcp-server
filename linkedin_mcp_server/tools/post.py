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
from linkedin_mcp_server.linkedin.contracts import FilterValidationError
from linkedin_mcp_server.linkedin.search_urls import build_content_search_url
from linkedin_mcp_server.tools.person import StrList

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
        title="Format LinkedIn Post",
        annotations={
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        tags={"post", "formatting"},
    )
    @tool_errors
    async def format_post(
        content: str,
        style: str = "unicode",
        bullet_style: str = "bullet",
    ) -> dict[str, Any]:
        """
        Format Markdown or rich text into LinkedIn-ready post text without opening a browser.

        LinkedIn's post composer strips or renders raw Markdown (``**bold**``,
        ``*italic*``, ``# Heading``, ``- item``, ``[label](url)``) literally and
        collapses extra spacing when copy-pasted from editors or AI chats.
        Use this tool to convert Markdown into clean LinkedIn-compatible text
        with Unicode bold/italic/monospace styling, normalized line breaks,
        and LinkedIn character/fold metrics.

        Args:
            content: Raw or Markdown-formatted post text.
            style: ``"unicode"`` (default) converts bold, italic, headings, and
                inline code into Unicode Mathematical Alphanumeric characters so
                formatting survives LinkedIn's plain-text composer. ``"plain"``
                strips Markdown syntax while keeping clean spacing and bullets.
            bullet_style: Marker for unordered list items: ``"bullet"`` (•),
                ``"arrow"`` (→), ``"square"`` (▪), ``"check"`` (✓), or ``"dash"`` (-).

        Returns:
            Dict with formatted_text, character_count, remaining_characters
            (out of 3000), within_limit, line_count, see_more_preview (first
            ~210 chars / 3 lines), hashtags, and warnings.
        """
        from typing import cast

        from linkedin_mcp_server.linkedin.post_formatter import (
            BulletStyle,
            PostFormatStyle,
            format_linkedin_post,
        )

        try:
            formatted = format_linkedin_post(
                content,
                style=cast(PostFormatStyle, style),
                bullet_style=cast(BulletStyle, bullet_style),
            )
        except ValueError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e
        return formatted.to_dict()

    @mcp.tool(
        timeout=tool_timeout,
        title="Create LinkedIn Post",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"post", "actions"},
    )
    @tool_errors
    async def create_post(
        content: str,
        ctx: Context,
        confirm_post: bool = False,
        format_markdown: bool = True,
        style: str = "unicode",
        bullet_style: str = "bullet",
        media_paths: StrList | None = None,
        document_title: str | None = None,
    ) -> dict[str, Any]:
        """
        Format and preview or publish a LinkedIn feed post via the browser UI.

        Supports attaching local images (`.jpg`, `.jpeg`, `.png`, `.gif`, `.webp`),
        a video (`.mp4`, `.mov`, `.avi`, `.wmv`, `.mkv`, `.webm`), or a document
        (`.pdf`, `.doc`, `.docx`, `.ppt`, `.pptx`). LinkedIn allows either up to 20
        images, 1 video, or 1 document per post without mixing types.

        When ``confirm_post`` is False (the default), formats the post, opens
        LinkedIn's post composer, inserts the text (and any attachments) to
        verify formatting and upload readiness, and closes the modal without
        publishing. When ``confirm_post`` is True, publishes the post and
        confirms the composer closes.

        Args:
            content: Post text (Markdown or plain text).
            ctx: FastMCP context for progress reporting.
            confirm_post: Must be True to actually publish the post. Defaults to False (preview).
            format_markdown: When True (default), converts Markdown to LinkedIn-ready
                formatting before inserting into the composer.
            style: ``"unicode"`` (default) or ``"plain"`` when ``format_markdown`` is True.
            bullet_style: List marker when ``format_markdown`` is True: ``"bullet"``,
                ``"arrow"``, ``"square"``, ``"check"``, or ``"dash"``.
            media_paths: Optional list of local file paths for images, a video,
                or a PDF/document to attach to the post.
            document_title: Optional title shown on LinkedIn when attaching a
                PDF/document.

        Returns:
            Dict with url, status (``"preview"``, ``"posted"``, or ``"post_failed"``),
            formatted_text, character_count, remaining_characters, within_limit,
            line_count, see_more_preview, hashtags, warnings, editor_verified,
            optional attachments/attachments_verified, posted, and retry_safe.
        """
        from typing import cast

        from linkedin_mcp_server.linkedin.post_formatter import (
            LINKEDIN_POST_MAX_CHARS,
            BulletStyle,
            PostFormatStyle,
            format_linkedin_post,
            validate_media_paths,
        )

        # Validate & format before acquiring a browser session.
        try:
            validate_media_paths(media_paths)
            if format_markdown:
                checked = format_linkedin_post(
                    content,
                    style=cast(PostFormatStyle, style),
                    bullet_style=cast(BulletStyle, bullet_style),
                )
            else:
                normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
                if not normalized:
                    raise ValueError(
                        "Post content must contain non-whitespace characters."
                    )
                checked = format_linkedin_post(normalized, style="plain")
                if len(normalized) > LINKEDIN_POST_MAX_CHARS:
                    raise ValueError(
                        f"Post is {len(normalized)} characters, exceeding LinkedIn's "
                        f"{LINKEDIN_POST_MAX_CHARS}-character limit."
                    )
            if not checked.within_limit:
                raise ValueError(
                    f"Post is {checked.character_count} characters, exceeding LinkedIn's "
                    f"{LINKEDIN_POST_MAX_CHARS}-character limit."
                )
        except ValueError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        extractor = await get_ready_extractor(ctx, tool_name="create_post")
        logger.info(
            "Creating LinkedIn post (confirm_post=%s, format_markdown=%s, media_count=%d)",
            confirm_post,
            format_markdown,
            len(media_paths) if media_paths else 0,
        )
        await ctx.report_progress(
            progress=0, total=100, message="Opening LinkedIn post composer"
        )

        result = await extractor.create_post(
            content,
            confirm_post=confirm_post,
            format_markdown=format_markdown,
            style=cast(PostFormatStyle, style),
            bullet_style=cast(BulletStyle, bullet_style),
            media_paths=media_paths,
            document_title=document_title,
        )

        await ctx.report_progress(progress=100, total=100, message="Complete")
        return result
