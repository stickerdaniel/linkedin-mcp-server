"""Read rendered post cards and attach only identities supported by card evidence."""

from __future__ import annotations

import base64
import binascii
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from urllib.parse import (
    ParseResult,
    parse_qs,
    unquote,
    unquote_plus,
    urlparse,
    urlunparse,
)

from linkedin_mcp_server.linkedin.feed_payload import (
    PostPayloadEvidence,
    canonical_post_id,
    post_published_at,
    unambiguous_post_urn,
)
from linkedin_mcp_server.linkedin.link_metadata import (
    RawReference,
    Reference,
    dedupe_references,
    normalize_reference,
)

if TYPE_CHECKING:
    from linkedin_mcp_server.linkedin.session import PageSession

logger = logging.getLogger(__name__)


class ResharedPost(TypedDict):
    canonical_urn: str | None
    permalink: str | None
    text: str


class PostCard(TypedDict):
    author_name: str | None
    author_url: str | None
    author_headline: str | None
    canonical_urn: str | None
    urn_aliases: list[str]
    permalink: str | None
    published_at: str | None
    published_at_source: Literal[
        "dom_time", "snowflake_id", "relative_label", "unknown"
    ]
    relative_time: str | None
    text: str
    is_truncated: bool
    outbound_links: list[Reference]
    identity_status: Literal["verified", "unresolved"]
    reshared_post: ResharedPost | None


POST_CARDS_JS = r"""() => {
    // main bounds the listing. Article and listitem mark card boundaries that
    // page-wide innerText loses. The data attributes also name non-article cards.
    const main = document.querySelector('main');
    if (!main) return [];
    const urn = /(?<![\w:])urn:li:(?:activity|share|ugcPost):[0-9]{10,30}(?![\w:])/g;
    const identityAttrs = ['data-urn', 'data-id', 'componentkey', 'data-view-tracking-scope'];
    const identityNodes = identityAttrs.map(attr => '[' + attr + ']').join(',');
    const directUrn = /^urn:li:(?:activity|share|ugcPost):[0-9]{10,30}$/;
    const isPostWrapper = el => directUrn.test(el.getAttribute('data-urn') || '')
        || directUrn.test(el.getAttribute('data-id') || '');
    const isVisible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const text = el => (el?.innerText || '').trim();
    const lines = value => value.split('\n').map(line => line.trim()).filter(Boolean);
    const outermost = nodes => nodes.filter(el =>
        !nodes.some(other => other !== el && other.contains(el)));

    // These labels have no shared attribute or URL. Use them only on matching
    // document locales. Other locales still use the structural signals below.
    const labels = {
        en: {
            composer: /^Start a post\b/i,
            social: /\b(?:(?:likes?|loves?|supports?|celebrates?) this|finds this insightful|reposted this|commented on this|follows this page)$/i,
            relative: /^(\d+(?:mo|yr|[smhdwy])|just now)(?=\s*(?:[·•]|$))/i,
            more: /(?:…|\.{3})\s*more$|^(?:see )?more$/i,
            badge: /^(?:follow|promoted|pinned|[·•]?\s*[123](?:st|nd|rd)\+?|\d[\d,]*\s+followers?)$/i,
        },
    }[document.documentElement.lang.toLowerCase().split('-')[0]];

    // href distinguishes actors from action links and records destinations
    // missing from innerText. Exclude profile subpages and non-LinkedIn hosts.
    const actorPath = anchor => /(^|\.)linkedin\.com$/i.test(anchor.hostname)
        && anchor.pathname.match(/^\/(?:in|company|school)\/[^/]+\/?$/);
    const postUrns = (root, owned) => [...new Set(
        [root, ...root.querySelectorAll(identityNodes)].filter(owned).flatMap(el =>
            identityAttrs.flatMap(attr => (el.getAttribute(attr) || '').match(urn) || []))
    )];
    const cardKeys = (root, owned) => {
        const focus = new Set(), fallback = new Set();
        // The focus component and header anchor expose opaque SDUI keys.
        // Split header candidates at every hyphen because keys can contain one.
        for (const el of [root, ...root.querySelectorAll('[componentkey],[data-sdui-anchor-id]')].filter(owned)) {
            const component = el.getAttribute('componentkey') || '';
            const key = component.match(/^update-card-focus([A-Za-z0-9_-]{20,64})FeedType_/)?.[1];
            if (key) focus.add(key);
            if (/^[A-Za-z0-9_-]{32,64}$/.test(component)) fallback.add(component);
            const header = el.getAttribute('data-sdui-anchor-id') || '';
            if (!header.startsWith('feed-header-')) continue;
            const value = header.slice('feed-header-'.length);
            for (const match of value.matchAll(/-/g)) {
                const candidate = value.slice(0, match.index);
                if (/^[A-Za-z0-9_-]{20,64}$/.test(candidate)) fallback.add(candidate);
            }
        }
        return [...(focus.size ? focus : fallback)].sort();
    };
    const commentToolPrefixes = (root, owned) => [...new Set(
        [root, ...root.querySelectorAll('[componentkey*="-replaceableCommentTools"],[id*="-replaceableCommentTools"]')]
            .filter(owned)
            .flatMap(el => [el.getAttribute('componentkey') || '', el.getAttribute('id') || ''])
            .map(value => value.match(/^([A-Za-z0-9+/_-]{12,64})-replaceableCommentTools/)?.[1])
            .filter(Boolean)
    )].sort();

    const articles = [...main.querySelectorAll('article,[data-urn],[data-id]')]
        .filter(el => isVisible(el) && (el.tagName === 'ARTICLE' || isPostWrapper(el)));
    const lists = [...main.querySelectorAll('[role="listitem"]')].filter(el =>
        isVisible(el) && !articles.some(other => el.contains(other) || other.contains(el)));
    const roots = outermost(articles).concat(outermost(lists)).sort((a, b) =>
        a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);

    return roots.flatMap(root => {
        // Nested articles represent reshares. Their text, anchors and URNs
        // cannot identify the enclosing post. Navigation/footer links are UI.
        const nested = outermost([...root.querySelectorAll('article')].filter(isVisible));
        const owned = el => !nested.some(other => other.contains(el))
            && !el.closest('nav, footer');
        const ids = postUrns(root, owned);
        const keys = cardKeys(root, owned);
        const commentPrefixes = commentToolPrefixes(root, owned);
        const rootText = text(root);
        if (!rootText) return [];
        const headerLines = lines(rootText).slice(0, 10);
        // Editable composer controls have no post identity, even inside an
        // article/listitem. The label covers the non-editable launch button.
        if (!ids.length && !keys.length && !commentPrefixes.length && labels?.composer.test(headerLines[0])) return [];

        // A time element owns its datetime. A semantic header bounds author
        // links so a profile mentioned in the post body cannot become its actor.
        const time = [...root.querySelectorAll('time')].find(el => owned(el) && isVisible(el));
        const header = [...root.querySelectorAll('header')].find(el => owned(el) && isVisible(el));
        const anchors = [...root.querySelectorAll('a[href]')].filter(el => owned(el) && isVisible(el));
        const relative = line => labels ? line.match(labels.relative)?.[1] : null;
        const timeLabel = text(time);
        const relativeTime = relative(timeLabel) || headerLines.map(relative).find(Boolean) || null;
        if (!ids.length && !keys.length && !commentPrefixes.length && !time && !relativeTime) {
            if (root.querySelector('textarea,[contenteditable="true"],[role="textbox"]')) return [];
            const hasAuthorHeader = header && anchors.some(anchor =>
                header.contains(anchor) && actorPath(anchor));
            if (!hasAuthorHeader && (!nested.length || root.tagName !== 'ARTICLE')) return [];
        }

        const social = headerLines.slice(0, 2).find(line => labels?.social.test(line));
        const actors = anchors.filter(anchor => {
            if (!actorPath(anchor) || (header && !header.contains(anchor))) return false;
            const name = lines(text(anchor))[0];
            if (!name || social?.includes(name)) return false;
            // Without a semantic header, a time (or its rendered line) marks
            // the end of the author area. A body mention after it is excluded.
            if (time) return Boolean(anchor.compareDocumentPosition(time) & Node.DOCUMENT_POSITION_FOLLOWING);
            const index = headerLines.indexOf(name);
            const timeIndex = headerLines.findIndex(line => relative(line));
            return Boolean(header) || (index >= 0 && index < timeIndex);
        });
        const actorPaths = new Set(actors.map(anchor => anchor.pathname.replace(/\/$/, '')));
        const author = actorPaths.size === 1 ? actors[0] : null;
        const authorLines = lines(text(author));
        // A name and headline may share an anchor or be adjacent text elements.
        const sibling = author?.nextElementSibling;
        const subtitle = authorLines.find((line, i) => i > 0 && line !== authorLines[0] && !labels?.badge.test(line))
            || (sibling?.matches('p, span') && owned(sibling) &&
                (header?.contains(sibling) || (time && sibling.compareDocumentPosition(time) & Node.DOCUMENT_POSITION_FOLLOWING))
                ? text(sibling) : '');
        const headline = subtitle && !relative(subtitle) && !labels?.badge.test(subtitle)
            ? subtitle : null;
        const reshared = nested[0];
        const embedded = text(reshared);
        let body = rootText;
        if (embedded) body = body.split(embedded, 1)[0].trim();
        let prefix = text(header);
        if (!prefix && (timeLabel || relativeTime)) {
            const bodyLines = body.split('\n');
            const index = bodyLines.findIndex(line =>
                timeLabel ? line.trim() === timeLabel : relative(line.trim()) === relativeTime);
            if (index >= 0 && index < 10) prefix = bodyLines.slice(0, index + 1).join('\n');
        }
        // Without a bounded header, keep the rendered text for callers but
        // withhold it as slug evidence. It may contain author or UI labels.
        const prefixAt = prefix ? body.indexOf(prefix) : -1;
        const separated = prefixAt >= 0;
        if (separated) body = body.slice(prefixAt + prefix.length).trim();

        // Buttons own the expansion label. Limit the rendered-text fallback
        // to a trailing marker so ordinary mentions of "more" are harmless.
        const truncated = Boolean(labels && (
            labels.more.test(lines(body).at(-1) || '')
            || [...root.querySelectorAll('button')].some(el =>
                owned(el) && isVisible(el) && labels.more.test(text(el)))
        ));
        return [{
            text: body,
            body_for_slug: separated ? body : '',
            urns: ids,
            card_keys: keys,
            comment_tool_prefixes: commentPrefixes,
            author_name: authorLines[0] || null,
            author_url: author?.pathname || null,
            author_headline: headline,
            dom_time: time?.getAttribute('datetime') || null,
            relative_time: relativeTime,
            is_truncated: truncated,
            links: anchors.filter(anchor => anchor !== author && !anchor.contains(time)
                && !(header && header.contains(anchor)) && !(social && social.includes(text(anchor))))
                .map(anchor => ({href: anchor.href, text: text(anchor)})),
            reshared: reshared ? {
                text: embedded,
                urns: postUrns(reshared, () => true),
                comment_tool_prefixes: commentToolPrefixes(reshared, () => true),
            } : null,
        }];
    });
}"""

_POST_URN = re.compile(r"urn:li:(?:activity|share|ugcPost):[0-9]{10,30}")
_SLUG = re.compile(
    r"/posts/(?P<author>[a-z0-9-]+)_(?P<body>[a-z0-9-]+)"
    r"-(?:activity|ugcPost|share)-[0-9]{10,30}-[a-z0-9_-]+",
    re.IGNORECASE,
)
_SLUG_ID = re.compile(
    r"/posts/[a-zA-Z0-9_-]+?-(activity|ugcPost|share)-([0-9]{10,30})-[a-zA-Z0-9_-]+"
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
_REDIRECT_PATHS = frozenset({"/redir/redirect", "/safety/go"})
_MAX_REDIRECT_UNWRAP_DEPTH = 3
_EXTERNAL_TRACKING_KEYS = frozenset(
    {"trk", "trkinfo", "refid", "lipi", "midtoken", "fbclid", "gclid"}
)
_EXTERNAL_CREDENTIAL_KEYS = frozenset(
    {
        "accesstoken",
        "apikey",
        "auth",
        "authorization",
        "authtoken",
        "clientsecret",
        "idtoken",
        "jwt",
        "oauthtoken",
        "passwd",
        "password",
        "pwd",
        "refreshtoken",
        "secret",
        "session",
        "sessionid",
        "sig",
        "signature",
        "token",
        "xamzcredential",
        "xamzsecuritytoken",
        "xamzsignature",
        "xgoogcredential",
        "xgoogsignature",
    }
)


def _normalized_host(parsed: ParseResult) -> str:
    return (parsed.hostname or "").lower().removesuffix(".")


def _has_default_port(parsed: ParseResult) -> bool:
    try:
        port = parsed.port
    except ValueError:
        return False
    return port is None or port == _DEFAULT_PORTS.get(parsed.scheme.lower())


def _is_linkedin_host(host: str) -> bool:
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def _unwrap_href(href: str, _depth: int = 0) -> ParseResult | None:
    if _depth > _MAX_REDIRECT_UNWRAP_DEPTH:
        return None
    href = href.strip()
    if not href or href.startswith("#"):
        return None
    try:
        parsed = urlparse(href)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = _normalized_host(parsed)
    if (
        _is_linkedin_host(host)
        and _has_default_port(parsed)
        and parsed.path.rstrip("/") in _REDIRECT_PATHS
    ):
        target = (parse_qs(parsed.query).get("url") or [""])[0].strip()
        if not target:
            return None
        return _unwrap_href(target, _depth + 1)
    return parsed


def _is_credential_key(raw_key: str) -> bool:
    name = unquote_plus(raw_key).lower()
    return re.sub(r"[-_]+", "", name) in _EXTERNAL_CREDENTIAL_KEYS


def _external_query(query: str) -> str:
    kept = []
    for parameter in query.split("&"):
        if not parameter:
            continue
        raw_key = parameter.partition("=")[0]
        name = unquote_plus(raw_key).lower()
        if (
            not name.startswith("utm_")
            and name not in _EXTERNAL_TRACKING_KEYS
            and not _is_credential_key(raw_key)
        ):
            kept.append(parameter)
    return "&".join(kept)


def _external_fragment(fragment: str) -> str:
    if not fragment or "=" not in fragment:
        return fragment
    kept = [
        part
        for part in fragment.split("&")
        if "=" not in part or not _is_credential_key(part.partition("=")[0])
    ]
    return "&".join(kept)


def _card_link_reference(raw: RawReference) -> Reference | None:
    """Normalize a card anchor while preserving external queries and fragments."""
    if raw.get("in_nav") or raw.get("in_footer"):
        return None
    parsed = _unwrap_href(raw.get("href", ""))
    if parsed is None:
        return None
    host = _normalized_host(parsed)
    if _is_linkedin_host(host):
        if not _has_default_port(parsed):
            return None
        canonical = urlunparse(
            (parsed.scheme.lower(), host, parsed.path, "", parsed.query, "")
        )
        return normalize_reference({**raw, "href": canonical}, "posts")
    stripped = urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path or "/", "", "", "")
    )
    ref = normalize_reference({**raw, "href": stripped}, "posts")
    if ref is None or ref["kind"] != "external":
        return ref
    ref["url"] = urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path or "/",
            "",
            _external_query(parsed.query),
            _external_fragment(parsed.fragment),
        )
    )
    return ref


def _decode_comment_tools_urn(prefix: str) -> str | None:
    """Decode LinkedIn's SDUI replaceableCommentTools protobuf prefix to a post URN."""
    cleaned = prefix.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    padded = cleaned.replace("-", "+").replace("_", "/") + "=" * (-len(cleaned) % 4)
    try:
        raw = base64.b64decode(padded, validate=True)
    except (ValueError, binascii.Error):
        return None
    if (
        not (5 <= len(raw) <= 13)
        or raw[0] not in (0x0A, 0x12)
        or raw[1] != len(raw) - 2
        or raw[2] != 0x08
    ):
        return None
    val = 0
    shift = 0
    idx = 3
    while idx < len(raw):
        byte = raw[idx]
        if byte == 0 and idx > 3:
            return None
        val |= (byte & 0x7F) << shift
        shift += 7
        idx += 1
        if not (byte & 0x80):
            break
    else:
        return None
    if idx != len(raw) or (val & 1):
        return None
    post_id = val >> 1
    if not (10**9 <= post_id < 10**30):
        return None
    kind = "activity" if raw[0] == 0x0A else "ugcPost"
    return f"urn:li:{kind}:{post_id}"


def _comment_tool_urns(raw: Mapping[str, Any]) -> list[str]:
    return list(
        dict.fromkeys(
            urn
            for prefix in raw.get("comment_tool_prefixes", ())
            if isinstance(prefix, str) and (urn := _decode_comment_tools_urn(prefix))
        )
    )


def _urns(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(urn for urn in values if _POST_URN.fullmatch(urn)))


def _post_id(urn: str, aliases: Mapping[int, int]) -> int:
    return canonical_post_id(int(urn.rsplit(":", 1)[1]), aliases)


def _urn_path(urn: str | None) -> str | None:
    return f"/feed/update/{urn}/" if urn else None


def _dom_time(value: str | None) -> str | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return (
                stamp.astimezone(timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
    except (ValueError, OverflowError):
        pass
    return None


@dataclass
class _RenderedCard:
    post: PostCard
    urns: list[str]
    keys: tuple[str, ...]
    comment_tool_urns: list[str]
    body_for_slug: str
    reshared_urns: list[str]

    @classmethod
    def from_dom(cls, raw: Mapping[str, Any]) -> _RenderedCard:
        author_url = raw.get("author_url")
        stamp = _dom_time(raw.get("dom_time"))
        relative = raw.get("relative_time")
        embedded = raw.get("reshared")
        links = [
            ref
            for link in raw.get("links", ())
            if (ref := _card_link_reference(link))
            and ref["url"].rstrip("/") != (author_url or "").rstrip("/")
        ]
        reshared_urns = (
            _urns(embedded.get("urns", ())) or _comment_tool_urns(embedded)
            if embedded
            else []
        )
        return cls(
            post=PostCard(
                author_name=raw.get("author_name"),
                author_url=author_url,
                author_headline=raw.get("author_headline"),
                canonical_urn=None,
                urn_aliases=[],
                permalink=None,
                published_at=stamp,
                published_at_source="dom_time"
                if stamp
                else "relative_label"
                if relative
                else "unknown",
                relative_time=relative,
                text=raw["text"],
                is_truncated=raw.get("is_truncated", False),
                outbound_links=dedupe_references(links),
                identity_status="unresolved",
                reshared_post=ResharedPost(
                    canonical_urn=None, permalink=None, text=embedded["text"]
                )
                if embedded
                else None,
            ),
            urns=_urns(raw.get("urns", ())),
            keys=tuple(raw.get("card_keys", ())),
            comment_tool_urns=_comment_tool_urns(raw),
            body_for_slug=raw.get("body_for_slug", ""),
            reshared_urns=reshared_urns,
        )

    def fingerprint(self) -> tuple[Any, ...]:
        # Strong evidence survives text expansion. With no identity, keep the
        # entire text and actor so similar prefixes cannot collapse two cards.
        actor = self.post["author_url"] or self.post["author_name"]
        boundary = (
            self.keys
            or tuple(sorted(self.urns))
            or tuple(sorted(self.comment_tool_urns))
        )
        if boundary:
            return ("boundary", actor, boundary)
        reshared = self.post["reshared_post"]
        return (
            "text",
            actor,
            self.post["text"],
            self.post["relative_time"],
            reshared["text"] if reshared else None,
        )

    def merge(self, later: _RenderedCard) -> None:
        self.urns = _urns([*self.urns, *later.urns])
        self.comment_tool_urns = _urns(
            [*self.comment_tool_urns, *later.comment_tool_urns]
        )
        self.reshared_urns = _urns([*self.reshared_urns, *later.reshared_urns])
        first = self.post
        other = later.post
        if (first["is_truncated"], -len(first["text"])) > (
            other["is_truncated"],
            -len(other["text"]),
        ):
            first["text"] = other["text"]
            first["is_truncated"] = other["is_truncated"]
            self.body_for_slug = later.body_for_slug
        elif first["text"] == other["text"] and not self.body_for_slug:
            self.body_for_slug = later.body_for_slug
        for field in ("author_name", "author_url", "author_headline", "relative_time"):
            if not first[field]:
                first[field] = other[field]
        if not first["published_at"] and other["published_at"]:
            first["published_at"] = other["published_at"]
            first["published_at_source"] = other["published_at_source"]
        if first["reshared_post"] is None:
            first["reshared_post"] = other["reshared_post"]
        first["outbound_links"] = dedupe_references(
            [*first["outbound_links"], *other["outbound_links"]]
        )

    def identity_evidence(self, keys: Mapping[str, tuple[str, ...]]) -> list[str]:
        matched = [urn for key in self.keys for urn in keys.get(key, ())]
        direct = _urns([*self.urns, *matched])
        return direct if direct else list(self.comment_tool_urns)


def _verified(
    card: PostCard, urn: str, evidence: Sequence[str], permalink: str | None
) -> PostCard:
    result = card.copy()
    result["canonical_urn"] = urn
    result["urn_aliases"] = list(
        dict.fromkeys(other for other in evidence if other != urn)
    )
    result["identity_status"] = "verified"
    result["permalink"] = permalink or _urn_path(urn)
    result["outbound_links"] = [
        ref
        for ref in result["outbound_links"]
        if ref["url"] not in {result["permalink"], _urn_path(urn)}
    ]
    if not result["published_at"] and (stamp := post_published_at(urn)):
        result["published_at"] = stamp
        result["published_at_source"] = "snowflake_id"
    return result


def _actor_slug(card: PostCard) -> str:
    path = card["author_url"] or ""
    return unquote(path.rstrip("/").rsplit("/", 1)[-1]).casefold()


def _slug_matches(card: _RenderedCard, path: str) -> bool:
    match = _SLUG.fullmatch(path)
    if not match or _actor_slug(card.post) != match["author"].casefold():
        return False
    normalized_body = unicodedata.normalize("NFKC", card.body_for_slug).casefold()
    body = re.findall(r"[^\W_]+", normalized_body)
    excerpt = re.findall(
        r"[^\W_]+", unicodedata.normalize("NFKC", match["body"]).casefold()
    )
    return len(set(excerpt)) >= 3 and any(
        body[start : start + len(excerpt)] == excerpt
        for start in range(len(body) - len(excerpt) + 1)
    )


def _slug_paths(
    paths: Sequence[str], aliases: Mapping[int, int]
) -> dict[int, dict[str, str]]:
    by_id: dict[int, dict[str, str]] = defaultdict(dict)
    for path in paths:
        if match := _SLUG_ID.fullmatch(path):
            kind, digits = match.groups()
            urn = f"urn:li:{kind}:{digits}"
            by_id[_post_id(urn, aliases)][path] = urn
    return by_id


def _slug_joins(
    cards: Sequence[_RenderedCard],
    evidence: Sequence[Sequence[str]],
    slugs: Mapping[int, dict[str, str]],
    claimed: set[int],
    verified: Mapping[int, str],
) -> dict[int, tuple[str, str]]:
    # Count both directions before assigning a link. A post shared by multiple
    # candidates, or a card with multiple candidates, stays unresolved.
    candidates: dict[int, list[tuple[int, str, str]]] = defaultdict(list)
    owners: Counter[int] = Counter()
    for index, card in enumerate(cards):
        if index in verified:
            continue
        for post_id, paths in slugs.items():
            if post_id in claimed:
                continue
            matches = [
                (path, urn) for path, urn in paths.items() if _slug_matches(card, path)
            ]
            if matches:
                candidates[index].extend((post_id, path, urn) for path, urn in matches)
                owners[post_id] += 1
    return {
        index: (matches[0][1], matches[0][2])
        for index, matches in candidates.items()
        if len(matches) == 1 and owners[matches[0][0]] == 1 and not evidence[index]
    }


class PostCardAccumulator:
    """Keep cards in first-seen order across scrolls and DOM eviction."""

    def __init__(self) -> None:
        self._cards: dict[tuple[Any, ...], _RenderedCard] = {}

    def add_snapshot(self, raw_cards: Sequence[Mapping[str, Any]]) -> None:
        occurrences: Counter[tuple[Any, ...]] = Counter()
        for raw in raw_cards:
            card = _RenderedCard.from_dom(raw)
            fingerprint = card.fingerprint()
            occurrences[fingerprint] += 1
            key = (*fingerprint, occurrences[fingerprint])
            if key in self._cards:
                self._cards[key].merge(card)
            else:
                self._cards[key] = card

    async def read(self, session: PageSession) -> None:
        """Snapshot the current DOM without interrupting legacy text reads."""
        try:
            raw = await session.run_on_linkedin(POST_CARDS_JS)
            if isinstance(raw, list):
                self.add_snapshot(raw)
        except Exception:
            logger.debug("Post card snapshot failed", exc_info=True)

    def finalize_from(self, evidence: PostPayloadEvidence | None) -> list[PostCard]:
        if evidence is None:
            return self.finalize()
        return self.finalize(
            list(evidence.paths),
            evidence.aliases(),
            evidence.card_key_urns(),
            reserved_ids=evidence.conflicting_ids(),
        )

    def finalize(
        self,
        paths: Sequence[str] = (),
        aliases: Mapping[int, int] | None = None,
        card_key_urns: Mapping[str, tuple[str, ...]] | None = None,
        *,
        reserved_ids: Collection[int] = (),
    ) -> list[PostCard]:
        aliases = aliases or {}
        cards = list(self._cards.values())
        keys = card_key_urns or {}
        evidence = [card.identity_evidence(keys) for card in cards]
        claimed = {
            _post_id(urn, aliases)
            for card, urns in zip(cards, evidence, strict=True)
            for urn in [*urns, *card.reshared_urns]
        }
        claimed.update(canonical_post_id(post_id, aliases) for post_id in reserved_ids)
        for urns in keys.values():
            valid = _urns(urns)
            if not unambiguous_post_urn(valid, aliases):
                claimed.update(_post_id(urn, aliases) for urn in valid)

        identities = {
            index: urn
            for index, urns in enumerate(evidence)
            if (urn := unambiguous_post_urn(urns, aliases))
        }
        actor_paths: dict[int, set[str]] = defaultdict(set)
        for index, urn in identities.items():
            if author_url := cards[index].post["author_url"]:
                actor_paths[_post_id(urn, aliases)].add(author_url.rstrip("/"))
        verified = {
            index: urn
            for index, urn in identities.items()
            if len(actor_paths[_post_id(urn, aliases)]) <= 1
        }
        slugs = _slug_paths(paths, aliases)
        joins = _slug_joins(cards, evidence, slugs, claimed, verified)
        result = []
        for index, card in enumerate(cards):
            post = card.post.copy()
            if embedded := post["reshared_post"]:
                urn = unambiguous_post_urn(card.reshared_urns, aliases)
                post["reshared_post"] = ResharedPost(
                    canonical_urn=urn, permalink=_urn_path(urn), text=embedded["text"]
                )
            if urn := verified.get(index):
                post_id = _post_id(urn, aliases)
                author = _actor_slug(post)
                paths_for_id = {
                    path: linked_urn
                    for path, linked_urn in slugs.get(post_id, {}).items()
                    if not author
                    or not (match := _SLUG.fullmatch(path))
                    or match["author"].casefold() == author
                }
                permalink = next(iter(paths_for_id)) if len(paths_for_id) == 1 else None
                post = _verified(
                    post,
                    urn,
                    [*evidence[index], *paths_for_id.values()],
                    permalink,
                )
            elif index in joins:
                path, urn = joins[index]
                post = _verified(post, urn, [], path)
            result.append(post)
        return result
