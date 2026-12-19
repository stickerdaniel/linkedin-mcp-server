"""Tests for the routing and reference policy of the job list workflows."""

from urllib.parse import quote

import pytest

from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.linkedin.job_policy import (
    dropped_filters_section_error,
    employer_apply_url,
    label_similar_jobs,
    normalize_dismiss_ids,
    parse_posting_title,
    reconcile_search_references,
    route,
    same_job_search,
    tracker_tab_count,
)
from linkedin_mcp_server.linkedin.link_metadata import (
    Reference,
    _SEARCH_RESULTS_REFERENCE_CAP,
)


def job(job_id: str, text: str | None = None) -> Reference:
    reference: Reference = {"kind": "job", "url": f"/jobs/view/{job_id}/"}
    if text is not None:
        reference["text"] = text
    return reference


def company(name: str) -> Reference:
    return {"kind": "company", "url": f"/company/{name}/"}


class TestLabelSimilarJobs:
    def test_other_jobs_on_a_posting_are_similar_jobs(self):
        own: Reference = {**job("100", "Easy Apply"), "context": "job posting"}
        other: Reference = {"kind": "job", "url": "/jobs/view/200/"}
        employer: Reference = {**company("acme"), "context": "job posting"}

        labelled = label_similar_jobs([employer, own, other], "100")

        assert labelled == [
            employer,
            own,
            {"kind": "job", "url": "/jobs/view/200/", "context": "similar job"},
        ]

    def test_the_input_references_are_not_modified(self):
        other: Reference = {**job("200"), "context": "job posting"}

        label_similar_jobs([other], "100")

        assert other["context"] == "job posting"


class TestReconcileSearchReferences:
    def test_the_rail_decides_which_jobs_the_page_has(self):
        references = reconcile_search_references(
            [job("100", "Kept"), job("999", "Detail pane")], ["100"]
        )

        assert references == [job("100", "Kept")]

    def test_an_id_without_an_anchor_still_becomes_a_reference(self):
        references = reconcile_search_references([job("100", "Kept")], ["100", "200"])

        assert references == [job("100", "Kept"), job("200")]

    def test_a_job_named_twice_is_emitted_once(self):
        references = reconcile_search_references(
            [job("100", "Anchor"), job("100", "Logo")], ["100"]
        )

        assert references == [job("100", "Anchor")]

    def test_ancillary_references_share_what_the_rail_leaves(self):
        ids = [str(index) for index in range(10)]
        left = _SEARCH_RESULTS_REFERENCE_CAP - len(ids)
        references = reconcile_search_references(
            [company(f"c{index}") for index in range(left + 3)], ids
        )

        ancillary = [ref for ref in references if ref["kind"] != "job"]
        assert len(ancillary) == left

    def test_a_rail_past_the_cap_leaves_no_ancillary_allowance(self):
        # Without the floor the remaining allowance goes negative, which is
        # truthy, so an overfull rail would admit every sidebar link instead
        # of none.
        ids = [str(index) for index in range(_SEARCH_RESULTS_REFERENCE_CAP + 1)]
        references = reconcile_search_references([company("acme")], ids)

        assert all(ref["kind"] == "job" for ref in references)
        assert len(references) == len(ids)


class TestRoute:
    def test_a_route_is_the_host_and_the_path(self):
        assert route("https://www.linkedin.com/jobs/search/?keywords=python") == (
            "www.linkedin.com",
            "/jobs/search",
        )

    def test_the_query_linkedin_appends_is_not_part_of_it(self):
        assert route("https://www.linkedin.com/jobs/search?currentJobId=1") == route(
            "https://www.linkedin.com/jobs/search/"
        )


class TestSameJobSearch:
    def test_the_redesign_redirect_is_the_same_search(self):
        assert same_job_search(
            ("www.linkedin.com", "/jobs/search"),
            ("www.linkedin.com", "/jobs/search-results"),
        )

    def test_a_third_route_is_not(self):
        assert not same_job_search(
            ("www.linkedin.com", "/jobs/search"),
            ("www.linkedin.com", "/checkpoint/challenge"),
        )

    def test_the_same_path_on_another_host_is_not(self):
        assert not same_job_search(
            ("www.linkedin.com", "/jobs/search"),
            ("evil.example", "/jobs/search-results"),
        )


class TestDroppedFiltersSectionError:
    HINT = "reads a location from the keywords"

    def test_the_redesigned_route_says_where_a_location_goes(self):
        error = dropped_filters_section_error(
            ["f_WT", "location"],
            "https://www.linkedin.com/jobs/search-results/?keywords=python",
        )

        assert error["error_type"] == "filters_dropped"
        assert "f_WT, location" in error["error_message"]
        assert self.HINT in error["error_message"]
        assert "work type" not in error["error_message"]

    def test_the_classic_route_carries_no_hint(self):
        error = dropped_filters_section_error(
            ["location"], "https://www.linkedin.com/jobs/search/?keywords=python"
        )

        assert self.HINT not in error["error_message"]

    def test_filters_the_keywords_cannot_carry_get_no_hint(self):
        """A job type or an f_SAL the redesign dropped is not recovered by rewording."""
        error = dropped_filters_section_error(
            ["f_E", "f_JT", "f_SAL"],
            "https://www.linkedin.com/jobs/search-results/?keywords=python",
        )

        assert "f_E, f_JT, f_SAL" in error["error_message"]
        assert self.HINT not in error["error_message"]


class TestEmployerApplyUrl:
    def test_the_interstitial_answers_with_its_destination(self):
        # The measured Continue link, which encodes the dots as well.
        href = (
            "https://www.linkedin.com/safety/go/?url=https%3A%2F%2Fgrnh%2Ese"
            "%2Fodiu26fu2us&urlhash=y2xy&isSdui=true"
        )

        assert employer_apply_url(href) == "https://grnh.se/odiu26fu2us"

    def test_an_address_off_linkedin_answers_as_itself(self):
        url = "https://job-boards.greenhouse.io/acme/jobs/1?gh_src=abc"

        assert employer_apply_url(url) == url

    def test_an_international_employer_name_answers_as_itself(self):
        url = "https://bücher.example/jobs/1"

        assert employer_apply_url(url) == url

    def test_a_linkedin_page_is_not_an_employer_site(self):
        assert employer_apply_url("https://www.linkedin.com/jobs/view/1/") is None
        assert employer_apply_url("https://fr.linkedin.com/company/acme/") is None

    def test_a_host_that_only_ends_in_the_name_is_not_linkedin(self):
        url = "https://notlinkedin.com/safety/go/?url=https%3A%2F%2Fevil.example"

        assert employer_apply_url(url) == url

    def test_an_interstitial_back_into_linkedin_answers_none(self):
        href = "https://www.linkedin.com/safety/go/?url=https%3A%2F%2Fwww.linkedin.com%2Ffeed%2F"

        assert employer_apply_url(href) is None

    def test_an_interstitial_without_a_destination_answers_none(self):
        assert employer_apply_url("https://www.linkedin.com/safety/go/") is None

    def test_what_is_not_a_web_address_answers_none(self):
        assert employer_apply_url("about:blank") is None
        assert employer_apply_url("chrome-error://chromewebdata/") is None

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1:8000",
            "localhost:8000",
            "[::1]",
            "[::ffff:127.0.0.1]",
            "169.254.169.254",
            "10.1.2.3",
            "192.168.0.1",
            "172.16.0.1",
            "box.local",
            "printer.internal",
            "intranet",
            # The loopback written so that `ipaddress` will not read it but
            # the browser still resolves it.
            "0177.0.0.1",
            "0x7f.0.0.1",
            "2130706433",
            "127.0.0.0x1",
            "0xa.0x0.0x0.0x1",
            # Fullwidth forms the browser folds into the loopback and `.local`.
            "\uff11\uff12\uff17.0.0.1",
            "box.loca\uff4c",
            "box\u3002local",
            "%31%32%37.0.0.%31",
            "127.0.0.1\\@jobs.example.com",
        ],
    )
    def test_an_address_that_never_leaves_this_host_is_not_an_employer(self, host):
        """A posting cannot send the browser at whatever the host can reach."""
        assert employer_apply_url(f"http://{host}/x") is None

    def test_the_interstitial_does_not_launder_one(self):
        href = "https://www.linkedin.com/safety/go/?url=" + quote(
            "http://169.254.169.254/latest/meta-data/", safe=""
        )

        assert employer_apply_url(href) is None

    def test_escapes_in_the_path_and_query_remain_valid(self):
        url = "https://jobs.example.com/acme%20jobs/1?source=some%20board"

        assert employer_apply_url(url) == url


class TestParsePostingTitle:
    def test_reads_the_card_title_and_company(self):
        assert parse_posting_title(
            "AI & Automation Engineer / Sales Focus | Malt | LinkedIn"
        ) == ("AI & Automation Engineer / Sales Focus", "Malt")

    def test_a_card_title_holding_the_separator_splits_from_the_right(self):
        assert parse_posting_title("Engineer | Platform | Acme | LinkedIn") == (
            "Engineer | Platform",
            "Acme",
        )

    def test_the_unread_count_prefix_is_dropped(self):
        assert parse_posting_title("(3) Product Manager | Acme | LinkedIn") == (
            "Product Manager",
            "Acme",
        )
        assert parse_posting_title("(99+) Engineer | Acme | LinkedIn") == (
            "Engineer",
            "Acme",
        )

    def test_other_titles_are_not_a_posting(self):
        for title in [
            "LinkedIn",
            "(3) LinkedIn",
            "Jobs | LinkedIn",
            "Engineer | Acme | Indeed",
            " | Acme | LinkedIn",
            "Engineer |  | LinkedIn",
            "",
        ]:
            assert parse_posting_title(title) is None, title


class TestTrackerTabCount:
    def test_reads_the_count_beside_its_own_tab(self):
        text = "Saved · 0\nIn Progress · 1\nApplied · 10\nArchived"

        assert tracker_tab_count(text, "Applied") == 10
        assert tracker_tab_count(text, "In Progress") == 1
        assert tracker_tab_count(text, "Saved") == 0

    def test_a_tab_with_no_count_has_none(self):
        assert tracker_tab_count("Saved · 0\nArchived", "Archived") is None

    def test_a_card_line_is_not_a_tab(self):
        assert tracker_tab_count("Applied 1d ago", "Applied") is None


class TestNormalizeDismissIds:
    def test_references_become_ids_once_each_in_order(self):
        assert normalize_dismiss_ids(
            [
                "222",
                "/jobs/view/111/",
                " 222 ",
                "https://www.linkedin.com/jobs/view/333/",
            ]
        ) == ["222", "111", "333"]

    def test_none_is_nothing_to_dismiss(self):
        assert normalize_dismiss_ids(None) == []

    def test_an_id_that_is_not_a_jobs_is_refused(self):
        with pytest.raises(InvalidReferenceError):
            normalize_dismiss_ids(["111", "not-a-job"])
