"""Feed permalink recognition across DOM anchors and SDUI payloads."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import re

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
    r"(?P<slug>[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-[0-9]{10,30}-[A-Za-z0-9_-]+)"
)
_POST_SLUG_END = r'(?=(?:\\u002[fF]|/)?(?:[?#]|\\?"))'
_STRUCTURED_SLUG_RE = re.compile(
    r'\\?"postSlugUrl\\?"\s*:\s*\\?"https?:(?:\\u002[fF]|/){2}(?:www\.)?'
    + POST_SLUG_URL_RE.pattern
    + _POST_SLUG_END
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
    r"urn:li:(?P<kind>ugcPost|share|activity):(?P<id>[0-9]{10,30})(?!\d)"
)
_POST_SLUG_PATH_RE = re.compile(
    r"/posts/[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-"
    r"(?P<id>[0-9]{10,30})-[A-Za-z0-9_-]+/?"
)
# LinkedIn RSC payloads frequently pair an activity URN with a separate ugcPost
# slug URL for the same post (for example, `activityId` alongside `postSlugUrl`
# or `updateUrnLegacy` alongside `url`). Matching both fields within the same
# object links their numeric IDs so one post is not counted or returned twice.
_ACTIVITY_TO_POST_SLUG_RE = re.compile(
    r'activityId\\?"\s*:\s*\\?"(?P<urn_id>[0-9]{10,30})\\?"'
    r"(?:(?!activityId|postSlugUrl|updateUrnLegacy)[^{}]){0,200}?"
    r'postSlugUrl\\?"\s*:\s*\\?"https?:(?:\\u002[fF]|/){2}(?:www\.)?'
    r"linkedin\.com(?:\\u002[fF]|/)posts(?:\\u002[fF]|/)"
    r"[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-(?P<slug_id>[0-9]{10,30})-[A-Za-z0-9_-]+"
    + _POST_SLUG_END,
    re.DOTALL,
)
_LEGACY_URN_TO_POST_URL_RE = re.compile(
    r'updateUrnLegacy\\?"\s*:\s*\\?"[^"\\]*?'
    r'urn:li:(?:activity|ugcPost|share):(?P<urn_id>[0-9]{10,30})(?!\d)[^"\\]*?\\?"'
    r'\s*,\s*\\?"url\\?"\s*:\s*\\?"https?:(?:\\u002[fF]|/){2}(?:www\.)?'
    r"linkedin\.com(?:\\u002[fF]|/)posts(?:\\u002[fF]|/)"
    r"(?P<slug>[A-Za-z0-9_-]+?-(?:ugcPost|activity|share)-"
    r"(?P<slug_id>[0-9]{10,30})-[A-Za-z0-9_-]+)" + _POST_SLUG_END,
    re.DOTALL,
)
_TRANSLATION_STATE_RE = re.compile(
    r'\\?"id\\?"\s*:\s*\\?"TranslationState-(?:null|(?!null))'
    r'(?P<key>[A-Za-z0-9_-]{20,64})\\?"'
)
_REACTION_STATE_RE = re.compile(
    r'\\?"id\\?"\s*:\s*\\?"(?:confirmedReactionState|reactionState)-'
    r'(?P<urn>urn:li:(?:activity|share|ugcPost):[0-9]{10,30})\\?"'
)
_STATE_LIST_BOUNDARY_RE = re.compile(r"TranslationState-|[\[\]]")
_PERMALINK_LINKEDIN_HOSTS = {"www.linkedin.com", "linkedin.com"}
# Same json family PR #894 measured on posts-listing pages, plus the document
# response (the initial HTML embeds the first results batch escaped with
# \u002f, which POST_SLUG_URL_RE already reads). Binary media never carries
# permalinks, so it is skipped by not being listed here.
_PERMALINK_MEDIA_TYPES = {
    "text/html",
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
    media = content_type.split(";", 1)[0].strip().lower()
    if media in _PERMALINK_MEDIA_TYPES:
        return True
    # Structured-suffix spellings of the normalized family, e.g. the
    # ``...+json+2.1`` measured on the voyager responses (PR #894).
    return media.startswith("application/vnd.linkedin.normalized+json")


def permalink_paths_from_payload(text: str) -> list[str]:
    """Extract relative post permalink paths from one payload body.

    Returns ``/posts/<slug>`` paths from slug-URL fields and
    ``/feed/update/<urn>/`` paths from post entity URNs, first-seen order,
    deduplicated per form. The two forms of one post do not collapse here
    (``build_feed_references`` documents the same polymorphic contract).
    """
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


def unambiguous_post_urn(
    urns: Iterable[str], aliases: Mapping[int, int] | None = None
) -> str | None:
    """Pick a preferred URN when all candidates identify the same post."""
    by_kind = {"activity": 0, "ugcPost": 1, "share": 2}
    candidates = []
    ids = set()
    for urn in urns:
        match = _POST_ENTITY_URN_RE.fullmatch(urn)
        if match is None:
            return None
        kind = match["kind"]
        post_id = int(match["id"])
        canonical = canonical_post_id(post_id, aliases)
        ids.add(canonical)
        candidates.append((by_kind[kind], post_id != canonical, urn))
    return min(candidates)[2] if len(ids) == 1 else None


def _shares_state_array(
    text: str, state_start: int, state_end: int, reaction_start: int
) -> bool:
    """Confirm TranslationState and reactionState are elements of one JSON array."""
    prefix = text[max(0, state_start - 160) : state_start]
    depth = 0
    found_array_element = False
    for index in range(len(prefix) - 1, -1, -1):
        char = prefix[index]
        if char == "}":
            depth -= 1
        elif char == "{":
            depth += 1
            before = prefix[:index].rstrip()
            if before.endswith(("[", ",")):
                found_array_element = True
                break
            if before.endswith(":"):
                continue
        elif char in "[]":
            return False
    if not found_array_element or depth <= 0:
        return False
    gap = text[state_end:reaction_start]
    if "[" in gap or "]" in gap:
        return False
    cur = depth
    saw_element_sep = False
    for index, char in enumerate(gap):
        if char == "{":
            cur += 1
        elif char == "}":
            cur -= 1
            if cur < 0:
                return False
            if cur == 0:
                rest = gap[index + 1 :].lstrip()
                if not rest.startswith(","):
                    return False
                after_comma = rest[1:].lstrip()
                if not after_comma.startswith("{"):
                    return False
                saw_element_sep = True
    return saw_element_sep and cur == depth


class CardKeyUrns:
    """Keep card identity evidence for one page, including conflicting URNs."""

    def __init__(self) -> None:
        self._candidates: dict[str, set[str]] = {}

    def add_payload(self, text: str) -> None:
        # SDUI emits the translation and reaction state IDs together in the
        # card's state list. Bound the scan to that array and stop at a new key.
        for state in _TRANSLATION_STATE_RE.finditer(text):
            start = state.end()
            limit = start + 350
            end = limit + 128
            boundary = _STATE_LIST_BOUNDARY_RE.search(text, start, end)
            if boundary:
                end = boundary.start()
            for reaction in _REACTION_STATE_RE.finditer(text, start, end):
                if reaction.start() > limit:
                    break
                if _shares_state_array(text, state.start(), start, reaction.start()):
                    self._candidates.setdefault(state["key"], set()).add(
                        reaction["urn"]
                    )

    def snapshot(self) -> dict[str, tuple[str, ...]]:
        return {key: tuple(sorted(urns)) for key, urns in self._candidates.items()}


def card_key_urns_from_payload(text: str) -> dict[str, str]:
    """Read unambiguous SDUI card key and post URN pairs from a payload."""
    evidence = PostPayloadEvidence()
    evidence.add_payload(text)
    aliases = evidence.aliases()
    return {
        key: urn
        for key, urns in evidence.card_key_urns().items()
        if (urn := unambiguous_post_urn(urns, aliases))
    }


class PostPayloadEvidence:
    """Page-local evidence separate from the historical permalink list."""

    def __init__(self) -> None:
        self.paths: dict[str, None] = {}
        self._keys = CardKeyUrns()
        self._alias_pairs: set[tuple[int, int]] = set()

    def add_payload(self, text: str) -> None:
        self._alias_pairs.update(post_id_aliases_from_payload(text))
        self._keys.add_payload(text)
        for pattern in (_STRUCTURED_SLUG_RE, _LEGACY_URN_TO_POST_URL_RE):
            for match in pattern.finditer(text):
                self.paths[f"/posts/{match['slug']}"] = None

    def aliases(self) -> dict[int, int]:
        # Refuse many-to-one and one-to-many alias evidence. Unioning either
        # would allow one post to inherit another post's slug or card key.
        forward, backward = self._alias_degrees()
        pairs = sorted(
            (left, right)
            for left, right in self._alias_pairs
            if len(forward[left]) == len(backward[right]) == 1
        )
        aliases: dict[int, int] = {}
        merge_post_id_aliases(aliases, pairs)
        return aliases

    def conflicting_ids(self) -> set[int]:
        """IDs involved in ambiguous many-to-one or one-to-many alias pairs."""
        forward, backward = self._alias_degrees()
        conflicts: set[int] = set()
        for left, right in self._alias_pairs:
            if len(forward[left]) > 1 or len(backward[right]) > 1:
                conflicts.add(left)
                conflicts.add(right)
        return conflicts

    def _alias_degrees(self) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
        forward: dict[int, set[int]] = defaultdict(set)
        backward: dict[int, set[int]] = defaultdict(set)
        for left, right in self._alias_pairs:
            forward[left].add(right)
            backward[right].add(left)
        return forward, backward

    def card_key_urns(self) -> dict[str, tuple[str, ...]]:
        return self._keys.snapshot()


def is_post_component_response(url: str, content_type: str) -> bool:
    """Identify bounded RSC responses already requested by the rendered page."""
    parsed = urlparse(url)
    return (
        parsed.netloc.lower() in _PERMALINK_LINKEDIN_HOSTS
        and parsed.path.startswith("/flagship-web/rsc-action/actions/")
        and not parsed.path.rstrip("/").endswith("/server-stream-request")
        and content_type.split(";", 1)[0].strip().lower() == "text/x-component"
    )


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

    return int(match["id"]) if match else None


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


def append_permalink_references(
    dom_references: list[Reference],
    captured_paths: list[str],
    *,
    context: str,
) -> list[Reference]:
    """Append captured permalinks after the DOM references of one section.

    DOM references keep their existing per-section cap and are never
    displaced — that is the #817 lesson (captured permalinks must not
    compete with what a caller already receives). Captured paths already
    present as DOM URLs are skipped on the exact string; the two URL
    shapes of one post do not collapse, as in ``build_feed_references``.
    """
    existing = {ref["url"] for ref in dom_references}
    appended: list[Reference] = []
    appended_urls: set[str] = set()
    for path in captured_paths:
        if len(appended) >= _PERMALINK_APPEND_CAP:
            break
        if path in existing or path in appended_urls:
            continue
        appended_urls.add(path)
        appended.append({"kind": "feed_post", "url": path, "context": context})
    return [*dom_references, *appended]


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
