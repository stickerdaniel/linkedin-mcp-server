"""Format Markdown and rich text into LinkedIn-ready post text.

LinkedIn's post composer ignores Markdown syntax (``**bold**``, ``# Heading``,
``- item``, ``[label](url)``) and often mangles line breaks when text is
copy-pasted from editors or AI chats. This module converts Markdown into
clean LinkedIn-compatible text using Unicode Mathematical Alphanumeric Symbols
(or clean plain text when ``style="plain"`` is requested), normalizes spacing,
and computes LinkedIn-specific metrics such as the 3,000-character limit and
the ~210-character "See more" fold preview.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal

LINKEDIN_POST_MAX_CHARS = 3000
LINKEDIN_SEE_MORE_CHARS = 210
LINKEDIN_SEE_MORE_LINES = 3
LINKEDIN_RECOMMENDED_MAX_HASHTAGS = 5
LINKEDIN_MAX_IMAGES_PER_POST = 20

PostFormatStyle = Literal["unicode", "plain"]
BulletStyle = Literal["bullet", "arrow", "square", "check", "dash"]
MediaKind = Literal["image", "video", "document"]

IMAGE_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})
VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mov", ".avi", ".wmv", ".mkv", ".webm"}
)
DOCUMENT_EXTENSIONS: frozenset[str] = frozenset(
    {".pdf", ".doc", ".docx", ".ppt", ".pptx"}
)

_BULLET_CHARS: dict[BulletStyle, str] = {
    "bullet": "•",
    "arrow": "→",
    "square": "▪",
    "check": "✓",
    "dash": "-",
}

# Unicode Mathematical Sans-Serif Bold (U+1D5D4..U+1D607, digits U+1D7EC..U+1D7F5)
_BOLD_UPPER_START = 0x1D5D4
_BOLD_LOWER_START = 0x1D5EE
_BOLD_DIGIT_START = 0x1D7EC

# Unicode Mathematical Sans-Serif Italic (U+1D608..U+1D63B)
_ITALIC_UPPER_START = 0x1D608
_ITALIC_LOWER_START = 0x1D622

# Unicode Mathematical Sans-Serif Bold Italic (U+1D63C..U+1D66F)
_BOLD_ITALIC_UPPER_START = 0x1D63C
_BOLD_ITALIC_LOWER_START = 0x1D656

# Unicode Mathematical Monospace (U+1D670..U+1D6A3, digits U+1D7F6..U+1D7FF)
_MONO_UPPER_START = 0x1D670
_MONO_LOWER_START = 0x1D68A
_MONO_DIGIT_START = 0x1D7F6

_COMBINING_STROKE = "\u0336"

_FENCED_CODE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\n(.*?)```", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^([ \t]*)[-*+]\s+(.*)$")
_ORDERED_RE = re.compile(r"^([ \t]*)(\d+)[.)]\s+(.*)$")
_BLOCKQUOTE_RE = re.compile(r"^>\s?(.*)$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(.+?)\*\*\*|___(.+?)___")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_ITALIC_RE = re.compile(
    r"(?<!\*)\*(?!\*)([^*\n]+?)(?<!\*)\*(?!\*)|(?<!\w)_(?!_)([^_\n]+?)(?<!_)_(?!\w)"
)
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_HASHTAG_RE = re.compile(r"(?<!\w)#([A-Za-z][A-Za-z0-9_]{0,49})\b")


def _map_chars(
    text: str,
    *,
    upper_start: int,
    lower_start: int,
    digit_start: int | None = None,
) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 65 <= code <= 90:  # A-Z
            out.append(chr(upper_start + (code - 65)))
        elif 97 <= code <= 122:  # a-z
            out.append(chr(lower_start + (code - 97)))
        elif digit_start is not None and 48 <= code <= 57:  # 0-9
            out.append(chr(digit_start + (code - 48)))
        else:
            out.append(ch)
    return "".join(out)


def to_unicode_bold(text: str) -> str:
    """Convert ASCII letters and digits to Mathematical Sans-Serif Bold."""
    return _map_chars(
        text,
        upper_start=_BOLD_UPPER_START,
        lower_start=_BOLD_LOWER_START,
        digit_start=_BOLD_DIGIT_START,
    )


def to_unicode_italic(text: str) -> str:
    """Convert ASCII letters to Mathematical Sans-Serif Italic."""
    return _map_chars(
        text,
        upper_start=_ITALIC_UPPER_START,
        lower_start=_ITALIC_LOWER_START,
    )


def to_unicode_bold_italic(text: str) -> str:
    """Convert ASCII letters to Mathematical Sans-Serif Bold Italic."""
    return _map_chars(
        text,
        upper_start=_BOLD_ITALIC_UPPER_START,
        lower_start=_BOLD_ITALIC_LOWER_START,
    )


def to_unicode_monospace(text: str) -> str:
    """Convert ASCII letters and digits to Mathematical Monospace."""
    return _map_chars(
        text,
        upper_start=_MONO_UPPER_START,
        lower_start=_MONO_LOWER_START,
        digit_start=_MONO_DIGIT_START,
    )


def to_unicode_strikethrough(text: str) -> str:
    """Apply Unicode combining long stroke overlay to non-whitespace characters."""
    return "".join(ch if ch.isspace() else f"{ch}{_COMBINING_STROKE}" for ch in text)


_PH_RE = re.compile(r"\uE000\d+\uE001")


def _transform_outside_placeholders(text: str, fn) -> str:
    """Apply *fn* only to substrings outside stashed placeholder tokens."""
    parts: list[str] = []
    last = 0
    for match in _PH_RE.finditer(text):
        if match.start() > last:
            parts.append(fn(text[last : match.start()]))
        parts.append(match.group(0))
        last = match.end()
    if last < len(text):
        parts.append(fn(text[last:]))
    return "".join(parts)


def _format_inline(text: str, *, style: PostFormatStyle) -> str:
    """Convert inline Markdown spans (links, code, bold, italic, strike)."""
    # Preserve inline code spans and URLs first so underscores/asterisks inside
    # them are never rewritten by emphasis substitutions, and protect the
    # placeholders themselves from being altered by bold/italic/strike rules.
    placeholders: list[str] = []

    def _stash(value: str) -> str:
        token = f"\ue000{len(placeholders)}\ue001"
        placeholders.append(value)
        return token

    def _stash_code(match: re.Match[str]) -> str:
        inner = match.group(1)
        rendered = to_unicode_monospace(inner) if style == "unicode" else inner
        return _stash(rendered)

    text = _INLINE_CODE_RE.sub(_stash_code, text)

    # Convert [label](url) -> "label (url)" or just "url", stashing the URL.
    def _replace_link(match: re.Match[str]) -> str:
        label, url = match.group(1).strip(), match.group(2).strip()
        stashed_url = _stash(url)
        if not label or label == url:
            return stashed_url
        return f"{label} ({stashed_url})"

    def _open_delimiters(before: str) -> set[str]:
        opened: set[str] = set()
        i = 0
        n = len(before)
        while i < n:
            if before.startswith("***", i):
                if "***" in opened:
                    opened.remove("***")
                elif "*" in opened and "**" in opened:
                    opened.remove("*")
                    opened.remove("**")
                else:
                    opened.add("***")
                i += 3
            elif before.startswith("___", i):
                if "___" in opened:
                    opened.remove("___")
                elif "_" in opened and "__" in opened:
                    opened.remove("_")
                    opened.remove("__")
                else:
                    opened.add("___")
                i += 3
            elif before.startswith("**", i):
                if "**" in opened:
                    opened.remove("**")
                else:
                    opened.add("**")
                i += 2
            elif before.startswith("__", i):
                if "__" in opened:
                    opened.remove("__")
                else:
                    opened.add("__")
                i += 2
            elif before.startswith("~~", i):
                if "~~" in opened:
                    opened.remove("~~")
                else:
                    opened.add("~~")
                i += 2
            elif before[i] == "*":
                if "*" in opened:
                    opened.remove("*")
                else:
                    opened.add("*")
                i += 1
            elif before[i] == "_":
                prev_ch = before[i - 1] if i > 0 else ""
                next_ch = before[i + 1] if i + 1 < n else ""
                is_opener = (
                    not prev_ch.isalnum()
                    and prev_ch != "_"
                    and bool(next_ch)
                    and not next_ch.isspace()
                )
                is_closer = (
                    not next_ch.isalnum()
                    and next_ch != "_"
                    and bool(prev_ch)
                    and not prev_ch.isspace()
                )
                if "_" in opened and is_closer:
                    opened.remove("_")
                elif "_" not in opened and is_opener:
                    opened.add("_")
                i += 1
            else:
                i += 1
        return opened

    def _strip_closing_delimiters(raw: str, before: str) -> str:
        opened = _open_delimiters(before)
        stripped = raw
        while stripped:
            if stripped.endswith("***") and (
                "***" in opened or ("*" in opened and "**" in opened)
            ):
                if "***" in opened:
                    opened.remove("***")
                else:
                    opened.discard("*")
                    opened.discard("**")
                stripped = stripped[:-3]
            elif stripped.endswith("___") and (
                "___" in opened or ("_" in opened and "__" in opened)
            ):
                if "___" in opened:
                    opened.remove("___")
                else:
                    opened.discard("_")
                    opened.discard("__")
                stripped = stripped[:-3]
            elif stripped.endswith("**") and "**" in opened:
                opened.remove("**")
                stripped = stripped[:-2]
            elif stripped.endswith("__") and "__" in opened:
                opened.remove("__")
                stripped = stripped[:-2]
            elif stripped.endswith("~~") and "~~" in opened:
                opened.remove("~~")
                stripped = stripped[:-2]
            elif (
                stripped.endswith("*") and not stripped.endswith("**") and "*" in opened
            ):
                opened.remove("*")
                stripped = stripped[:-1]
            elif (
                stripped.endswith("_") and not stripped.endswith("__") and "_" in opened
            ):
                opened.remove("_")
                stripped = stripped[:-1]
            else:
                break
        return stripped

    text = _LINK_RE.sub(_replace_link, text)

    # Scan bare URLs left-to-right so already-stashed URLs cannot affect
    # delimiter counts for later URLs on the same line.
    out_parts: list[str] = []
    last_pos = 0
    for url_match in re.finditer(r"https?://\S+", text):
        out_parts.append(text[last_pos : url_match.start()])
        before = "".join(out_parts)
        raw_url = url_match.group(0)
        clean_url = _strip_closing_delimiters(raw_url, before)
        trailing = raw_url[len(clean_url) :]
        out_parts.append(_stash(clean_url) + trailing)
        last_pos = url_match.end()
    out_parts.append(text[last_pos:])
    text = "".join(out_parts)

    if style == "unicode":
        text = _BOLD_ITALIC_RE.sub(
            lambda m: _transform_outside_placeholders(
                m.group(1) or m.group(2) or "", to_unicode_bold_italic
            ),
            text,
        )
        text = _BOLD_RE.sub(
            lambda m: _transform_outside_placeholders(
                m.group(1) or m.group(2) or "", to_unicode_bold
            ),
            text,
        )
        text = _ITALIC_RE.sub(
            lambda m: _transform_outside_placeholders(
                m.group(1) or m.group(2) or "", to_unicode_italic
            ),
            text,
        )
        text = _STRIKE_RE.sub(
            lambda m: _transform_outside_placeholders(
                m.group(1), to_unicode_strikethrough
            ),
            text,
        )
    else:
        text = _BOLD_ITALIC_RE.sub(lambda m: m.group(1) or m.group(2) or "", text)
        text = _BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", text)
        text = _ITALIC_RE.sub(lambda m: m.group(1) or m.group(2) or "", text)
        text = _STRIKE_RE.sub(lambda m: m.group(1), text)

    for idx, rendered in enumerate(placeholders):
        text = text.replace(f"\ue000{idx}\ue001", rendered)

    return text


def _compute_see_more_preview(text: str) -> str:
    """Approximate what LinkedIn shows above the '...see more' fold."""
    if not text:
        return ""
    lines = text.splitlines()
    visible_lines = lines[:LINKEDIN_SEE_MORE_LINES]
    joined = "\n".join(visible_lines)
    if len(joined) > LINKEDIN_SEE_MORE_CHARS:
        return joined[:LINKEDIN_SEE_MORE_CHARS].rstrip() + "…"
    if len(lines) > LINKEDIN_SEE_MORE_LINES:
        return joined.rstrip() + "…"
    return joined


@dataclass(frozen=True, slots=True)
class FormattedPost:
    """Formatted LinkedIn post text and diagnostics."""

    formatted_text: str
    character_count: int
    remaining_characters: int
    within_limit: bool
    line_count: int
    see_more_preview: str
    hashtags: list[str]
    warnings: list[str]

    def to_dict(self) -> dict[str, object]:
        return {
            "formatted_text": self.formatted_text,
            "character_count": self.character_count,
            "remaining_characters": self.remaining_characters,
            "within_limit": self.within_limit,
            "line_count": self.line_count,
            "see_more_preview": self.see_more_preview,
            "hashtags": self.hashtags,
            "warnings": self.warnings,
        }


def format_linkedin_post(
    content: str,
    *,
    style: PostFormatStyle = "unicode",
    bullet_style: BulletStyle = "bullet",
) -> FormattedPost:
    """Convert Markdown/plain text into LinkedIn-ready formatted post text.

    Args:
        content: Raw or Markdown-formatted post text.
        style: ``"unicode"`` converts ``**bold**``, ``*italic*``, headings, and
            `` `code` `` into Unicode Mathematical Alphanumeric characters so
            formatting survives LinkedIn's plain-text composer. ``"plain"``
            strips Markdown markers while keeping clean structure and spacing.
        bullet_style: Marker used for unordered list items (``"bullet"``,
            ``"arrow"``, ``"square"``, ``"check"``, or ``"dash"``).
    """
    if style not in ("unicode", "plain"):
        raise ValueError(f"Unsupported style: {style!r}. Use 'unicode' or 'plain'.")
    if bullet_style not in _BULLET_CHARS:
        raise ValueError(
            f"Unsupported bullet_style: {bullet_style!r}. "
            f"Choose from {', '.join(_BULLET_CHARS)}."
        )

    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("Post content must contain non-whitespace characters.")

    # Stash fenced code blocks so their contents aren't parsed as Markdown lists/headings.
    fenced_blocks: list[str] = []

    def _stash_fenced(match: re.Match[str]) -> str:
        body = match.group(1).rstrip("\n")
        if style == "unicode":
            rendered_lines = [to_unicode_monospace(line) for line in body.splitlines()]
            rendered = "\n".join(rendered_lines)
        else:
            rendered = body
        token = f"\x00FENCE{len(fenced_blocks)}\x00"
        fenced_blocks.append(rendered)
        return token

    normalized = _FENCED_CODE_RE.sub(_stash_fenced, normalized)

    bullet_char = _BULLET_CHARS[bullet_style]
    out_lines: list[str] = []
    blank_run = 0

    for raw_line in normalized.split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            blank_run += 1
            if blank_run == 1 and out_lines:
                out_lines.append("")
            continue
        blank_run = 0

        if stripped.startswith("\x00FENCE") and stripped.endswith("\x00"):
            out_lines.append(stripped)
            continue

        if _HR_RE.match(stripped):
            out_lines.append("──────────")
            continue

        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            heading_text = _format_inline(heading_match.group(2).strip(), style="plain")
            out_lines.append(
                to_unicode_bold(heading_text) if style == "unicode" else heading_text
            )
            continue

        bullet_match = _BULLET_RE.match(raw_line)
        if bullet_match:
            indent = len(bullet_match.group(1).replace("\t", "  "))
            item_text = _format_inline(bullet_match.group(2).strip(), style=style)
            prefix = "  ◦ " if indent >= 2 else f"{bullet_char} "
            out_lines.append(f"{prefix}{item_text}")
            continue

        ordered_match = _ORDERED_RE.match(raw_line)
        if ordered_match:
            indent = len(ordered_match.group(1).replace("\t", "  "))
            num = ordered_match.group(2)
            item_text = _format_inline(ordered_match.group(3).strip(), style=style)
            pad = "  " if indent >= 2 else ""
            out_lines.append(f"{pad}{num}. {item_text}")
            continue

        quote_match = _BLOCKQUOTE_RE.match(stripped)
        if quote_match:
            quote_text = _format_inline(quote_match.group(1).strip(), style=style)
            out_lines.append(f"│ {quote_text}" if quote_text else "│")
            continue

        out_lines.append(_format_inline(raw_line.rstrip(), style=style))

    # Trim trailing blank lines
    while out_lines and not out_lines[-1]:
        out_lines.pop()

    formatted_text = "\n".join(out_lines)
    for idx, block in enumerate(fenced_blocks):
        formatted_text = formatted_text.replace(f"\x00FENCE{idx}\x00", block)

    char_count = len(formatted_text)
    remaining = LINKEDIN_POST_MAX_CHARS - char_count
    within_limit = char_count <= LINKEDIN_POST_MAX_CHARS
    hashtags = list(dict.fromkeys(f"#{m}" for m in _HASHTAG_RE.findall(formatted_text)))

    warnings: list[str] = []
    if not within_limit:
        warnings.append(
            f"Post is {char_count} characters, exceeding LinkedIn's "
            f"{LINKEDIN_POST_MAX_CHARS}-character limit by {-remaining} characters."
        )
    if len(hashtags) > LINKEDIN_RECOMMENDED_MAX_HASHTAGS:
        warnings.append(
            f"Post contains {len(hashtags)} hashtags; LinkedIn recommends at most "
            f"{LINKEDIN_RECOMMENDED_MAX_HASHTAGS} for reach."
        )

    return FormattedPost(
        formatted_text=formatted_text,
        character_count=char_count,
        remaining_characters=remaining,
        within_limit=within_limit,
        line_count=len(formatted_text.splitlines()),
        see_more_preview=_compute_see_more_preview(formatted_text),
        hashtags=hashtags,
        warnings=warnings,
    )


def build_raw_post(content: str) -> FormattedPost:
    """Normalize line endings and compute metrics without Markdown conversion."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("Post content must contain non-whitespace characters.")

    char_count = len(normalized)
    remaining = LINKEDIN_POST_MAX_CHARS - char_count
    within_limit = char_count <= LINKEDIN_POST_MAX_CHARS
    hashtags = list(dict.fromkeys(f"#{m}" for m in _HASHTAG_RE.findall(normalized)))

    warnings: list[str] = []
    if not within_limit:
        warnings.append(
            f"Post is {char_count} characters, exceeding LinkedIn's "
            f"{LINKEDIN_POST_MAX_CHARS}-character limit by {-remaining} characters."
        )
    if len(hashtags) > LINKEDIN_RECOMMENDED_MAX_HASHTAGS:
        warnings.append(
            f"Post contains {len(hashtags)} hashtags; LinkedIn recommends at most "
            f"{LINKEDIN_RECOMMENDED_MAX_HASHTAGS} for reach."
        )

    return FormattedPost(
        formatted_text=normalized,
        character_count=char_count,
        remaining_characters=remaining,
        within_limit=within_limit,
        line_count=len(normalized.splitlines()),
        see_more_preview=_compute_see_more_preview(normalized),
        hashtags=hashtags,
        warnings=warnings,
    )


def validate_media_paths(
    media_paths: list[str] | None,
) -> tuple[MediaKind | None, list[Path]]:
    """Validate local image, video, or PDF/document paths for a LinkedIn post.

    LinkedIn allows attaching either up to 20 images, 1 video, or 1 document
    (PDF, Word, or PowerPoint) per post, without mixing media types.
    """
    if not media_paths:
        return None, []

    resolved: list[Path] = []
    detected_kind: MediaKind | None = None

    for raw_path in media_paths:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("Each media_paths entry must be a non-empty file path.")
        raw_expanded = Path(raw_path)
        if raw_path.startswith("~"):
            try:
                raw_expanded = raw_expanded.expanduser()
            except RuntimeError as e:
                raise ValueError(
                    f"Cannot expand '~' in media path {raw_path!r}: {e}"
                ) from e
        path = raw_expanded.resolve()
        if not path.is_file():
            raise ValueError(f"Media file does not exist or is not a file: {raw_path}")
        if path.stat().st_size == 0:
            raise ValueError(f"Media file is empty: {raw_path}")

        ext = path.suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            kind: MediaKind = "image"
        elif ext in VIDEO_EXTENSIONS:
            kind = "video"
        elif ext in DOCUMENT_EXTENSIONS:
            kind = "document"
        else:
            supported = sorted(
                IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | DOCUMENT_EXTENSIONS
            )
            raise ValueError(
                f"Unsupported media file extension {ext!r} for {path.name}. "
                f"Supported: {', '.join(supported)}"
            )

        if detected_kind is None:
            detected_kind = kind
        elif detected_kind != kind:
            raise ValueError(
                f"Cannot mix {detected_kind} and {kind} attachments in one LinkedIn post."
            )

        resolved.append(path)

    if detected_kind == "video" and len(resolved) > 1:
        raise ValueError("LinkedIn allows at most 1 video per post.")
    if detected_kind == "document" and len(resolved) > 1:
        raise ValueError("LinkedIn allows at most 1 document (PDF/slides) per post.")
    if detected_kind == "image" and len(resolved) > LINKEDIN_MAX_IMAGES_PER_POST:
        raise ValueError(
            f"LinkedIn allows at most {LINKEDIN_MAX_IMAGES_PER_POST} images per post."
        )

    return detected_kind, resolved
