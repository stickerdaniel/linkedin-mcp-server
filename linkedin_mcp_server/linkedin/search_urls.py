"""URL grammar and filter validation for LinkedIn's four search surfaces."""

from __future__ import annotations

from urllib.parse import quote_plus

import json
import re

from linkedin_mcp_server.linkedin.contracts import FilterValidationError

# Normalization maps for job search filters. Job search encodes recency as
# ``f_TPR=r<seconds>``; content search uses named tokens, hence the separate
# ``CONTENT_DATE_POSTED_MAP`` below.
JOB_DATE_POSTED_MAP = {
    "past_hour": "r3600",
    "past_24_hours": "r86400",
    "past_week": "r604800",
    "past_month": "r2592000",
}

EXPERIENCE_LEVEL_MAP = {
    "internship": "1",
    "entry": "2",
    "associate": "3",
    "mid_senior": "4",
    "director": "5",
    "executive": "6",
}

JOB_TYPE_MAP = {
    "full_time": "F",
    "part_time": "P",
    "contract": "C",
    "temporary": "T",
    "volunteer": "V",
    "internship": "I",
    "other": "O",
}

WORK_TYPE_MAP = {"on_site": "1", "remote": "2", "hybrid": "3"}

SORT_BY_MAP = {"date": "DD", "relevance": "R"}

# Easy Apply is ``f_AL=true``. ``f_EA=true`` is a different filter, "Under 10
# applicants", and the redesigned search applies it without complaint, so a
# search sent with it returns early-applicant postings that read as Easy Apply
# ones. Measured on the redesigned search's own filter bar (#1459): the Easy
# Apply toggle writes ``f_AL=true``, the route keeps it through the
# ``/jobs/search/`` redirect, and ``f_EA=true`` checks "Under 10 applicants".
_EASY_APPLY_PARAM = "f_AL=true"

# Content (post) search uses literal ``datePosted`` tokens inside a JSON-list
# facet, e.g. ``datePosted=["past-week"]`` — unlike job search, which uses
# ``f_TPR=r<seconds>`` codes. The three hyphenated values are LinkedIn's
# complete set, verified live: the filter dropdown offers exactly Past 24
# hours / week / month, and anything else is ignored while still being echoed
# back in the url, so a near-miss spelling returns unfiltered results that
# look filtered. The underscore keys are this server's own spelling, carried
# over so ``date_posted`` reads the same here as in ``search_jobs``
# (``JOB_DATE_POSTED_MAP``); ``past_hour`` has no content-search equivalent.
CONTENT_DATE_POSTED_MAP = {
    "past-24h": "past-24h",
    "past_24_hours": "past-24h",
    "past-week": "past-week",
    "past_week": "past-week",
    "past-month": "past-month",
    "past_month": "past-month",
}

# Content-search ``contentType`` facet: the "Content type" menu's options,
# keyed by their label, valued by the token LinkedIn writes into the URL.
# Measured on the live menu; the labels are not the tokens ("Images" writes
# "photos", "Job posts" writes "jobs"). There is no Articles option.
CONTENT_TYPE_MAP = {
    "videos": "videos",
    "images": "photos",
    "job_posts": "jobs",
    "live_videos": "liveVideos",
    "documents": "documents",
}

CONTENT_SORT_BY_MAP = {
    "date": "date_posted",
    "relevance": "relevance",
}

COMPANY_SIZE_MAP: dict[str, str] = {
    "A": "A",
    "self_employed": "A",
    "1": "A",
    "B": "B",
    "1-10": "B",
    "C": "C",
    "11-50": "C",
    "D": "D",
    "51-200": "D",
    "E": "E",
    "201-500": "E",
    "F": "F",
    "501-1000": "F",
    "G": "G",
    "1001-5000": "G",
    "H": "H",
    "5001-10000": "H",
    "I": "I",
    "10001+": "I",
}

# Valid tokens for the people-search ``network`` facet.
# LinkedIn accepts "F" (1st-degree), "S" (2nd-degree), "O" (3rd-degree and beyond).
NETWORK_TOKENS = ("F", "S", "O")

# The ``connectionOf`` facet takes a member's profile id, the ``ACoA...`` value
# ``get_person_profile`` returns as ``profile_urn``. A vanity name or any other
# string is accepted by the URL and then dropped, so it is refused here. The
# ``urn:li:fsd_profile:`` form is accepted and reduced to the bare id the facet
# carries.
_PROFILE_URN_PREFIX = "urn:li:fsd_profile:"
_CONNECTION_OF_ID = re.compile(r"ACoA[A-Za-z0-9_-]+")


def _normalize_csv(value: str, mapping: dict[str, str]) -> str:
    """Normalize and encode each token in a comma-separated filter value."""
    parts = [v.strip() for v in value.split(",")]
    return ",".join(quote_plus(mapping.get(p, p), safe="") for p in parts)


def _encode_list_facet(values: list[str]) -> str:
    """Encode a list of string values for a LinkedIn search list facet.

    LinkedIn's people- and content-search URLs use JSON-list encoded facets of
    the form ``["A","B"]``. This helper URL-encodes the rendered JSON so the
    final URL contains e.g. ``%5B%22F%22%5D`` for ``["F"]``.
    """
    return quote_plus(json.dumps(values, separators=(",", ":")))


def _facet_values(values: str | list[str] | None) -> list[str]:
    return [values] if isinstance(values, str) else values or []


def _company_ids(values: str | list[str] | None, field_name: str) -> list[str]:
    ids = _facet_values(values)
    for company_id in ids:
        if not isinstance(company_id, str) or not re.fullmatch(r"[0-9]+", company_id):
            raise FilterValidationError(
                f"{field_name} must be a numeric LinkedIn company URN id "
                f"(e.g. '1115' for SAP); got {company_id!r}. Plain-text "
                f"company names are silently ignored by LinkedIn. Look up the "
                f'URN via get_company_profile -> references["about"].'
            )
    return ids


def _page_param(page: int) -> str:
    if page < 1:
        raise FilterValidationError(f"page must be at least 1, got {page!r}.")
    if page > 100:
        raise FilterValidationError(f"page must be at most 100, got {page!r}.")
    return f"&page={page}" if page > 1 else ""


def build_job_search_url(
    keywords: str,
    location: str | None = None,
    date_posted: str | None = None,
    job_type: str | None = None,
    experience_level: str | None = None,
    work_type: str | None = None,
    easy_apply: bool = False,
    sort_by: str | None = None,
) -> str:
    """Build a LinkedIn job search URL with optional filters.

    Human-readable names are normalized to LinkedIn URL codes.
    Comma-separated values are normalized individually.
    Unknown values pass through unchanged.
    """
    params = f"keywords={quote_plus(keywords)}"
    if location:
        params += f"&location={quote_plus(location)}"

    if date_posted:
        mapped = JOB_DATE_POSTED_MAP.get(date_posted.strip(), date_posted)
        params += f"&f_TPR={quote_plus(mapped)}"
    if job_type:
        params += f"&f_JT={_normalize_csv(job_type, JOB_TYPE_MAP)}"
    if experience_level:
        params += f"&f_E={_normalize_csv(experience_level, EXPERIENCE_LEVEL_MAP)}"
    if work_type:
        params += f"&f_WT={_normalize_csv(work_type, WORK_TYPE_MAP)}"
    if easy_apply:
        params += f"&{_EASY_APPLY_PARAM}"
    if sort_by:
        mapped = SORT_BY_MAP.get(sort_by.strip(), sort_by)
        params += f"&sortBy={quote_plus(mapped)}"

    return f"https://www.linkedin.com/jobs/search/?{params}"


def build_people_search_url(
    keywords: str,
    location: str | list[str] | None = None,
    network: list[str] | None = None,
    current_company: str | list[str] | None = None,
    connection_of: str | None = None,
    past_company: str | list[str] | None = None,
    page: int = 1,
) -> str:
    """Build a LinkedIn people search URL, refusing filters LinkedIn ignores.

    Every refusal happens before a URL exists, so a workflow calling this can
    never navigate on a filter LinkedIn would swallow. An unknown ``network``
    token, a plain-text ``location``, a plain-text ``currentCompany`` and a
    ``connectionOf`` that is not a profile id are each accepted by the URL and
    then dropped, which answers with the unfiltered result set while the
    request still reads as filtered.

    ``location`` is the same shape of mistake as ``currentCompany``: people
    search filters on the numeric geo URN id via the ``geoUrn`` list facet, and
    a ``location=`` query parameter is ignored outright -- so a search that
    reads as scoped to one city returns the whole world.
    """
    if network is not None:
        invalid = [t for t in network if t not in NETWORK_TOKENS]
        if invalid:
            raise FilterValidationError(
                "Invalid network token(s) "
                f"{invalid!r}; expected any of {list(NETWORK_TOKENS)!r}"
            )

    locations = _facet_values(location or None)
    for location_id in locations:
        if not isinstance(location_id, str) or not re.fullmatch(r"[0-9]+", location_id):
            raise FilterValidationError(
                f"location must be a numeric LinkedIn geo URN id "
                f"(e.g. '103644278' for the United States); got {location_id!r}. "
                f"Plain-text place names are silently ignored by LinkedIn and "
                f"return the unfiltered result set. Use keywords when the geo URN "
                f"is not available."
            )

    current_companies = _company_ids(current_company or None, "current_company")
    connection_of_id = (
        connection_of.removeprefix(_PROFILE_URN_PREFIX) if connection_of else None
    )
    if connection_of_id is not None and not _CONNECTION_OF_ID.fullmatch(
        connection_of_id
    ):
        raise FilterValidationError(
            f"connection_of must be a LinkedIn profile id (e.g. 'ACoAAB...'); "
            f"got {connection_of!r}. A vanity name is silently ignored by "
            f'LinkedIn. Look up the id via get_person_profile -> "profile_urn".'
        )
    past_companies = _company_ids(past_company, "past_company")

    params = f"keywords={quote_plus(keywords)}"
    if locations:
        params += f"&geoUrn={_encode_list_facet(locations)}"
    if network:
        params += f"&network={_encode_list_facet(network)}"
    if current_companies:
        params += f"&currentCompany={_encode_list_facet(current_companies)}"
    if connection_of_id:
        params += f"&connectionOf={_encode_list_facet([connection_of_id])}"
    if past_companies:
        params += f"&pastCompany={_encode_list_facet(past_companies)}"
    params += _page_param(page)

    return f"https://www.linkedin.com/search/results/people/?{params}"


def build_company_search_url(
    keywords: str, company_size: list[str] | None = None, page: int = 1
) -> str:
    """Build a LinkedIn company search URL with optional size and page."""
    codes: list[str] = []
    for size in company_size or []:
        token = size.strip() if isinstance(size, str) else ""
        if len(token) == 1 and "a" <= token <= "i":
            token = token.upper()
        code = COMPANY_SIZE_MAP.get(token)
        if code is None:
            raise FilterValidationError(
                f"Invalid company_size {size!r}. Use a code A through I or a size range "
                "such as '11-50'."
            )
        codes.append(code)

    params = f"keywords={quote_plus(keywords)}"
    if codes:
        params += f"&companySize={_encode_list_facet(list(dict.fromkeys(codes)))}"
    params += _page_param(page)
    return f"https://www.linkedin.com/search/results/companies/?{params}"


def build_content_search_url(
    keywords: str,
    date_posted: str | None = None,
    content_type: str | None = None,
    sort_by: str | None = None,
) -> str:
    """Build a LinkedIn content (post) search URL.

    Reproduces the ``FACETED_SEARCH`` URL LinkedIn produces from the
    Posts results tab, e.g. for "Buscamos Unity" in the past week:
    ``/search/results/content/?keywords=Buscamos+Unity&origin=FACETED_SEARCH&datePosted=%5B%22past-week%22%5D``

    The ``datePosted`` facet is a one-element JSON list carrying a literal
    LinkedIn token, URL-encoded — unlike job search, which uses
    ``f_TPR=r<seconds>``. The value is mapped through
    ``CONTENT_DATE_POSTED_MAP`` so the server's own underscore spelling
    reaches LinkedIn in the form it recognizes. An unmapped value is refused
    here rather than sent, because LinkedIn ignores one instead of rejecting
    it and answers an unfiltered search that reads as a filtered one.

    ``content_type`` is refused the same way and for the same reason. It is
    written after ``datePosted``, the order the live page produces.

    ``sort_by`` accepts ``date`` for Latest and
    ``relevance`` for Top match. It uses its own JSON-list facet, unlike
    job search's ``sortBy=DD|R``. Omission keeps LinkedIn's default ordering.
    """
    if (
        date_posted is not None
        and date_posted.strip()
        and date_posted.strip() not in CONTENT_DATE_POSTED_MAP
    ):
        raise FilterValidationError(
            f"Invalid date_posted {date_posted!r}; expected one of "
            f"{list(CONTENT_DATE_POSTED_MAP)!r}."
        )

    if (
        content_type is not None
        and content_type.strip()
        and content_type.strip() not in CONTENT_TYPE_MAP
    ):
        raise FilterValidationError(
            f"Invalid content_type {content_type!r}; expected one of "
            f"{list(CONTENT_TYPE_MAP)!r}."
        )

    if (
        sort_by is not None
        and sort_by.strip()
        and sort_by.strip() not in CONTENT_SORT_BY_MAP
    ):
        raise FilterValidationError(
            f"Invalid sort_by {sort_by!r}; expected one of "
            f"{list(CONTENT_SORT_BY_MAP)!r}."
        )

    params = f"keywords={quote_plus(keywords)}&origin=FACETED_SEARCH"
    if date_posted and date_posted.strip():
        token = CONTENT_DATE_POSTED_MAP.get(date_posted.strip(), date_posted.strip())
        params += f"&datePosted={_encode_list_facet([token])}"
    if content_type and content_type.strip():
        token = CONTENT_TYPE_MAP[content_type.strip()]
        params += f"&contentType={_encode_list_facet([token])}"
    if sort_by and sort_by.strip():
        token = CONTENT_SORT_BY_MAP[sort_by.strip()]
        params += f"&sortBy={_encode_list_facet([token])}"
    return f"https://www.linkedin.com/search/results/content/?{params}"
