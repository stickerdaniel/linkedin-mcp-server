"""Unit tests for the create_post MCP tool and post contract validation."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Coroutine, cast
from unittest.mock import AsyncMock, MagicMock, patch

from fastmcp import Context, FastMCP
from fastmcp.tools import FunctionTool
import pytest

from linkedin_mcp_server.linkedin.contracts import (
    MAX_POST_LENGTH,
    POST_INTERRUPTED_WARNING,
    invalid_image_path_reason,
    invalid_post_reason,
    post_action_result,
)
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


def test_invalid_post_reason() -> None:
    assert invalid_post_reason("") is not None
    assert invalid_post_reason("   \n  ") is not None
    assert invalid_post_reason("hello\x00world") is not None
    assert invalid_post_reason("hello\tworld") is not None
    assert invalid_post_reason("a" * (MAX_POST_LENGTH + 1)) is not None
    assert invalid_post_reason("Hello LinkedIn!\n\nNew post.") is None


def test_invalid_image_path_reason(tmp_path: Path) -> None:
    assert invalid_image_path_reason("   ") is not None
    assert invalid_image_path_reason(str(tmp_path / "missing.png")) is not None

    bad_ext = tmp_path / "doc.pdf"
    bad_ext.write_bytes(b"pdf")
    assert invalid_image_path_reason(str(bad_ext)) is not None

    empty_img = tmp_path / "empty.png"
    empty_img.write_bytes(b"")
    assert invalid_image_path_reason(str(empty_img)) is not None

    valid_img = tmp_path / "cover.jpg"
    valid_img.write_bytes(b"\xff\xd8\xff\xe0")
    assert invalid_image_path_reason(str(valid_img)) is None


async def test_create_post_rejects_invalid_text_without_browser() -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)
    fn = await _get_tool_fn(mcp, "create_post")
    ctx = _make_ctx()

    with patch(
        "linkedin_mcp_server.tools.post.get_ready_extractor",
        new_callable=AsyncMock,
    ) as mock_get:
        res = await fn(text="   ", ctx=ctx, confirm_post=True)

    mock_get.assert_not_awaited()
    assert res["status"] == "invalid_post"
    assert res["posted"] is False
    assert res["retry_safe"] is True


async def test_create_post_rejects_invalid_image_without_browser(
    tmp_path: Path,
) -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)
    fn = await _get_tool_fn(mcp, "create_post")
    ctx = _make_ctx()

    with patch(
        "linkedin_mcp_server.tools.post.get_ready_extractor",
        new_callable=AsyncMock,
    ) as mock_get:
        res = await fn(
            text="Hello!",
            ctx=ctx,
            confirm_post=True,
            image_path=str(tmp_path / "missing.png"),
        )

    mock_get.assert_not_awaited()
    assert res["status"] == "invalid_post"
    assert res["posted"] is False
    assert res["has_image"] is True


async def test_create_post_forwards_arguments_and_returns_result(
    tmp_path: Path,
) -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)
    fn = await _get_tool_fn(mcp, "create_post")
    ctx = _make_ctx()
    img = tmp_path / "chart.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    preview_payload = post_action_result(
        "https://www.linkedin.com/sharing/compose",
        "preview",
        "Post preview ready. Call again with confirm_post=True to publish.",
        posted=False,
        retry_safe=True,
        character_count=12,
        has_image=True,
    )
    posted_payload = post_action_result(
        "https://www.linkedin.com/feed/",
        "posted",
        "Post published successfully.",
        posted=True,
        retry_safe=False,
        character_count=12,
        has_image=True,
    )

    extractor = MagicMock()
    extractor.create_post = AsyncMock(side_effect=[preview_payload, posted_payload])

    with patch(
        "linkedin_mcp_server.tools.post.get_ready_extractor",
        new_callable=AsyncMock,
        return_value=extractor,
    ):
        res_preview = await fn(
            text="Hello world!", ctx=ctx, confirm_post=False, image_path=str(img)
        )
        res_posted = await fn(
            text="Hello world!", ctx=ctx, confirm_post=True, image_path=str(img)
        )

    assert res_preview["status"] == "preview"
    assert res_posted["status"] == "posted"
    assert res_posted["posted"] is True
    assert extractor.create_post.await_args_list[0].kwargs == {
        "confirm_post": False,
        "image_path": str(img),
    }
    assert extractor.create_post.await_args_list[1].kwargs == {
        "confirm_post": True,
        "image_path": str(img),
    }


@pytest.mark.parametrize(
    ("retry_safe", "expects_warning"),
    [(False, True), (True, False)],
)
async def test_create_post_logs_warning_when_final_progress_cancelled(
    caplog: pytest.LogCaptureFixture,
    retry_safe: bool,
    expects_warning: bool,
) -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)
    fn = await _get_tool_fn(mcp, "create_post")
    ctx = _make_ctx()
    ctx.report_progress = AsyncMock(
        side_effect=[None, asyncio.CancelledError("client went away")]
    )

    extractor = MagicMock()
    extractor.create_post = AsyncMock(
        return_value=post_action_result(
            "https://www.linkedin.com/sharing/compose",
            "posted" if not retry_safe else "preview",
            "done",
            posted=not retry_safe,
            retry_safe=retry_safe,
            character_count=5,
        )
    )

    with (
        caplog.at_level(logging.WARNING),
        patch(
            "linkedin_mcp_server.tools.post.get_ready_extractor",
            new_callable=AsyncMock,
            return_value=extractor,
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await fn(text="Hello", ctx=ctx, confirm_post=not retry_safe)

    assert (POST_INTERRUPTED_WARNING in caplog.text) is expects_warning
