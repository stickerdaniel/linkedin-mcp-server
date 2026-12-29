"""Workflow tests for linkedin_mcp_server.linkedin.post_formatter."""

from __future__ import annotations

from linkedin_mcp_server.linkedin.post_formatter import (
    LINKEDIN_POST_MAX_CHARS,
    build_raw_post,
    format_linkedin_post,
    to_unicode_bold,
    to_unicode_italic,
)


def test_link_urls_with_underscores_are_not_mangled() -> None:
    raw = "Check [docs](https://example.com/a__b__c) and https://example.com/x_y_z."
    unicode_res = format_linkedin_post(raw, style="unicode")
    plain_res = format_linkedin_post(raw, style="plain")

    assert "docs (https://example.com/a__b__c)" in unicode_res.formatted_text
    assert "https://example.com/x_y_z." in unicode_res.formatted_text
    assert "docs (https://example.com/a__b__c)" in plain_res.formatted_text
    assert "https://example.com/x_y_z." in plain_res.formatted_text


def test_build_raw_post_keeps_literal_dashes_and_exact_length() -> None:
    # A 3-char '---' stays 3 chars (not expanded to a 10-char rule).
    raw = "---\n" + ("a" * (LINKEDIN_POST_MAX_CHARS - 4))
    assert len(raw) == LINKEDIN_POST_MAX_CHARS

    res = build_raw_post(raw)
    assert res.within_limit is True
    assert res.character_count == LINKEDIN_POST_MAX_CHARS
    assert res.formatted_text.startswith("---\n")
    assert to_unicode_bold("a") not in res.formatted_text


def test_bold_link_and_bold_bare_url_preserve_destination() -> None:
    bold_link = format_linkedin_post("**[docs](https://example.com)**")
    assert "\x00" not in bold_link.formatted_text
    assert "\ue000" not in bold_link.formatted_text
    assert (
        f"{to_unicode_bold('docs')} (https://example.com)" == bold_link.formatted_text
    )

    bold_url_plain = format_linkedin_post("**See https://example.com**", style="plain")
    assert bold_url_plain.formatted_text == "See https://example.com"

    bold_url_unicode = format_linkedin_post(
        "**See https://example.com**", style="unicode"
    )
    assert (
        bold_url_unicode.formatted_text
        == f"{to_unicode_bold('See')} https://example.com"
    )

    trailing_underscores = "https://example.com/alpha_ and https://example.com/beta_"
    assert format_linkedin_post(trailing_underscores, style="plain").formatted_text == (
        trailing_underscores
    )
    assert (
        format_linkedin_post(trailing_underscores, style="unicode").formatted_text
        == trailing_underscores
    )

    earlier_url = "https://example.com/a__b and __See https://example.com/docs__"
    assert format_linkedin_post(earlier_url, style="plain").formatted_text == (
        "https://example.com/a__b and See https://example.com/docs"
    )

    triple_underscore = "___See https://example.com/docs___"
    assert format_linkedin_post(triple_underscore, style="plain").formatted_text == (
        "See https://example.com/docs"
    )

    earlier_italics = "_Heads up_ and _read https://example.com/x_"
    assert format_linkedin_post(earlier_italics, style="plain").formatted_text == (
        "Heads up and read https://example.com/x"
    )
    assert format_linkedin_post(earlier_italics, style="unicode").formatted_text == (
        f"{to_unicode_italic('Heads up')} and {to_unicode_italic('read')} https://example.com/x"
    )

    nested_stars = "**Bold *italic*** and **read https://example.com/docs**"
    assert format_linkedin_post(nested_stars, style="plain").formatted_text == (
        "Bold italic and read https://example.com/docs"
    )

    stray_underscore = "Use foo_ then _see https://example.com/docs_"
    assert format_linkedin_post(stray_underscore, style="plain").formatted_text == (
        "Use foo_ then see https://example.com/docs"
    )

    standalone_underscore = "Use _ as a separator in https://example.com/foo_"
    assert (
        format_linkedin_post(standalone_underscore, style="plain").formatted_text
        == standalone_underscore
    )

    italic_url = "_https://example.com/docs_"
    assert (
        format_linkedin_post(italic_url, style="plain").formatted_text
        == "https://example.com/docs"
    )
    assert (
        format_linkedin_post(italic_url, style="unicode").formatted_text
        == "https://example.com/docs"
    )
