"""Identity joins use card evidence and retain scroll order."""

import pytest

from linkedin_mcp_server.linkedin.feed_payload import PostPayloadEvidence
from linkedin_mcp_server.linkedin.post_cards import PostCardAccumulator

FIRST = "urn:li:activity:7214916299838103554"
SECOND = "urn:li:ugcPost:7424761688761069570"
KEY = "7Tt7_KXF9-05j2P_CAbFJ9CI2qxl0cRQka"
BODY = "Engines never tire during calculations."
SLUG = "/posts/ada_engines-never-tire-activity-7214916299838103554-Z91"


def card(text=BODY, *, author="/in/ada/", **fields):
    return {"author_url": author, "text": text, "body_for_slug": text, **fields}


def payload(key, urn):
    return f'[{{"id":"TranslationState-null{key}"}},{{"id":"reactionState-{urn}"}}]'


def slug_payload(path=SLUG):
    return f'{{"postSlugUrl":"https://www.linkedin.com{path}"}}'


def test_exact_key_survives_eviction_and_links_by_id():
    captures = PostCardAccumulator()
    captures.add_snapshot([card(card_keys=[KEY])])
    captures.add_snapshot([card("A different post", urns=[SECOND])])
    evidence = PostPayloadEvidence()
    evidence.add_payload(payload(KEY, FIRST))
    evidence.add_payload(slug_payload())

    first, second = captures.finalize_from(evidence)
    assert first["canonical_urn"] == FIRST
    assert first["permalink"] == SLUG
    assert first["published_at"] == "2024-07-05T09:01:32Z"
    assert first["published_at_source"] == "snowflake_id"
    assert second["canonical_urn"] == SECOND
    assert second["text"] == "A different post"


def test_conflicting_payloads_do_not_verify_even_with_matching_slug():
    captures = PostCardAccumulator()
    captures.add_snapshot([card(card_keys=[KEY])])
    evidence = PostPayloadEvidence()
    evidence.add_payload(payload(KEY, FIRST))
    evidence.add_payload(payload(KEY, SECOND))
    evidence.add_payload(slug_payload())

    (post,) = captures.finalize_from(evidence)
    assert post["identity_status"] == "unresolved"
    assert post["permalink"] is None
    assert post["published_at"] is None


def test_disagreement_between_dom_and_key_is_unresolved():
    captures = PostCardAccumulator()
    captures.add_snapshot([card(urns=[FIRST], card_keys=[KEY])])
    (post,) = captures.finalize([SLUG], card_key_urns={KEY: (SECOND,)})
    assert post["identity_status"] == "unresolved"
    assert post["urn_aliases"] == []


def test_slug_fallback_requires_author_and_three_distinct_body_words():
    captures = PostCardAccumulator()
    captures.add_snapshot(
        [
            card(author="/in/grace/"),
            card("Engines tire"),
            card(),
        ]
    )

    wrong_actor, short_body, matched = captures.finalize([SLUG])
    assert (
        wrong_actor["identity_status"] == short_body["identity_status"] == "unresolved"
    )
    assert matched["identity_status"] == "verified"
    assert matched["permalink"] == SLUG


def test_repeated_slug_words_do_not_supply_three_distinct_matches():
    captures = PostCardAccumulator()
    captures.add_snapshot([card("Engines never stop.")])
    repeated = SLUG.replace("engines-never-tire", "engines-engines-never")
    (post,) = captures.finalize([repeated])
    assert post["identity_status"] == "unresolved"


def test_slug_fallback_refuses_two_cards_with_the_same_excerpt():
    captures = PostCardAccumulator()
    captures.add_snapshot([card(), card()])
    posts = captures.finalize([SLUG])
    assert [post["identity_status"] for post in posts] == ["unresolved", "unresolved"]


def test_slug_fallback_requires_contiguous_body_tokens():
    captures = PostCardAccumulator()
    captures.add_snapshot(
        [card("Are there plans for hiring? We have frozen headcount.")]
    )
    slug = SLUG.replace("engines-never-tire", "we-are-hiring")
    (post,) = captures.finalize([slug])
    assert post["permalink"] is None


def test_slug_fallback_ignores_payload_anchors():
    captures = PostCardAccumulator()
    captures.add_snapshot([card()])
    evidence = PostPayloadEvidence()
    evidence.add_payload(f'{{"href":"https://www.linkedin.com{SLUG}"}}')
    (post,) = captures.finalize_from(evidence)
    assert post["permalink"] is None


@pytest.mark.parametrize("urn", [FIRST, SECOND])
def test_conflicting_key_reserves_both_ids_for_slug_fallback(urn):
    captures = PostCardAccumulator()
    captures.add_snapshot(
        [card("Different body", card_keys=[KEY]), card(author="/company/ada/")]
    )
    evidence = PostPayloadEvidence()
    evidence.add_payload(payload(KEY, FIRST))
    evidence.add_payload(payload(KEY, SECOND))
    slug = SLUG.replace(FIRST.rsplit(":", 1)[1], urn.rsplit(":", 1)[1])
    evidence.add_payload(slug_payload(slug))
    assert [post["permalink"] for post in captures.finalize_from(evidence)] == [
        None,
        None,
    ]


def test_slug_fallback_counts_unresolved_keyed_cards():
    captures = PostCardAccumulator()
    captures.add_snapshot([card(card_keys=[KEY]), card(author="/company/ada/")])
    assert [post["permalink"] for post in captures.finalize([SLUG])] == [None, None]


def test_slug_fallback_refuses_two_matching_post_ids():
    captures = PostCardAccumulator()
    captures.add_snapshot([card()])
    other = SLUG.replace(FIRST.rsplit(":", 1)[1], SECOND.rsplit(":", 1)[1])
    (post,) = captures.finalize([SLUG, other])
    assert post["identity_status"] == "unresolved"


def test_embedded_post_urn_and_body_never_name_the_outer_card():
    captures = PostCardAccumulator()
    captures.add_snapshot(
        [
            card("Sharing this", reshared={"text": BODY, "urns": [FIRST]}),
            card(),
        ]
    )
    outer, similar = captures.finalize([SLUG])

    assert outer["canonical_urn"] is None
    assert outer["text"] == "Sharing this"
    assert outer["reshared_post"] == {
        "canonical_urn": FIRST,
        "permalink": f"/feed/update/{FIRST}/",
        "text": BODY,
    }
    assert similar["canonical_urn"] is None


def test_repeated_snapshots_keep_fuller_text_and_dom_time():
    captures = PostCardAccumulator()
    captures.add_snapshot([card("Engines", urns=[FIRST], is_truncated=True)])
    captures.add_snapshot(
        [
            card(urns=[FIRST], dom_time="2024-07-04T12:30:00+02:00"),
            card(author="/in/grace/", urns=[SECOND]),
        ]
    )
    first, second = captures.finalize()
    assert first["text"] == BODY
    assert first["is_truncated"] is False
    assert first["published_at"] == "2024-07-04T10:30:00Z"
    assert first["published_at_source"] == "dom_time"
    assert second["canonical_urn"] == SECOND


def test_unicode_word_breaks_contiguous_slug_match():
    captures = PostCardAccumulator()
    captures.add_snapshot([card("We are 𝗡𝗢𝗧 hiring.")])
    slug = f"/posts/ada_we-are-hiring-ugcPost-{FIRST.rsplit(':', 1)[1]}-Z91"
    (post,) = captures.finalize([slug])
    assert post["identity_status"] == "unresolved"


def test_conflicting_alias_slug_id_is_reserved_from_fallback():
    from linkedin_mcp_server.linkedin.feed_payload import PostPayloadEvidence

    evidence = PostPayloadEvidence()
    slug = f"/posts/ada_engines-never-tire-ugcPost-{FIRST.rsplit(':', 1)[1]}-Z91"
    evidence.add_payload(
        f'{{"activityId":"7000000000000000001","postSlugUrl":"https://www.linkedin.com{slug}"}},'
        f'{{"activityId":"7000000000000000002","postSlugUrl":"https://www.linkedin.com{slug}"}}'
    )
    assert int(FIRST.rsplit(":", 1)[1]) in evidence.conflicting_ids()
    captures = PostCardAccumulator()
    captures.add_snapshot([card()])
    (post,) = captures.finalize_from(evidence)
    assert post["identity_status"] == "unresolved"


def test_unpaired_card_key_allows_unique_slug_fallback():
    captures = PostCardAccumulator()
    captures.add_snapshot([card(card_keys=[KEY])])
    (post,) = captures.finalize([SLUG])
    assert post["identity_status"] == "verified"
    assert post["canonical_urn"] == FIRST
    assert post["permalink"] == SLUG


def test_outbound_links_preserve_external_queries_and_fragments():
    captures = PostCardAccumulator()
    captures.add_snapshot(
        [
            card(
                urns=[FIRST],
                links=[
                    {
                        "href": "https://www.youtube.com/watch?v=123#t=30",
                        "text": "Part 1",
                    },
                    {"href": "https://www.youtube.com/watch?v=456", "text": "Part 2"},
                    {
                        "href": "https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fjobs.example.com%2Fopen%3Fgh_jid%3D42%26utm_source%3Dli%26access_token%3Dsecret%23apply",
                        "text": "Apply",
                    },
                    {
                        "href": "https://docs.example.com/guide#access_token=secret&section=2",
                        "text": "Guide",
                    },
                    {
                        "href": "https://www.linkedin.com:443/jobs/view/999/?trackingId=drop",
                        "text": "Role",
                    },
                ],
            )
        ]
    )
    (post,) = captures.finalize()
    urls = [ref["url"] for ref in post["outbound_links"]]
    assert urls == [
        "https://www.youtube.com/watch?v=123#t=30",
        "https://www.youtube.com/watch?v=456",
        "https://jobs.example.com/open?gh_jid=42#apply",
        "https://docs.example.com/guide#section=2",
        "/jobs/view/999/",
    ]


def test_comment_tools_protobuf_prefix_decodes_and_respects_conflicts():
    from linkedin_mcp_server.linkedin.post_cards import _decode_comment_tools_urn

    assert (
        _decode_comment_tools_urn("EgsIgMDGnMeNpKnRAQ")
        == "urn:li:ugcPost:7541638448743501824"
    )
    assert (
        _decode_comment_tools_urn("CgsIgMDFoMmkianRAQ")
        == "urn:li:activity:7541579470525214720"
    )
    assert _decode_comment_tools_urn("not-valid-protobuf") is None
    assert _decode_comment_tools_urn("") is None

    captures = PostCardAccumulator()
    captures.add_snapshot(
        [
            card(
                "WorkOS is expanding!",
                author="/in/grinich/",
                card_keys=[KEY],
                comment_tool_prefixes=["EgsIgMDGnMeNpKnRAQ"],
            ),
            card(
                "Conflicting prefixes",
                author="/in/grace/",
                comment_tool_prefixes=["EgsIgMDGnMeNpKnRAQ", "CgsIgMDFoMmkianRAQ"],
            ),
            card(
                "Explicit URN wins without conflict",
                author="/in/ada/",
                urns=[FIRST],
                comment_tool_prefixes=["CgsIgMDFoMmkianRAQ"],
            ),
        ]
    )
    decoded, conflict, explicit = captures.finalize()
    assert decoded["identity_status"] == "verified"
    assert decoded["canonical_urn"] == "urn:li:ugcPost:7541638448743501824"
    assert decoded["permalink"] == "/feed/update/urn:li:ugcPost:7541638448743501824/"
    assert decoded["published_at"] == "2026-12-23T22:58:43Z"
    assert decoded["published_at_source"] == "snowflake_id"
    assert conflict["identity_status"] == "unresolved"
    assert conflict["canonical_urn"] is None
    assert explicit["identity_status"] == "verified"
    assert explicit["canonical_urn"] == FIRST
