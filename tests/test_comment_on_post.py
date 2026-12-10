from typing import Any, Callable, Coroutine, cast
from unittest.mock import AsyncMock, MagicMock, patch

from fastmcp import Context, FastMCP
from fastmcp.tools import FunctionTool
import pytest

from linkedin_mcp_server.error_handler import CodedToolError
from linkedin_mcp_server.linkedin.contracts import (
    MAX_COMMENT_LENGTH,
    comment_action_result,
    invalid_comment_reason,
)
from linkedin_mcp_server.linkedin.posts import normalize_post_url
from linkedin_mcp_server.tools.post import register_post_tools


async def _get_tool_fn(
    mcp: FastMCP, name: str
) -> Callable[..., Coroutine[Any, Any, dict[str, Any]]]:
    tool = await mcp.get_tool(name)
    if tool is None:
        raise ValueError(f"Tool '{name}' not found")
    return cast(FunctionTool, tool).fn


def _make_ctx() -> MagicMock:
    ctx = MagicMock(spec=Context)
    ctx.report_progress = AsyncMock()
    return ctx


def test_normalize_post_url_and_comment_validation() -> None:
    assert (
        normalize_post_url("urn:li:activity:123456")
        == "https://www.linkedin.com/feed/update/urn:li:activity:123456/"
    )
    assert (
        normalize_post_url("/feed/update/urn:li:activity:123456/")
        == "https://www.linkedin.com/feed/update/urn:li:activity:123456/"
    )
    assert (
        normalize_post_url("https://www.linkedin.com/posts/someone_test-123")
        == "https://www.linkedin.com/posts/someone_test-123"
    )
    with pytest.raises(ValueError):
        normalize_post_url("https://example.com/feed/update/123")

    assert invalid_comment_reason("") is not None
    assert invalid_comment_reason("a" * (MAX_COMMENT_LENGTH + 1)) is not None
    assert invalid_comment_reason("Great post!") is None


async def test_comment_on_post_validation_and_flow() -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)
    fn = await _get_tool_fn(mcp, "comment_on_post")
    ctx = _make_ctx()

    with pytest.raises(CodedToolError):
        await fn(
            post_url="https://example.com/not-linkedin",
            text="Nice!",
            ctx=ctx,
        )

    with patch(
        "linkedin_mcp_server.tools.post.get_ready_extractor",
        new_callable=AsyncMock,
    ) as mock_get:
        res_invalid = await fn(
            post_url="urn:li:activity:123",
            text="   ",
            ctx=ctx,
            confirm_comment=True,
        )

    mock_get.assert_not_awaited()
    assert res_invalid["status"] == "invalid_comment"
    assert res_invalid["commented"] is False

    preview_payload = comment_action_result(
        "https://www.linkedin.com/feed/update/urn:li:activity:123/",
        "preview",
        "Comment preview ready.",
        commented=False,
        retry_safe=True,
        character_count=11,
    )
    commented_payload = comment_action_result(
        "https://www.linkedin.com/feed/update/urn:li:activity:123/",
        "commented",
        "Comment submitted successfully.",
        commented=True,
        retry_safe=False,
        character_count=11,
    )
    extractor = MagicMock()
    extractor.comment_on_post = AsyncMock(
        side_effect=[preview_payload, commented_payload]
    )

    with patch(
        "linkedin_mcp_server.tools.post.get_ready_extractor",
        new_callable=AsyncMock,
        return_value=extractor,
    ):
        res_preview = await fn(
            post_url="urn:li:activity:123",
            text="Great post!",
            ctx=ctx,
            confirm_comment=False,
        )
        res_done = await fn(
            post_url="urn:li:activity:123",
            text="Great post!",
            ctx=ctx,
            confirm_comment=True,
        )

    assert res_preview["status"] == "preview"
    assert res_done["status"] == "commented"
    assert res_done["commented"] is True
