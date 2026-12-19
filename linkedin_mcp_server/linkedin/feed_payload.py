"""Feed permalink recognition across DOM anchors and SDUI payloads."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from linkedin_mcp_server.linkedin.link_metadata import (
    Reference,
    build_references,
    dedupe_references,
)

_FEED_RSC_MARKER = "sduiid=com.linkedin.sdui.pagers.feed.mainFeed"
# Matches a LinkedIn post permalink in either plain or JSON-escaped form
# (the initial /feed/ HTML embeds the RSC flight data with \u002f for slashes,
# while paginated responses use plain slashes). Captures the slug portion so
# we can rebuild a canonical URL regardless of the source encoding.
POST_SLUG_URL_RE = re.compile(
    r"linkedin\.com(?:\\u002[fF]|/)posts(?:\\u002[fF]|/)"
    r"(?P<slug>[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-\d+-[A-Za-z0-9_-]+)"
)
_FEED_DOCUMENT_URLS = {
    "https://www.linkedin.com/feed",
    "https://www.linkedin.com/feed/",
}
# Post entity URNs that build a canonical /feed/update/<urn>/ permalink.
# Only these three URN types resolve as post permalinks; comment, reaction
# and profile URNs are deliberately not matched. The id length floor of 10
# keeps short fixture-style numbers out of live captures while covering
# every real LinkedIn entity id (all are 12+ digits since the migration).
_POST_ENTITY_URN_RE = re.compile(
    r"urn:li:(?P<kind>ugcPost|share|activity):(?P<id>\d{10,})"
)
_POST_SLUG_PATH_RE = re.compile(
    r"/posts/[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-"
    r"(?P<id>[0-9]{10,})-[A-Za-z0-9_-]+/?"
)
# LinkedIn RSC payloads frequently pair an activity URN with a separate ugcPost
# slug URL for the same post (for example, `activityId` alongside `postSlugUrl`
# or `updateUrnLegacy` alongside `url`). Matching both fields within the same
# object links their numeric IDs so one post is not counted or returned twice.
_ACTIVITY_TO_POST_SLUG_RE = re.compile(
    r'activityId\\?"\s*:\s*\\?"(?P<urn_id>\d{10,})\\?"'
    r"(?:(?!activityId|postSlugUrl|updateUrnLegacy).){0,200}?"
    r'postSlugUrl\\?"\s*:\s*\\?"https?:(?:\\u002[fF]|/){2}[^"\\]*?'
    r"linkedin\.com(?:\\u002[fF]|/)posts(?:\\u002[fF]|/)"
    r"[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-(?P<slug_id>\d{10,})-[A-Za-z0-9_-]+",
    re.DOTALL,
)
_LEGACY_URN_TO_POST_URL_RE = re.compile(
    r'updateUrnLegacy\\?"\s*:\s*\\?"[^"\\]*?'
    r'urn:li:(?:activity|ugcPost|share):(?P<urn_id>\d{10,})[^"\\]*?\\?"'
    r'\s*,\s*\\?"url\\?"\s*:\s*\\?"https?:(?:\\u002[fF]|/){2}[^"\\]*?'
    r"linkedin\.com(?:\\u002[fF]|/)posts(?:\\u002[fF]|/)"
    r"[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-(?P<slug_id>\d{10,})-[A-Za-z0-9_-]+",
    re.DOTALL,
)
_PERMALINK_LINKEDIN_HOSTS = {"www.linkedin.com", "linkedin.com"}
# Same json family PR #894 measured on posts-listing pages, plus the document
# response (the initial HTML embeds the first results batch escaped with
# \u002f, which POST_SLUG_URL_RE already reads) and React Server Components.
_RSC_ACTION_STREAM_PATH = "/flagship-web/rsc-action/actions/server-stream-request"
_PERMALINK_MEDIA_TYPES = {
    "text/html",
    "text/x-component",
    "application/json",
    "application/vnd.linkedin.normalized+json",
}
# Mirrors the 50-entry ceiling of build_feed_references: the number of post
# permalinks a caller can be asked for in one listing capture.
_PERMALINK_APPEND_CAP = 50


def is_permalink_payload_response(url: str, content_type: str) -> bool:
    """True for LinkedIn payload responses that can carry post permalinks."""
    parsed = urlparse(url)
    if parsed.netloc.lower() not in _PERMALINK_LINKEDIN_HOSTS:
        return False
    if parsed.path.rstrip("/") == _RSC_ACTION_STREAM_PATH:
        return False
    media = content_type.split(";", 1)[0].strip().lower()
    if media in _PERMALINK_MEDIA_TYPES:
        return True
    if media == "application/octet-stream":
        return parsed.path.startswith("/flagship-web/rsc-action/")
    # Structured-suffix spellings of the normalized family, e.g. the
    # ``...+json+2.1`` measured on the voyager responses (PR #894).
    return media.startswith("application/vnd.linkedin.normalized+json")


def permalink_paths_from_payload(
    text: str, *, preserve_order: bool = False
) -> list[str]:
    """Extract relative post permalink paths from one payload body.

    Returns ``/posts/<slug>`` paths from slug-URL fields and
    ``/feed/update/<urn>/`` paths from post entity URNs, deduplicated per form.
    When ``preserve_order`` is true, paths are ordered by their first offset in
    *text* across both forms; otherwise slug paths precede URN paths. The two
    forms of one post do not collapse here (``build_feed_references`` documents
    the same polymorphic contract).
    """
    if preserve_order:
        matches: list[tuple[int, str]] = []
        for match in POST_SLUG_URL_RE.finditer(text):
            matches.append((match.start(), f"/posts/{match.group('slug')}"))
        for match in _POST_ENTITY_URN_RE.finditer(text):
            matches.append(
                (
                    match.start(),
                    f"/feed/update/urn:li:{match.group('kind')}:{match.group('id')}/",
                )
            )
        matches.sort(key=lambda item: item[0])
        ordered: list[str] = []
        seen_ordered: set[str] = set()
        for _, path in matches:
            if path not in seen_ordered:
                seen_ordered.add(path)
                ordered.append(path)
        return ordered

    paths: list[str] = []
    seen: set[str] = set()
    for match in POST_SLUG_URL_RE.finditer(text):
        path = f"/posts/{match.group('slug')}"
        if path not in seen:
            seen.add(path)
            paths.append(path)
    for match in _POST_ENTITY_URN_RE.finditer(text):
        path = f"/feed/update/urn:li:{match.group('kind')}:{match.group('id')}/"
        if path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def post_id_aliases_from_payload(text: str) -> list[tuple[int, int]]:
    """Extract paired `(activity_id, slug_post_id)` aliases for the same post."""
    pairs: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for pattern in (_ACTIVITY_TO_POST_SLUG_RE, _LEGACY_URN_TO_POST_URL_RE):
        for match in pattern.finditer(text):
            urn_id = int(match.group("urn_id"))
            slug_id = int(match.group("slug_id"))
            if urn_id == slug_id:
                continue
            pair = (urn_id, slug_id)
            if pair not in seen:
                seen.add(pair)
                pairs.append(pair)
    return pairs


def canonical_post_id(post_id: int, aliases: Mapping[int, int] | None = None) -> int:
    """Resolve *post_id* to its canonical numeric ID under *aliases*."""
    if not aliases:
        return post_id
    current = post_id
    visited: set[int] = set()
    while current in aliases and current not in visited:
        visited.add(current)
        nxt = aliases[current]
        if nxt == current:
            break
        current = nxt
    return current


def merge_post_id_aliases(
    aliases: dict[int, int], pairs: Iterable[tuple[int, int]]
) -> None:
    """Merge paired post IDs in place into a single equivalence class."""
    for left, right in pairs:
        root_left = canonical_post_id(left, aliases)
        root_right = canonical_post_id(right, aliases)
        if root_left != root_right:
            aliases[root_left] = root_right


def extract_post_urn_id(path_or_urn: str) -> int | None:
    """Read a post ID from a LinkedIn permalink path or post entity URN."""
    if path_or_urn.startswith("/posts/"):
        match = _POST_SLUG_PATH_RE.fullmatch(path_or_urn)
    else:
        urn = path_or_urn
        if urn.startswith("/feed/update/"):
            urn = urn.removeprefix("/feed/update/").removesuffix("/")
        match = _POST_ENTITY_URN_RE.fullmatch(urn)

    if match is None:
        return None
    digits = match.group("id")
    if not digits.isascii():
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def decode_post_urn_timestamp(path_or_urn: str) -> datetime | None:
    """Decode a post ID's creation time as a plausible UTC datetime."""
    urn_id = extract_post_urn_id(path_or_urn)
    if urn_id is None:
        return None
    try:
        published_at = datetime.fromtimestamp((urn_id >> 22) / 1000.0, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    earliest = datetime(2003, 1, 1, tzinfo=timezone.utc)
    latest = datetime.now(timezone.utc) + timedelta(days=1)
    return published_at if earliest <= published_at <= latest else None


def post_published_at(path_or_urn: str) -> str | None:
    """Format a post's decoded creation time in UTC to the second."""
    published_at = decode_post_urn_timestamp(path_or_urn)
    return published_at.strftime("%Y-%m-%dT%H:%M:%SZ") if published_at else None


def filter_post_references(
    references: list[Reference], until_date: str | None
) -> list[Reference]:
    """Exclude post links with known dates after the inclusive cutoff."""
    if until_date is None:
        return references
    return [
        ref
        for ref in references
        if ref["kind"] != "feed_post"
        or not (
            published_at := ref.get("published_at") or post_published_at(ref["url"])
        )
        or published_at[:10] <= until_date
    ]


def post_reference_stats(
    references: list[Reference],
    *,
    post_id_aliases: Mapping[int, int] | None = None,
) -> dict[str, int | str | None]:
    """Count distinct returned posts and find their publication date range."""
    post_ids: set[int | str] = set()
    dates: list[str] = []
    for ref in references:
        if ref["kind"] != "feed_post":
            continue
        url = ref["url"]
        raw_id = extract_post_urn_id(url)
        post_id: int | str = (
            canonical_post_id(raw_id, post_id_aliases) if raw_id is not None else url
        )
        post_ids.add(post_id)
        published_at = ref.get("published_at") or post_published_at(url)
        if published_at:
            dates.append(published_at[:10])
    return {
        "posts_found": len(post_ids),
        "oldest_date": min(dates, default=None),
        "newest_date": max(dates, default=None),
    }


def append_permalink_references(
    dom_references: list[Reference],
    captured_paths: list[str],
    *,
    context: str,
    cap: int | None = None,
    include_published_at: bool = False,
    until_date: str | None = None,
    dom_cap: int | None = None,
    dedupe_by_urn: bool = False,
    post_id_aliases: Mapping[int, int] | None = None,
) -> list[Reference]:
    """Append captured permalinks after the DOM references of one section.

    DOM references keep their per-section cap and take priority over
    captured paths (#817). A captured path that matches a DOM URL is skipped.
    Set ``dedupe_by_urn`` to keep one reference per post ID, regardless of URL form.

    When ``include_published_at`` is true, decodable ``feed_post`` DOM
    references receive ``published_at`` as well. When ``until_date`` is set,
    dated ``feed_post`` entries newer than ``until_date`` are excluded before
    ``dom_cap`` and ``cap`` are applied so newer posts do not crowd out
    eligible older ones.
    """
    effective_cap = _PERMALINK_APPEND_CAP if cap is None else cap
    base_references: list[Reference] = []
    existing: set[str] = set()
    seen_urn_ids: set[int] = set()
    for ref in dom_references:
        enriched: Reference = {**ref}
        if (
            include_published_at
            and enriched["kind"] == "feed_post"
            and "published_at" not in enriched
        ):
            timestamp = post_published_at(enriched["url"])
            if timestamp is not None:
                enriched["published_at"] = timestamp
        if until_date is not None and enriched["kind"] == "feed_post":
            pub = enriched.get("published_at") or post_published_at(enriched["url"])
            if pub is not None and pub[:10] > until_date:
                continue
        if dom_cap is not None and len(base_references) >= dom_cap:
            continue
        if dedupe_by_urn and enriched["kind"] == "feed_post":
            urn_id = extract_post_urn_id(enriched["url"])
            if urn_id is not None:
                canonical = canonical_post_id(urn_id, post_id_aliases)
                if canonical in seen_urn_ids:
                    continue
                seen_urn_ids.add(canonical)
        existing.add(enriched["url"])
        base_references.append(enriched)

    appended: list[Reference] = []
    appended_urls: set[str] = set()
    for path in captured_paths:
        if len(appended) >= effective_cap:
            break
        if path in existing or path in appended_urls:
            continue
        timestamp = (
            post_published_at(path) if (include_published_at or until_date) else None
        )
        if (
            until_date is not None
            and timestamp is not None
            and timestamp[:10] > until_date
        ):
            continue
        if dedupe_by_urn:
            urn_id = extract_post_urn_id(path)
            if urn_id is not None:
                canonical = canonical_post_id(urn_id, post_id_aliases)
                if canonical in seen_urn_ids:
                    continue
                seen_urn_ids.add(canonical)
        appended_urls.add(path)
        reference: Reference = {"kind": "feed_post", "url": path, "context": context}
        if include_published_at and timestamp is not None:
            reference["published_at"] = timestamp
        appended.append(reference)
    return [*base_references, *appended]


def is_feed_payload_response(url: str) -> bool:
    """True if the response URL is one that carries `postSlugUrl` fields."""
    if _FEED_RSC_MARKER in url:
        return True
    return url.split("?", 1)[0] in _FEED_DOCUMENT_URLS


# How much of a post's own text a reference carries: enough to recognise the
# post inside ``sections["feed"]``, which remains the full text (#817).
_POST_EXCERPT_LIMIT = 240


def build_feed_references(
    raw_references: list[Any],
    captured_urls: list[str],
    *,
    post_boundaries: list[dict[str, Any]] | None = None,
) -> list[Reference]:
    """Compose feed references from DOM anchors + SDUI captures.

    The feed page renders many anchors that are not post permalinks:
    sidebar widgets, profile cards, employer logos, etc. Mixing them
    into ``references["feed"]`` blurs the contract and competes with
    SDUI permalinks for the per-section cap. We keep only the
    ``feed_post`` slice from the DOM:

    - DOM anchors → ``feed_post`` entries with ``/feed/update/<urn>/``
      URLs (whatever ``classify_link`` recognises).
    - SDUI captures → ``feed_post`` entries with ``/posts/<slug>`` URLs
      for permalinks that the DOM does not surface as an anchor.

    Both are deduped on exact URL string. The two shapes pointing at
    the same underlying post will *not* collapse — ``dedupe_references``
    matches strings, not URNs. Both are valid LinkedIn permalinks, so
    consumers should treat ``feed_post`` as polymorphic on URL form;
    URN-based equivalence is left to the consumer.

    ``post_boundaries`` is the per-post read of the same page (see
    ``FEED_POST_BOUNDARIES_JS`` in feed.py): each entry names one rendered
    post by its own URN, or carries ``urn: None`` when the post's own
    markup does not name exactly one, so the reference can carry the
    post's text as an excerpt and its URN as ``value``. A post without
    a URN is not paired: no URL is guessed for it. Boundary
    entries sit before the anchor-derived slice, and an anchor whose URL
    a boundary already claimed is skipped outright — a paired post never
    competes with its bare anchor on label richness or cap space (#817).
    """
    paired: list[Reference] = []
    for post in post_boundaries or []:
        urn = post.get("urn")
        if not urn:
            continue
        ref: Reference = {
            "kind": "feed_post",
            "url": f"/feed/update/{urn}/",
            "context": "feed",
            "value": urn,
        }
        text = post.get("text") or ""
        if text:
            ref["text"] = text[:_POST_EXCERPT_LIMIT]
        paired.append(ref)
    paired_urls = {ref["url"] for ref in paired}
    refs = paired + [
        ref
        for ref in build_references(raw_references, "feed")
        if ref["kind"] == "feed_post" and ref["url"] not in paired_urls
    ]
    existing = {r["url"] for r in refs}
    for sdui_url in captured_urls:
        # AGENTS.md mandates relative paths for LinkedIn references.
        # The SDUI capture carries fully-qualified URLs like
        # https://www.linkedin.com/posts/<slug>; strip the host so the
        # relative-path convention holds. ``classify_link`` does not
        # currently route ``/posts/<slug>`` paths to any kind, so we
        # bypass it for this fallback append.
        parsed = urlparse(sdui_url)
        if not parsed.path.startswith("/posts/"):
            continue
        relative = parsed.path
        if relative in existing:
            continue
        refs.append({"kind": "feed_post", "url": relative, "context": "feed"})
        existing.add(relative)
    # Cap kept in sync with _REFERENCE_CAPS["feed"] in link_metadata.py;
    # changing one without the other will drop or duplicate entries
    # silently. Matches get_feed's num_posts ceiling (Field(ge=1, le=50)).
    return dedupe_references(refs, cap=50)
