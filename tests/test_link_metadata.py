"""Tests for compact LinkedIn reference extraction helpers."""

from urllib.parse import quote

import pytest

from linkedin_mcp_server.linkedin.fields import COMPANY_SECTIONS, PERSON_SECTIONS
from linkedin_mcp_server.linkedin.link_metadata import (
    _REFERENCE_CAPS,
    RawReference,
    build_references,
    classify_link,
    dedupe_references,
    normalize_url,
)


class TestBuildReferences:
    def test_canonicalizes_and_types_linkedin_urls(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/williamhgates?miniProfileUrn=123",
                    "text": "Bill Gates",
                    "heading": "Featured",
                },
                {
                    "href": "https://www.linkedin.com/company/gates-foundation/posts/",
                    "text": "Gates Foundation",
                    "heading": "Experience",
                },
                {
                    "href": "https://www.linkedin.com/pulse/phone-call-saves-lives-bill-gates-yspvc?trackingId=123",
                    "text": "A phone call that saves lives",
                },
            ],
            "main_profile",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/williamhgates/",
                "text": "Bill Gates",
                "context": "featured",
            },
            {
                "kind": "company",
                "url": "/company/gates-foundation/",
                "text": "Gates Foundation",
                "context": "experience",
            },
            {
                "kind": "article",
                "url": "/pulse/phone-call-saves-lives-bill-gates-yspvc/",
                "text": "A phone call that saves lives",
                "context": "top card",
            },
        ]

    def test_preserves_person_slug_named_details(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/details/",
                    "text": "Details Person",
                }
            ],
            "main_profile",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/details/",
                "text": "Details Person",
                "context": "top card",
            }
        ]

    def test_drops_person_details_subpage(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/williamhgates/details/experience/",
                    "text": "Bill Gates",
                }
            ],
            "main_profile",
        )

        assert references == []

    def test_unwraps_redirect_and_drops_junk(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/redir/redirect/?url=https%3A%2F%2Fgatesnot.es%2Ftgn&urlhash=abc",
                    "text": "Gates Notes",
                },
                {
                    "href": "blob:https://www.linkedin.com/123",
                    "text": "Video",
                },
                {
                    "href": "#caret-small",
                    "text": "",
                },
                {
                    "href": "https://www.linkedin.com/help/linkedin/",
                    "text": "Questions?",
                },
            ],
            "posts",
        )

        assert references == [
            {
                "kind": "external",
                "url": "https://gatesnot.es/tgn",
                "text": "Gates Notes",
                "context": "post attachment",
            }
        ]

    def test_drops_non_http_external_schemes(self):
        references = build_references(
            [
                {
                    "href": "data:text/html,<p>hello</p>",
                    "text": "Inline payload",
                },
                {
                    "href": "ftp://example.com/report.csv",
                    "text": "FTP report",
                },
                {
                    "href": "https://example.com/report.csv",
                    "text": "HTTPS report",
                },
            ],
            "posts",
        )

        assert references == [
            {
                "kind": "external",
                "url": "https://example.com/report.csv",
                "text": "HTTPS report",
                "context": "post attachment",
            }
        ]

    def test_dedupes_external_tracking_variants(self):
        references = build_references(
            [
                {
                    "href": "https://example.com/report?utm_source=linkedin",
                    "text": "Report",
                },
                {
                    "href": "https://example.com/report?utm_source=share",
                    "text": "Detailed annual report",
                },
            ],
            "posts",
        )

        assert references == [
            {
                "kind": "external",
                "url": "https://example.com/report",
                "text": "Detailed annual report",
                "context": "post attachment",
            }
        ]

    def test_prefers_cleaner_duplicate_label(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/newsletters/gates-notes-123/",
                    "text": "View my newsletter",
                    "aria_label": "Gates Notes",
                },
                {
                    "href": "https://www.linkedin.com/newsletters/gates-notes-123/",
                    "text": "Gates Notes Gates Notes",
                },
            ],
            "posts",
        )

        assert references == [
            {
                "kind": "newsletter",
                "url": "/newsletters/gates-notes-123/",
                "text": "Gates Notes",
                "context": "post attachment",
            }
        ]

    def test_normalize_url_unwraps_nested_redirects_within_cap(self):
        target = "https://example.com/report"
        nested = "https://www.linkedin.com/redir/redirect/?url=" + quote(
            "https://www.linkedin.com/redir/redirect/?url=" + quote(target, safe=""),
            safe="",
        )

        assert normalize_url(nested) == target

    def test_normalize_url_unwraps_redirect_without_trailing_slash(self):
        # LinkedIn writes this form too: uBlock Origin's linkedin.com rule
        # matches `a[href^="https://www.linkedin.com/redir/redirect?url=http"]`.
        href = (
            "https://www.linkedin.com/redir/redirect"
            "?url=https%3A%2F%2Fgatesnot.es%2Ftgn&urlhash=abc"
        )

        assert normalize_url(href) == "https://gatesnot.es/tgn"

    @pytest.mark.parametrize("path", ["/safety/go/", "/safety/go"])
    def test_normalize_url_unwraps_safety_redirect(self, path):
        # An external posting's Apply link takes this form (job_policy.py).
        href = f"https://www.linkedin.com{path}?url=https%3A%2F%2Fgrnh.se%2Fabc"

        assert normalize_url(href) == "https://grnh.se/abc"

    def test_references_keep_link_behind_safety_redirect(self):
        assert build_references(
            [
                {
                    "href": "https://www.linkedin.com/safety/go/"
                    "?url=https%3A%2F%2Facme.example%2Fcareers",
                    "text": "Acme careers",
                }
            ],
            "about",
        ) == [
            {
                "kind": "external",
                "url": "https://acme.example/careers",
                "text": "Acme careers",
                "context": "top card",
            }
        ]

    def test_normalize_url_drops_redirect_chain_beyond_cap(self):
        target = "https://example.com/report"
        href = target
        for _ in range(7):
            href = "https://www.linkedin.com/redir/redirect/?url=" + quote(
                href, safe=""
            )

        assert normalize_url(href) is None

    @pytest.mark.parametrize(
        "target",
        [
            "https://en.wikipedia.org/wiki/What%3F",
            "https://example.com/notes%23draft",
            "https://example.com/docs/a%2Fb",
            "https://example.com/My%20CV.pdf",
        ],
    )
    def test_normalize_url_keeps_the_escapes_of_a_redirect_target(self, target):
        # The url parameter carries the target encoded once, and reading the
        # query decodes it once. Decoding again turned an escaped "?" or "#"
        # into a delimiter and cut the path short.
        href = (
            "https://www.linkedin.com/redir/redirect/?url="
            + quote(target, safe="")
            + "&urlhash=abc"
        )

        assert normalize_url(href) == target

    def test_prefers_shorter_clean_label_over_merged_visible_text(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/pulse/test-post?trackingId=123",
                    "text": "Gates Notes Gates Notes A phone call that saves lives Bill Gates",
                    "aria_label": "Open article: A phone call that saves lives by Bill Gates • 3 min read",
                }
            ],
            "posts",
        )

        assert references == [
            {
                "kind": "article",
                "url": "/pulse/test-post/",
                "text": "A phone call that saves lives",
                "context": "post attachment",
            }
        ]

    def test_rejects_single_character_labels(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/williamhgates/",
                    "text": "1",
                    "aria_label": "Bill Gates",
                }
            ],
            "main_profile",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/williamhgates/",
                "text": "Bill Gates",
                "context": "top card",
            }
        ]

    def test_keeps_cyrillic_only_names(self):
        """Regression: a non-Latin (Cyrillic) name must survive label
        cleaning — the alphanumeric guard uses a Unicode word check, not
        [A-Za-z0-9], so search results from RU/BY/other locales keep
        their person references instead of being dropped."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/margo-yunanova/",
                    "text": "Маргарита Юнанова",
                }
            ],
            "search_results",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/margo-yunanova/",
                "text": "Маргарита Юнанова",
                "context": "search result",
            }
        ]

    def test_rejects_punctuation_only_labels_across_scripts(self):
        """The Unicode word guard must still reject pure punctuation and
        symbols (no letter or digit in any script)."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/williamhgates/",
                    "text": "—·—",
                    "aria_label": "Bill Gates",
                }
            ],
            "main_profile",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/williamhgates/",
                "text": "Bill Gates",
                "context": "top card",
            }
        ]

    def test_rejects_invisible_hangul_filler_labels(self):
        """Hangul fillers carry the Unicode word property but render as
        nothing, so a label made only of them must not shadow the
        aria-label fallback with invisible text."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/williamhgates/",
                    "text": "\u115f\u1160\u3164\uffa0",
                    "aria_label": "Bill Gates",
                }
            ],
            "main_profile",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/williamhgates/",
                "text": "Bill Gates",
                "context": "top card",
            }
        ]

    def test_preserves_words_starting_with_view(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/company/viewpoint-economics/",
                    "text": "Viewpoint Economics",
                }
            ],
            "about",
        )

        assert references == [
            {
                "kind": "company",
                "url": "/company/viewpoint-economics/",
                "text": "Viewpoint Economics",
                "context": "top card",
            }
        ]

    def test_prefers_company_post_context_for_feed_posts(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/feed/update/urn:li:activity:123/",
                    "text": "Original company post",
                    "in_article": True,
                }
            ],
            "posts",
        )

        assert references == [
            {
                "kind": "feed_post",
                "url": "/feed/update/urn:li:activity:123/",
                "text": "Original company post",
                "context": "company post",
            }
        ]

    def test_drops_social_proof_company_labels(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/company/gates-foundation/",
                    "text": "Falguni & 8 other connections follow this page",
                },
                {
                    "href": "https://www.linkedin.com/company/gates-foundation/",
                    "text": "Gates Foundation",
                },
            ],
            "about",
        )

        assert references == [
            {
                "kind": "company",
                "url": "/company/gates-foundation/",
                "text": "Gates Foundation",
                "context": "top card",
            }
        ]

    def test_drops_nav_and_footer_anchors(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/williamhgates/",
                    "text": "Bill Gates",
                    "in_nav": True,
                },
                {
                    "href": "https://www.linkedin.com/company/gates-foundation/",
                    "text": "Gates Foundation",
                    "in_footer": True,
                },
            ],
            "main_profile",
        )

        assert references == []

    def test_caps_results_per_section(self):
        raw: list[RawReference] = [
            {
                "href": f"https://www.linkedin.com/company/test-{idx}/",
                "text": f"Company {idx}",
            }
            for idx in range(20)
        ]

        references = build_references(raw, "about")

        assert len(references) == 12
        assert references[0]["url"] == "/company/test-0/"
        assert references[-1]["url"] == "/company/test-11/"

    def test_search_results_cap_can_be_disabled(self):
        raw: list[RawReference] = [
            {
                "href": f"https://www.linkedin.com/jobs/view/{idx}/",
                "text": f"Job {idx}",
            }
            for idx in range(20)
        ]

        capped = build_references(raw, "search_results")
        uncapped = build_references(raw, "search_results", apply_cap=False)

        assert len(capped) == 15
        assert capped[-1]["url"] == "/jobs/view/14/"
        assert len(uncapped) == 20
        assert uncapped[-1]["url"] == "/jobs/view/19/"

    def test_caps_jobs_section_more_tightly(self):
        raw: list[RawReference] = [
            {
                "href": f"https://www.linkedin.com/jobs/view/{idx}/",
                "text": f"Job {idx}",
            }
            for idx in range(20)
        ]

        references = build_references(raw, "jobs")

        assert len(references) == 8
        assert references[0]["url"] == "/jobs/view/0/"
        assert references[-1]["url"] == "/jobs/view/7/"

    def test_uses_default_cap_for_unknown_section(self):
        raw: list[RawReference] = [
            {
                "href": f"https://www.linkedin.com/company/test-{idx}/",
                "text": f"Company {idx}",
            }
            for idx in range(20)
        ]

        references = build_references(raw, "unknown_section")

        assert len(references) == 12

    def test_prefers_richer_duplicate_text(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/jobs/view/12345/",
                    "text": "Job",
                },
                {
                    "href": "https://www.linkedin.com/jobs/view/12345/",
                    "text": "Senior Software Engineer",
                },
            ],
            "search_results",
        )

        assert references == [
            {
                "kind": "job",
                "url": "/jobs/view/12345/",
                "text": "Senior Software Engineer",
                "context": "job result",
            }
        ]

    def test_uses_search_result_contexts(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/jobs/view/12345/",
                    "text": "Senior Engineer",
                },
                {
                    "href": "https://www.linkedin.com/in/stickerdaniel/",
                    "text": "Daniel Sticker",
                },
            ],
            "search_results",
        )

        assert references == [
            {
                "kind": "job",
                "url": "/jobs/view/12345/",
                "text": "Senior Engineer",
                "context": "job result",
            },
            {
                "kind": "person",
                "url": "/in/stickerdaniel/",
                "text": "Daniel Sticker",
                "context": "search result",
            },
        ]

    def test_uses_job_posting_context_for_job_pages(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/company/acme/",
                    "text": "Acme",
                }
            ],
            "job_posting",
        )

        assert references == [
            {
                "kind": "company",
                "url": "/company/acme/",
                "text": "Acme",
                "context": "job posting",
            }
        ]

    def test_every_more_jobs_card_on_a_posting_is_kept(self):
        """Each card is one anchor around its whole content, measured live.

        That text is too long to be a label, and a job without a label was
        dropped. The dozen cards also sit below everything else on the page,
        past a cap of 8 references.
        """
        header: list[RawReference] = [
            {"href": "https://www.linkedin.com/company/acme/", "text": "Acme"},
            {"href": "https://www.linkedin.com/jobs/view/100/", "text": "Easy Apply"},
            {"href": "https://www.linkedin.com/in/recruiter/", "text": "Recruiter"},
        ]
        cards: list[RawReference] = [
            {
                "href": (
                    "https://www.linkedin.com/jobs/search-results/?keywords=Data"
                    f"&currentJobId={4458959200 + index}"
                ),
                "text": (
                    "Product Manager Data H/F NEXTON Paris (On-site) 3 school "
                    "alumni work here Promoted · Posted 2 weeks ago 2 weeks ago · "
                    "Easy Apply"
                ),
            }
            for index in range(12)
        ]

        references = build_references(header + cards, "job_posting")

        assert references[3:] == [
            {
                "kind": "job",
                "url": f"/jobs/view/{4458959200 + index}/",
                "context": "job posting",
            }
            for index in range(12)
        ]

    def test_uses_person_detail_section_contexts(self):
        """certifications, skills and projects joined PERSON_SECTIONS after
        this table was written, so their references carried no context while
        every sibling detail section named itself."""
        for section in ("certifications", "skills", "projects"):
            references = build_references(
                [
                    {
                        "href": "https://www.linkedin.com/company/aws/",
                        "text": "Amazon Web Services",
                    }
                ],
                section,
            )

            assert references == [
                {
                    "kind": "company",
                    "url": "/company/aws/",
                    "text": "Amazon Web Services",
                    "context": section,
                }
            ]

    def test_uses_volunteering_context(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/company/codeforportugal/",
                    "text": "Code for Portugal",
                }
            ],
            "volunteering",
        )

        assert references == [
            {
                "kind": "company",
                "url": "/company/codeforportugal/",
                "text": "Code for Portugal",
                "context": "volunteering",
            }
        ]

    def test_uses_employees_context_for_company_people_pages(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/in/stickerdaniel/",
                    "text": "Daniel Sticker",
                }
            ],
            "employees",
        )

        assert references == [
            {
                "kind": "person",
                "url": "/in/stickerdaniel/",
                "text": "Daniel Sticker",
                "context": "employees",
            }
        ]

    def test_names_the_context_for_jobs_saved_jobs_and_feed(self):
        """The structural guard below only proves a context key exists, so it
        survives a wrong label. These are the values themselves."""
        raw: list[RawReference] = [
            {
                "href": "https://www.linkedin.com/jobs/view/123/",
                "text": "Senior Engineer",
            }
        ]

        contexts = {
            section: build_references(raw, section)[0]["context"]
            for section in ("jobs", "saved_jobs", "feed")
        }

        assert contexts == {
            "jobs": "jobs",
            "saved_jobs": "saved jobs",
            "feed": "feed",
        }

    def test_every_read_section_gives_its_references_a_context(self):
        """Nothing tied the context table to the section tables, which is how
        seven sections have now reached main without an entry. A context-less
        reference also scores below every duplicate that has one, so it loses
        cross-page dedupe ties it should win.

        Section names are declared in three separate places, and `saved_jobs`
        is declared in none of them -- it exists only as a literal in the
        extractor -- so it is named here explicitly."""
        raw: list[RawReference] = [
            {
                "href": "https://www.linkedin.com/company/aws/",
                "text": "Amazon Web Services",
            }
        ]

        sections = (
            set(PERSON_SECTIONS)
            | set(COMPANY_SECTIONS)
            | set(_REFERENCE_CAPS)
            | {"saved_jobs"}
        )

        missing = sorted(
            section
            for section in sections
            if "context" not in build_references(raw, section)[0]
        )

        assert missing == []

    def test_does_not_treat_lookalike_domains_as_linkedin(self):
        references = build_references(
            [
                {
                    "href": "https://www.notlinkedin.com/company/fake/about/",
                    "text": "Fake Company",
                }
            ],
            "about",
        )

        assert references == [
            {
                "kind": "external",
                "url": "https://www.notlinkedin.com/company/fake/about/",
                "text": "Fake Company",
                "context": "top card",
            }
        ]

    def test_keeps_company_about_routes(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/company/legalzoom/about/",
                    "text": "LegalZoom",
                }
            ],
            "about",
        )

        assert references == [
            {
                "kind": "company",
                "url": "/company/legalzoom/",
                "text": "LegalZoom",
                "context": "top card",
            }
        ]

    def test_cross_page_dedupe_keeps_better_reference(self):
        references = dedupe_references(
            [
                {
                    "kind": "job",
                    "url": "/jobs/view/123/",
                    "text": "Job",
                },
                {
                    "kind": "job",
                    "url": "/jobs/view/123/",
                    "text": "Senior Software Engineer",
                    "context": "job result",
                },
            ]
        )

        assert references == [
            {
                "kind": "job",
                "url": "/jobs/view/123/",
                "text": "Senior Software Engineer",
                "context": "job result",
            }
        ]

    def test_company_urn_single_id_anchor(self):
        """Anthropic-style: single id in the currentCompany list."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?currentCompany=%5B%2274126343%22%5D"
                    "&origin=COMPANY_PAGE_CANNED_SEARCH",
                    "text": "501-1K employees",
                }
            ],
            "about",
        )

        assert references == [
            {
                "kind": "company_urn",
                "url": "/search/results/people/?currentCompany=%5B%2274126343%22%5D",
                "value": "74126343",
                "context": "top card",
            }
        ]

    def test_company_urn_multi_id_anchor_uses_first_id(self):
        """SAP-style: parent + subsidiaries; the first id is the parent company."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?currentCompany=%5B%221115%22%2C%222573558%22%2C%222818%22%5D"
                    "&origin=COMPANY_PAGE_CANNED_SEARCH",
                    "text": "143,150 associated members",
                }
            ],
            "about",
        )

        assert references == [
            {
                "kind": "company_urn",
                "url": "/search/results/people/?currentCompany=%5B%221115%22%5D",
                "value": "1115",
                "context": "top card",
            }
        ]

    def test_company_urn_suppresses_anchor_text(self):
        """Anchor text like '10K+ employees' is not user-meaningful for a URN
        reference; callers should key off ``value``."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?currentCompany=%5B%221115%22%5D",
                    "text": "10K+ employees",
                }
            ],
            "about",
        )

        assert len(references) == 1
        assert references[0]["kind"] == "company_urn"
        assert references[0]["value"] == "1115"
        assert "text" not in references[0]

    def test_company_urn_accepts_unquoted_json_integers(self):
        """Defensive: LinkedIn currently serialises ids as quoted strings,
        but plain JSON integers are also valid and should still classify."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?currentCompany=%5B1115%5D",
                    "text": "10K+ employees",
                }
            ],
            "about",
        )

        assert len(references) == 1
        assert references[0]["kind"] == "company_urn"
        assert references[0]["value"] == "1115"

    def test_company_urn_lowercase_percent_escapes(self):
        """``parse_qs`` decodes percent-escapes regardless of case, so
        lowercase variants must still classify and extract the same id."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?currentCompany=%5b%221115%22%5d",
                    "text": "10K+ employees",
                }
            ],
            "about",
        )

        assert len(references) == 1
        assert references[0]["kind"] == "company_urn"
        assert references[0]["value"] == "1115"

    def test_plain_people_search_still_dropped(self):
        """A people-search href without ``currentCompany`` is page chrome
        and stays excluded — preserves existing behaviour."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?keywords=engineer",
                    "text": "engineer",
                }
            ],
            "about",
        )

        assert references == []


class TestClassifyLink:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "https://boards.greenhouse.io/acme?utm_source=linkedin&gh_jid=12345&fbclid=f&gclid=g",
                "https://boards.greenhouse.io/acme?gh_jid=12345",
            ),
            (
                "https://careers.example.com/apply?jobId=abc&trk=t&id=99&lipi=l&refId=r&midToken=m",
                "https://careers.example.com/apply?jobId=abc&id=99",
            ),
            (
                "https://jobs.ashbyhq.com/acme?%55TM_Source=linkedin&ashby_jid=a%2Fb&TrKiNfO=t&id=1&id=2&flag=",
                "https://jobs.ashbyhq.com/acme?ashby_jid=a%2Fb&id=1&id=2&flag=",
            ),
            (
                "https://example.com/report?FBCLID=1&UTM_TEST=yes",
                "https://example.com/report",
            ),
            (
                "https://boards.greenhouse.io/acme?gh_jid=12345&access_token=s1&%61uth_token=s2&api_key=s3&X-Amz-Signature=s4",
                "https://boards.greenhouse.io/acme?gh_jid=12345",
            ),
            (
                "https://boards.greenhouse.io/acme?gh_jid=12345&accessToken=a&authToken=b&refreshToken=c&clientSecret=d&api-key=e",
                "https://boards.greenhouse.io/acme?gh_jid=12345",
            ),
        ],
    )
    def test_external_links_preserve_meaningful_query_parameters(self, url, expected):
        assert classify_link(url) == ("external", expected)

    def test_redirected_external_link_keeps_job_id_and_strips_tokens(self):
        redirected = (
            "https://www.linkedin.com/redir/redirect?"
            "url=https%3A%2F%2Fboards.greenhouse.io%2Facme%3Fgh_jid%3D12345"
            "%26access_token%3Dsecret%26%2561uth_token%3Dsecret2"
            "%26accessToken%3Ds3%26refreshToken%3Ds4%26clientSecret%3Ds5%26api-key%3Ds6"
        )
        normalized = normalize_url(redirected)
        assert normalized is not None
        assert classify_link(normalized) == (
            "external",
            "https://boards.greenhouse.io/acme?gh_jid=12345",
        )

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://www.linkedin.com:443/in/alice/?trk=1", ("person", "/in/alice/")),
            ("https://www.linkedin.com./in/alice/?trk=1", ("person", "/in/alice/")),
            (
                "http://www.linkedin.com:80/company/acme/?q=1",
                ("company", "/company/acme/"),
            ),
            ("https://www.linkedin.com:444/in/alice/?secret=1", None),
            ("http://www.linkedin.com:443/in/alice/?secret=1", None),
        ],
    )
    def test_linkedin_host_variants_do_not_leak_as_external(self, url, expected):
        assert classify_link(url) == expected

    def test_a_slugged_job_url_keeps_its_id(self):
        """LinkedIn serves a job under a bare id and under a slugged path.

        Both 301 to the same page, so the slugged form is just as real, and
        anchoring the id to the front of the segment dropped it: the link
        vanished from ``references`` entirely.
        """
        assert classify_link(
            "https://www.linkedin.com/jobs/view/senior-ai-engineer-at-acme-1967281839/"
        ) == ("job", "/jobs/view/1967281839/")

    def test_a_title_opening_with_a_number_is_not_the_job_id(self):
        """The quiet half of the same bug, and the worse one.

        A title starting with a year matched the front anchor, so the link
        was kept and pointed at a different job. A dropped reference is
        visibly missing; this one looks like a result.
        """
        assert classify_link(
            "https://www.linkedin.com/jobs/view/2026-software-engineer-at-acme-4252026496/"
        ) == ("job", "/jobs/view/4252026496/")

    def test_unicode_digits_are_not_a_job_id(self):
        """Python's ``\\d`` matches more than JavaScript's does.

        Arabic-Indic digits pass ``\\d`` here and fail it in the two
        JavaScript copies of this pattern, and ``normalize_job_id`` accepts
        only ``[0-9]``. Classifying such a link produces a reference whose
        very next use raises, so the digits are ASCII on purpose.
        """
        assert (
            classify_link(
                "https://www.linkedin.com/jobs/view/\u0645\u0647\u0646\u062f\u0633-"
                "\u0664\u0662\u0665\u0662\u0660\u0662\u0666\u0664\u0669\u0666/"
            )
            is None
        )

    def test_a_bare_job_url_is_unchanged(self):
        assert classify_link("https://www.linkedin.com/jobs/view/1967281839/") == (
            "job",
            "/jobs/view/1967281839/",
        )

    def test_a_search_link_selecting_a_job_is_that_job(self):
        """The "More jobs" cards on a posting link here, never to the job.

        Measured href shape, trimmed of its tracking parameters.
        """
        assert classify_link(
            "https://www.linkedin.com/jobs/search-results/"
            "?keywords=Product+Owner&origin=JobSearchOrigin_JOB_DETAILS_SIMILAR_JOBS_CARD"
            "&currentJobId=4458959237&originToLandingJobPostings=4458959237"
        ) == ("job", "/jobs/view/4458959237/")
        assert classify_link(
            "https://www.linkedin.com/jobs/search/?currentJobId=4458959237"
        ) == ("job", "/jobs/view/4458959237/")

    @pytest.mark.parametrize("collection", ["recommended", "similar-jobs"])
    def test_a_collection_link_selecting_a_job_is_that_job(self, collection: str):
        """A job card on the jobs home opens inside its collection."""
        assert classify_link(
            f"https://www.linkedin.com/jobs/collections/{collection}/"
            "?currentJobId=4458959237&originToLandingJobPostings=4458959237"
        ) == ("job", "/jobs/view/4458959237/")

    @pytest.mark.parametrize(
        "href",
        [
            "https://www.linkedin.com/jobs/collections/recommended/",
            "https://www.linkedin.com/jobs/collections/?currentJobId=4458959237",
            "https://www.linkedin.com/jobs/collections/a/b/?currentJobId=4458959237",
        ],
    )
    def test_a_collection_link_without_one_job_is_not_a_job(self, href: str):
        assert classify_link(href) is None

    def test_a_search_link_without_a_selected_job_is_not_a_job(self):
        """The module's "See more jobs like this" link is a search, not a job."""
        assert (
            classify_link(
                "https://www.linkedin.com/jobs/search-results/"
                "?keywords=Product+Owner&origin=JobSearchOrigin_JOB_DETAILS_SIMILAR_JOBS_SEE_MORE"
            )
            is None
        )
        assert (
            classify_link(
                "https://www.linkedin.com/jobs/search-results/"
                "?currentJobId=%D9%A4%D9%A2%D9%A5"
            )
            is None
        )

    def test_messaging_thread_url(self):
        result = classify_link(
            "https://www.linkedin.com/messaging/thread/2-NjAwMDAyMDEtZWVh/"
        )
        assert result == (
            "conversation",
            "/messaging/thread/2-NjAwMDAyMDEtZWVh/",
        )

    def test_messaging_thread_url_with_query(self):
        result = classify_link(
            "https://www.linkedin.com/messaging/thread/2-abc123/?focusedMsgUrn=xyz"
        )
        assert result == ("conversation", "/messaging/thread/2-abc123/")

    @pytest.mark.parametrize("section", ["inbox", "search_results"])
    @pytest.mark.parametrize(
        "path",
        [
            "/messaging/thread/new/",
            "/messaging/thread/new",
            "/messaging/thread/new/?recipient=ACoAAB",
            "/messaging/thread/%6Eew/#draft",
        ],
    )
    def test_compose_link_is_not_a_conversation(self, section, path):
        references = build_references(
            [
                {"href": f"https://www.linkedin.com{path}", "text": "New message"},
                {
                    "href": "https://www.linkedin.com/messaging/thread/new-existing/",
                    "text": "Ada",
                },
            ],
            section,
        )

        assert [ref["url"] for ref in references] == ["/messaging/thread/new-existing/"]

    def test_inbox_references_include_threads(self):
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/messaging/thread/2-abc123/",
                    "text": "Tony Chan",
                },
                {
                    "href": "https://www.linkedin.com/messaging/thread/2-def456/",
                    "text": "Paul Jasper",
                },
            ],
            "inbox",
        )
        assert len(references) == 2
        assert references[0]["kind"] == "conversation"
        assert references[0]["url"] == "/messaging/thread/2-abc123/"
        assert references[0]["text"] == "Tony Chan"
        assert references[0]["context"] == "inbox"
        assert references[1]["kind"] == "conversation"
        assert references[1]["url"] == "/messaging/thread/2-def456/"
        assert references[1]["text"] == "Paul Jasper"

    def test_inbox_conversation_without_text_still_captured(self):
        """Conversation references are kept even without a usable text label."""
        references = build_references(
            [
                {
                    "href": "https://www.linkedin.com/messaging/thread/2-xyz/",
                    "text": "",
                },
            ],
            "inbox",
        )
        assert len(references) == 1
        assert references[0]["kind"] == "conversation"
        assert references[0]["url"] == "/messaging/thread/2-xyz/"
