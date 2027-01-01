"""Browser-DOM tests for PostComposer JavaScript snippets against a synthetic DOM."""

from __future__ import annotations

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.linkedin.post_composer import (
    _CHECK_DIALOG_STATE_JS,
    _CLICK_TOOLBAR_BUTTON_JS,
    _FIND_MATCHING_FILE_INPUT_JS,
    _FIND_START_POST_BUTTON_JS,
    _SETTLE_MEDIA_SUBSTEP_JS,
    _SUBMIT_POST_JS,
    _TOOLBAR_BUTTON_COUNT_JS,
    _WRITE_POST_EDITOR_JS,
)

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

_SYNTHETIC_COMPOSER_HTML = """
<!doctype html>
<html>
<body>
  <main>
    <section>
      <button id="start-post" style="width: 240px; height: 40px;">Start a post</button>
    </section>
    <article data-urn="urn:li:activity:1">
      <button style="width: 200px; height: 40px;">Feed item button</button>
    </article>
  </main>
  <script>
    document.getElementById('start-post').addEventListener('click', () => {
      const dialog = document.createElement('div');
      dialog.setAttribute('role', 'dialog');
      dialog.innerHTML = `
        <div role="textbox" contenteditable="true" style="width: 300px; height: 100px;"></div>
        <input type="file" accept="image/*" style="display: none;" />
        <div id="preview-slot"></div>
        <button id="media-btn" type="button">Media</button>
        <button id="submit-btn" type="button" disabled>Post</button>
      `;
      document.body.appendChild(dialog);
      const tb = dialog.querySelector('[role="textbox"]');
      const submit = dialog.querySelector('#submit-btn');
      const fileInput = dialog.querySelector('input[type="file"]');
      tb.addEventListener('input', () => {
        if (tb.innerText.trim()) submit.disabled = false;
      });
      fileInput.addEventListener('change', () => {
        const img = document.createElement('img');
        img.src = 'data:image/gif;base64,R0lGODlhAQABAAAAACw=';
        img.style.width = '20px';
        img.style.height = '20px';
        dialog.querySelector('#preview-slot').appendChild(img);
      });
      submit.addEventListener('click', () => {
        dialog.remove();
      });
    });
  </script>
</body>
</html>
"""


async def test_post_composer_js_runs_end_to_end_in_chromium(tmp_path) -> None:
    try:
        pw_cm = async_playwright()
        pw = await pw_cm.__aenter__()
    except Exception as exc:
        pytest.skip(f"playwright unavailable: {exc}")

    try:
        try:
            browser = await pw.chromium.launch(channel="chromium", headless=True)
        except Exception as exc:
            pytest.skip(f"chromium unavailable: {exc}")

        try:
            page = await browser.new_page()
            await page.set_content(_SYNTHETIC_COMPOSER_HTML)

            clicked = await page.evaluate(_FIND_START_POST_BUTTON_JS)
            assert clicked == {"status": "clicked"}

            state = await page.evaluate(_CHECK_DIALOG_STATE_JS)
            assert state == {"open": True, "alert": None}

            written = await page.evaluate(
                _WRITE_POST_EDITOR_JS, {"text": "Line 1\n\nLine 2"}
            )
            assert written["status"] == "written"
            assert written["matched"] is True

            assert await page.evaluate(_TOOLBAR_BUTTON_COUNT_JS) == 1
            assert await page.evaluate(_CLICK_TOOLBAR_BUTTON_JS, 0) is True

            file_match = await page.evaluate(_FIND_MATCHING_FILE_INPUT_JS, "image")
            assert file_match["found"] is True

            img = tmp_path / "pixel.gif"
            img.write_bytes(
                b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
            )
            await (
                page.locator('[role="dialog"]')
                .nth(file_match["dialogIndex"])
                .locator('input[type="file"]')
                .nth(file_match["inputIndex"])
                .set_input_files([str(img)])
            )

            settled = await page.evaluate(_SETTLE_MEDIA_SUBSTEP_JS, None)
            assert settled == {"state": "composer_ready", "submitReady": True}

            submitted = await page.evaluate(_SUBMIT_POST_JS)
            assert submitted == {"status": "clicked"}

            closed = await page.evaluate(_CHECK_DIALOG_STATE_JS)
            assert closed == {"open": False, "alert": None}
        finally:
            await browser.close()
    finally:
        await pw_cm.__aexit__(None, None, None)
