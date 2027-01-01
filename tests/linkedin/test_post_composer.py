"""Workflow tests for linkedin_mcp_server.linkedin.post_composer."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from linkedin_mcp_server.core.exceptions import LinkedInOperationError
from linkedin_mcp_server.linkedin.post_composer import PostComposer


async def test_post_composer_aborts_publish_when_attachment_unverified(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img = tmp_path / "photo.png"
    img.write_bytes(b"png")

    file_input = MagicMock()
    file_input.set_input_files = AsyncMock()
    dialog_locator = MagicMock()
    dialog_locator.nth.return_value.locator.return_value.nth.return_value = file_input

    page = MagicMock()
    page.url = "https://www.linkedin.com/feed/"
    page.wait_for_selector = AsyncMock()
    page.locator = MagicMock(return_value=dialog_locator)
    page.evaluate = AsyncMock(
        side_effect=[
            {"status": "clicked"},  # _FIND_START_POST_BUTTON_JS
            {"open": True, "alert": None},  # _CHECK_DIALOG_STATE_JS
            {
                "status": "written",
                "matched": True,
                "observedLength": 5,
            },  # _WRITE_POST_EDITOR_JS
            {
                "found": True,
                "dialogIndex": 0,
                "inputIndex": 0,
                "accept": "image/*",
            },  # _FIND_MATCHING_FILE_INPUT_JS
        ]
    )

    session = MagicMock()
    session.page = page
    session.check_rate_limit = AsyncMock()
    navigator = MagicMock()
    navigator._navigate_to_page = AsyncMock()

    composer = PostComposer(session, navigator)
    monkeypatch.setattr(composer, "_attach_media", AsyncMock(return_value=False))

    result = await composer.create_post(
        "Hello", confirm_post=True, media_paths=[str(img)]
    )

    assert result["status"] == "attachment_failed"
    assert result["posted"] is False
    assert result["retry_safe"] is True
    assert result["attachments_verified"] is False


async def test_attach_media_raises_on_linkedin_alert(tmp_path) -> None:
    pdf = tmp_path / "bad.pdf"
    pdf.write_bytes(b"%PDF")

    file_input = MagicMock()
    file_input.set_input_files = AsyncMock()
    dialog_locator = MagicMock()
    dialog_locator.nth.return_value.locator.return_value.nth.return_value = file_input

    page = MagicMock()
    page.locator = MagicMock(return_value=dialog_locator)
    page.evaluate = AsyncMock(
        side_effect=[
            {
                "found": True,
                "dialogIndex": 0,
                "inputIndex": 0,
                "accept": ".pdf",
            },
            {"state": "alert", "alert": "File exceeds size limit"},
        ]
    )

    session = MagicMock()
    session.page = page
    navigator = MagicMock()
    composer = PostComposer(session, navigator)

    with pytest.raises(LinkedInOperationError, match="File exceeds size limit"):
        await composer._attach_media("document", [pdf])
