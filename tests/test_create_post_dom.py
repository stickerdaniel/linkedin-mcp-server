"""Browser-DOM tests for PostComposer.create_post workflows."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from patchright.async_api import Error as PlaywrightError, Page, async_playwright

from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.posts import PostComposer
from linkedin_mcp_server.linkedin.session import PageSession

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]


def _make_png(path: Path) -> Path:
    """Write a valid 16x16 solid PNG image to *path*."""
    width, height = 16, 16
    raw = b"".join(b"\x00" + b"\x1a\x73\xe8" * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)
    return path


_TINY_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _compose_html(
    *,
    lang: str = "en",
    promo_overlay: bool = False,
    use_media_editor: bool = True,
    media_editor_sticks: bool = False,
    next_label: str = "Next",
    back_label: str = "Back",
    media_aria_label: str = "Media",
    post_label: str = "Post",
    trigger_file_chooser: bool = True,
    initial_draft: str = "",
) -> str:
    promo_markup = (
        f"""
        <dialog id="promo" open style="position:fixed;inset:0;width:700px;height:520px;z-index:20;">
          <button type="button" aria-label="Dismiss" onclick="this.closest('dialog').remove()">X</button>
          <img src="{_TINY_DATA_URI}" alt="avatar">
          <img src="{_TINY_DATA_URI}" alt="promo1">
          <img src="{_TINY_DATA_URI}" alt="promo2">
          <p>Reactivate Premium</p>
        </dialog>
        """
        if promo_overlay
        else ""
    )

    return f"""<!doctype html>
<html lang="{lang}">
<head><meta charset="utf-8"><title>Compose</title></head>
<body>
  <dialog id="compose" open style="position:fixed;top:24px;left:120px;width:720px;height:520px;z-index:10;">
    <button type="button" aria-label="Dismiss">X</button>
    <img src="{_TINY_DATA_URI}" alt="author-avatar" width="32" height="32">
    <div role="textbox" contenteditable="true" id="editor" style="min-height:120px;border:1px solid #ccc;">{initial_draft}</div>
    <div id="attachments"></div>
    <div id="toolbar">
      <button type="button">Proofread</button>
      <button type="button" id="media-btn" aria-label="{media_aria_label}">Media</button>
    </div>
    <div id="footer">
      <button type="button" aria-label="Post options">...</button>
      <button type="button" id="post-btn" disabled>{post_label}</button>
    </div>
  </dialog>
  {promo_markup}
  <script>
    const compose = document.getElementById('compose');
    const editor = document.getElementById('editor');
    const attachments = document.getElementById('attachments');
    const mediaBtn = document.getElementById('media-btn');
    const postBtn = document.getElementById('post-btn');
    const USE_MEDIA_EDITOR = {str(use_media_editor).lower()};
    const MEDIA_EDITOR_STICKS = {str(media_editor_sticks).lower()};
    const TRIGGER_FILE_CHOOSER = {str(trigger_file_chooser).lower()};

    function updatePostEnabled() {{
      const hasText = editor.innerText.trim().length > 0;
      const hasMedia = attachments.querySelectorAll('img').length > 0;
      postBtn.disabled = !(hasText || hasMedia);
    }}

    editor.addEventListener('input', updatePostEnabled);
    updatePostEnabled();

    function attachBlob(file) {{
      const url = URL.createObjectURL(file);
      const img = document.createElement('img');
      img.src = url;
      img.alt = 'attached';
      attachments.appendChild(img);
      updatePostEnabled();
    }}

    function openMediaEditor(file) {{
      const url = URL.createObjectURL(file);
      const dlg = document.createElement('dialog');
      dlg.id = 'media-editor';
      dlg.setAttribute('open', '');
      dlg.style.cssText = 'position:fixed;top:24px;left:40px;width:900px;height:440px;z-index:30;';
      dlg.innerHTML = `
        <button type="button" aria-label="Dismiss">X</button>
        <img src="${{url}}" alt="Image Preview">
        <img src="${{url}}" alt="image 0">
        <button type="button" aria-label="Edit">Edit</button>
        <button type="button" aria-label="Delete">Del</button>
        <button type="button" id="back-btn">{back_label}</button>
        <button type="button" id="next-btn" disabled>{next_label}</button>
        <button type="button" aria-label="Close content credentials tooltip">x</button>
      `;
      document.body.appendChild(dlg);
      const nextBtn = dlg.querySelector('#next-btn');
      setTimeout(() => {{ nextBtn.disabled = false; }}, 80);
      nextBtn.addEventListener('click', () => {{
        document.body.dataset.nextClicked = 'true';
        if (MEDIA_EDITOR_STICKS) return;
        dlg.remove();
        attachBlob(file);
      }});
    }}

    mediaBtn.addEventListener('click', () => {{
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = 'image/png,image/jpeg';
      input.style.display = 'none';
      input.addEventListener('change', () => {{
        const file = input.files && input.files[0];
        if (!file) return;
        if (USE_MEDIA_EDITOR) {{
          openMediaEditor(file);
        }} else {{
          attachBlob(file);
        }}
      }});
      document.body.appendChild(input);
      if (TRIGGER_FILE_CHOOSER) {{
        input.click();
      }}
    }});

    postBtn.addEventListener('click', () => {{
      document.body.dataset.postClicked = 'true';
      document.body.dataset.submittedText = editor.innerText.trim();
      document.body.dataset.submittedHasBlob = String(
        attachments.querySelectorAll('img[src^="blob:"]').length > 0
      );
      setTimeout(() => {{
        compose.remove();
      }}, 80);
    }});
  </script>
</body>
</html>"""


@pytest.fixture
async def compose_page():
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            context = await browser.new_context(viewport={"width": 1280, "height": 720})
            page = await context.new_page()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            yield page
        finally:
            await browser.close()


def _make_composer(page: Page, html: str) -> PostComposer:
    session = PageSession(page)
    navigator = PageNavigator(session)

    async def _serve(url: str, *, deadline: float | None = None) -> None:
        del deadline
        await page.route(
            f"{url}*",
            lambda route: route.fulfill(
                status=200, content_type="text/html", body=html
            ),
        )
        await page.goto(url, wait_until="domcontentloaded")

    navigator._navigate_to_page = AsyncMock(side_effect=_serve)  # type: ignore[method-assign]
    composer = PostComposer(session, navigator)
    composer._POLL_INTERVAL_MS = 50
    composer._EDITOR_WAIT_TIMEOUT_MS = 500
    composer._OVERLAY_DISMISS_POLLS = 10
    composer._MEDIA_WAIT_POLLS = 12
    composer._POST_ENABLE_POLLS = 10
    composer._PUBLISH_POLL_INTERVAL_MS = 50
    composer._PUBLISH_TEXT_POLLS = 15
    composer._PUBLISH_IMAGE_POLLS = 15
    composer._FILE_CHOOSER_TIMEOUT_MS = 500
    composer._ATTACH_SETTLE_MS = 50
    return composer


async def test_create_post_preview_leaves_editor_untouched_and_does_not_click_post(
    compose_page: Page,
) -> None:
    composer = _make_composer(compose_page, _compose_html())

    res = await composer.create_post("Hello preview", confirm_post=False)

    assert res["status"] == "preview"
    assert res["posted"] is False
    assert res["retry_safe"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.postClicked || ''")
        == ""
    )
    assert (
        await compose_page.evaluate(
            "() => document.getElementById('editor').innerText.trim()"
        )
        == ""
    )


async def test_create_post_refuses_occupied_draft_without_modifying_it(
    compose_page: Page,
) -> None:
    composer = _make_composer(
        compose_page, _compose_html(initial_draft="Existing unfinished draft")
    )

    res = await composer.create_post("New post body", confirm_post=True)

    assert res["status"] == "composer_occupied"
    assert res["posted"] is False
    assert res["retry_safe"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.postClicked || ''")
        == ""
    )
    assert (
        await compose_page.evaluate(
            "() => document.getElementById('editor').innerText.trim()"
        )
        == "Existing unfinished draft"
    )


async def test_create_post_attaches_image_through_media_editor_and_publishes(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "chart.png")
    composer = _make_composer(compose_page, _compose_html())

    res = await composer.create_post(
        "Hello LinkedIn!\nLine two.",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "posted"
    assert res["posted"] is True
    assert res["has_image"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.nextClicked") == "true"
    )
    assert (
        await compose_page.evaluate("() => document.body.dataset.postClicked") == "true"
    )
    assert (
        await compose_page.evaluate("() => document.body.dataset.submittedHasBlob")
        == "true"
    )
    assert "Hello LinkedIn!" in await compose_page.evaluate(
        "() => document.body.dataset.submittedText"
    )


async def test_create_post_dismisses_blocking_promo_overlay_before_posting_image(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "cover.png")
    composer = _make_composer(compose_page, _compose_html(promo_overlay=True))

    res = await composer.create_post(
        "Post despite promo popup",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "posted"
    assert res["posted"] is True
    assert res["has_image"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.submittedHasBlob")
        == "true"
    )


async def test_create_post_refuses_to_publish_when_media_editor_does_not_close(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "stuck.png")
    composer = _make_composer(compose_page, _compose_html(media_editor_sticks=True))

    res = await composer.create_post(
        "Must not publish without image",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "post_failed"
    assert res["posted"] is False
    assert res["retry_safe"] is True
    assert res["has_image"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.postClicked || ''")
        == ""
    )


async def test_create_post_supports_non_english_and_unlisted_locales(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "ja.png")
    composer = _make_composer(
        compose_page,
        _compose_html(
            lang="ja",
            next_label="次へ",
            back_label="戻る",
            media_aria_label="メディア",
            post_label="投稿",
        ),
    )

    res = await composer.create_post(
        "こんにちは LinkedIn!",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "posted"
    assert res["posted"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.submittedHasBlob")
        == "true"
    )


async def test_create_post_falls_back_to_file_input_and_direct_attachment(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "direct.png")
    composer = _make_composer(
        compose_page,
        _compose_html(use_media_editor=False, trigger_file_chooser=False),
    )

    res = await composer.create_post(
        "Direct upload fallback",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "posted"
    assert res["posted"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.submittedHasBlob")
        == "true"
    )


async def test_create_post_ignores_shadow_dom_file_input_when_media_button_fails(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "ignored.png")
    html = f"""<!doctype html>
<html lang="en">
<body>
  <dialog id="compose" open>
    <img src="{_TINY_DATA_URI}" alt="author-avatar">
    <div role="textbox" contenteditable="true"></div>
    <button type="button" aria-label="Media">Media</button>
    <button type="button">Post</button>
  </dialog>
  <div id="interop-outlet"></div>
  <script>
    const host = document.getElementById('interop-outlet');
    const shadow = host.attachShadow({{ mode: 'open' }});
    const input = document.createElement('input');
    input.type = 'file';
    input.addEventListener('change', () => {{
      document.body.dataset.shadowTouched = 'true';
    }});
    shadow.appendChild(input);
  </script>
</body>
</html>"""
    composer = _make_composer(compose_page, html)

    res = await composer.create_post(
        "Should not touch messaging input",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "post_failed"
    assert "file chooser" in res["message"]
    assert res["posted"] is False
    assert (
        await compose_page.evaluate("() => document.body.dataset.shadowTouched || ''")
        == ""
    )


async def test_create_post_opens_composer_via_start_a_post_fallback_on_feed(
    compose_page: Page, tmp_path: Path
) -> None:
    img = _make_png(tmp_path / "feed.png")
    html = f"""<!doctype html>
<html lang="en">
<body>
  <main>
    <button type="button" id="start-post">Start a post</button>
  </main>
  <script>
    document.getElementById('start-post').addEventListener('click', () => {{
      const dlg = document.createElement('dialog');
      dlg.open = true;
      dlg.innerHTML = `
        <img src="{_TINY_DATA_URI}" alt="avatar">
        <div role="textbox" contenteditable="true" id="editor"></div>
        <div id="attachments"></div>
        <button type="button" id="media-btn" aria-label="Media">Media</button>
        <button type="button" id="post-btn" disabled>Post</button>
      `;
      document.body.appendChild(dlg);
      const editor = dlg.querySelector('#editor');
      const attachments = dlg.querySelector('#attachments');
      const postBtn = dlg.querySelector('#post-btn');
      const update = () => {{
        postBtn.disabled = !(editor.innerText.trim() || attachments.querySelector('img'));
      }};
      editor.addEventListener('input', update);
      dlg.querySelector('#media-btn').addEventListener('click', () => {{
        const input = document.createElement('input');
        input.type = 'file';
        input.addEventListener('change', () => {{
          const im = document.createElement('img');
          im.src = URL.createObjectURL(input.files[0]);
          attachments.appendChild(im);
          update();
        }});
        document.body.appendChild(input);
        input.click();
      }});
      postBtn.addEventListener('click', () => {{
        document.body.dataset.submittedHasBlob = String(
          attachments.querySelectorAll('img[src^="blob:"]').length > 0
        );
        document.body.dataset.submittedText = editor.innerText.trim();
        dlg.remove();
      }});
    }});
  </script>
</body>
</html>"""
    composer = _make_composer(compose_page, html)

    res = await composer.create_post(
        "Opened from feed trigger",
        confirm_post=True,
        image_path=str(img),
    )

    assert res["status"] == "posted"
    assert res["posted"] is True
    assert (
        await compose_page.evaluate("() => document.body.dataset.submittedHasBlob")
        == "true"
    )
    assert (
        await compose_page.evaluate("() => document.body.dataset.submittedText")
        == "Opened from feed trigger"
    )


async def test_create_post_returns_outcome_unknown_retry_unsafe_on_post_click_error(
    compose_page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    composer = _make_composer(compose_page, _compose_html())
    monkeypatch.setattr(
        composer,
        "_click_with_fallback",
        AsyncMock(side_effect=PlaywrightError("Target closed mid-click")),
    )

    res = await composer.create_post("Disconnect after submit", confirm_post=True)

    assert res["status"] == "outcome_unknown"
    assert res["posted"] is False
    assert res["retry_safe"] is False
