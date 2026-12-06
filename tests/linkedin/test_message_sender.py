"""Tests for the browser-UI message sender."""

from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncio
import gc
import logging
import math

import anyio
from patchright.async_api import Error as PatchrightError
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

import pytest

from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.linkedin import contracts
from linkedin_mcp_server.linkedin import message_sender as message_sender_module
from linkedin_mcp_server.linkedin.message_sender import (
    MessageSender,
    _MESSAGE_COMPOSER_OWNER_JS,
    _MESSAGE_COMPOSER_SUBMIT_READY_JS,
    _MESSAGE_CONFIRMATION_DISPOSE_JS,
    _MESSAGE_CONFIRMATION_PREPARE_JS,
    _MESSAGE_CONFIRMATION_READY_JS,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession


def _sender(page) -> MessageSender:
    session = PageSession(page)
    return MessageSender(session, PageNavigator(session))


class TestMessageTargetUrls:
    @pytest.mark.parametrize("path", ["/messaging/compose/", "/messaging/thread/new/"])
    def test_compose_confirmation_has_no_thread_id(self, path):
        confirmation = message_sender_module._confirmation_from_snapshot({"path": path})

        assert confirmation is not None
        assert confirmation.thread_id is None

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "https://www.linkedin.com/messaging/compose/?recipient=ACoAAB",
                "ACoAAB",
            ),
            (
                "https://de.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&profileUrn=urn%3Ali%3Afsd_profile%3AACoAAB",
                "ACoAAB",
            ),
            (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&recipient=ACoAAB",
                "ACoAAB",
            ),
            ("http://www.linkedin.com/messaging/compose/?recipient=ACoAAB", None),
            ("https://evil.example/messaging/compose/?recipient=ACoAAB", None),
            ("//evil.example/messaging/compose/?recipient=ACoAAB", None),
            ("https://user@www.linkedin.com/messaging/compose/?recipient=ACoAAB", None),
            ("https://www.linkedin.com:444/messaging/compose/?recipient=ACoAAB", None),
            ("https://www.linkedin.com/jobs/?recipient=ACoAAB", None),
            (
                "https://www.linkedin.com/messaging/compose/?recipient=ACoAAB#draft",
                None,
            ),
            ("https://www.linkedin.com/messaging/compose/?recipient=ACoAAB\n", None),
            ("https://www.linkedin.com/messaging/compose/?recipient=", None),
            (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&recipient=OTHER",
                None,
            ),
            (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&profileUrn=urn%3Ali%3Afsd_profile%3AOTHER",
                None,
            ),
            (
                "https://www.linkedin.com/messaging/compose/?profileUrn=malformed%3Aurn",
                None,
            ),
        ],
    )
    def test_compose_url_requires_one_linkedin_recipient(self, url, expected):
        assert message_sender_module._profile_urn_from_compose_url(url) == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://www.linkedin.com/in/testuser/", "/in/testuser/"),
            ("https://de.linkedin.com/in/testuser/", "/in/testuser/"),
            ("http://www.linkedin.com/in/testuser/", None),
            ("https://evil.example/in/testuser/", None),
            ("https://user@www.linkedin.com/in/testuser/", None),
            ("https://www.linkedin.com:444/in/testuser/", None),
            ("https://www.linkedin.com/in/testuser/edit/intro/", None),
            ("https://www.linkedin.com/in/testuser%2Fedit/", None),
            ("https://www.linkedin.com/in/testuser/?trk=profile", None),
            # The 2026 profile page lands on these flags; they are the only queries allowed.
            (
                "https://www.linkedin.com/in/testuser/?isSelfProfile=false",
                "/in/testuser/",
            ),
            (
                # Viewing your own profile (e.g. via /in/me/) lands on this flag.
                "https://www.linkedin.com/in/testuser/?isSelfProfile=true",
                "/in/testuser/",
            ),
            ("https://www.linkedin.com/in/testuser/?isSelfProfile=false&trk=x", None),
            ("https://www.linkedin.com/in/testuser/#details", None),
        ],
    )
    def test_profile_url_requires_exact_linkedin_profile(self, url, expected):
        assert message_sender_module._profile_path_from_url(url) == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://www.linkedin.com/messaging/compose/", True),
            (
                "https://www.linkedin.com/messaging/compose/?recipient=ACoAAB",
                True,
            ),
            (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&recipient=ACoAAB&"
                "profileUrn=urn%3Ali%3Afsd_profile%3AACoAAB",
                True,
            ),
            ("https://de.linkedin.com/messaging/thread/2-abc/", True),
            (
                "https://www.linkedin.com/messaging/thread/2-abc/"
                "?recipient=ACoAAB&profileUrn=urn%3Ali%3Afsd_profile%3AACoAAB",
                True,
            ),
            (
                "https://www.linkedin.com/messaging/compose/?recipient=OTHER",
                False,
            ),
            (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&recipient=OTHER",
                False,
            ),
            (
                "https://www.linkedin.com/messaging/compose/?profileUrn=",
                False,
            ),
            (
                "https://www.linkedin.com/messaging/thread/2-abc/"
                "?recipient=ACoAAB&recipient=OTHER",
                False,
            ),
            (
                "https://www.linkedin.com/messaging/thread/2-abc/?profileUrn=",
                False,
            ),
            ("http://www.linkedin.com/messaging/compose/", False),
            ("https://evil.example/messaging/compose/", False),
            ("https://user@www.linkedin.com/messaging/thread/2-abc/", False),
            ("https://www.linkedin.com:444/messaging/compose/", False),
            ("https://www.linkedin.com/messaging/compose/#draft", False),
            ("https://www.linkedin.com/messaging/thread/2-abc%2Fother/", False),
            # Measured live: LinkedIn redirects an existing conversation to a
            # padded base64url id, and the padding reaches the path unescaped.
            (
                "https://www.linkedin.com/messaging/thread/"
                "2-ZDBkMjZiY2UtNjQwYi00NzczLWIxYWYtNTczZTZhZDkzMzQ4XzEwMA==/",
                True,
            ),
            ("https://www.linkedin.com/feed/", False),
        ],
    )
    def test_final_url_requires_safe_messaging_path(self, url, expected):
        assert (
            message_sender_module._message_page_url_is_safe(url, "ACoAAB") is expected
        )


class TestReadProfileMessageTarget:
    async def test_accepts_safe_final_vanity_redirect(self, mock_page):
        mock_page.evaluate = AsyncMock(
            return_value={
                "status": "resolved",
                "pageUrl": "https://www.linkedin.com/in/canonical-user/",
                "displayName": "Test User",
                "composeHrefs": [
                    "/messaging/compose/?recipient=ACoAAB&"
                    "profileUrn=urn%3Ali%3Afsd_profile%3AACoAAB"
                ],
            }
        )

        resolution = await _sender(mock_page)._read_profile_message_target()

        assert resolution.status == "resolved"
        assert resolution.target is not None
        assert resolution.target.profile_path == "/in/canonical-user/"
        assert resolution.target.profile_urn == "ACoAAB"

    @pytest.mark.parametrize("status", ["resolved", "unavailable"])
    async def test_a_profile_that_became_a_portal_names_the_landing(
        self, mock_page, status
    ):
        # Read as a failed recipient, the redirect would be hidden as a profile
        # without a Message action.
        from linkedin_mcp_server.core.exceptions import OffLinkedInLandingError

        mock_page.evaluate = AsyncMock(
            return_value={
                "status": status,
                "pageUrl": "https://portal.invalid/interstitial",
                "composeHrefs": ["/messaging/compose/?recipient=ACoAAB"],
            }
        )

        with pytest.raises(OffLinkedInLandingError, match="https://portal.invalid"):
            await _sender(mock_page)._read_profile_message_target()


class TestSendMessage:
    @pytest.mark.parametrize("message", ["", " \t\n"], ids=["empty", "whitespace"])
    async def test_blank_message_is_rejected_before_browser_interaction(
        self, mock_page, message
    ):
        sender = _sender(mock_page)
        keyboard = MagicMock()
        mock_page.keyboard = keyboard

        with patch.object(
            PageNavigator, "_navigate_to_page", new_callable=AsyncMock
        ) as navigate:
            result = await sender.send_message("testuser", message, confirm_send=True)

        # Not `message_unavailable`: that status is about the recipient and
        # tells a caller to move on, while this one is about their own input.
        assert result == {
            "url": "https://www.linkedin.com/in/testuser/",
            "status": "invalid_message",
            "message": "Message must contain non-whitespace characters.",
            "recipient_selected": False,
            "sent": False,
            "retry_safe": True,
        }
        navigate.assert_not_awaited()
        mock_page.evaluate.assert_not_awaited()
        keyboard.type.assert_not_called()
        keyboard.press.assert_not_called()

    async def test_path_profile_urn_is_rejected_before_navigation(self, mock_page):
        sender = _sender(mock_page)

        with patch.object(
            PageNavigator, "_navigate_to_page", new_callable=AsyncMock
        ) as navigate:
            with pytest.raises(InvalidReferenceError, match="profile_urn"):
                await sender.send_message(
                    "testuser",
                    "Hello!",
                    confirm_send=False,
                    profile_urn="/feed/",
                )

        navigate.assert_not_awaited()

    @pytest.mark.parametrize(
        "message",
        ["First\tSecond", "First\x7fSecond", "First\u2028Second"],
        ids=["tab", "del", "line-separator"],
    )
    async def test_control_message_is_rejected_before_browser_interaction(
        self, mock_page, message
    ):
        sender = _sender(mock_page)
        mock_page.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())

        with patch.object(
            PageNavigator, "_navigate_to_page", new_callable=AsyncMock
        ) as navigate:
            result = await sender.send_message("testuser", message, confirm_send=True)

        assert result["status"] == "invalid_message"
        assert result["message"] == (
            "Message must not contain control characters other than line breaks."
        )
        assert result["retry_safe"] is True
        navigate.assert_not_awaited()
        mock_page.evaluate.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_unavailable_message_action_returns_connection_handoff(
        self, mock_page
    ):
        sender = _sender(mock_page)
        mock_page.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())

        with (
            patch.object(
                PageNavigator, "_navigate_to_page", new_callable=AsyncMock
            ) as navigate,
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(
                sender,
                "_read_profile_message_target",
                new_callable=AsyncMock,
                return_value=message_sender_module._ProfileMessageTargetResolution(
                    "unavailable"
                ),
            ),
            patch.object(
                sender, "_wait_for_message_surface", new_callable=AsyncMock
            ) as surface,
            patch.object(
                sender, "_read_message_composer_state", new_callable=AsyncMock
            ) as state,
            patch.object(
                sender,
                "_focus_verified_message_editor",
                new_callable=AsyncMock,
            ) as focus,
            patch.object(
                sender, "_submit_verified_message", new_callable=AsyncMock
            ) as submit,
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result == {
            "url": "https://www.linkedin.com/in/testuser/",
            "status": "message_unavailable",
            "message": (
                "LinkedIn did not expose a normal Message action for this profile. "
                "Use connect_with_person first, then retry only after the connection "
                "request is accepted."
            ),
            "recipient_selected": False,
            "sent": False,
            "retry_safe": True,
        }
        navigate.assert_awaited_once_with("https://www.linkedin.com/in/testuser/")
        surface.assert_not_awaited()
        state.assert_not_awaited()
        focus.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_unresolved_profile_target_is_not_connection_handoff(self, mock_page):
        sender = _sender(mock_page)
        with (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(
                sender,
                "_read_profile_message_target",
                new_callable=AsyncMock,
                return_value=message_sender_module._ProfileMessageTargetResolution(
                    "failed"
                ),
            ),
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        assert "connect_with_person" not in result["message"]
        assert result["retry_safe"] is True

    @staticmethod
    def _target():
        return message_sender_module._ProfileMessageTarget(
            profile_path="/in/testuser/",
            profile_urn="ACoAAB",
            compose_url=(
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&profileUrn=urn%3Ali%3Afsd_profile%3AACoAAB"
            ),
            display_name="Test User",
        )

    @staticmethod
    def _patch_to_composer(
        sender,
        mock_page,
        *,
        states=None,
        submission="clicked",
        write_result="written",
    ):
        target = TestSendMessage._target()
        mock_page.url = "https://www.linkedin.com/messaging/compose/?recipient=ACoAAB"
        mock_page.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())
        owner = MagicMock()
        owner.as_element.return_value = owner
        owner.evaluate = AsyncMock(return_value="ready")
        owner.dispose = AsyncMock()
        mock_page.evaluate_handle = AsyncMock(return_value=owner)

        # An empty composer is the ordinary precondition for sending, so a
        # state that says nothing about it means empty. A case about a draft
        # still standing in the editor says `"empty": False` and gets it.
        def with_empty(state):
            if not isinstance(state, dict):
                return state
            return {
                "empty": True,
                "submitCount": 1,
                "submitUsable": True,
                **state,
            }

        if callable(states):
            inner = states

            async def states(*args, **kwargs):
                return with_empty(await inner(*args, **kwargs))
        elif states is not None:
            states = [with_empty(state) for state in states]
        return (
            target,
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(
                sender,
                "_read_profile_message_target",
                new_callable=AsyncMock,
                return_value=message_sender_module._ProfileMessageTargetResolution(
                    "resolved", target
                ),
            ),
            patch.object(
                sender,
                "_wait_for_message_surface",
                new_callable=AsyncMock,
                return_value="composer",
            ),
            patch.object(
                sender,
                "_read_message_composer_state",
                new_callable=AsyncMock,
                side_effect=states or None,
                return_value={
                    "status": "valid",
                    "active": False,
                    "empty": True,
                    "submitCount": 1,
                    "submitUsable": True,
                },
            ),
            patch.object(
                sender,
                "_write_verified_message",
                new_callable=AsyncMock,
                return_value=write_result,
            ),
            patch.object(
                sender,
                "_submit_verified_message",
                new_callable=AsyncMock,
                return_value=submission,
            ),
            patch(
                "linkedin_mcp_server.linkedin.message_sender.asyncio.sleep",
                new_callable=AsyncMock,
            ),
            patch.object(
                sender,
                "_prepare_message_confirmation",
                new_callable=AsyncMock,
                return_value="confirmation-token",
            ),
            patch.object(
                sender,
                "_message_send_confirmed",
                new_callable=AsyncMock,
                return_value=message_sender_module._SendConfirmation(thread_id=None),
            ),
        )

    async def test_dry_run_returns_before_focus_or_text_entry(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as focus,
            patches[7] as submit,
            patches[8],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=False)

        assert result["status"] == "confirmation_required"
        assert result["recipient_selected"] is True
        focus.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()

    async def test_rejects_supplied_urn_before_compose_navigation(self, mock_page):
        sender = _sender(mock_page)
        target = self._target()
        with (
            patch.object(
                PageNavigator, "_navigate_to_page", new_callable=AsyncMock
            ) as navigate,
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(
                sender,
                "_read_profile_message_target",
                new_callable=AsyncMock,
                return_value=message_sender_module._ProfileMessageTargetResolution(
                    "resolved", target
                ),
            ),
        ):
            result = await sender.send_message(
                "testuser",
                "Hello!",
                confirm_send=True,
                profile_urn="OTHER",
            )

        assert result["status"] == "recipient_resolution_failed"
        navigate.assert_awaited_once_with("https://www.linkedin.com/in/testuser/")

    async def test_rejects_foreign_url_recipient_after_navigation(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        mock_page.url = "https://www.linkedin.com/messaging/compose/?recipient=OTHER"
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4] as surface,
            patches[5] as state,
            patches[6] as focus,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        surface.assert_not_awaited()
        state.assert_not_awaited()
        focus.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()

    async def test_rejects_contradictory_url_before_focus(self, mock_page):
        sender = _sender(mock_page)

        async def change_url_after_initial_state(_target):
            mock_page.url = (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&recipient=OTHER"
            )
            return {"status": "valid", "active": False}

        patches = self._patch_to_composer(
            sender,
            mock_page,
            states=change_url_after_initial_state,
        )
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5] as state,
            patches[6] as focus,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        state.assert_awaited_once()
        focus.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()

    async def test_rejects_foreign_url_recipient_before_text_entry(self, mock_page):
        sender = _sender(mock_page)
        state_calls = 0

        async def change_url_during_prefocus_state(_target):
            nonlocal state_calls
            state_calls += 1
            if state_calls == 2:
                mock_page.url = (
                    "https://www.linkedin.com/messaging/compose/?recipient=OTHER"
                )
            return {"status": "valid", "active": state_calls > 1}

        patches = self._patch_to_composer(
            sender,
            mock_page,
            states=change_url_during_prefocus_state,
        )
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as focus,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        focus.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()

    async def test_queryless_route_switch_during_surface_wait_fails_closed(
        self, mock_page
    ):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        alice_route = "https://www.linkedin.com/messaging/thread/ALICE/"
        bob_route = "https://www.linkedin.com/messaging/thread/BOB/"
        mock_page.url = alice_route

        async def switch_route(_target):
            mock_page.url = bob_route
            return "composer"

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4] as surface,
            patches[5] as state,
            patches[6] as write,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            surface.side_effect = switch_route
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        assert result["retry_safe"] is True
        assert result["url"] == bob_route
        state.assert_not_awaited()
        write.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_queryless_route_is_captured_before_owner_resolution(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        alice_route = "https://www.linkedin.com/messaging/thread/ALICE/"
        bob_route = "https://www.linkedin.com/messaging/thread/BOB/"
        mock_page.url = alice_route

        async def switch_route(target, *, expected_route):
            assert target == self._target()
            assert expected_route == alice_route
            mock_page.url = bob_route
            return None

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
            patch.object(
                sender,
                "_resolve_message_owner",
                new_callable=AsyncMock,
                side_effect=switch_route,
            ) as resolve_owner,
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        assert result["retry_safe"] is True
        resolve_owner.assert_awaited_once_with(
            self._target(), expected_route=alice_route
        )
        write.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_rejects_contradictory_url_before_submission(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)

        async def change_url_during_write(message, *, target, owner):
            assert message == "Hello!"
            assert target == self._target()
            assert owner is mock_page.evaluate_handle.return_value
            mock_page.url = (
                "https://www.linkedin.com/messaging/compose/"
                "?recipient=ACoAAB&profileUrn=urn%3Ali%3Afsd_profile%3AOTHER"
            )
            return "invalid"

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            write.side_effect = change_url_during_write
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        write.assert_awaited_once()
        mock_page.keyboard.type.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_refuses_a_composer_that_already_holds_a_draft(self, mock_page):
        """A draft in the editor is not ours to send, and not ours to clear."""
        sender = _sender(mock_page)
        patches = self._patch_to_composer(
            sender,
            mock_page,
            # The recipient check first, then the read taken immediately
            # before focus: that one still finds the author's draft.
            states=[
                {"status": "valid", "active": False},
                {"status": "valid", "active": False, "empty": False},
            ],
        )
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as focus,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "composer_occupied"
        assert result["sent"] is False
        # Nothing is typed, nothing is submitted, and the draft is left where
        # its author put it.
        focus.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_rejects_recipient_change_before_focus(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(
            sender,
            mock_page,
            states=[
                {"status": "valid", "active": False},
                {"status": "recipient_mismatch", "active": False},
            ],
        )
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as focus,
            patches[7],
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "compose_interact_failed"
        focus.assert_not_awaited()
        mock_page.keyboard.type.assert_not_awaited()

    async def test_rejects_editor_change_before_text_entry(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(
            sender,
            mock_page,
            states=[
                {"status": "valid", "active": False},
                {"status": "valid", "active": False},
            ],
            write_result="invalid",
        )
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patch.object(
                sender,
                "_prepare_message_confirmation",
                new_callable=AsyncMock,
                return_value=0,
            ),
            patch.object(
                sender,
                "_message_send_confirmed",
                new_callable=AsyncMock,
                return_value=message_sender_module._SendConfirmation(thread_id=None),
            ),
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "compose_interact_failed"
        mock_page.keyboard.type.assert_not_awaited()

    async def test_missing_owner_is_retryable_before_dispatch(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        owner = mock_page.evaluate_handle.return_value
        owner.as_element.return_value = None
        with ExitStack() as stack:
            entered = [stack.enter_context(item) for item in patches[1:]]
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "recipient_resolution_failed"
        assert result["sent"] is False
        assert result["retry_safe"] is True
        entered[6].assert_not_awaited()
        owner.dispose.assert_awaited_once_with()

    async def test_rejects_ambiguous_submit_after_text_entry(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page, submission="invalid")
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7],
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "send_unavailable"
        assert result["retry_safe"] is True
        write.assert_awaited_once()
        mock_page.keyboard.type.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_disabled_pinned_submit_cleans_before_retryable_failure(
        self, mock_page
    ):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        owner = mock_page.evaluate_handle.return_value
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7] as submit,
            patches[8],
            patches[9] as prepare,
            patches[10],
            patch.object(
                sender,
                "_wait_for_verified_submit",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch.object(
                sender, "_cleanup_owned_message", new_callable=AsyncMock
            ) as cleanup,
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "send_unavailable"
        assert result["retry_safe"] is True
        write.assert_awaited_once()
        prepare.assert_not_awaited()
        submit.assert_not_awaited()
        cleanup.assert_awaited_once_with("Hello!", owner)

    @pytest.mark.parametrize(
        ("submit_count", "submit_usable"),
        [(0, False), (2, False)],
        ids=["missing", "ambiguous"],
    )
    async def test_only_one_active_submit_path_can_send(
        self, mock_page, submit_count, submit_usable
    ):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(
            sender,
            mock_page,
            states=[
                {"status": "valid"},
                {
                    "status": "valid",
                    "submitCount": submit_count,
                    "submitUsable": submit_usable,
                },
            ],
        )
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "send_unavailable"
        assert result["retry_safe"] is True
        write.assert_not_awaited()
        submit.assert_not_awaited()
        mock_page.keyboard.press.assert_not_awaited()

    async def test_observer_is_prepared_after_typing_and_before_submission(
        self, mock_page
    ):
        """The mutation observer starts immediately before the only submit."""
        sender = _sender(mock_page)
        steps: list[str] = []
        patches = self._patch_to_composer(sender, mock_page)

        async def write(message, *, target, owner):
            assert message == "Hello!"
            assert target == self._target()
            assert owner is mock_page.evaluate_handle.return_value
            steps.append("write")
            return "written"

        async def prepare(message, *, target, owner):
            assert message == "Hello!"
            assert target == self._target()
            assert owner is mock_page.evaluate_handle.return_value
            steps.append("prepare")
            return "confirmation-token"

        async def submit(message, *, target, owner):
            assert message == "Hello!"
            assert target == self._target()
            assert owner is mock_page.evaluate_handle.return_value
            steps.append("submit")
            return "clicked"

        async def confirmed(message, *, target, owner, confirmation, reply_deadline):
            assert isinstance(reply_deadline, float)
            assert message == "Hello!"
            assert target == self._target()
            assert owner is mock_page.evaluate_handle.return_value
            steps.append(f"confirm:{confirmation}")
            return message_sender_module._SendConfirmation(thread_id=None)

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patch.object(
                sender,
                "_write_verified_message",
                new_callable=AsyncMock,
                side_effect=write,
            ),
            patch.object(
                sender,
                "_submit_verified_message",
                new_callable=AsyncMock,
                side_effect=submit,
            ),
            patches[8],
            patch.object(
                sender,
                "_prepare_message_confirmation",
                new_callable=AsyncMock,
                side_effect=prepare,
            ),
            patch.object(
                sender,
                "_message_send_confirmed",
                new_callable=AsyncMock,
                side_effect=confirmed,
            ),
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "sent"
        assert steps == [
            "write",
            "prepare",
            "submit",
            "confirm:confirmation-token",
        ]

    async def test_every_step_receives_the_normalized_message(self, mock_page):
        """The editor is written, checked and confirmed with one text."""
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        owner = mock_page.evaluate_handle.return_value
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7] as submit,
            patches[8],
            patches[9] as prepare,
            patches[10] as confirmed,
        ):
            result = await sender.send_message(
                "testuser", "First\r\n \r\nSecond\n", confirm_send=True
            )

        assert result["status"] == "sent"
        normalized = "First\n\nSecond"
        assert write.await_args.args[0] == normalized
        assert prepare.await_args.args[0] == normalized
        assert submit.await_args.args[0] == normalized
        assert confirmed.await_args.args[0] == normalized
        ready = [
            call.args[1]["message"]
            for call in owner.evaluate.await_args_list
            if call.args[0] is _MESSAGE_COMPOSER_SUBMIT_READY_JS
        ]
        assert ready == [normalized]

    async def test_pre_submit_cleanup_receives_the_normalized_message(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        owner = mock_page.evaluate_handle.return_value
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10],
            patch.object(
                sender,
                "_wait_for_verified_submit",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch.object(
                sender, "_cleanup_owned_message", new_callable=AsyncMock
            ) as cleanup,
        ):
            result = await sender.send_message(
                "testuser", "First\r\n \r\nSecond\n", confirm_send=True
            )

        assert result["status"] == "send_unavailable"
        submit.assert_not_awaited()
        cleanup.assert_awaited_once_with("First\n\nSecond", owner)

    async def test_interrupted_submission_is_not_a_failure(self, mock_page):
        """A click round trip can fail after dispatching the local event."""
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        visible = AsyncMock()

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7] as submit,
            patches[8],
            patches[9],
            patch.object(sender, "_message_send_confirmed", visible),
        ):
            submit.side_effect = PatchrightError("execution context was destroyed")
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "send_unconfirmed"
        assert result["sent"] is False
        assert result["retry_safe"] is False
        visible.assert_not_awaited()

    @pytest.mark.parametrize(
        "stage",
        ["dispatch", "confirmation", "owner-cleanup"],
    )
    async def test_cancellation_after_dispatch_is_logged(
        self, mock_page, caplog, stage
    ):
        """Cancellation in the destructive window leaves a warning behind."""
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        if stage == "owner-cleanup":
            mock_page.evaluate_handle.return_value.dispose = AsyncMock(
                side_effect=asyncio.CancelledError()
            )

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7] as submit,
            patches[8],
            patches[9],
            patches[10] as confirmed,
            caplog.at_level(
                logging.WARNING, logger="linkedin_mcp_server.linkedin.message_sender"
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            if stage == "dispatch":
                submit.side_effect = asyncio.CancelledError()
            elif stage == "confirmation":
                confirmed.side_effect = asyncio.CancelledError()
            await sender.send_message("testuser", "Hello!", confirm_send=True)

        # Cancellation has to keep propagating, or the surrounding scope
        # never unwinds. The warning names the duplicate-delivery risk that
        # the discarded result can no longer report.
        warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("retry may deliver the message twice" in w for w in warnings), (
            warnings
        )

    async def test_cancellation_while_writing_does_not_warn(self, mock_page, caplog):
        """Validated text cannot submit before the explicit submit path."""
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            caplog.at_level(
                logging.WARNING, logger="linkedin_mcp_server.linkedin.message_sender"
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            write.side_effect = asyncio.CancelledError()
            await sender.send_message("testuser", "Hello there!", confirm_send=True)

        warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert not any("retry may deliver the message twice" in w for w in warnings)

    async def test_ordinary_error_after_dispatch_still_answers(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10] as confirmed,
        ):
            confirmed.side_effect = RuntimeError("context destroyed")
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "send_unconfirmed"
        assert result["sent"] is False
        assert result["retry_safe"] is False

    async def test_owner_cleanup_runs_when_confirmation_cleanup_fails(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        owner = mock_page.evaluate_handle.return_value

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patch.object(
                sender,
                "_dispose_message_confirmation",
                new_callable=AsyncMock,
                side_effect=RuntimeError("cleanup failed"),
            ),
            patch.object(
                sender, "_dispose_message_owner", new_callable=AsyncMock
            ) as dispose_owner,
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        assert result["status"] == "send_unconfirmed"
        assert result["retry_safe"] is False
        dispose_owner.assert_awaited_once_with(owner)

    async def test_an_error_before_anything_can_submit_is_raised(self, mock_page):
        """Without a newline nothing has submitted yet, so the error is the answer.

        The pair to the case above. Reporting `send_unconfirmed` here would
        claim a duplicate-delivery risk that cannot exist and take the real
        error away from a caller who can simply retry.
        """
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)

        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6] as write,
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            pytest.raises(RuntimeError, match="page closed"),
        ):
            write.side_effect = RuntimeError("page closed")
            await sender.send_message("testuser", "Single line", confirm_send=True)

    async def test_send_unconfirmed_when_click_adds_nothing(self, mock_page):
        """A clicked Send button that changes nothing is not a sent message."""
        sender = _sender(mock_page)
        patches = self._patch_to_composer(sender, mock_page)
        with (
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patch.object(
                sender,
                "_prepare_message_confirmation",
                new_callable=AsyncMock,
                return_value=1,
            ),
            patch.object(
                sender,
                "_message_send_confirmed",
                new_callable=AsyncMock,
                return_value=False,
            ) as visible,
        ):
            result = await sender.send_message("testuser", "Hello!", confirm_send=True)

        # The click happened, so nothing here proves the message did not go
        # out. Answering "not sent" would invite a retry that delivers twice,
        # which is what `retry_safe` says and `sent` cannot.
        assert result["status"] == "send_unconfirmed"
        assert result["sent"] is False
        assert result["retry_safe"] is False
        visible.assert_awaited_once_with(
            "Hello!",
            target=self._target(),
            owner=mock_page.evaluate_handle.return_value,
            confirmation=1,
            reply_deadline=float("inf"),
        )


async def _stall(*_args, **_kwargs):
    await anyio.sleep_forever()


class _SkippedClock:
    """The running loop's clock, moved forward without the loop running.

    The loop reads real time plus every skip, so a deadline passes at once
    and its timer fires on the next iteration, while the work after it still
    has its share of the tool deadline in real time.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._real_time = loop.time
        self._skipped = 0.0

    def time(self) -> float:
        return self._real_time() + self._skipped

    def skip_to(self, moment: float) -> None:
        self._skipped += max(0.0, moment - self.time())

    async def stall(self, *_args: object, **_kwargs: object) -> None:
        """Stall past the innermost deadline without waiting for it."""
        self.skip_to(anyio.current_effective_deadline() + 0.001)
        await anyio.sleep_forever()


class TestSendMessageDeadline:
    """The tool's own deadline never takes the answer of a started send (#889).

    Driven through the in-memory MCP client, because the deadline is FastMCP's
    `anyio.fail_after()` around the tool, and what matters is what reaches the
    caller once it fires.
    """

    _TOOL_TIMEOUT = 0.5
    # For tests that stall on a skipped clock. With the `clock` fixture its
    # reply reserve is 10 s, of which a stalled disposal takes half: far more
    # than any host needs for the work after a stall, where 0.5 s left that
    # work about 80 ms of real time.
    _SKIPPED_TOOL_TIMEOUT = 60.0

    @pytest.fixture
    async def clock(self, monkeypatch) -> _SkippedClock:
        """A skipped clock, with the reserve a sixth of the tool deadline.

        The 5-second cap on the reserve would leave a stalled disposal's
        half of it, 2.5 s, to a host that can stall longer.
        """
        monkeypatch.setattr(
            message_sender_module, "_SEND_REPLY_RESERVE_SECONDS", math.inf
        )
        loop = asyncio.get_running_loop()
        clock = _SkippedClock(loop)
        monkeypatch.setattr(loop, "time", clock.time)
        return clock

    @pytest.fixture(autouse=True)
    def _without_collector_pauses(self):
        """Keep collector pauses out of the deadlines these tests measure.

        Collecting the heap earlier tests left behind can stop the event loop
        for longer than the whole reply reserve, and a test then ends at the
        tool deadline instead of the answer it checks.
        """
        enabled = gc.isenabled()
        gc.disable()
        try:
            yield
        finally:
            if enabled:
                gc.enable()

    @staticmethod
    async def _call(sender, monkeypatch, tool_timeout=_TOOL_TIMEOUT):
        from fastmcp import Client, FastMCP

        from linkedin_mcp_server.tools.messaging import register_messaging_tools

        monkeypatch.setattr(
            "linkedin_mcp_server.tools.messaging.get_ready_extractor",
            AsyncMock(return_value=SimpleNamespace(send_message=sender.send_message)),
        )
        mcp = FastMCP("test")
        register_messaging_tools(mcp, tool_timeout=tool_timeout)
        async with Client(mcp) as client:
            return await client.call_tool(
                "send_message",
                {
                    "linkedin_username": "testuser",
                    "message": "Hello!",
                    "confirm_send": True,
                },
                raise_on_error=False,
            )

    @staticmethod
    def _composer(stack, sender, mock_page):
        patches = TestSendMessage._patch_to_composer(sender, mock_page)
        # Index 8 replaces `asyncio.sleep` for the whole process, the MCP
        # session included; the submit wait it exists for answers at once here.
        for index in range(1, 6):
            stack.enter_context(patches[index])
        return SimpleNamespace(
            write=stack.enter_context(patches[6]),
            submit=stack.enter_context(patches[7]),
            prepare=stack.enter_context(patches[9]),
            confirmed=stack.enter_context(patches[10]),
        )

    @pytest.mark.parametrize("stage", ["dispatch", "confirmation"])
    async def test_a_stalled_send_answers_unconfirmed(
        self, mock_page, monkeypatch, clock, stage
    ):
        sender = _sender(mock_page)
        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            if stage == "dispatch":
                mocks.submit.side_effect = clock.stall
            else:
                mocks.confirmed.side_effect = clock.stall
            result = await self._call(
                sender, monkeypatch, tool_timeout=self._SKIPPED_TOOL_TIMEOUT
            )

        assert result.is_error is False, result.content
        assert result.structured_content is not None
        assert result.structured_content["status"] == "send_unconfirmed"
        assert result.structured_content["sent"] is False
        assert result.structured_content["retry_safe"] is False
        assert mocks.submit.call_count == 1

    @pytest.mark.parametrize("stage", ["cleanup", "notification"])
    async def test_a_stalled_ending_keeps_the_answer(
        self, mock_page, monkeypatch, clock, stage
    ):
        """Work after a confirmed send ends in time for the answer to leave.

        The cleanup cap is raised above the time left, so only the tool
        deadline can end a stalled cleanup in time.
        """
        from fastmcp import Context

        async def report_progress(self, progress, total=None, message=None):
            if progress == 100:
                await clock.stall()

        monkeypatch.setattr(
            message_sender_module, "_MESSAGE_CLEANUP_TIMEOUT_SECONDS", 3600.0
        )
        sender = _sender(mock_page)
        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            if stage == "cleanup":
                mock_page.evaluate_handle.return_value.dispose = AsyncMock(
                    side_effect=clock.stall
                )
            else:
                stack.enter_context(
                    patch.object(Context, "report_progress", report_progress)
                )
            result = await self._call(
                sender, monkeypatch, tool_timeout=self._SKIPPED_TOOL_TIMEOUT
            )

        assert result.is_error is False, result.content
        assert result.structured_content is not None
        assert result.structured_content["status"] == "sent"
        assert result.structured_content["sent"] is True
        assert mocks.submit.call_count == 1

    @pytest.mark.parametrize("stage", ["writing", "budget-spent"])
    async def test_a_deadline_before_dispatch_sends_nothing(
        self, mock_page, monkeypatch, stage
    ):
        """Nothing left the composer, so the timeout error is the answer.

        `budget-spent` ends preparation inside the reserve the send keeps for
        its answer: there is still time before the deadline, but not enough
        to confirm a click, so there is no click.
        """

        async def prepare(*_args, **_kwargs):
            deadline = anyio.current_effective_deadline()
            await anyio.sleep(deadline - anyio.current_time() - 0.02)
            return "confirmation-token"

        sender = _sender(mock_page)
        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            if stage == "writing":
                mocks.write.side_effect = _stall
            else:
                mocks.prepare.side_effect = prepare
            result = await self._call(sender, monkeypatch)

        assert result.is_error is True
        assert result.structured_content is None
        mocks.submit.assert_not_called()

    async def test_an_outside_cancellation_still_propagates(self, mock_page, caplog):
        """A client that cancels gets no answer, so the cancellation goes on."""
        sender = _sender(mock_page)
        confirming = anyio.Event()

        async def confirmed(*_args, **_kwargs):
            confirming.set()
            await anyio.sleep_forever()

        async def send():
            with anyio.fail_after(30):
                await sender.send_message("testuser", "Hello!", confirm_send=True)

        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            mocks.confirmed.side_effect = confirmed
            stack.enter_context(
                caplog.at_level(
                    logging.WARNING,
                    logger="linkedin_mcp_server.linkedin.message_sender",
                )
            )
            task = asyncio.create_task(send())
            await confirming.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert mocks.submit.call_count == 1
        warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("retry may deliver the message twice" in w for w in warnings)

    async def test_a_stalled_snapshot_read_is_unconfirmed(
        self, mock_page, monkeypatch, clock
    ):
        """The path is read after the click, so a stall there is unconfirmed."""
        handle = MagicMock()
        handle.json_value = AsyncMock(side_effect=clock.stall)
        handle.dispose = AsyncMock()
        mock_page.wait_for_function = AsyncMock(return_value=handle)
        sender = _sender(mock_page)

        async def confirmed(*args, **kwargs):
            return await MessageSender._message_send_confirmed(sender, *args, **kwargs)

        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            mocks.confirmed.side_effect = confirmed
            result = await self._call(
                sender, monkeypatch, tool_timeout=self._SKIPPED_TOOL_TIMEOUT
            )

        assert result.is_error is False, result.content
        assert result.structured_content is not None
        assert result.structured_content["status"] == "send_unconfirmed"
        assert result.structured_content["sent"] is False
        assert result.structured_content["retry_safe"] is False
        assert "thread_id" not in result.structured_content
        assert mocks.submit.call_count == 1
        handle.dispose.assert_awaited()

    async def test_a_stalled_read_and_disposal_stays_unconfirmed(
        self, mock_page, monkeypatch, clock
    ):
        """Disposal of a stalled read stays inside the tool deadline.

        The read is cancelled by the send budget, and disposal then runs in
        that cancelled scope. A bound taken there would outlast the deadline,
        and the client would get a bare timeout instead of this answer.

        The cleanup cap is raised above the reply reserve, as it is against
        the 0.5 s deadline, so only the tool deadline can end disposal in time.
        """
        monkeypatch.setattr(
            message_sender_module, "_MESSAGE_CLEANUP_TIMEOUT_SECONDS", 3600.0
        )
        handle = MagicMock()
        handle.json_value = AsyncMock(side_effect=clock.stall)
        handle.dispose = AsyncMock(side_effect=clock.stall)
        mock_page.wait_for_function = AsyncMock(return_value=handle)
        sender = _sender(mock_page)

        async def confirmed(*args, **kwargs):
            return await MessageSender._message_send_confirmed(sender, *args, **kwargs)

        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            mocks.confirmed.side_effect = confirmed
            result = await self._call(
                sender, monkeypatch, tool_timeout=self._SKIPPED_TOOL_TIMEOUT
            )

        assert result.is_error is False, result.content
        assert result.structured_content is not None
        assert result.structured_content["status"] == "send_unconfirmed"
        assert result.structured_content["retry_safe"] is False
        assert "thread_id" not in result.structured_content
        assert mocks.submit.call_count == 1

    @pytest.mark.parametrize(
        ("path", "thread_id"),
        [("/messaging/thread/2-abc==/", "2-abc=="), ("/messaging/compose/", None)],
    )
    async def test_a_late_snapshot_keeps_the_thread_when_disposal_overruns(
        self, mock_page, monkeypatch, clock, path, thread_id
    ):
        """A snapshot accepted before the work deadline survives that deadline.

        The snapshot arrives just before the budget the answer returns
        through ends, and the event loop then stalls past it while disposal
        is in flight, as a collector pause or a starved CPU does. The send
        was confirmed before the budget ended, so its cancellation must not
        take the answer back on the way out.
        """
        budget_end = 0.0

        async def late_snapshot():
            nonlocal budget_end
            budget_end = anyio.current_effective_deadline()
            clock.skip_to(budget_end - 0.02)
            return {"path": path}

        async def overrunning_dispose():
            # Time passes without the loop running, the way a collector
            # pause stops it.
            clock.skip_to(budget_end + 0.001)
            await anyio.sleep_forever()

        handle = MagicMock()
        handle.json_value = AsyncMock(side_effect=late_snapshot)
        handle.dispose = AsyncMock(side_effect=overrunning_dispose)
        mock_page.wait_for_function = AsyncMock(return_value=handle)
        sender = _sender(mock_page)

        async def confirmed(*args, **kwargs):
            return await MessageSender._message_send_confirmed(sender, *args, **kwargs)

        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            mocks.confirmed.side_effect = confirmed
            result = await self._call(
                sender, monkeypatch, tool_timeout=self._SKIPPED_TOOL_TIMEOUT
            )

        assert result.is_error is False, result.content
        body = result.structured_content
        assert body is not None
        assert body["status"] == "sent"
        assert body["sent"] is True
        assert body["thread_id"] == thread_id
        assert mocks.submit.call_count == 1

    async def test_a_stalled_snapshot_disposal_keeps_the_thread(
        self, mock_page, monkeypatch, clock
    ):
        """Disposal runs out of time after the path is known, so the send stands."""
        handle = MagicMock()
        handle.json_value = AsyncMock(
            return_value={"path": "/messaging/thread/2-abc==/"}
        )
        handle.dispose = AsyncMock(side_effect=clock.stall)
        mock_page.wait_for_function = AsyncMock(return_value=handle)
        sender = _sender(mock_page)

        async def confirmed(*args, **kwargs):
            return await MessageSender._message_send_confirmed(sender, *args, **kwargs)

        with ExitStack() as stack:
            mocks = self._composer(stack, sender, mock_page)
            mocks.confirmed.side_effect = confirmed
            result = await self._call(
                sender, monkeypatch, tool_timeout=self._SKIPPED_TOOL_TIMEOUT
            )

        assert result.is_error is False, result.content
        body = result.structured_content
        assert body is not None
        assert body["status"] == "sent"
        assert body["sent"] is True
        assert body["thread_id"] == "2-abc=="
        assert "2-abc==" not in body["url"]
        assert mocks.submit.call_count == 1

    async def test_a_refusal_omits_thread_id(self):
        """A result that is not ``sent`` does not carry ``thread_id``."""
        from fastmcp import Client, FastMCP

        from linkedin_mcp_server.tools.messaging import register_messaging_tools

        mcp = FastMCP("test")
        register_messaging_tools(mcp)
        async with Client(mcp) as client:
            result = await client.call_tool(
                "send_message",
                {
                    "linkedin_username": "testuser",
                    "message": "   ",
                    "confirm_send": True,
                },
                raise_on_error=False,
            )

        assert result.is_error is False, result.content
        assert result.structured_content is not None
        assert result.structured_content["status"] == "invalid_message"
        assert "thread_id" not in result.structured_content


class TestResolveMessageComposeBox:
    async def test_requires_exactly_one_visible_editor(self, mock_page):
        sender = _sender(mock_page)
        locator = MagicMock(count=AsyncMock(return_value=2))
        locator.first = MagicMock()
        mock_page.locator.return_value = locator

        assert await sender._resolve_message_compose_box() is None

        mock_page.locator.assert_called_once_with(
            f"{message_sender_module._MESSAGING_COMPOSE_SELECTOR}:visible"
        )


class TestMessageConfirmation:
    """Tests for the owner-pinned message-list mutation contract."""

    @staticmethod
    def _arguments():
        target = TestSendMessage._target()
        owner = MagicMock()
        return target, owner

    async def test_owner_handle_uses_the_shared_recipient_inspection(self, mock_page):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        owner.as_element.return_value = owner
        mock_page.evaluate_handle = AsyncMock(return_value=owner)

        expected_route = "https://www.linkedin.com/messaging/thread/ALICE/"

        assert (
            await sender._resolve_message_owner(target, expected_route=expected_route)
            is owner
        )

        mock_page.evaluate_handle.assert_awaited_once_with(
            _MESSAGE_COMPOSER_OWNER_JS,
            arg={
                "target": {
                    "profilePath": target.profile_path,
                    "profileUrn": target.profile_urn,
                },
                "expectedRoute": expected_route,
            },
        )

    async def test_invalid_owner_handle_is_released(self, mock_page):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        owner.as_element.return_value = None
        owner.dispose = AsyncMock()
        mock_page.evaluate_handle = AsyncMock(return_value=owner)

        assert (
            await sender._resolve_message_owner(
                target,
                expected_route="https://www.linkedin.com/messaging/thread/ALICE/",
            )
            is None
        )
        owner.dispose.assert_awaited_once_with()

    async def test_owner_disposal_error_is_suppressed(self, mock_page):
        sender = _sender(mock_page)
        owner = MagicMock(dispose=AsyncMock(side_effect=RuntimeError("closed")))

        await sender._dispose_message_owner(owner)

        owner.dispose.assert_awaited_once_with()

    async def test_prepare_installs_observer_in_the_target_owner(self, mock_page):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        mock_page.evaluate = AsyncMock(return_value="confirmation-token")

        assert (
            await sender._prepare_message_confirmation(
                "Hello!", target=target, owner=owner
            )
            == "confirmation-token"
        )
        mock_page.evaluate.assert_awaited_once_with(
            _MESSAGE_CONFIRMATION_PREPARE_JS,
            {
                "profilePath": target.profile_path,
                "profileUrn": target.profile_urn,
                "expected": "Hello!",
                "owner": owner,
            },
        )

    @pytest.mark.parametrize("result", [None, "", 0, {"token": "wrong"}])
    async def test_invalid_prepare_result_fails_closed(self, mock_page, result):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        mock_page.evaluate = AsyncMock(return_value=result)

        assert (
            await sender._prepare_message_confirmation(
                "Hello!", target=target, owner=owner
            )
            is None
        )

    async def test_confirmation_waits_for_the_exact_token(self, mock_page):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        handle = MagicMock()
        handle.json_value = AsyncMock(
            return_value={"path": "/messaging/thread/2-abc==/"}
        )
        handle.dispose = AsyncMock()
        mock_page.wait_for_function = AsyncMock(return_value=handle)

        assert await sender._message_send_confirmed(
            "Hello!",
            target=target,
            owner=owner,
            confirmation="confirmation-token",
        ) == message_sender_module._SendConfirmation(thread_id="2-abc==")
        handle.json_value.assert_awaited_once_with()
        handle.dispose.assert_awaited_once_with()
        mock_page.wait_for_function.assert_awaited_once_with(
            _MESSAGE_CONFIRMATION_READY_JS,
            arg={
                "profilePath": target.profile_path,
                "profileUrn": target.profile_urn,
                "expected": "Hello!",
                "owner": owner,
                "token": "confirmation-token",
            },
        )

    @pytest.mark.parametrize(
        "error",
        [
            PlaywrightTimeoutError("timeout"),
            PatchrightError("execution context destroyed"),
        ],
        ids=["timeout", "context-destroyed"],
    )
    async def test_confirmation_errors_do_not_confirm(self, mock_page, error):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        mock_page.wait_for_function = AsyncMock(side_effect=error)

        assert (
            await sender._message_send_confirmed(
                "Hello!",
                target=target,
                owner=owner,
                confirmation="confirmation-token",
            )
            is None
        )

    @pytest.mark.parametrize(
        "snapshot",
        [
            None,
            {"path": "/feed/"},
            {"path": "/messaging/compose"},
            {"path": "/messaging/thread/2-abc=="},
            {"path": "/messaging/thread/2-abc==/", "ok": True},
            {"path": 1},
            {"confirmed": True},
            "/messaging/thread/2-abc==/",
        ],
    )
    async def test_a_snapshot_that_is_not_a_route_is_not_a_send(
        self, mock_page, snapshot
    ):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        handle = MagicMock()
        handle.json_value = AsyncMock(return_value=snapshot)
        handle.dispose = AsyncMock()
        mock_page.wait_for_function = AsyncMock(return_value=handle)

        assert (
            await sender._message_send_confirmed(
                "Hello!",
                target=target,
                owner=owner,
                confirmation="confirmation-token",
            )
            is None
        )
        handle.dispose.assert_awaited_once_with()

    async def test_a_snapshot_read_error_is_not_a_send(self, mock_page):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        handle = MagicMock()
        handle.json_value = AsyncMock(side_effect=RuntimeError("gone"))
        handle.dispose = AsyncMock()
        mock_page.wait_for_function = AsyncMock(return_value=handle)

        assert (
            await sender._message_send_confirmed(
                "Hello!",
                target=target,
                owner=owner,
                confirmation="confirmation-token",
            )
            is None
        )
        handle.dispose.assert_awaited_once_with()

    async def test_disposal_failure_keeps_the_thread(self, mock_page):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        handle = MagicMock()
        handle.json_value = AsyncMock(
            return_value={"path": "/messaging/thread/2-abc==/"}
        )
        handle.dispose = AsyncMock(side_effect=RuntimeError("closed"))
        mock_page.wait_for_function = AsyncMock(return_value=handle)

        assert await sender._message_send_confirmed(
            "Hello!",
            target=target,
            owner=owner,
            confirmation="confirmation-token",
        ) == message_sender_module._SendConfirmation(thread_id="2-abc==")

    async def test_disposal_stall_finishes_without_a_deadline(self, mock_page, caplog):
        sender = _sender(mock_page)
        target, owner = self._arguments()
        handle = MagicMock()
        handle.json_value = AsyncMock(return_value={"path": "/messaging/compose/"})
        handle.dispose = AsyncMock(side_effect=_stall)
        mock_page.wait_for_function = AsyncMock(return_value=handle)

        with caplog.at_level(
            logging.WARNING, logger="linkedin_mcp_server.linkedin.message_sender"
        ):
            confirmed = await asyncio.wait_for(
                sender._message_send_confirmed(
                    "Hello!",
                    target=target,
                    owner=owner,
                    confirmation="confirmation-token",
                ),
                timeout=3,
            )

        assert confirmed == message_sender_module._SendConfirmation(thread_id=None)
        assert any(
            "Timed out releasing message confirmation snapshot" in record.message
            for record in caplog.records
        )

    async def test_dispose_disconnects_the_owner_token(self, mock_page):
        sender = _sender(mock_page)
        _target, owner = self._arguments()
        mock_page.evaluate = AsyncMock()

        await sender._dispose_message_confirmation(owner, "confirmation-token")

        mock_page.evaluate.assert_awaited_once_with(
            _MESSAGE_CONFIRMATION_DISPOSE_JS,
            {"owner": owner, "token": "confirmation-token"},
        )


THREAD_ROUTE = "https://www.linkedin.com/messaging/thread/2-abc==/"


class TestReplyThreadRoute:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (THREAD_ROUTE, True),
            # The navigation escapes the padding; LinkedIn may keep either form.
            ("https://www.linkedin.com/messaging/thread/2-abc%3D%3D/", True),
            ("https://de.linkedin.com/messaging/thread/2-abc==/", True),
            ("https://www.linkedin.com/messaging/thread/2-other/", False),
            ("https://www.linkedin.com/messaging/thread/2-abc/", False),
            ("https://www.linkedin.com/messaging/", False),
            ("https://www.linkedin.com/messaging/compose/?recipient=ACoAAB", False),
            (THREAD_ROUTE + "?recipient=ACoAAB", False),
            (THREAD_ROUTE + "?profileUrn=urn%3Ali%3Afsd_profile%3AACoAAB", False),
            ("http://www.linkedin.com/messaging/thread/2-abc==/", False),
            ("https://evil.example/messaging/thread/2-abc==/", False),
            ("https://www.linkedin.com/messaging/thread/2-abc==/#x", False),
            ("https://www.linkedin.com/messaging/thread/2-abc%2F..%2F/", False),
        ],
    )
    def test_only_the_requested_thread_route_matches(self, url, expected):
        assert message_sender_module._thread_page_url_matches(url, "2-abc==") is (
            expected
        )

    @pytest.mark.parametrize(
        "thread_id",
        ["2-abc==", "2-abc%3D%3D", "/messaging/thread/2-abc==/", THREAD_ROUTE],
    )
    def test_thread_id_forms_resolve_to_one_target(self, thread_id):
        target = message_sender_module._thread_target(thread_id)

        assert target.thread_id == "2-abc=="
        assert target.thread_url == (
            "https://www.linkedin.com/messaging/thread/2-abc%3D%3D/"
        )

    @pytest.mark.parametrize(
        "path", ["/messaging/thread/2-abc==/", "/messaging/thread/2-abc%3D%3D/"]
    )
    def test_a_reply_confirms_on_its_thread_in_either_form(self, path):
        target = message_sender_module._thread_target("2-abc==")

        assert message_sender_module._confirmation_from_snapshot(
            {"path": path}, target
        ) == message_sender_module._SendConfirmation(thread_id="2-abc==")

    @pytest.mark.parametrize(
        "path",
        [
            "/messaging/thread/2-other/",
            "/messaging/compose/",
            "/messaging/thread/new/",
            "/messaging/thread/2-abc%2F..%2F/",
        ],
    )
    def test_a_reply_does_not_confirm_elsewhere(self, path):
        target = message_sender_module._thread_target("2-abc==")

        assert (
            message_sender_module._confirmation_from_snapshot({"path": path}, target)
            is None
        )

    async def test_an_escaped_route_confirms_a_delivered_reply(self, mock_page):
        """LinkedIn may keep the escaped route the navigation asked for."""
        sender = _sender(mock_page)
        target = message_sender_module._thread_target("2-abc==")
        handle = MagicMock()
        handle.json_value = AsyncMock(
            return_value={"path": "/messaging/thread/2-abc%3D%3D/"}
        )
        handle.dispose = AsyncMock()
        mock_page.wait_for_function = AsyncMock(return_value=handle)

        assert await sender._message_send_confirmed(
            "Hi", target=target, owner=MagicMock(), confirmation="token"
        ) == message_sender_module._SendConfirmation(thread_id="2-abc==")

    async def test_enter_to_send_keeps_the_reply_fields(self, mock_page):
        sender = _sender(mock_page)
        target = message_sender_module._thread_target("2-abc==")
        mock_page.url = THREAD_ROUTE
        respond = partial(
            contracts.reply_action_result, thread_id="2-abc==", participant="Ada"
        )
        with patch.object(
            sender,
            "_read_message_composer_state",
            new_callable=AsyncMock,
            return_value={"status": "valid", "empty": True, "enterToSend": True},
        ):
            result = await sender._submit_to_verified_composer(
                "Hi", target=target, expected_route=THREAD_ROUTE, respond=respond
            )

        assert result["status"] == "enter_to_send_enabled"
        assert result["sent"] is False
        assert result["thread_id"] == "2-abc=="
        assert result["participant"] == "Ada"

    @pytest.mark.parametrize("thread_id", ["2-abc%2Fother", "../../feed", ""])
    def test_an_id_that_is_not_one_segment_is_refused(self, thread_id):
        with pytest.raises(InvalidReferenceError):
            message_sender_module._thread_target(thread_id)


class TestReplyToConversation:
    @staticmethod
    def _patches(sender, mock_page, *, landed=THREAD_ROUTE, ready=True, state=None):
        mock_page.url = landed
        return (
            patch.object(PageNavigator, "_navigate_to_page", new_callable=AsyncMock),
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(
                sender,
                "_wait_for_message_composer",
                new_callable=AsyncMock,
                return_value=ready,
            ),
            patch.object(
                sender,
                "_read_message_composer_state",
                new_callable=AsyncMock,
                return_value=state
                or {
                    "status": "valid",
                    "empty": True,
                    "submitCount": 1,
                    "submitUsable": True,
                },
            ),
            patch.object(
                sender,
                "_read_thread_participant",
                new_callable=AsyncMock,
                return_value="Ada Lovelace",
            ),
            patch.object(
                sender,
                "_submit_to_verified_composer",
                new_callable=AsyncMock,
                return_value={"status": "sent", "sent": True, "retry_safe": False},
            ),
        )

    async def test_blank_reply_is_refused_before_navigation(self, mock_page):
        sender = _sender(mock_page)
        with patch.object(
            PageNavigator, "_navigate_to_page", new_callable=AsyncMock
        ) as navigate:
            result = await sender.reply_to_conversation(
                "2-abc==", "  ", confirm_send=True
            )

        navigate.assert_not_awaited()
        assert result["status"] == "invalid_message"
        assert result["retry_safe"] is True
        assert result["thread_id"] == "2-abc=="

    async def test_navigates_to_the_thread_it_was_given(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page)
        with ExitStack() as stack:
            navigate, *_ = [stack.enter_context(p) for p in patches]
            await sender.reply_to_conversation("2-abc==", "Hi", confirm_send=False)

        navigate.assert_awaited_once_with(
            "https://www.linkedin.com/messaging/thread/2-abc%3D%3D/"
        )

    async def test_landing_on_another_thread_touches_no_composer(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(
            sender,
            mock_page,
            landed="https://www.linkedin.com/messaging/thread/2-latest/",
        )
        with ExitStack() as stack:
            _, _, wait, state, _, submit = [stack.enter_context(p) for p in patches]
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=True
            )

        assert result["status"] == "recipient_resolution_failed"
        assert result["retry_safe"] is True
        assert result["recipient_selected"] is False
        wait.assert_not_awaited()
        state.assert_not_awaited()
        submit.assert_not_awaited()

    async def test_a_thread_without_a_composer_fails_closed(self, mock_page):
        """An InMail offering only quick replies has nothing to type into."""
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page, ready=False)
        with ExitStack() as stack:
            *_, submit = [stack.enter_context(p) for p in patches]
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=True
            )

        assert result["status"] == "composer_unavailable"
        assert "no quick reply was clicked" in result["message"]
        assert result["sent"] is False
        assert result["retry_safe"] is True
        submit.assert_not_awaited()

    async def test_route_change_while_the_composer_loads_fails_closed(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page)

        async def drift(target):
            mock_page.url = "https://www.linkedin.com/messaging/thread/2-latest/"
            return True

        with ExitStack() as stack:
            _, _, wait, _, _, submit = [stack.enter_context(p) for p in patches]
            wait.side_effect = drift
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=True
            )

        assert result["status"] == "recipient_resolution_failed"
        submit.assert_not_awaited()

    async def test_unverified_composer_state_fails_closed(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page, state={"status": "ambiguous_editor"})
        with ExitStack() as stack:
            *_, submit = [stack.enter_context(p) for p in patches]
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=True
            )

        assert result["status"] == "recipient_resolution_failed"
        submit.assert_not_awaited()

    async def test_dry_run_names_the_participant_and_types_nothing(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page)
        with ExitStack() as stack:
            *_, submit = [stack.enter_context(p) for p in patches]
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=False
            )

        assert result == {
            "url": THREAD_ROUTE,
            "status": "confirmation_required",
            "message": (
                "Nothing was sent. The message would go to Ada Lovelace as a "
                "reply in this thread; set confirm_send=true to send it."
            ),
            "recipient_selected": True,
            "sent": False,
            "retry_safe": True,
            "thread_id": "2-abc==",
            "participant": "Ada Lovelace",
        }
        submit.assert_not_awaited()

    async def test_confirmed_reply_goes_through_the_pinned_thread_route(
        self, mock_page
    ):
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page)
        with ExitStack() as stack:
            *_, submit = [stack.enter_context(p) for p in patches]
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=True
            )

        assert result["status"] == "sent"
        submit.assert_awaited_once()
        (message,), kwargs = submit.await_args
        assert message == "Hi"
        assert kwargs["target"] == message_sender_module._ThreadMessageTarget(
            thread_id="2-abc==",
            thread_url="https://www.linkedin.com/messaging/thread/2-abc%3D%3D/",
        )
        assert kwargs["expected_route"] == THREAD_ROUTE
        answer = kwargs["respond"](THREAD_ROUTE, "sent", "ok", retry_safe=False)
        assert answer["participant"] == "Ada Lovelace"
        assert answer["thread_id"] == "2-abc=="

    async def test_route_change_while_the_title_is_read_fails_closed(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(sender, mock_page)

        async def drift():
            mock_page.url = "https://www.linkedin.com/messaging/thread/2-latest/"
            return "Someone Else"

        with ExitStack() as stack:
            *_, participant, submit = [stack.enter_context(p) for p in patches]
            participant.side_effect = drift
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=False
            )

        assert result["status"] == "recipient_resolution_failed"
        assert result["participant"] is None
        assert "Someone Else" not in result["message"]
        submit.assert_not_awaited()

    async def test_dry_run_reports_enter_to_send_with_the_thread(self, mock_page):
        sender = _sender(mock_page)
        patches = self._patches(
            sender,
            mock_page,
            state={"status": "valid", "empty": True, "enterToSend": True},
        )
        with ExitStack() as stack:
            *_, submit = [stack.enter_context(p) for p in patches]
            result = await sender.reply_to_conversation(
                "2-abc==", "Hi", confirm_send=False
            )

        assert result["status"] == "enter_to_send_enabled"
        assert result["thread_id"] == "2-abc=="
        assert result["participant"] == "Ada Lovelace"
        submit.assert_not_awaited()

    async def test_a_thread_url_change_after_typing_is_refused(self, mock_page):
        """The shared submit tail checks the thread route, not a profile URN."""
        sender = _sender(mock_page)
        target = message_sender_module._thread_target("2-abc==")
        mock_page.url = THREAD_ROUTE
        owner = MagicMock()
        owner.as_element.return_value = owner
        owner.evaluate = AsyncMock()
        owner.dispose = AsyncMock()
        mock_page.evaluate_handle = AsyncMock(return_value=owner)

        async def write(message, *, target, owner):
            mock_page.url = "https://www.linkedin.com/messaging/thread/2-latest/"
            return "written"

        with (
            patch.object(
                sender,
                "_read_message_composer_state",
                new_callable=AsyncMock,
                return_value={"status": "valid", "empty": True, "submitCount": 1},
            ),
            patch.object(sender, "_write_verified_message", side_effect=write),
            patch.object(
                sender, "_submit_verified_message", new_callable=AsyncMock
            ) as submit,
        ):
            result = await sender._submit_to_verified_composer(
                "Hi", target=target, expected_route=THREAD_ROUTE
            )

        assert result["status"] == "recipient_resolution_failed"
        assert result["retry_safe"] is True
        submit.assert_not_awaited()
