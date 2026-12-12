"""
LinkedIn feed reading tool.

Fetches posts from the authenticated user's LinkedIn home feed using
innerText extraction. Scrolls until the requested number of post
permalinks have been observed in SDUI pagination responses — a
locale-independent progress signal, since the feed DOM exposes no
stable per-post container selector.
"""

import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode
from linkedin_mcp_server.linkedin.contracts import RATE_LIMITED_SECTION_TEXT
from linkedin_mcp_server.linkedin.contracts import (
    FilterValidationError,
    rate_limited_section_error,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.posts import SAVED_POSTS_URL, saved_post_stop_ids
from linkedin_mcp_server.tools.person import StrList

logger = logging.getLogger(__name__)


def register_feed_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register feed-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Feed",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"feed"},
    )
    @tool_errors
    async def get_feed(
        ctx: Context,
        num_posts: Annotated[int, Field(ge=1, le=50)] = 10,
        max_scrolls: Annotated[int, Field(ge=1, le=12)] | None = None,
    ) -> dict[str, Any]:
        """
        Get posts from the authenticated user's LinkedIn feed.

        Args:
            ctx: FastMCP context for progress reporting
            num_posts: Number of posts to fetch (1-50, default 10).
                       Posts are loaded in batches of ~5 as the page scrolls,
                       so the actual count may slightly exceed the target.
            max_scrolls: Maximum feed scrolls before returning what has loaded
                (1-12). Default (None) uses 12. Each scroll can wait up to
                ~12 s for a new batch, so a lower value returns sooner with
                fewer posts.

        Returns:
            Dict with url, sections (name -> raw text), and optional keys:
            - references["feed"]: list of {kind: "feed_post", url, ...}
              entries. URLs are relative paths and may carry either
              ``/feed/update/<urn>/`` (DOM-anchor-derived) or
              ``/posts/<slug>`` (SDUI-derived) shape — both are valid
              LinkedIn permalinks. An entry paired with a rendered post
              carries that post's URN as ``value`` and may carry ``text``
              (an excerpt of the post).
            - section_errors: present when the feed is rate-limited or
              extraction fails.

            Truncated posts are not auto-expanded; full text for any post
            is reachable via its permalink in references["feed"]. The LLM
            should parse sections["feed"] for post bodies.
        """
        extractor = await get_ready_extractor(ctx, tool_name="get_feed")
        logger.info(
            "Reading feed (num_posts=%d, max_scrolls=%s)", num_posts, max_scrolls
        )

        await ctx.report_progress(
            progress=0, total=100, message="Reading the home feed"
        )

        extracted = await extractor.extract_feed(
            num_posts=num_posts, max_scrolls=max_scrolls
        )

        url = "https://www.linkedin.com/feed/"
        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
            sections["feed"] = extracted.text
            if extracted.references:
                references["feed"] = extracted.references
        elif extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_errors["feed"] = rate_limited_section_error()
        elif extracted.error:
            section_errors["feed"] = extracted.error

        await ctx.report_progress(progress=100, total=100, message="Complete")

        result: dict[str, Any] = {"url": url, "sections": sections}
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors
        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Saved Posts",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"feed"},
    )
    @tool_errors
    async def get_saved_posts(
        ctx: Context,
        num_posts: Annotated[int, Field(ge=1, le=50)] = 10,
        stop_at_urns: StrList | None = None,
    ) -> dict[str, Any]:
        """
        Get posts saved (bookmarked) by the authenticated user, newest first.

        Args:
            ctx: FastMCP context for progress reporting
            num_posts: Approximate number of saved posts to load (1-50,
                default 10). It sets the scroll budget, not an exact count.
            stop_at_urns: URNs of already-processed posts, such as
                "urn:li:activity:<id>" (a /feed/update/ permalink or a bare
                id also works). Scrolling stops as soon as one of them has
                loaded. The text is not cut there: it still holds that post
                and any loaded after it, so drop them on your side.

        Returns:
            Dict with url, sections (saved_posts -> raw text), and optional
            references["saved_posts"] and section_errors.
        """
        try:
            # Refused before the browser, as in search_posts.
            saved_post_stop_ids(stop_at_urns or [])
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        extractor = await get_ready_extractor(ctx, tool_name="get_saved_posts")
        logger.info("Reading saved posts (num_posts=%d)", num_posts)

        await ctx.report_progress(progress=0, total=100, message="Reading saved posts")

        extracted = await extractor.extract_saved_posts(
            num_posts=num_posts, stop_at_urns=stop_at_urns
        )

        url = SAVED_POSTS_URL
        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
            sections["saved_posts"] = extracted.text
            if extracted.references:
                references["saved_posts"] = extracted.references
        elif extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_errors["saved_posts"] = rate_limited_section_error()
        elif extracted.error:
            section_errors["saved_posts"] = extracted.error

        await ctx.report_progress(progress=100, total=100, message="Complete")

        result: dict[str, Any] = {"url": url, "sections": sections}
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors
        return result
