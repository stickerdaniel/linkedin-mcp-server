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

# The redesigned job search reads workplace, employment and experience as one
# ``f_SAL`` parameter: ``f_SA_id_<facet>:<option>``, several joined by ``$``.
# Read from that search's own filter bar (#1459). Facet 225001 is workplace
# type, 226001 employment type, 227001 experience. Experience there is entry,
# senior, manager, director and executive, not the six ``f_E`` levels, and the
# bar offered only part-time and contract, so full-time has no token here.
# ``senior`` and ``manager`` are those bar labels; ``mid_senior`` is not one.
_SAL_WORK_TYPE = {
    "on_site": "225001:296001",
    "remote": "225001:272001",
    "hybrid": "225001:1621001",
}
_SAL_JOB_TYPE = {
    "part_time": "226001:273001",
    "contract": "226001:274001",
}
_SAL_EXPERIENCE = {
    "entry": "227001:276001",
    "senior": "227001:277001",
    "manager": "227001:278001",
    "director": "227001:272003",
    "executive": "227001:279001",
}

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


def _classic_and_sal(
    value: str,
    classic: dict[str, str],
    sal: dict[str, str],
    raw_codes: dict[str, str] | None = None,
) -> tuple[str | None, list[str]]:
    """Split one filter into a classic parameter and redesigned ``f_SAL`` tokens.

    A value measured on the redesigned bar becomes ``f_SA_id_<facet>:<option>``.
    Anything else, unknown spellings included, stays on the classic parameter,
    so a code this server does not translate is still sent. ``raw_codes`` maps
    a classic code back to its alias, for a facet whose classic parameter the
    redesigned search rewrites into ``f_SAL`` itself.
    """
    classic_parts: list[str] = []
    sal_tokens: list[str] = []
    for part in (piece.strip() for piece in value.split(",")):
        token = sal.get(part)
        if token is None and raw_codes is not None:
            token = sal.get(raw_codes.get(part, ""))
        if token is not None:
            sal_tokens.append(f"f_SA_id_{token}")
        else:
            classic_parts.append(part)
    if not classic_parts:
        return None, sal_tokens
    return _normalize_csv(",".join(classic_parts), classic), sal_tokens


def _encode_list_facet(values: list[str]) -> str:
    """Encode a list of string values for a LinkedIn search list facet.

    LinkedIn's people- and content-search URLs use JSON-list encoded facets of
    the form ``["A","B"]``. This helper URL-encodes the rendered JSON so the
    final URL contains e.g. ``%5B%22F%22%5D`` for ``["F"]``.
    """
    return quote_plus(json.dumps(values, separators=(",", ":")))


def build_job_search_url(
    keywords: str,
    location: str | None = None,
    date_posted: str | None = None,
    job_type: str | None = None,
    experience_level: str | None = None,
    work_type: str | None = None,
    easy_apply: bool = False,
    sort_by: str | None = None,
    redesigned: bool = False,
) -> str:
    """Build a LinkedIn job search URL with optional filters.

    Human-readable names are normalized to LinkedIn URL codes.
    Comma-separated values are normalized individually.
    Unknown values pass through unchanged.

    The classic search reads ``f_WT``, ``f_E`` and ``f_JT``. With
    ``redesigned``, work type and the experience and job-type values measured
    on that search are sent as ``f_SAL`` instead (#1459); values with no such
    token stay on the classic parameters.
    """
    params = f"keywords={quote_plus(keywords)}"
    # A place name stays ``location``. The redesigned search filters on
    # ``geoId``, and the ids in #1459 were read for one account's places.
    # Nothing offline turns a name into one, so this does not guess.
    if location:
        params += f"&location={quote_plus(location)}"

    if date_posted:
        mapped = JOB_DATE_POSTED_MAP.get(date_posted.strip(), date_posted)
        params += f"&f_TPR={quote_plus(mapped)}"
    # Both searches are reached through ``/jobs/search/``. On the redesigned
    # one a value with a measured token is sent only as ``f_SAL``: the redesigned search ignores ``f_JT``
    # and ``f_E``, and it rewrites ``f_WT`` into a single ``f_SAL`` token of
    # its own (#1459, evidence 4), which would replace the list built here.
    # Tokens are assembled workplace, employment, experience — facet ids
    # 225, 226, 227, the order of the one combined address in that issue.
    # Caller order is kept inside a facet. Classic parameters stay in the
    # order they already had, and only for values with no token.
    sal_job: list[str] = []
    sal_experience: list[str] = []
    sal_work: list[str] = []
    if job_type:
        classic, sal_job = _classic_and_sal(
            job_type, JOB_TYPE_MAP, _SAL_JOB_TYPE if redesigned else {}
        )
        if classic is not None:
            params += f"&f_JT={classic}"
    if experience_level:
        classic, sal_experience = _classic_and_sal(
            experience_level,
            EXPERIENCE_LEVEL_MAP,
            _SAL_EXPERIENCE if redesigned else {},
        )
        if classic is not None:
            params += f"&f_E={classic}"
    if work_type:
        # LinkedIn's own work-type codes are translated too: the redesigned
        # search rewrites ``f_WT`` into one ``f_SAL`` token, which would
        # replace the experience and employment tokens sent beside it.
        classic, sal_work = _classic_and_sal(
            work_type,
            WORK_TYPE_MAP,
            _SAL_WORK_TYPE if redesigned else {},
            {code: name for name, code in WORK_TYPE_MAP.items()},
        )
        if classic is not None:
            params += f"&f_WT={classic}"
    sal_tokens = [*sal_work, *sal_job, *sal_experience]
    if sal_tokens:
        params += "&f_SAL=" + quote_plus("$".join(sal_tokens), safe="")
    if easy_apply:
        params += f"&{_EASY_APPLY_PARAM}"
    if sort_by:
        mapped = SORT_BY_MAP.get(sort_by.strip(), sort_by)
        params += f"&sortBy={quote_plus(mapped)}"

    return f"https://www.linkedin.com/jobs/search/?{params}"


def build_people_search_url(
    keywords: str,
    location: str | None = None,
    network: list[str] | None = None,
    current_company: str | None = None,
    connection_of: str | None = None,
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

    if location and not re.fullmatch(r"[0-9]+", location):
        raise FilterValidationError(
            f"location must be a numeric LinkedIn geo URN id "
            f"(e.g. '103644278' for the United States); got {location!r}. "
            f"Plain-text place names are silently ignored by LinkedIn and "
            f"return the unfiltered result set. Use keywords when the geo URN "
            f"is not available."
        )

    if current_company and not re.fullmatch(r"[0-9]+", current_company):
        raise FilterValidationError(
            f"current_company must be a numeric LinkedIn company URN id "
            f"(e.g. '1115' for SAP); got {current_company!r}. Plain-text "
            f"company names are silently ignored by LinkedIn. Look up the "
            f'URN via get_company_profile -> references["about"].'
        )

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

    params = f"keywords={quote_plus(keywords)}"
    if location:
        params += f"&geoUrn={_encode_list_facet([location])}"
    if network:
        params += f"&network={_encode_list_facet(network)}"
    if current_company:
        params += f"&currentCompany={_encode_list_facet([current_company])}"
    if connection_of_id:
        params += f"&connectionOf={_encode_list_facet([connection_of_id])}"

    return f"https://www.linkedin.com/search/results/people/?{params}"


def build_company_search_url(keywords: str) -> str:
    """Build a LinkedIn company search URL.

    One parameter today, and a function anyway: every search URL this server
    navigates to is then written in one place, so the next caller has nothing
    to assemble by hand and no second spelling of the host and route to keep
    in step with the other three.
    """
    return (
        "https://www.linkedin.com/search/results/companies/"
        f"?keywords={quote_plus(keywords)}"
    )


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
