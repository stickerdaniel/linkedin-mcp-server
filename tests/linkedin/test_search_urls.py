"""Tests for the URL grammar of LinkedIn's four search surfaces.

Browser-free by construction: every assertion here is against a string the
builders return, so nothing in this file needs a page, a mock or an event
loop. The expected codes are written out rather than read back from the maps
under test, because a test that derives its expectation from the table it
checks agrees with any table.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from linkedin_mcp_server.linkedin.contracts import FilterValidationError
from linkedin_mcp_server.linkedin.search_urls import (
    CONTENT_DATE_POSTED_MAP,
    CONTENT_TYPE_MAP,
    EXPERIENCE_LEVEL_MAP,
    JOB_DATE_POSTED_MAP,
    JOB_TYPE_MAP,
    NETWORK_TOKENS,
    SORT_BY_MAP,
    WORK_TYPE_MAP,
    build_company_search_url,
    build_content_search_url,
    build_job_search_url,
    build_people_search_url,
)

JOBS = "https://www.linkedin.com/jobs/search/?"
PEOPLE = "https://www.linkedin.com/search/results/people/?"
COMPANIES = "https://www.linkedin.com/search/results/companies/?"
CONTENT = "https://www.linkedin.com/search/results/content/?"

# One keyword per encoding hazard: the plus sign LinkedIn would otherwise read
# as a space, non-ASCII that has to survive as UTF-8 percent-escapes, and a
# script with no ASCII in it at all.
ENCODED_KEYWORDS = [
    ("C++", "C%2B%2B"),
    ("Müller", "M%C3%BCller"),
    ("软件工程师", "%E8%BD%AF%E4%BB%B6%E5%B7%A5%E7%A8%8B%E5%B8%88"),
    ("a&b=c", "a%26b%3Dc"),
    ("python developer", "python+developer"),
]


class TestFilterTables:
    """The vocabulary itself, written out once so a silent edit is visible."""

    def test_job_date_posted_codes_are_linkedin_second_windows(self):
        assert JOB_DATE_POSTED_MAP == {
            "past_hour": "r3600",
            "past_24_hours": "r86400",
            "past_week": "r604800",
            "past_month": "r2592000",
        }

    def test_experience_levels_are_linkedin_ordinals(self):
        assert EXPERIENCE_LEVEL_MAP == {
            "internship": "1",
            "entry": "2",
            "associate": "3",
            "mid_senior": "4",
            "director": "5",
            "executive": "6",
        }

    def test_job_types_are_linkedin_initials(self):
        assert JOB_TYPE_MAP == {
            "full_time": "F",
            "part_time": "P",
            "contract": "C",
            "temporary": "T",
            "volunteer": "V",
            "internship": "I",
            "other": "O",
        }

    def test_work_types_are_linkedin_ordinals(self):
        assert WORK_TYPE_MAP == {"on_site": "1", "remote": "2", "hybrid": "3"}

    def test_sort_by_codes(self):
        assert SORT_BY_MAP == {"date": "DD", "relevance": "R"}

    def test_network_tokens_are_the_three_degrees(self):
        assert NETWORK_TOKENS == ("F", "S", "O")

    def test_content_date_posted_accepts_both_spellings(self):
        assert CONTENT_DATE_POSTED_MAP == {
            "past-24h": "past-24h",
            "past_24_hours": "past-24h",
            "past-week": "past-week",
            "past_week": "past-week",
            "past-month": "past-month",
            "past_month": "past-month",
        }

    def test_past_hour_is_the_one_job_window_content_search_has_not(self):
        # Documented asymmetry rather than an oversight: LinkedIn's Posts tab
        # offers Past 24 hours / week / month and nothing shorter. Reading it
        # off both tables keeps the two from drifting into an hour token that
        # LinkedIn would ignore while echoing it back.
        assert set(JOB_DATE_POSTED_MAP) - set(CONTENT_DATE_POSTED_MAP) == {"past_hour"}
        assert "past_hour" in JOB_DATE_POSTED_MAP

    def test_content_search_refuses_the_job_only_hour_window(self):
        with pytest.raises(FilterValidationError, match="Invalid date_posted"):
            build_content_search_url("python", date_posted="past_hour")

    def test_every_content_token_is_one_linkedin_recognizes(self):
        assert set(CONTENT_DATE_POSTED_MAP.values()) == {
            "past-24h",
            "past-week",
            "past-month",
        }


class TestBuildContentSearchUrlContentType:
    def test_every_content_type_maps_to_the_token_linkedin_writes(self):
        # Read off the live "Content type" menu: the Images option writes
        # "photos" and Job posts writes "jobs", so the labels are not the
        # tokens and each pairing is a measurement.
        assert CONTENT_TYPE_MAP == {
            "videos": "videos",
            "images": "photos",
            "job_posts": "jobs",
            "live_videos": "liveVideos",
            "documents": "documents",
        }

    def test_content_type_follows_date_posted(self):
        assert build_content_search_url(
            "robotics", date_posted="past-week", content_type="documents"
        ) == (
            f"{CONTENT}keywords=robotics&origin=FACETED_SEARCH"
            "&datePosted=%5B%22past-week%22%5D&contentType=%5B%22documents%22%5D"
        )

    @pytest.mark.parametrize(("content_type", "token"), list(CONTENT_TYPE_MAP.items()))
    def test_content_type_alone(self, content_type: str, token: str):
        assert build_content_search_url("robotics", content_type=content_type) == (
            f"{CONTENT}keywords=robotics&origin=FACETED_SEARCH"
            f"&contentType=%5B%22{token}%22%5D"
        )

    def test_padded_content_type_is_trimmed_before_lookup(self):
        assert build_content_search_url("robotics", content_type=" documents ") == (
            f"{CONTENT}keywords=robotics&origin=FACETED_SEARCH"
            "&contentType=%5B%22documents%22%5D"
        )

    @pytest.mark.parametrize("content_type", [None, "", "   "])
    def test_absent_content_type_omits_the_facet(self, content_type):
        assert "contentType" not in build_content_search_url(
            "robotics", content_type=content_type
        )

    @pytest.mark.parametrize(
        "content_type", ["articles", "photos", "jobs", "Documents", "pdf"]
    )
    def test_unknown_content_type_is_refused_rather_than_passed_through(
        self, content_type: str
    ):
        # LinkedIn has no Articles option, and the raw tokens are not accepted
        # as input either: one public spelling per option keeps the schema
        # honest about what the menu offers.
        with pytest.raises(FilterValidationError) as error:
            build_content_search_url("robotics", content_type=content_type)

        assert repr(content_type) in str(error.value)
        assert "documents" in str(error.value)


class TestBuildContentSearchUrlSort:
    @pytest.mark.parametrize(
        ("sort_by", "token"),
        [
            ("date", "date_posted"),
            ("relevance", "relevance"),
            (" date ", "date_posted"),
        ],
    )
    def test_sort_uses_the_content_json_facet_not_the_jobs_sort_code(
        self, sort_by, token
    ):
        query = parse_qs(
            urlparse(build_content_search_url("SRE", sort_by=sort_by)).query
        )
        assert query == {
            "keywords": ["SRE"],
            "origin": ["FACETED_SEARCH"],
            "sortBy": [f'["{token}"]'],
        }

    @pytest.mark.parametrize("sort_by", [None, "", " \t\n"])
    def test_absent_sort_preserves_the_legacy_url_byte_for_byte(self, sort_by):
        assert build_content_search_url(
            "C++", "past-week", "documents", sort_by=sort_by
        ) == (
            f"{CONTENT}keywords=C%2B%2B&origin=FACETED_SEARCH"
            "&datePosted=%5B%22past-week%22%5D&contentType=%5B%22documents%22%5D"
        )

    def test_sort_combines_with_escaped_keywords_and_existing_positional_filters(self):
        query = parse_qs(
            urlparse(
                build_content_search_url(
                    "C++ & SRE=freelance à Paris", "past_week", "images", "date"
                )
            ).query
        )
        assert query == {
            "keywords": ["C++ & SRE=freelance à Paris"],
            "origin": ["FACETED_SEARCH"],
            "datePosted": ['["past-week"]'],
            "contentType": ['["photos"]'],
            "sortBy": ['["date_posted"]'],
        }

    @pytest.mark.parametrize(
        "sort_by",
        [
            "latest",
            "date_posted",
            "DD",
            "R",
            "DATE",
            " date posted ",
            '["date_posted"]',
        ],
    )
    def test_unknown_nonblank_sort_is_refused(self, sort_by):
        with pytest.raises(FilterValidationError, match="Invalid sort_by"):
            build_content_search_url("SRE", sort_by=sort_by)


class TestBuildJobSearchUrl:
    def test_keywords_only(self):
        assert build_job_search_url("python developer") == (
            f"{JOBS}keywords=python+developer"
        )

    def test_every_parameter_keeps_its_recorded_position(self):
        # Whole-URL equality locks the concatenation order. Substring
        # assertions pass under any permutation.
        assert build_job_search_url(
            "python",
            location="Berlin",
            date_posted="past_week",
            job_type="full_time",
            experience_level="entry,mid_senior",
            work_type="remote",
            easy_apply=True,
            sort_by="date",
        ) == (
            f"{JOBS}keywords=python&location=Berlin&f_TPR=r604800&f_JT=F"
            "&f_E=2,4&f_WT=2&f_AL=true&sortBy=DD"
        )

    @pytest.mark.parametrize("keywords,encoded", ENCODED_KEYWORDS)
    def test_keywords_are_percent_encoded(self, keywords: str, encoded: str):
        assert build_job_search_url(keywords) == f"{JOBS}keywords={encoded}"

    def test_empty_keywords_still_produce_the_parameter(self):
        assert build_job_search_url("") == f"{JOBS}keywords="

    def test_location_is_percent_encoded(self):
        assert build_job_search_url("python", location="New York") == (
            f"{JOBS}keywords=python&location=New+York"
        )

    @pytest.mark.parametrize(
        "date_posted,code",
        [
            ("past_hour", "r3600"),
            ("past_24_hours", "r86400"),
            ("past_week", "r604800"),
            ("past_month", "r2592000"),
        ],
    )
    def test_date_posted_aliases(self, date_posted: str, code: str):
        assert build_job_search_url("python", date_posted=date_posted) == (
            f"{JOBS}keywords=python&f_TPR={code}"
        )

    def test_date_posted_alias_coverage_is_exhaustive(self):
        assert set(JOB_DATE_POSTED_MAP) == {
            "past_hour",
            "past_24_hours",
            "past_week",
            "past_month",
        }

    def test_unknown_date_posted_passes_through(self):
        assert build_job_search_url("python", date_posted="r7200") == (
            f"{JOBS}keywords=python&f_TPR=r7200"
        )

    def test_padded_date_posted_looks_up_trimmed_but_falls_back_untrimmed(self):
        # The lookup strips, the fallback does not. A padded known alias is
        # therefore mapped, while a padded unknown value reaches LinkedIn with
        # its spaces encoded — which is what makes such a filter visible in the
        # url rather than silently ignored.
        assert build_job_search_url("python", date_posted="  past_week ") == (
            f"{JOBS}keywords=python&f_TPR=r604800"
        )
        assert build_job_search_url("python", date_posted=" r7200 ") == (
            f"{JOBS}keywords=python&f_TPR=+r7200+"
        )

    @pytest.mark.parametrize(
        "level,code",
        [
            ("internship", "1"),
            ("entry", "2"),
            ("associate", "3"),
            ("mid_senior", "4"),
            ("director", "5"),
            ("executive", "6"),
        ],
    )
    def test_experience_level_aliases(self, level: str, code: str):
        assert build_job_search_url("python", experience_level=level) == (
            f"{JOBS}keywords=python&f_E={code}"
        )

    @pytest.mark.parametrize(
        "job_type,code",
        [
            ("full_time", "F"),
            ("part_time", "P"),
            ("contract", "C"),
            ("temporary", "T"),
            ("volunteer", "V"),
            ("internship", "I"),
            ("other", "O"),
        ],
    )
    def test_job_type_aliases(self, job_type: str, code: str):
        assert build_job_search_url("python", job_type=job_type) == (
            f"{JOBS}keywords=python&f_JT={code}"
        )

    @pytest.mark.parametrize(
        "work_type,code", [("on_site", "1"), ("remote", "2"), ("hybrid", "3")]
    )
    def test_work_type_aliases(self, work_type: str, code: str):
        assert build_job_search_url("python", work_type=work_type) == (
            f"{JOBS}keywords=python&f_WT={code}"
        )

    @pytest.mark.parametrize("sort_by,code", [("date", "DD"), ("relevance", "R")])
    def test_sort_by_aliases(self, sort_by: str, code: str):
        assert build_job_search_url("python", sort_by=sort_by) == (
            f"{JOBS}keywords=python&sortBy={code}"
        )

    def test_csv_values_are_normalized_element_by_element(self):
        assert build_job_search_url(
            "python",
            job_type="full_time,contract",
            experience_level="entry,director",
            work_type="on_site,hybrid",
        ) == (f"{JOBS}keywords=python&f_JT=F,C&f_E=2,5&f_WT=1,3")

    def test_job_type_encodes_a_literal_plus_once(self):
        url = build_job_search_url("python", job_type="C++")

        assert url == f"{JOBS}keywords=python&f_JT=C%2B%2B"
        assert parse_qs(urlparse(url).query)["f_JT"] == ["C++"]

    def test_experience_level_encodes_a_literal_plus_once(self):
        url = build_job_search_url("python", experience_level="C++")

        assert url == f"{JOBS}keywords=python&f_E=C%2B%2B"
        assert parse_qs(urlparse(url).query)["f_E"] == ["C++"]

    def test_work_type_encodes_a_literal_plus_once(self):
        url = build_job_search_url("python", work_type="C++")

        assert url == f"{JOBS}keywords=python&f_WT=C%2B%2B"
        assert parse_qs(urlparse(url).query)["f_WT"] == ["C++"]

    def test_a_facet_token_cannot_inject_an_easy_apply_parameter(self):
        url = build_job_search_url("python", job_type="x&f_AL=true", easy_apply=True)

        assert url == f"{JOBS}keywords=python&f_JT=x%26f_AL%3Dtrue&f_AL=true"
        assert parse_qs(urlparse(url).query) == {
            "keywords": ["python"],
            "f_JT": ["x&f_AL=true"],
            "f_AL": ["true"],
        }

    def test_mixed_work_types_keep_token_order_and_literal_commas(self):
        url = build_job_search_url("python", work_type="remote,C++")

        assert url == f"{JOBS}keywords=python&f_WT=2,C%2B%2B"
        assert parse_qs(urlparse(url).query)["f_WT"] == ["2,C++"]

    @pytest.mark.parametrize(
        "value,encoded",
        [
            ("%", "%25"),
            ("%2C", "%252C"),
            ("C%2B%2B", "C%252B%252B"),
            ("x y/?#&=;", "x+y%2F%3F%23%26%3D%3B"),
            ("軟體", "%E8%BB%9F%E9%AB%94"),
            ("AZaz09-._~", "AZaz09-._~"),
        ],
    )
    def test_unknown_facet_tokens_are_encoded_as_raw_text_once(
        self, value: str, encoded: str
    ):
        url = build_job_search_url("python", experience_level=value)

        assert url == f"{JOBS}keywords=python&f_E={encoded}"
        assert parse_qs(urlparse(url).query)["f_E"] == [value]

    def test_csv_stability_keeps_unknown_case_order_and_empty_components(self):
        assert build_job_search_url(
            "python", job_type=" full_time,,MiXeD,contract, "
        ) == (f"{JOBS}keywords=python&f_JT=F,,MiXeD,C,")

    def test_csv_elements_are_trimmed_before_lookup(self):
        assert build_job_search_url(
            "python", experience_level=" entry , director "
        ) == (f"{JOBS}keywords=python&f_E=2,5")

    def test_unknown_csv_elements_pass_through_beside_known_ones(self):
        # LinkedIn's own codes are accepted verbatim, so a caller who already
        # knows one is not forced through this server's spelling.
        assert build_job_search_url("python", job_type="F,other,X") == (
            f"{JOBS}keywords=python&f_JT=F,O,X"
        )

    def test_unknown_sort_by_passes_through(self):
        assert build_job_search_url("python", sort_by="XX") == (
            f"{JOBS}keywords=python&sortBy=XX"
        )

    def test_easy_apply_true_adds_the_flag(self):
        # f_AL, never f_EA: f_EA is LinkedIn's "Under 10 applicants" filter,
        # and a search sent with it is kept, so nothing downstream would notice.
        assert build_job_search_url("python", easy_apply=True) == (
            f"{JOBS}keywords=python&f_AL=true"
        )

    def test_easy_apply_false_omits_the_flag(self):
        assert build_job_search_url("python", easy_apply=False) == (
            f"{JOBS}keywords=python"
        )

    def test_empty_filter_values_are_omitted_entirely(self):
        assert build_job_search_url(
            "python",
            location="",
            date_posted="",
            job_type="",
            experience_level="",
            work_type="",
            sort_by="",
        ) == (f"{JOBS}keywords=python")

    def test_whitespace_filter_values_are_sent_rather_than_dropped(self):
        # Only emptiness is a "no filter" signal here. Whitespace survives to
        # the url, where LinkedIn ignores it: visible in the request rather
        # than quietly discarded on the way out.
        assert build_job_search_url("python", location="  ") == (
            f"{JOBS}keywords=python&location=++"
        )


PROFILE_ID = "ACoAADdZSNYBiaacxEw6je-wVIKjGkKp-it0gD8"


class TestBuildPeopleSearchUrl:
    def test_keywords_only(self):
        assert build_people_search_url("recruiter") == f"{PEOPLE}keywords=recruiter"

    def test_every_parameter_keeps_its_recorded_position(self):
        assert build_people_search_url(
            "engineer",
            location="103644278",
            network=["F"],
            current_company="1115",
        ) == (
            f"{PEOPLE}keywords=engineer&geoUrn=%5B%22103644278%22%5D"
            "&network=%5B%22F%22%5D&currentCompany=%5B%221115%22%5D"
        )

    def test_multiple_geo_and_company_ids_share_their_facets(self):
        assert build_people_search_url(
            "engineer",
            location=["103644278", "101174742"],
            current_company=["1115", "1441"],
            past_company=["1337", "1598"],
            page=3,
        ) == (
            f"{PEOPLE}keywords=engineer&geoUrn=%5B%22103644278%22%2C%22101174742%22%5D"
            "&currentCompany=%5B%221115%22%2C%221441%22%5D"
            "&pastCompany=%5B%221337%22%2C%221598%22%5D&page=3"
        )

    def test_single_past_company_becomes_a_json_facet(self):
        assert build_people_search_url("engineer", past_company="1115") == (
            f"{PEOPLE}keywords=engineer&pastCompany=%5B%221115%22%5D"
        )

    @pytest.mark.parametrize("field", ["location", "current_company", "past_company"])
    @pytest.mark.parametrize("invalid", ["SAP", "", "1115 ", "١١١٥"])
    def test_every_numeric_facet_element_must_be_an_id(self, field, invalid):
        with pytest.raises(FilterValidationError, match=field) as error:
            if field == "location":
                build_people_search_url("engineer", location=["1234", invalid])
            elif field == "current_company":
                build_people_search_url("engineer", current_company=["1234", invalid])
            else:
                build_people_search_url("engineer", past_company=["1234", invalid])

        assert repr(invalid) in str(error.value)

    def test_empty_numeric_facet_lists_are_omitted(self):
        assert (
            build_people_search_url(
                "engineer", location=[], current_company=[], past_company=[]
            )
            == f"{PEOPLE}keywords=engineer"
        )

    @pytest.mark.parametrize("keywords,encoded", ENCODED_KEYWORDS)
    def test_keywords_are_percent_encoded(self, keywords: str, encoded: str):
        assert build_people_search_url(keywords) == f"{PEOPLE}keywords={encoded}"

    def test_empty_keywords_still_produce_the_parameter(self):
        assert build_people_search_url("") == f"{PEOPLE}keywords="

    @pytest.mark.parametrize(
        "token,encoded",
        [("F", "%5B%22F%22%5D"), ("S", "%5B%22S%22%5D"), ("O", "%5B%22O%22%5D")],
    )
    def test_every_network_token_is_accepted(self, token: str, encoded: str):
        assert build_people_search_url("engineer", network=[token]) == (
            f"{PEOPLE}keywords=engineer&network={encoded}"
        )

    def test_multiple_network_tokens_share_one_json_facet(self):
        assert build_people_search_url("engineer", network=["F", "S"]) == (
            f"{PEOPLE}keywords=engineer&network=%5B%22F%22%2C%22S%22%5D"
        )

    def test_network_token_order_is_the_caller_order(self):
        assert build_people_search_url("engineer", network=["S", "F"]) == (
            f"{PEOPLE}keywords=engineer&network=%5B%22S%22%2C%22F%22%5D"
        )

    @pytest.mark.parametrize("token", ["X", "f", "1st", "", " F"])
    def test_invalid_network_token_is_refused(self, token: str):
        with pytest.raises(FilterValidationError) as error:
            build_people_search_url("engineer", network=[token])

        assert repr(token) in str(error.value)
        assert "['F', 'S', 'O']" in str(error.value)

    def test_every_invalid_token_is_named_at_once(self):
        with pytest.raises(FilterValidationError) as error:
            build_people_search_url("engineer", network=["F", "X", "Y"])

        assert str(error.value) == (
            "Invalid network token(s) ['X', 'Y']; expected any of ['F', 'S', 'O']"
        )

    def test_empty_network_list_is_validated_and_then_omitted(self):
        assert build_people_search_url("engineer", network=[]) == (
            f"{PEOPLE}keywords=engineer"
        )

    def test_absent_network_is_omitted(self):
        assert build_people_search_url("engineer", network=None) == (
            f"{PEOPLE}keywords=engineer"
        )

    def test_numeric_current_company_becomes_a_json_facet(self):
        assert build_people_search_url("engineer", current_company="1115") == (
            f"{PEOPLE}keywords=engineer&currentCompany=%5B%221115%22%5D"
        )

    @pytest.mark.parametrize(
        "value",
        [
            "SAP",
            "1115 ",
            " 1115",
            "11 15",
            "+1115",
            "-1115",
            "1115.0",
            "urn:li:fsd_company:1115",
            # ASCII decimal only: str.isdigit() accepts Arabic-Indic digits,
            # and LinkedIn's URN ids are never written in them.
            "١١١٥",
        ],
    )
    def test_non_numeric_current_company_is_refused(self, value: str):
        with pytest.raises(FilterValidationError) as error:
            build_people_search_url("engineer", current_company=value)

        assert repr(value) in str(error.value)
        assert "numeric LinkedIn company URN id" in str(error.value)

    def test_empty_current_company_is_omitted_rather_than_refused(self):
        assert build_people_search_url("engineer", current_company="") == (
            f"{PEOPLE}keywords=engineer"
        )

    def test_numeric_location_becomes_a_geo_urn_facet(self):
        assert build_people_search_url("engineer", location="103644278") == (
            f"{PEOPLE}keywords=engineer&geoUrn=%5B%22103644278%22%5D"
        )

    @pytest.mark.parametrize(
        "value",
        [
            "Seattle",
            "São Paulo",
            "Remote",
            "103644278 ",
            " 103644278",
            "103 644278",
            "+103644278",
            "-103644278",
            "103644278.0",
            "urn:li:fsd_geo:103644278",
            # ASCII decimal only, for the same reason currentCompany is:
            # str.isdigit() accepts Arabic-Indic digits and LinkedIn's URN
            # ids are never written in them.
            "١٠٣٦٤٤٢٧٨",
        ],
    )
    def test_non_numeric_location_is_refused(self, value: str):
        with pytest.raises(FilterValidationError) as error:
            build_people_search_url("engineer", location=value)

        assert repr(value) in str(error.value)
        assert "numeric LinkedIn geo URN id" in str(error.value)

    def test_empty_location_is_omitted_rather_than_refused(self):
        assert build_people_search_url("engineer", location="") == (
            f"{PEOPLE}keywords=engineer"
        )

    def test_absent_location_is_omitted(self):
        assert build_people_search_url("engineer", location=None) == (
            f"{PEOPLE}keywords=engineer"
        )

    def test_location_is_refused_before_a_company_urn_is_looked_at(self):
        # Same ordering contract the network check already has: the first
        # wrong filter is the one named back to the caller.
        with pytest.raises(FilterValidationError, match="numeric LinkedIn geo URN"):
            build_people_search_url(
                "engineer", location="Berlin", current_company="SAP"
            )

    def test_profile_id_connection_of_becomes_a_json_facet(self):
        assert build_people_search_url("", network=["F"], connection_of=PROFILE_ID) == (
            f"{PEOPLE}keywords=&network=%5B%22F%22%5D"
            f"&connectionOf=%5B%22{PROFILE_ID}%22%5D"
        )

    def test_full_profile_urn_is_reduced_to_the_id(self):
        assert build_people_search_url(
            "", connection_of=f"urn:li:fsd_profile:{PROFILE_ID}"
        ) == (f"{PEOPLE}keywords=&connectionOf=%5B%22{PROFILE_ID}%22%5D")

    @pytest.mark.parametrize(
        "value",
        [
            # A vanity name: LinkedIn drops it and returns unfiltered results.
            "williamhgates",
            "/in/williamhgates/",
            f"https://www.linkedin.com/in/{PROFILE_ID}/",
            f" {PROFILE_ID}",
            "urn:li:fsd_profile:",
            "urn:li:company:1115",
        ],
    )
    def test_non_profile_id_connection_of_is_refused(self, value: str):
        with pytest.raises(FilterValidationError) as error:
            build_people_search_url("", connection_of=value)

        assert repr(value) in str(error.value)
        assert "LinkedIn profile id" in str(error.value)

    def test_empty_connection_of_is_omitted_rather_than_refused(self):
        assert build_people_search_url("engineer", connection_of="") == (
            f"{PEOPLE}keywords=engineer"
        )

    def test_network_is_refused_before_a_company_urn_is_looked_at(self):
        # Order matters for the message a caller reads back: both filters are
        # wrong here and the network token is the one reported.
        with pytest.raises(FilterValidationError, match="Invalid network token"):
            build_people_search_url("engineer", network=["X"], current_company="SAP")


class TestBuildCompanySearchUrl:
    def test_keywords_only(self):
        assert build_company_search_url("engine") == f"{COMPANIES}keywords=engine"

    @pytest.mark.parametrize("keywords,encoded", ENCODED_KEYWORDS)
    def test_keywords_are_percent_encoded(self, keywords: str, encoded: str):
        assert build_company_search_url(keywords) == f"{COMPANIES}keywords={encoded}"

    def test_empty_keywords_still_produce_the_parameter(self):
        assert build_company_search_url("") == f"{COMPANIES}keywords="

    def test_whitespace_keywords_reach_linkedin_encoded(self):
        assert build_company_search_url("   ") == f"{COMPANIES}keywords=+++"

    @pytest.mark.parametrize(
        "alias,code",
        [
            ("self_employed", "A"),
            ("1", "A"),
            ("1-10", "B"),
            ("11-50", "C"),
            ("51-200", "D"),
            ("201-500", "E"),
            ("501-1000", "F"),
            ("1001-5000", "G"),
            ("5001-10000", "H"),
            ("10001+", "I"),
        ],
    )
    def test_company_size_aliases(self, alias, code):
        assert build_company_search_url("engine", company_size=[f" {alias} "]) == (
            f"{COMPANIES}keywords=engine&companySize=%5B%22{code}%22%5D"
        )

    def test_size_codes_and_aliases_deduplicate_in_input_order(self):
        assert build_company_search_url(
            "engine", company_size=[" i ", "B", "1-10", "I", "self_employed"], page=2
        ) == (
            f"{COMPANIES}keywords=engine&companySize=%5B%22I%22%2C%22B%22%2C%22A%22%5D"
            "&page=2"
        )

    @pytest.mark.parametrize("invalid", ["J", "medium", "", "ı"])
    def test_unknown_company_size_is_refused(self, invalid):
        with pytest.raises(FilterValidationError, match="company_size") as error:
            build_company_search_url("engine", company_size=["B", invalid])

        assert repr(invalid) in str(error.value)

    def test_empty_company_size_list_is_omitted(self):
        assert build_company_search_url("engine", company_size=[]) == (
            f"{COMPANIES}keywords=engine"
        )


@pytest.mark.parametrize("builder", [build_people_search_url, build_company_search_url])
class TestSearchPages:
    def test_page_one_is_omitted(self, builder):
        assert builder("engineer", page=1) == builder("engineer")

    @pytest.mark.parametrize("page", [0, -1])
    def test_page_below_one_is_refused(self, builder, page):
        with pytest.raises(FilterValidationError, match="page must be at least 1"):
            builder("engineer", page=page)

    def test_page_above_one_hundred_is_refused(self, builder):
        with pytest.raises(FilterValidationError, match="page must be at most 100"):
            builder("engineer", page=101)


class TestBuildContentSearchUrl:
    def test_keywords_carry_the_faceted_search_origin(self):
        assert build_content_search_url("Buscamos Unity") == (
            f"{CONTENT}keywords=Buscamos+Unity&origin=FACETED_SEARCH"
        )

    def test_every_parameter_keeps_its_recorded_position(self):
        assert build_content_search_url("Buscamos Unity", date_posted="past-week") == (
            f"{CONTENT}keywords=Buscamos+Unity&origin=FACETED_SEARCH"
            "&datePosted=%5B%22past-week%22%5D"
        )

    @pytest.mark.parametrize("keywords,encoded", ENCODED_KEYWORDS)
    def test_keywords_are_percent_encoded(self, keywords: str, encoded: str):
        assert build_content_search_url(keywords) == (
            f"{CONTENT}keywords={encoded}&origin=FACETED_SEARCH"
        )

    def test_empty_keywords_still_produce_the_parameter(self):
        assert build_content_search_url("") == (
            f"{CONTENT}keywords=&origin=FACETED_SEARCH"
        )

    @pytest.mark.parametrize(
        "date_posted,token",
        [
            ("past-24h", "past-24h"),
            ("past_24_hours", "past-24h"),
            ("past-week", "past-week"),
            ("past_week", "past-week"),
            ("past-month", "past-month"),
            ("past_month", "past-month"),
        ],
    )
    def test_date_posted_aliases(self, date_posted: str, token: str):
        assert build_content_search_url("python", date_posted=date_posted) == (
            f"{CONTENT}keywords=python&origin=FACETED_SEARCH"
            f"&datePosted=%5B%22{token}%22%5D"
        )

    def test_date_posted_alias_coverage_is_exhaustive(self):
        assert set(CONTENT_DATE_POSTED_MAP) == {
            "past-24h",
            "past_24_hours",
            "past-week",
            "past_week",
            "past-month",
            "past_month",
        }

    def test_padded_date_posted_is_trimmed_before_lookup(self):
        assert build_content_search_url("python", date_posted="  past_week ") == (
            f"{CONTENT}keywords=python&origin=FACETED_SEARCH"
            "&datePosted=%5B%22past-week%22%5D"
        )

    def test_absent_date_posted_omits_the_facet(self):
        assert "datePosted" not in build_content_search_url("python")

    @pytest.mark.parametrize("date_posted", ["", "   ", "\t\n"])
    def test_blank_date_posted_omits_the_facet(self, date_posted: str):
        # Blank is "no filter", not an invalid token: appending it would send
        # an empty facet LinkedIn ignores while the request reads as filtered.
        assert build_content_search_url("python", date_posted=date_posted) == (
            f"{CONTENT}keywords=python&origin=FACETED_SEARCH"
        )

    @pytest.mark.parametrize(
        "date_posted", ["past-day", "past_hour", "PAST-WEEK", "past week", "r604800"]
    )
    def test_unknown_date_posted_is_refused_rather_than_passed_through(
        self, date_posted: str
    ):
        # The opposite of job search, and deliberately so: LinkedIn echoes an
        # unrecognized content token back in the url and then ignores it, so
        # passing one through returns an unfiltered answer that looks filtered.
        with pytest.raises(FilterValidationError) as error:
            build_content_search_url("python", date_posted=date_posted)

        assert repr(date_posted) in str(error.value)
        assert "past-24h" in str(error.value)
