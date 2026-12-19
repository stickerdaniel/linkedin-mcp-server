"""Tests for feed permalink recognition across DOM anchors and SDUI payloads."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from linkedin_mcp_server.linkedin import feed_payload
from linkedin_mcp_server.linkedin.feed_payload import (
    append_permalink_references,
    build_feed_references,
    decode_post_urn_timestamp,
    extract_post_urn_id,
    is_permalink_payload_response,
    permalink_paths_from_payload,
    post_published_at,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference


class TestBuildFeedReferences:
    """Tests for build_feed_references SDUI-capture / DOM-anchor merging."""

    def test_sdui_urls_become_relative_feed_post_references(self):
        captured = [
            "https://www.linkedin.com/posts/alice_some-slug-ugcPost-1-xx",
            "https://www.linkedin.com/posts/bob_other-post-share-2-yy",
        ]
        refs = build_feed_references([], captured)
        assert refs == [
            {
                "kind": "feed_post",
                "url": "/posts/alice_some-slug-ugcPost-1-xx",
                "context": "feed",
            },
            {
                "kind": "feed_post",
                "url": "/posts/bob_other-post-share-2-yy",
                "context": "feed",
            },
        ]

    def test_duplicate_sdui_urls_are_deduped(self):
        captured = [
            "https://www.linkedin.com/posts/alice_x-ugcPost-1-xx",
            "https://www.linkedin.com/posts/alice_x-ugcPost-1-xx",
        ]
        refs = build_feed_references([], captured)
        assert len(refs) == 1
        assert refs[0]["url"] == "/posts/alice_x-ugcPost-1-xx"

    def test_dom_anchor_feed_update_passes_through(self):
        # DOM anchors that classify_link recognises as feed_post survive
        # the merge alongside SDUI captures.
        raw_anchors = [
            {
                "href": "https://www.linkedin.com/feed/update/urn:li:activity:1234567890/",
                "text": "View post",
            }
        ]
        refs = build_feed_references(raw_anchors, [])
        assert any(
            r["url"] == "/feed/update/urn:li:activity:1234567890/"
            and r["kind"] == "feed_post"
            for r in refs
        )

    def test_non_posts_paths_in_sdui_capture_are_skipped(self):
        # Defensive: only /posts/<slug> shapes count for SDUI append.
        captured = [
            "https://www.linkedin.com/in/someuser/",
            "https://www.linkedin.com/posts/alice_x-ugcPost-1-xx",
        ]
        refs = build_feed_references([], captured)
        assert [r["url"] for r in refs] == ["/posts/alice_x-ugcPost-1-xx"]

    def test_cap_matches_num_posts_ceiling(self):
        captured = [
            f"https://www.linkedin.com/posts/p{i}-ugcPost-{i}-xx" for i in range(60)
        ]
        refs = build_feed_references([], captured)
        # Cap is 50, mirroring _REFERENCE_CAPS["feed"] / num_posts <= 50.
        assert len(refs) == 50

    def test_non_feed_post_dom_anchors_are_filtered(self):
        # Sidebar profile / company / external anchors must not crowd
        # out SDUI permalinks — references["feed"] is feed_post-only.
        raw_anchors = [
            {
                "href": "https://www.linkedin.com/in/sidebar-user/",
                "text": "Sidebar User",
            },
            {
                "href": "https://www.linkedin.com/company/some-corp/",
                "text": "Some Corp",
            },
            {
                "href": "https://example.com/external/",
                "text": "External Link",
            },
        ]
        refs = build_feed_references(raw_anchors, [])
        assert refs == []

    def test_feed_post_dom_anchors_coexist_with_sdui_captures(self):
        # The two sources fold into the same feed_post kind without
        # collapsing across URL shapes pointing at the same post.
        raw_anchors = [
            {
                "href": "https://www.linkedin.com/feed/update/urn:li:activity:111/",
                "text": "View post",
            }
        ]
        captured = ["https://www.linkedin.com/posts/alice_x-ugcPost-1-xx"]
        refs = build_feed_references(raw_anchors, captured)
        urls = [r["url"] for r in refs]
        kinds = {r["kind"] for r in refs}
        assert urls == [
            "/feed/update/urn:li:activity:111/",
            "/posts/alice_x-ugcPost-1-xx",
        ]
        assert kinds == {"feed_post"}


class TestFeedPostBoundaries:
    """Post-boundary extraction merged into build_feed_references (#817)."""

    def test_a_urn_boundary_pairs_text_with_the_canonical_url(self):
        posts = [
            {
                "text": "Ada writes about engines",
                "urn": "urn:li:activity:7214916299838103554",
            }
        ]
        refs = build_feed_references([], [], post_boundaries=posts)
        assert refs == [
            {
                "kind": "feed_post",
                "url": "/feed/update/urn:li:activity:7214916299838103554/",
                "context": "feed",
                "text": "Ada writes about engines",
                "value": "urn:li:activity:7214916299838103554",
            }
        ]

    def test_a_boundary_without_a_urn_is_not_paired(self):
        # A post whose own markup names no URN gets no guessed URL; the
        # anchor and SDUI fallbacks still cover it.
        posts = [{"text": "Grace on compilers", "urn": None}]
        refs = build_feed_references([], [], post_boundaries=posts)
        assert refs == []

    def test_the_excerpt_is_capped(self):
        posts = [
            {
                "text": "x" * 900,
                "urn": "urn:li:activity:7000000000000000000",
            }
        ]
        (ref,) = build_feed_references([], [], post_boundaries=posts)
        assert len(ref["text"]) == 240

    def test_a_boundary_richer_than_the_same_dom_anchor_wins(self):
        # The old anchor-derived reference and the boundary reference name
        # the same URL; the one carrying the post's text must survive.
        raw_anchors = [
            {
                "href": "https://www.linkedin.com/feed/update/urn:li:activity:1234567890/",
            }
        ]
        posts = [
            {
                "text": "The post's own words",
                "urn": "urn:li:activity:1234567890",
            }
        ]
        refs = build_feed_references(raw_anchors, [], post_boundaries=posts)
        assert len(refs) == 1
        assert refs[0]["text"] == "The post's own words"

    def test_boundaries_precede_sdui_appends_and_share_the_cap(self):
        posts = [
            {
                "text": f"Post {i}",
                "urn": f"urn:li:activity:{7000000000000000000 + i}",
            }
            for i in range(55)
        ]
        captured = ["https://www.linkedin.com/posts/sdui-ugcPost-1-xx"]
        refs = build_feed_references([], captured, post_boundaries=posts)
        assert len(refs) == 50
        assert all(r["url"].startswith("/feed/update/") for r in refs)
        assert "/posts/sdui-ugcPost-1-xx" not in [r["url"] for r in refs]

    def test_no_text_still_yields_the_identified_post(self):
        posts = [
            {
                "text": "",
                "urn": "urn:li:activity:7000000000000000000",
            }
        ]
        (ref,) = build_feed_references([], [], post_boundaries=posts)
        assert ref["url"] == "/feed/update/urn:li:activity:7000000000000000000/"
        assert "text" not in ref

    def test_boundaries_survive_a_cap_filling_anchor_slice(self):
        # A rendered post must not lose its paired entry because earlier
        # anchor-derived references already filled the 50-entry cap.
        raw_anchors = [
            {
                "href": "https://www.linkedin.com/feed/update/"
                f"urn:li:activity:{7000000000000000000 + i}/"
            }
            for i in range(50)
        ]
        posts = [
            {
                "text": "The paired post",
                "urn": "urn:li:activity:1",
            }
        ]
        refs = build_feed_references(raw_anchors, [], post_boundaries=posts)
        assert len(refs) == 50
        assert refs[0]["value"] == "urn:li:activity:1"

    def test_a_wordier_same_url_anchor_loses_to_the_boundary(self):
        # A permalink anchor's label ("3 comments") can outscore a short
        # excerpt on text length; the boundary's pairing must still win
        # or the URN and the post's own words are lost.
        raw_anchors = [
            {
                "href": "https://www.linkedin.com/feed/update/urn:li:activity:1234567890/",
                "text": "42 comments and a very long anchor label",
            }
        ]
        posts = [
            {
                "text": "Short",
                "urn": "urn:li:activity:1234567890",
            }
        ]
        refs = build_feed_references(raw_anchors, [], post_boundaries=posts)
        assert len(refs) == 1
        assert refs[0]["text"] == "Short"
        assert refs[0]["value"] == "urn:li:activity:1234567890"


class TestIsPermalinkPayloadResponse:
    def test_voyager_normalized_json_counts(self):
        assert is_permalink_payload_response(
            "https://www.linkedin.com/voyager/api/graphql",
            "application/vnd.linkedin.normalized+json+2.1",
        )

    def test_json_media_type_parameters_are_stripped(self):
        assert is_permalink_payload_response(
            "https://www.linkedin.com/voyager/api/search",
            "application/json; charset=utf-8",
        )

    def test_document_html_counts(self):
        assert is_permalink_payload_response(
            "https://www.linkedin.com/search/results/content/?keywords=python",
            "text/html",
        )

    def test_react_component_media_type_counts_on_linkedin(self):
        assert is_permalink_payload_response(
            "https://linkedin.com/feed/", "Text/X-Component; charset=utf-8"
        )

    def test_rsc_action_octet_stream_counts(self):
        assert is_permalink_payload_response(
            "https://www.linkedin.com/flagship-web/rsc-action/actions/pagination?foo=bar",
            "application/octet-stream; charset=utf-8",
        )

    @pytest.mark.parametrize(
        "path",
        [
            "/voyager/api/search",
            "/flagship-web/rsc-action-download/file",
            "/download?next=/flagship-web/rsc-action/actions/pagination",
        ],
    )
    def test_octet_stream_elsewhere_does_not_count(self, path):
        assert not is_permalink_payload_response(
            f"https://www.linkedin.com{path}", "application/octet-stream"
        )

    @pytest.mark.parametrize("media", ["text/x-component", "application/octet-stream"])
    def test_open_ended_rsc_stream_is_excluded(self, media):
        assert not is_permalink_payload_response(
            "https://www.linkedin.com/flagship-web/rsc-action/actions/server-stream-request",
            media,
        )

    def test_binary_media_does_not_count(self):
        for media in ("image/png", "text/css", "font/woff2", "video/mp4", ""):
            assert not is_permalink_payload_response(
                "https://www.linkedin.com/flagship-web/rsc-action/actions/pagination",
                media,
            )

    @pytest.mark.parametrize(
        "media", ["application/json", "text/x-component", "application/octet-stream"]
    )
    def test_non_linkedin_hosts_never_count(self, media):
        assert not is_permalink_payload_response(
            "https://linkedin.com.example/flagship-web/rsc-action/actions/pagination",
            media,
        )


class TestPostUrnTimestamps:
    @pytest.mark.parametrize("kind", ["activity", "ugcPost", "share"])
    def test_extracts_id_from_urn_and_permalink_forms(self, kind):
        assert extract_post_urn_id(f"urn:li:{kind}:1234567890") == 1234567890
        assert (
            extract_post_urn_id(f"/feed/update/urn:li:{kind}:1234567890/") == 1234567890
        )
        assert (
            extract_post_urn_id(f"/posts/alice_2024-review-{kind}-1234567890-xx/")
            == 1234567890
        )

    @pytest.mark.parametrize(
        "path_or_urn",
        [
            "urn:li:activity:123456789",
            "urn:li:comment:1234567890",
            "urn:li:activity:1234567890invalid",
            "urn:li:activity:١٢٣٤٥٦٧٨٩٠",
            "/posts/alice_hi-share-123456789-x",
            "/posts/alice_hi-comment-1234567890-x",
            "/jobs/alice_hi-share-1234567890-x",
            "",
        ],
    )
    def test_rejects_non_post_ids(self, path_or_urn):
        assert extract_post_urn_id(path_or_urn) is None

    def test_decodes_utc_milliseconds_and_formats_whole_seconds(self):
        urn = "urn:li:activity:7214916299838103554"
        decoded = decode_post_urn_timestamp(urn)

        assert decoded is not None
        assert decoded == datetime(2024, 7, 5, 9, 1, 32, 544000, tzinfo=timezone.utc)
        assert decoded.tzinfo is timezone.utc
        assert post_published_at(urn) == "2024-07-05T09:01:32Z"

    @pytest.mark.parametrize(
        ("post_id", "expected"),
        [
            (4367860944072605819, None),
            (4367860944076800123, "2003-01-01T00:00:00Z"),
            (7280372219904000123, "2025-01-02T00:00:00Z"),
            (7280372219908194427, None),
        ],
    )
    def test_inclusive_sanity_bounds(self, monkeypatch, post_id, expected):
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime(2025, 1, 1, tzinfo=timezone.utc)
        monkeypatch.setattr(feed_payload, "datetime", clock)

        assert post_published_at(f"urn:li:activity:{post_id}") == expected

    def test_out_of_range_datetime_returns_none(self):
        assert decode_post_urn_timestamp(f"urn:li:activity:{10**100}") is None

    def test_missing_id_has_no_timestamp(self):
        assert post_published_at("/posts/no-post-id") is None


class TestPermalinkPathsFromPayload:
    def test_slug_urls_in_both_escape_forms(self):
        payload = (
            '{"a":"https://www.linkedin.com/posts/alice_hi-ugcPost-1234567890-x",'
            '"b":"https:\\u002f\\u002fwww.linkedin.com\\u002fposts\\u002f'
            'bob_yo-share-9876543210-y"}'
        )
        assert permalink_paths_from_payload(payload) == [
            "/posts/alice_hi-ugcPost-1234567890-x",
            "/posts/bob_yo-share-9876543210-y",
        ]

    def test_post_entity_urns_become_feed_update_paths(self):
        payload = (
            '"urn:li:ugcPost:7505583248597512192" '
            '"urn:li:share:7123456789012345678" '
            '"urn:li:activity:7000000000000000000"'
        )
        assert permalink_paths_from_payload(payload) == [
            "/feed/update/urn:li:ugcPost:7505583248597512192/",
            "/feed/update/urn:li:share:7123456789012345678/",
            "/feed/update/urn:li:activity:7000000000000000000/",
        ]

    def test_non_post_urns_are_not_matched(self):
        payload = (
            '"urn:li:comment:(ugcPost:7505583248597512192,7505593519835721729)" '
            '"urn:li:fsd_profile:ACoAAABCD1234" "urn:li:ugcPost:123"'
        )
        assert permalink_paths_from_payload(payload) == []

    def test_preserve_order_interleaves_slug_and_urn_by_offset(self):
        slug = "https://www.linkedin.com/posts/alice_x-ugcPost-1234567890-z"
        payload = (
            f'{{"first":"urn:li:ugcPost:1234567890","second":"{slug}",'
            f'"third":"urn:li:activity:7214916299838103554"}}'
        )
        assert permalink_paths_from_payload(payload, preserve_order=True) == [
            "/feed/update/urn:li:ugcPost:1234567890/",
            "/posts/alice_x-ugcPost-1234567890-z",
            "/feed/update/urn:li:activity:7214916299838103554/",
        ]

    def test_slug_form_precedes_urn_form_and_dedupes(self):
        slug = "https://www.linkedin.com/posts/alice_x-ugcPost-1234567890-z"
        payload = (
            f'{{"urn":"urn:li:ugcPost:1234567890","url":"{slug}","again":"{slug}"}}'
        )
        assert permalink_paths_from_payload(payload) == [
            "/posts/alice_x-ugcPost-1234567890-z",
            "/feed/update/urn:li:ugcPost:1234567890/",
        ]


class TestAppendPermalinkReferences:
    def test_dom_references_stay_in_front_and_are_never_displaced(self):
        dom: list[Reference] = [
            {"kind": "person", "url": "/in/ada/", "text": "Ada"},
            {"kind": "company", "url": "/company/acme/", "text": "Acme"},
        ]
        refs = append_permalink_references(
            dom, ["/feed/update/urn:li:ugcPost:1234567890/"], context="search_results"
        )
        assert refs[:2] == dom
        assert refs[2:] == [
            {
                "kind": "feed_post",
                "url": "/feed/update/urn:li:ugcPost:1234567890/",
                "context": "search_results",
            }
        ]

    def test_paths_already_present_as_dom_urls_are_skipped(self):
        dom: list[Reference] = [
            {"kind": "feed_post", "url": "/feed/update/urn:li:activity:123/"}
        ]
        refs = append_permalink_references(
            dom,
            ["/feed/update/urn:li:activity:123/", "/posts/alice_x-ugcPost-9-xx"],
            context="search_results",
        )
        assert [r["url"] for r in refs] == [
            "/feed/update/urn:li:activity:123/",
            "/posts/alice_x-ugcPost-9-xx",
        ]

    @pytest.mark.parametrize("from_dom", [False, True])
    def test_urn_dedupe_keeps_both_url_forms_by_default(self, from_dom):
        slug = "/posts/ada-activity-7505583248597512192-test"
        urn = "/feed/update/urn:li:activity:7505583248597512192/"
        other = "/feed/update/urn:li:activity:7505583248597512193/"
        dom: list[Reference] = [{"kind": "feed_post", "url": slug}] if from_dom else []
        captured = [urn, other] if from_dom else [slug, urn, other]

        default_refs = append_permalink_references(dom, captured, context="posts")
        deduped_refs = append_permalink_references(
            dom,
            captured,
            context="posts",
            cap=1 if from_dom else 2,
            dedupe_by_urn=True,
        )

        assert [ref["url"] for ref in default_refs] == [slug, urn, other]
        assert [ref["url"] for ref in deduped_refs] == [slug, other]

    def test_empty_capture_returns_dom_references_unchanged(self):
        dom: list[Reference] = [{"kind": "person", "url": "/in/ada/"}]
        assert append_permalink_references(dom, [], context="search_results") == dom

    def test_appended_permalinks_are_capped(self):
        captured = [
            f"/feed/update/urn:li:ugcPost:{7505583248597512000 + i}/" for i in range(60)
        ]
        refs = append_permalink_references([], captured, context="search_results")
        # Cap mirrors build_feed_references' 50-entry ceiling.
        assert len(refs) == 50
        assert refs[0]["url"] == "/feed/update/urn:li:ugcPost:7505583248597512000/"
        assert refs[-1]["url"] == "/feed/update/urn:li:ugcPost:7505583248597512049/"

    @pytest.mark.parametrize("cap", [0, 2, 55])
    def test_cap_applies_only_to_distinct_appended_urls(self, cap):
        dom: list[Reference] = [{"kind": "person", "url": "/in/ada/"}]
        paths = [
            f"/feed/update/urn:li:activity:{7214916299838103500 + i}/"
            for i in range(60)
        ]
        captured = [dom[0]["url"], paths[0], *paths]

        refs = append_permalink_references(dom, captured, context="posts", cap=cap)

        assert [ref["url"] for ref in refs] == ["/in/ada/", *paths[:cap]]

    def test_publication_time_is_opt_in_and_added_only_to_valid_appends(self):
        dom_path = "/feed/update/urn:li:ugcPost:7214916299250905089/"
        dom: list[Reference] = [{"kind": "feed_post", "url": dom_path}]
        post_path = "/posts/sample-topic-activity-7214916299838103554-2_2a"
        legacy_path = "/feed/update/urn:li:activity:1234567890/"
        captured = [dom_path, post_path, legacy_path]

        default_refs = append_permalink_references(dom, captured, context="posts")
        dated_refs = append_permalink_references(
            dom, captured, context="posts", include_published_at=True
        )

        assert default_refs == [
            {"kind": "feed_post", "url": dom_path},
            {"kind": "feed_post", "url": post_path, "context": "posts"},
            {"kind": "feed_post", "url": legacy_path, "context": "posts"},
        ]
        assert dated_refs == [
            {
                "kind": "feed_post",
                "url": dom_path,
                "published_at": "2024-07-05T09:01:32Z",
            },
            {
                "kind": "feed_post",
                "url": post_path,
                "context": "posts",
                "published_at": "2024-07-05T09:01:32Z",
            },
            {"kind": "feed_post", "url": legacy_path, "context": "posts"},
        ]

    def test_until_date_filters_dom_and_payload_before_applying_cap(self):
        # 2025-06-01T00:00:00Z -> (1748736000000 << 22) = 7334721028096000000
        # 2024-07-05T09:01:32Z -> 7214916299838103554
        newer_dom = "/feed/update/urn:li:activity:7334721028096000000/"
        newer_payload = "/posts/new-activity-7334721028096000001-aa"
        older_payload = "/posts/old-activity-7214916299838103554-bb"
        dom: list[Reference] = [
            {"kind": "person", "url": "/in/ada/"},
            {"kind": "feed_post", "url": newer_dom},
        ]
        refs = append_permalink_references(
            dom,
            [newer_dom, newer_payload, older_payload],
            context="posts",
            cap=1,
            include_published_at=True,
            until_date="2024-12-31",
        )
        assert refs == [
            {"kind": "person", "url": "/in/ada/"},
            {
                "kind": "feed_post",
                "url": older_payload,
                "context": "posts",
                "published_at": "2024-07-05T09:01:32Z",
            },
        ]

    def test_until_date_filters_dom_posts_before_dom_cap(self):
        newer_dom = "/feed/update/urn:li:activity:7481482393992921088/"
        older_dom = "/feed/update/urn:li:activity:7214916299838103554/"
        refs = append_permalink_references(
            [
                {"kind": "feed_post", "url": newer_dom},
                {"kind": "feed_post", "url": older_dom},
            ],
            [],
            context="posts",
            include_published_at=True,
            until_date="2024-12-31",
            dom_cap=1,
        )
        assert refs == [
            {
                "kind": "feed_post",
                "url": older_dom,
                "published_at": "2024-07-05T09:01:32Z",
            }
        ]

    def test_capped_dom_post_does_not_block_captured_twin(self):
        first = "/feed/update/urn:li:activity:7214916299838103554/"
        second = "/feed/update/urn:li:activity:7214916299838103555/"
        refs = append_permalink_references(
            [
                {"kind": "feed_post", "url": first},
                {"kind": "feed_post", "url": second},
            ],
            [second],
            context="posts",
            include_published_at=True,
            until_date="2024-12-31",
            dom_cap=1,
        )
        assert [ref["url"] for ref in refs] == [first, second]


CONTENT_SEARCH_FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "linkedin" / "content_search_document.html"
)
CONTENT_SEARCH_URL = "https://www.linkedin.com/search/results/content/?keywords=sample"


class TestContentSearchDocumentFixture:
    """Guards the live payload shape behind search_posts permalinks.

    The fixture is a sanitized excerpt of a real logged-in content-search
    document, so recognition and extraction run against the genuine field
    names and escaping rather than hand-built snippets. If LinkedIn drops
    postSlugUrl or the permalink URNs from the document, this fails.
    """

    def _fixture_text(self) -> str:
        return CONTENT_SEARCH_FIXTURE.read_text(encoding="utf-8")

    def test_the_real_document_content_type_is_recognized(self):
        assert is_permalink_payload_response(
            CONTENT_SEARCH_URL, "text/html; charset=utf-8"
        )

    def test_the_document_carries_slugged_and_urn_permalinks(self):
        urls = set(permalink_paths_from_payload(self._fixture_text()))
        assert urls == {
            "/posts/sample-topic-ugcPost-7214916299250905089-2_2a",
            "/posts/sample-topic-ugcPost-7424761687905288194-WwYG",
            "/posts/sample-topic-ugcPost-7481465171073236992-U1pG",
            "/feed/update/urn:li:activity:7214916299838103554/",
            "/feed/update/urn:li:activity:7424761688761069570/",
            "/feed/update/urn:li:activity:7481482393992921088/",
        }

    def test_no_member_identifiers_survive_in_permalinks(self):
        urls = permalink_paths_from_payload(self._fixture_text())
        assert all("member" not in url and "ACoA" not in url for url in urls)

    def test_paired_activity_and_ugc_post_ids_collapse_to_three_distinct_posts(self):
        from linkedin_mcp_server.linkedin.feed_payload import (
            merge_post_id_aliases,
            post_id_aliases_from_payload,
            post_reference_stats,
        )

        text = self._fixture_text()
        aliases: dict[int, int] = {}
        merge_post_id_aliases(aliases, post_id_aliases_from_payload(text))
        paths = permalink_paths_from_payload(text, preserve_order=True)
        refs = append_permalink_references(
            [],
            paths,
            context="search_results",
            include_published_at=True,
            dedupe_by_urn=True,
            post_id_aliases=aliases,
        )
        assert len(refs) == 3
        assert post_reference_stats(refs, post_id_aliases=aliases)["posts_found"] == 3
