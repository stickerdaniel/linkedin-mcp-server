"""Tests for LinkedIn post formatting and post composition tools."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from fastmcp import FastMCP
from fastmcp.tools import FunctionTool
import pytest

from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode
from linkedin_mcp_server.linkedin.post_composer import PostComposer
from linkedin_mcp_server.linkedin.post_formatter import (
    LINKEDIN_POST_MAX_CHARS,
    format_linkedin_post,
    to_unicode_bold,
    to_unicode_italic,
    to_unicode_monospace,
)
from linkedin_mcp_server.tools.post import register_post_tools


def test_format_markdown_to_unicode_preserves_structure() -> None:
    raw = (
        "# Weekly Update\n\n"
        "Here is **important news** and *subtle emphasis* plus `uv run pytest`.\n\n"
        "- First **point**\n"
        "- Second point with [docs](https://example.com/docs)\n"
        "  - Nested detail\n\n"
        "> A thoughtful quote\n\n"
        "Read more #AI #LinkedIn"
    )
    res = format_linkedin_post(raw)

    assert res.within_limit is True
    assert res.character_count == len(res.formatted_text)
    assert res.remaining_characters == LINKEDIN_POST_MAX_CHARS - res.character_count
    assert to_unicode_bold("Weekly Update") in res.formatted_text
    assert to_unicode_bold("important news") in res.formatted_text
    assert to_unicode_italic("subtle emphasis") in res.formatted_text
    assert to_unicode_monospace("uv run pytest") in res.formatted_text
    assert "• First " in res.formatted_text
    assert "  ◦ Nested detail" in res.formatted_text
    assert "docs (https://example.com/docs)" in res.formatted_text
    assert "│ A thoughtful quote" in res.formatted_text
    assert res.hashtags == ["#AI", "#LinkedIn"]
    assert res.warnings == []


def test_format_plain_style_strips_markdown_without_unicode_math() -> None:
    raw = "## Title\n\n**Bold** and *italic* and `code` and ~~old~~."
    res = format_linkedin_post(raw, style="plain", bullet_style="arrow")

    assert res.formatted_text == "Title\n\nBold and italic and code and old."
    assert to_unicode_bold("Bold") not in res.formatted_text


def test_format_collapses_excess_blank_lines_and_normalizes_crlf() -> None:
    raw = "Line 1\r\n\r\n\r\n\r\nLine 2\rLine 3"
    res = format_linkedin_post(raw)
    assert res.formatted_text == "Line 1\n\nLine 2\nLine 3"


def test_format_warns_on_over_limit_and_too_many_hashtags() -> None:
    tags = " ".join(f"#tag{i}" for i in range(7))
    long_text = ("a" * (LINKEDIN_POST_MAX_CHARS + 10)) + " " + tags
    res = format_linkedin_post(long_text)

    assert res.within_limit is False
    assert res.remaining_characters < 0
    assert len(res.warnings) == 2


def test_format_rejects_empty_or_invalid_options() -> None:
    with pytest.raises(ValueError, match="non-whitespace"):
        format_linkedin_post("   \n\t ")
    with pytest.raises(ValueError, match="Unsupported style"):
        format_linkedin_post("hello", style=cast(Any, "fancy"))
    with pytest.raises(ValueError, match="Unsupported bullet_style"):
        format_linkedin_post("hello", bullet_style=cast(Any, "star"))


async def test_post_composer_preview_does_not_submit() -> None:
    page = MagicMock()
    page.url = "https://www.linkedin.com/feed/"
    page.wait_for_selector = AsyncMock()
    page.keyboard = MagicMock()
    page.keyboard.press = AsyncMock()
    page.evaluate = AsyncMock(
        side_effect=[
            {"status": "clicked"},  # _FIND_START_POST_BUTTON_JS
            {"open": True, "alert": None},  # _CHECK_DIALOG_STATE_JS
            {
                "status": "written",
                "matched": True,
                "observedLength": 10,
            },  # _WRITE_POST_EDITOR_JS
        ]
    )

    session = MagicMock()
    session.page = page
    session.check_rate_limit = AsyncMock()
    navigator = MagicMock()
    navigator._navigate_to_page = AsyncMock()

    composer = PostComposer(session, navigator)
    result = await composer.create_post("**Hello** LinkedIn!", confirm_post=False)

    assert result["status"] == "preview"
    assert result["posted"] is False
    assert result["retry_safe"] is True
    assert result["editor_verified"] is True
    assert to_unicode_bold("Hello") in result["formatted_text"]
    page.keyboard.press.assert_awaited_once_with("Escape")


async def test_post_composer_publishes_and_confirms_dialog_close() -> None:
    page = MagicMock()
    page.url = "https://www.linkedin.com/feed/"
    page.wait_for_selector = AsyncMock()
    page.evaluate = AsyncMock(
        side_effect=[
            {"status": "clicked"},  # _FIND_START_POST_BUTTON_JS
            {"open": True, "alert": None},  # _CHECK_DIALOG_STATE_JS (open)
            {
                "status": "written",
                "matched": True,
                "observedLength": 10,
            },  # _WRITE_POST_EDITOR_JS
            {"status": "clicked"},  # _SUBMIT_POST_JS
            {"open": False, "alert": None},  # _CHECK_DIALOG_STATE_JS (closed)
        ]
    )

    session = MagicMock()
    session.page = page
    session.check_rate_limit = AsyncMock()
    navigator = MagicMock()
    navigator._navigate_to_page = AsyncMock()

    composer = PostComposer(session, navigator)
    result = await composer.create_post("Hello **world**", confirm_post=True)

    assert result["status"] == "posted"
    assert result["posted"] is True
    assert result["retry_safe"] is False


async def test_mcp_format_post_and_create_post_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = FastMCP("test")
    register_post_tools(mcp)

    format_tool = await mcp.get_tool("format_post")
    assert format_tool is not None
    format_fn = format_tool.fn if isinstance(format_tool, FunctionTool) else None
    assert format_fn is not None

    formatted: dict[str, Any] = await format_fn(content="**Launch** day!")
    assert to_unicode_bold("Launch") in formatted["formatted_text"]
    assert formatted["within_limit"] is True

    create_tool = await mcp.get_tool("create_post")
    assert create_tool is not None
    create_fn = create_tool.fn if isinstance(create_tool, FunctionTool) else None
    assert create_fn is not None

    mock_extractor = MagicMock()
    mock_extractor.create_post = AsyncMock(
        return_value={"status": "preview", "posted": False, "retry_safe": True}
    )
    ready = AsyncMock(return_value=mock_extractor)
    monkeypatch.setattr("linkedin_mcp_server.tools.post.get_ready_extractor", ready)

    ctx = MagicMock()
    ctx.report_progress = AsyncMock()

    with pytest.raises(CodedToolError) as exc_info:
        await create_fn(content="   ", ctx=ctx, confirm_post=False)
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT
    ready.assert_not_awaited()

    with pytest.raises(CodedToolError) as exc_info:
        await create_fn(
            content="Hello",
            ctx=ctx,
            confirm_post=False,
            media_paths=["/nonexistent/file.png"],
        )
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT
    ready.assert_not_awaited()

    preview = await create_fn(content="**Launch** day!", ctx=ctx, confirm_post=False)
    assert preview["status"] == "preview"
    mock_extractor.create_post.assert_awaited_once()


def test_validate_media_paths_accepts_images_video_or_pdf(tmp_path) -> None:
    from linkedin_mcp_server.linkedin.post_formatter import validate_media_paths

    img1 = tmp_path / "a.png"
    img2 = tmp_path / "b.jpg"
    img1.write_bytes(b"pngdata")
    img2.write_bytes(b"jpgdata")
    kind, paths = validate_media_paths([str(img1), str(img2)])
    assert kind == "image"
    assert len(paths) == 2

    pdf = tmp_path / "deck.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    kind, paths = validate_media_paths([str(pdf)])
    assert kind == "document"
    assert paths == [pdf.resolve()]

    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"mp4data")
    kind, paths = validate_media_paths([str(vid)])
    assert kind == "video"
    assert paths == [vid.resolve()]


def test_validate_media_paths_rejects_mixed_empty_or_excess(tmp_path) -> None:
    from linkedin_mcp_server.linkedin.post_formatter import validate_media_paths

    img = tmp_path / "a.png"
    img.write_bytes(b"png")
    pdf = tmp_path / "deck.pdf"
    pdf.write_bytes(b"%PDF")
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    bad = tmp_path / "notes.txt"
    bad.write_text("hi")

    with pytest.raises(ValueError, match="Cannot mix"):
        validate_media_paths([str(img), str(pdf)])
    with pytest.raises(ValueError, match="empty"):
        validate_media_paths([str(empty)])
    with pytest.raises(ValueError, match="Unsupported media"):
        validate_media_paths([str(bad)])
    with pytest.raises(ValueError, match="at most 1 document"):
        validate_media_paths([str(pdf), str(pdf)])


async def test_post_composer_attaches_pdf_in_preview(tmp_path) -> None:
    pdf = tmp_path / "slides.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    file_input = MagicMock()
    file_input.set_input_files = AsyncMock()
    dialog_locator = MagicMock()
    dialog_locator.nth.return_value.locator.return_value.nth.return_value = file_input

    page = MagicMock()
    page.url = "https://www.linkedin.com/feed/"
    page.wait_for_selector = AsyncMock()
    page.locator = MagicMock(return_value=dialog_locator)
    page.keyboard = MagicMock()
    page.keyboard.press = AsyncMock()
    page.evaluate = AsyncMock(
        side_effect=[
            {"status": "clicked"},  # _FIND_START_POST_BUTTON_JS
            {"open": True, "alert": None},  # _CHECK_DIALOG_STATE_JS
            {
                "status": "written",
                "matched": True,
                "observedLength": 10,
            },  # _WRITE_POST_EDITOR_JS
            {
                "found": True,
                "dialogIndex": 0,
                "inputIndex": 0,
                "accept": ".pdf",
            },  # _FIND_MATCHING_FILE_INPUT_JS
            {
                "state": "composer_ready",
                "submitReady": True,
            },  # _SETTLE_MEDIA_SUBSTEP_JS
        ]
    )

    session = MagicMock()
    session.page = page
    session.check_rate_limit = AsyncMock()
    navigator = MagicMock()
    navigator._navigate_to_page = AsyncMock()

    composer = PostComposer(session, navigator)
    result = await composer.create_post(
        "**Deck** attached",
        confirm_post=False,
        media_paths=[str(pdf)],
        document_title="My Deck",
    )

    assert result["status"] == "preview"
    assert result["attachments_verified"] is True
    assert result["attachments"][0]["kind"] == "document"
    assert result["attachments"][0]["name"] == "slides.pdf"
    file_input.set_input_files.assert_awaited_once_with([str(pdf.resolve())])
