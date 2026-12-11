from pathlib import Path
from typing import Any, Callable, Coroutine, cast
from unittest.mock import AsyncMock, MagicMock, patch

from fastmcp import Context, FastMCP
from fastmcp.tools import FunctionTool

from linkedin_mcp_server.linkedin.contracts import (
    MAX_POST_LENGTH,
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


async def test_create_post_preview_and_publish() -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)
    fn = await _get_tool_fn(mcp, "create_post")
    ctx = _make_ctx()

    preview_payload = post_action_result(
        "https://www.linkedin.com/sharing/compose",
        "preview",
        "Post preview ready. Call again with confirm_post=True to publish.",
        posted=False,
        retry_safe=True,
        character_count=12,
    )
    posted_payload = post_action_result(
        "https://www.linkedin.com/feed/",
        "posted",
        "Post published successfully.",
        posted=True,
        retry_safe=False,
        character_count=12,
    )

    extractor = MagicMock()
    extractor.create_post = AsyncMock(side_effect=[preview_payload, posted_payload])

    with patch(
        "linkedin_mcp_server.tools.post.get_ready_extractor",
        new_callable=AsyncMock,
        return_value=extractor,
    ):
        res_preview = await fn(text="Hello world!", ctx=ctx, confirm_post=False)
        res_posted = await fn(text="Hello world!", ctx=ctx, confirm_post=True)

    assert res_preview["status"] == "preview"
    assert res_preview["posted"] is False
    assert res_posted["status"] == "posted"
    assert res_posted["posted"] is True
    assert extractor.create_post.await_count == 2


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
