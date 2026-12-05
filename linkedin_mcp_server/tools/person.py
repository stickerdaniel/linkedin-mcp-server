"""
LinkedIn person profile reading tools.

Uses innerText extraction for resilient profile data capture
with configurable section selection.
"""

import json
import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from pydantic import BeforeValidator, Field

from linkedin_mcp_server.callbacks import MCPContextProgressCallback
from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
from linkedin_mcp_server.error_handler import CodedToolError, ErrorCode
from linkedin_mcp_server.linkedin import parse_person_sections
from linkedin_mcp_server.linkedin.contracts import FilterValidationError
from linkedin_mcp_server.linkedin.identifiers import normalize_person_identifier
from linkedin_mcp_server.linkedin.search_urls import build_people_search_url

logger = logging.getLogger(__name__)


def _coerce_str_list(value: Any) -> Any:
    """Accept a string where a list of strings is declared.

    ``network`` is published as ``anyOf: [array, null]``, which is a correct
    JSON Schema. Some MCP clients collapse an ``anyOf``-with-null union to an
    untyped ``{}`` and then transmit the value as a string, so the array the
    caller wrote never arrives as one and pydantic rejects it (#739).

    Coercing at the tool boundary keeps the transport quirk here and leaves
    ``LinkedInExtractor.search_people`` strictly ``list[str]``. Only the
    container shape is repaired; token values are still validated downstream,
    so an invalid token fails with the same message it always did.
    """
    if not isinstance(value, str):
        return value

    text = value.strip()
    if text.startswith("["):
        try:
            decoded = json.loads(text)
        except ValueError:
            pass
        else:
            if isinstance(decoded, list):
                return decoded

    return [part.strip() for part in text.split(",") if part.strip()]


StrList = Annotated[list[str], BeforeValidator(_coerce_str_list)]


def register_person_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register all person-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Person Profile",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person"},
    )
    @tool_errors
    async def get_person_profile(
        linkedin_username: str,
        ctx: Context,
        sections: str | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=50)] | None = None,
    ) -> dict[str, Any]:
        """
        Get a specific person's LinkedIn profile.

        Args:
            linkedin_username: LinkedIn username (e.g., "stickerdaniel", "williamhgates"). A full profile URL is accepted too and is reduced to the username.
            ctx: FastMCP context for progress reporting
            sections: Comma-separated list of extra sections to read.
                The main profile page is always included.
                Available sections: experience, education, interests, honors, volunteering, languages, certifications, skills, projects, contact_info, posts
                Examples: "experience,education", "contact_info", "skills,projects", "honors,languages", "posts"
                Default (None) reads only the main profile page.
            max_scrolls: Maximum pagination attempts per section to load more content.
                On detail sections (experience, certifications, skills, etc.) this
                is the max number of "Show more" button clicks. On skills it also
                caps the mouse-wheel rounds that load the list. On activity/posts
                it is the max scroll-to-bottom iterations. Applies to all sections
                in this call. Default (None) uses 5 for detail sections, 20 wheel
                rounds for skills and 10 for posts. Increase when a profile has
                many items in a section (e.g., 30+ certifications,
                max_scrolls=20). To avoid slowing down other sections, request
                heavy sections in a separate call.

        Returns:
            Dict with url, sections (name -> raw text), and optional references and section_errors.
            Sections may be absent if extraction yielded no content for that page.
            section_errors.skills.error_type "list_incomplete" means the skills
            list did not show its end, because max_scrolls ran out or LinkedIn
            throttled a request. The text is kept but may be incomplete.
            section_errors.main_profile.error_type "page_incomplete" means the
            main page was still loading its cards when the read stopped. The
            text is kept but may be incomplete; calling again may return more.
            contact_info is read only from an accepted contact-overlay root. If no such root
            is found, the section is omitted and section_errors explains the failure;
            underlying profile text and links are never substituted. Existing suspected
            rate-limit retry and stop behavior is retained.
            Includes unknown_sections when unrecognised names are passed.
            When the posts section is included, references["posts"] may carry
            kind "feed_post" permalinks read from the page's payload responses
            (/feed/update/<urn>/ or /posts/<slug>, both valid permalinks). They
            are not aligned to post order and may include posts quoted or
            reshared on the page.
            The LLM should parse the raw text in each section.
        """
        linkedin_username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="get_person_profile")
        requested, unknown = parse_person_sections(sections)

        logger.info(
            "Reading profile: %s (sections=%s)",
            linkedin_username,
            sections,
        )

        cb = MCPContextProgressCallback(ctx)
        result = await extractor.read_person(
            linkedin_username,
            requested,
            callbacks=cb,
            max_scrolls=max_scrolls,
        )

        if unknown:
            result["unknown_sections"] = unknown

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Search People",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person", "search"},
    )
    @tool_errors
    async def search_people(
        keywords: str,
        ctx: Context,
        location: str | None = None,
        network: StrList | None = None,
        current_company: str | None = None,
        connection_of: str | None = None,
    ) -> dict[str, Any]:
        """
        Search for people on LinkedIn.

        Args:
            keywords: Search keywords (e.g., "software engineer", "recruiter at Google")
            ctx: FastMCP context for progress reporting
            location: Optional location filter, as LinkedIn's numeric geo URN
                id (e.g., "103644278" for the United States). Plain-text place
                names are silently ignored by LinkedIn and return unfiltered
                results, so they are refused here. The id is the geoUrn value
                in the URL of a LinkedIn people search filtered to that place;
                without one, put the place in keywords instead.
            network: Optional connection-degree filter. Each element is one of
                "F" (1st-degree), "S" (2nd-degree), "O" (3rd-degree and beyond).
                Example: ["F"] to only return 1st-degree connections. A single
                token ("F") or a comma-separated string ("F,S") is also
                accepted, for clients that cannot transmit an array.
            current_company: Optional current-employer filter. LinkedIn's
                currentCompany facet only filters on the numeric company URN id
                (e.g. "1115" for SAP); plain company names are accepted by the
                URL but ignored by LinkedIn and return the unfiltered result
                set. Look up a company's URN via get_company_profile -- it is
                exposed under references["about"]. For company-wide employee
                demographics (location/education/function breakdown) plus a
                slug-based lookup, use get_company_employees instead.
            connection_of: Optional profile id (e.g. "ACoAAB...") limiting
                results to that member's connections. Combine with
                network=["F"] to list the mutual connections you share with
                them; keywords may be "". Take the id from get_person_profile's
                "profile_urn"; a vanity name is refused, because LinkedIn
                ignores it and returns unfiltered results. LinkedIn also
                drops the filter, without saying so, when the member is
                3rd-degree or beyond (you share no connections): the result
                is then your unfiltered network, not an empty list.

        Returns:
            Dict with url, sections (name -> raw text), and optional references.
            The LLM should parse the raw text to extract individual people and their profiles.
        """
        try:
            # The builder refuses a filter LinkedIn would ignore. Doing it here
            # keeps that refusal off the browser: get_ready_extractor can install
            # Chromium or rotate a login before this call would have failed.
            build_people_search_url(
                keywords,
                location=location,
                network=network,
                current_company=current_company,
                connection_of=connection_of,
            )
        except FilterValidationError as e:
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        extractor = await get_ready_extractor(ctx, tool_name="search_people")
        logger.info(
            "Searching people: keywords='%s', location='%s', network=%s, "
            "current_company='%s', connection_of='%s'",
            keywords,
            location,
            network,
            current_company,
            connection_of,
        )

        await ctx.report_progress(
            progress=0, total=100, message="Starting people search"
        )

        try:
            result = await extractor.search_people(
                keywords,
                location,
                network=network,
                current_company=current_company,
                connection_of=connection_of,
            )
        except FilterValidationError as e:
            # Validation messages carry actionable detail; surface
            # them as ToolError so mask_error_details doesn't reduce
            # them to "Error calling tool 'search_people'".
            raise CodedToolError(str(e), ErrorCode.INVALID_ARGUMENT) from e

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Connect With Person",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"person", "actions"},
    )
    @tool_errors
    async def connect_with_person(
        linkedin_username: str,
        ctx: Context,
        note: str | None = None,
    ) -> dict[str, Any]:
        """
        Send a LinkedIn connection request, or accept the person's incoming one.

        Acts on the owner's real account: call it only when the user asked to
        connect with, or to accept, this exact person. When the profile shows an
        incoming invitation (Accept / Ignore), this call ACCEPTS it; it never
        ignores one (that is ignore_incoming_invitation).

        Args:
            linkedin_username: LinkedIn username (e.g., "stickerdaniel", "williamhgates"). A full profile URL is accepted too and is reduced to the username.
            ctx: FastMCP context for progress reporting
            note: Optional note to include with the invitation (ignored when
                accepting an incoming invitation)

        Returns:
            Dict with url, status, message, and note_sent.
            Statuses: pending, already_connected, follow_only,
            connect_unavailable, unavailable, send_failed,
            note_not_supported, custom_note_limit_reached,
            connected, or accepted.

            ``accepted`` means the person had invited the user, this call
            clicked Accept, and the re-read profile shows a 1st-degree
            connection; ``accepted_via`` says where (profile or
            invitation_manager). ``connected`` means this call submitted an
            invitation and the re-read profile no longer exposes Connect; it
            does not mean a 1st-degree connection. The ``message`` names the
            state read after the send, normally pending. ``pending`` means an
            outgoing invitation (sent by the user) was already outstanding
            before the call: a control on the profile said Pending, or the
            sent-invitations list has the person.

            When status is ``custom_note_limit_reached`` LinkedIn rejected
            personalized invite notes because the free note quota for the
            account is exhausted. The ``message`` is the raw Premium dialog
            text read from LinkedIn.

            A status of ``outcome_unknown`` comes from the transport rather
            than the page: the call's answer never arrived from the browser
            process, so whether the invitation was sent is unknown. It carries
            ``retry_safe: False`` and no ``note_sent``; check the profile
            before calling again, because a repeat may invite twice.
        """
        linkedin_username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="connect_with_person")
        logger.info(
            "Connecting with person: %s (note=%s)",
            linkedin_username,
            note is not None,
        )

        await ctx.report_progress(
            progress=0,
            total=100,
            message="Starting LinkedIn connection flow",
        )

        result = await extractor.connect_with_person(
            linkedin_username,
            note=note,
        )

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="List Incoming Invitations",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person"},
    )
    @tool_errors
    async def list_incoming_invitations(
        ctx: Context,
        max_invitations: Annotated[int, Field(ge=1, le=200)] = 25,
        offset: Annotated[int, Field(ge=0, le=5000)] = 0,
    ) -> dict[str, Any]:
        """
        List the connection invitations the user has received and not answered.

        Reads one page of LinkedIn's received-invitations manager
        (linkedin.com/mynetwork/invitation-manager/received/), newest first.
        Read-only: it clicks nothing, so no invitation is accepted or ignored.
        The first page answers in seconds; a page further down takes longer,
        about a second per ten invitations before it. To see more, call again
        with offset=next_offset.

        To act on one, only when the user says so for that person:
        connect_with_person accepts it, ignore_incoming_invitation ignores it.

        Args:
            ctx: FastMCP context for progress reporting
            max_invitations: Page size (default 25, at most 200).
            offset: How many of the newest invitations to skip (default 0).

        Returns:
            Dict with url, offset, count (invitations returned), next_offset
            (where the next page starts; None when this page reached the end),
            total_shown_by_linkedin (the number LinkedIn prints on its "All"
            filter; it can differ from what the list holds), complete (True
            when the end of the list was reached), message (how to get the
            next page, or why the page is short) and invitations, newest
            first. Each invitation:
            name, username (the /in/ identifier, None for an invitation that
            is not from a person), profile_url, headline, mutual_connections,
            message (the note the sender wrote, or None), sent_at (ISO 8601
            UTC, decoded from LinkedIn's invitation id, as the page prints no
            date) and invitation_id.
        """
        extractor = await get_ready_extractor(
            ctx, tool_name="list_incoming_invitations"
        )
        logger.info(
            "Listing incoming invitations (max=%s, offset=%s)", max_invitations, offset
        )
        await ctx.report_progress(
            progress=0, total=100, message="Reading received invitations"
        )
        result = await extractor.list_incoming_invitations(
            max_invitations=max_invitations,
            offset=offset,
            # Inside the tool timeout, as invitation_manager_budget() is.
            budget_seconds=max(tool_timeout * 0.75, tool_timeout - 40.0),
        )
        await ctx.report_progress(progress=100, total=100, message="Complete")
        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Ignore Incoming Invitation",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"person", "actions"},
    )
    @tool_errors
    async def ignore_incoming_invitation(
        linkedin_username: str,
        ctx: Context,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """
        Ignore (decline) one person's incoming connection invitation.

        Acts on the owner's real account and cannot be undone from here: the
        invitation disappears and the person is not told. Call it only when
        the user explicitly asked to ignore, decline or deny the invitation
        from this exact person; never on your own judgement, never in bulk
        unless the user named everyone, and not to clean up a list. To accept
        instead, use connect_with_person.

        Clicks Ignore on the person's profile; when the profile does not show
        the invitation, on their row in the invitation manager.

        Args:
            linkedin_username: LinkedIn username (e.g., "stickerdaniel"). A
                full profile URL is accepted too and is reduced to the username.
            ctx: FastMCP context for progress reporting
            dry_run: Find the Ignore button and stop before clicking it.

        Returns:
            Dict with url, status and message. Statuses:
            ignored (clicked, and the invitation is gone; ignored_via says
            where: profile or invitation_manager), dry_run (the button was
            found, nothing clicked; found_on and button say where and which),
            no_incoming_invitation (nothing to ignore), ignore_unavailable
            (listed, but no Ignore button could be identified),
            ignore_unverified (clicked, but the invitation still shows; check
            LinkedIn before trying again), unknown (the list could not be
            read to the end in time; nothing clicked).
        """
        linkedin_username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(
            ctx, tool_name="ignore_incoming_invitation"
        )
        logger.info(
            "Ignoring incoming invitation: %s (dry_run=%s)",
            linkedin_username,
            dry_run,
        )
        await ctx.report_progress(
            progress=0, total=100, message="Looking for the invitation"
        )
        result = await extractor.ignore_incoming_invitation(
            linkedin_username, dry_run=dry_run
        )
        await ctx.report_progress(progress=100, total=100, message="Complete")
        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Sidebar Profiles",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person"},
    )
    @tool_errors
    async def get_sidebar_profiles(
        linkedin_username: str,
        ctx: Context,
    ) -> dict[str, Any]:
        """
        Get profile links from sidebar recommendation sections on a LinkedIn profile page.

        Extracts profiles from "More profiles for you", "Explore premium profiles",
        and "People you may know" sidebar sections. Follows "Show all" links to
        return the full list from each section. Sections that redirect to
        linkedin.com/premium are skipped.

        Args:
            linkedin_username: LinkedIn username of the profile page to read; a full profile URL is accepted too
                (e.g., "stickerdaniel", "williamhgates")
            ctx: FastMCP context for progress reporting

        Returns:
            Dict with url and sidebar_profiles mapping section key to a list of
            /in/username/ paths. Only sections present on the page are included.
        """
        linkedin_username = normalize_person_identifier(linkedin_username)
        extractor = await get_ready_extractor(ctx, tool_name="get_sidebar_profiles")
        logger.info("Getting sidebar profiles for: %s", linkedin_username)

        await ctx.report_progress(
            progress=0, total=100, message="Extracting sidebar profiles"
        )

        result = await extractor.get_sidebar_profiles(linkedin_username)

        await ctx.report_progress(progress=100, total=100, message="Complete")

        return result

    @mcp.tool(
        timeout=tool_timeout,
        title="Get My Profile",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"person"},
    )
    @tool_errors
    async def get_my_profile(
        ctx: Context,
        sections: str | None = None,
        max_scrolls: Annotated[int, Field(ge=1, le=50)] | None = None,
    ) -> dict[str, Any]:
        """
        Get the authenticated user's own LinkedIn profile.

        Navigates to /in/me/ and resolves the redirect to obtain the real
        username before reading the profile, so the url field in the result is the actual
        profile URL (e.g. linkedin.com/in/johndoe/) rather than /in/me/.

        Args:
            ctx: FastMCP context for progress reporting
            sections: Comma-separated list of extra sections to read.
                The main profile page is always included.
                Available sections: experience, education, interests, honors, volunteering, languages, certifications, skills, projects, contact_info, posts
                Examples: "experience,education", "contact_info", "skills,projects"
                Default (None) reads only the main profile page.
            max_scrolls: Maximum pagination attempts per section (same as get_person_profile).

        Returns:
            Dict with url, sections (name -> raw text), and optional references and section_errors.
            The url field reflects the resolved profile URL, revealing the real username.
            Sections may be absent if extraction yielded no content for that page.
            section_errors.skills.error_type "list_incomplete" means the skills
            list did not show its end, because max_scrolls ran out or LinkedIn
            throttled a request. The text is kept but may be incomplete.
            section_errors.main_profile.error_type "page_incomplete" means the
            main page was still loading its cards when the read stopped. The
            text is kept but may be incomplete; calling again may return more.
            contact_info is read only from an accepted contact-overlay root. If no such root
            is found, the section is omitted and section_errors explains the failure;
            underlying profile text and links are never substituted. Existing suspected
            rate-limit retry and stop behavior is retained.
            Includes unknown_sections when unrecognised names are passed.
            When the posts section is included, references["posts"] may carry
            kind "feed_post" permalinks read from the page's payload responses
            (/feed/update/<urn>/ or /posts/<slug>, both valid permalinks). They
            are not aligned to post order and may include posts quoted or
            reshared on the page.
        """
        extractor = await get_ready_extractor(ctx, tool_name="get_my_profile")
        requested, unknown = parse_person_sections(sections)

        logger.info("Reading own profile (sections=%s)", sections)

        cb = MCPContextProgressCallback(ctx)
        result = await extractor.get_my_profile(
            sections=requested,
            callbacks=cb,
            max_scrolls=max_scrolls,
        )

        if unknown:
            result["unknown_sections"] = unknown

        return result
