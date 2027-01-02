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
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    FilterValidationError,
    rate_limited_section_error,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference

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
        sort_by: str | None = None,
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
            sort_by: Optional "top" or "recent". Omit or leave blank to keep
                the current feed order.

        Returns:
            Dict with url, sections (name -> raw text), and effective_sort
            ("top", "recent", or "unknown" when the order could not be read).
            Optional keys:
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
        try:
            sort_by = (sort_by or "").strip() or None
            if sort_by not in (None, "top", "recent"):
                raise FilterValidationError(
                    f"Invalid sort_by {sort_by!r}; expected one of ['top', 'recent']."
                )
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        extractor = await get_ready_extractor(ctx, tool_name="get_feed")
        logger.info(
            "Reading feed (num_posts=%d, max_scrolls=%s)", num_posts, max_scrolls
        )

        await ctx.report_progress(
            progress=0, total=100, message="Reading the home feed"
        )

        extracted = await extractor.extract_feed(
            num_posts=num_posts, max_scrolls=max_scrolls, sort_by=sort_by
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

        result: dict[str, Any] = {
            "url": url,
            "sections": sections,
            "effective_sort": extracted.effective_sort,
        }
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors
        return result
