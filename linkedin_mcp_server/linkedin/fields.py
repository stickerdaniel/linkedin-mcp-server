"""Section config dicts controlling which LinkedIn pages are visited during a read."""

from dataclasses import dataclass

import logging

from linkedin_mcp_server.linkedin.capture import CaptureMode, CapturePlan

logger = logging.getLogger(__name__)

# Maps section name -> (url_suffix, is_overlay)
PERSON_SECTIONS: dict[str, tuple[str, bool]] = {
    "main_profile": ("/", False),
    "experience": ("/details/experience/", False),
    "education": ("/details/education/", False),
    "interests": ("/details/interests/", False),
    "honors": ("/details/honors/", False),
    "volunteering": ("/details/volunteering-experiences/", False),
    "languages": ("/details/languages/", False),
    "certifications": ("/details/certifications/", False),
    "skills": ("/details/skills/", False),
    "projects": ("/details/projects/", False),
    "contact_info": ("/overlay/contact-info/", True),
    "posts": ("/recent-activity/all/", False),
}

COMPANY_SECTIONS: dict[str, tuple[str, bool]] = {
    "about": ("/about/", False),
    "posts": ("/posts/", False),
    "jobs": ("/jobs/", False),
}


@dataclass(frozen=True)
class _SectionSpec:
    name: str
    suffix: str
    plan: CapturePlan


_PERSON_SECTION_MODES = {
    # The main page loads its cards (About, Activity, ...) after first paint.
    "main_profile": CaptureMode.SETTLE,
    "experience": CaptureMode.DETAILS,
    "education": CaptureMode.DETAILS,
    "interests": CaptureMode.DETAILS,
    "honors": CaptureMode.DETAILS,
    "volunteering": CaptureMode.DETAILS,
    "languages": CaptureMode.DETAILS,
    "certifications": CaptureMode.DETAILS,
    # The skills list loads only on a real wheel event (issue #590).
    "skills": CaptureMode.DETAILS | CaptureMode.WHEEL_LOAD,
    "projects": CaptureMode.DETAILS,
    "contact_info": CaptureMode.OVERLAY,
    # Posts pages render no permalink anchor per post; the permalinks come
    # from the payload responses, as on the content-search tab (issue #788).
    "posts": CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS,
}
_COMPANY_SECTION_MODES = {"posts": CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS}


def _person_section_specs(
    sections: dict[str, tuple[str, bool]],
    max_scrolls: int | None = None,
) -> tuple[_SectionSpec, ...]:
    return tuple(
        _SectionSpec(
            name,
            suffix,
            CapturePlan(
                CaptureMode.OVERLAY
                if is_overlay
                else _PERSON_SECTION_MODES.get(name, CaptureMode.STANDARD),
                max_scrolls,
            ),
        )
        for name, (suffix, is_overlay) in sections.items()
    )


def _company_section_specs(
    sections: dict[str, tuple[str, bool]] = COMPANY_SECTIONS,
    max_scrolls: int | None = None,
) -> tuple[_SectionSpec, ...]:
    return tuple(
        _SectionSpec(
            name,
            suffix,
            CapturePlan(
                CaptureMode.OVERLAY
                if is_overlay
                else _COMPANY_SECTION_MODES.get(name, CaptureMode.STANDARD),
                max_scrolls,
            ),
        )
        for name, (suffix, is_overlay) in sections.items()
    )


def parse_person_sections(
    sections: str | None,
) -> tuple[set[str], list[str]]:
    """Parse comma-separated section names into a set of requested sections.

    "main_profile" is always included. Empty/None returns {"main_profile"} only.
    Unknown section names are logged as warnings and returned.

    Returns:
        Tuple of (requested_sections, unknown_section_names).
    """
    requested: set[str] = {"main_profile"}
    unknown: list[str] = []
    if not sections:
        return requested, unknown
    for name in sections.split(","):
        name = name.strip().lower()
        if not name:
            continue
        if name in PERSON_SECTIONS:
            requested.add(name)
        else:
            unknown.append(name)
            logger.warning(
                "Unknown person section %r ignored. Valid: %s",
                name,
                ", ".join(sorted(PERSON_SECTIONS)),
            )
    return requested, unknown


def parse_company_sections(
    sections: str | None,
) -> tuple[set[str], list[str]]:
    """Parse comma-separated section names into a set of requested sections.

    "about" is always included. Empty/None returns {"about"} only.
    Unknown section names are logged as warnings and returned.

    Returns:
        Tuple of (requested_sections, unknown_section_names).
    """
    requested: set[str] = {"about"}
    unknown: list[str] = []
    if not sections:
        return requested, unknown
    for name in sections.split(","):
        name = name.strip().lower()
        if not name:
            continue
        if name in COMPANY_SECTIONS:
            requested.add(name)
        else:
            unknown.append(name)
            logger.warning(
                "Unknown company section %r ignored. Valid: %s",
                name,
                ", ".join(sorted(COMPANY_SECTIONS)),
            )
    return requested, unknown
