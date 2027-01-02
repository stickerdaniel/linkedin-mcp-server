"""Strict deterministic browser doubles for policy traces."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable, Coroutine, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import asyncio
import inspect
import re


_MISSING = object()
_REAL_ASYNCIO_SLEEP = asyncio.sleep


def trace_value(value: Any) -> Any:
    """Replace strict-fake object identities with portable semantic references."""

    reference = getattr(value, "trace_reference", None)
    if reference is not None:
        return reference
    if isinstance(value, dict):
        return {key: trace_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [trace_value(item) for item in value]
    return value


class TraceRecorder:
    """Record declared semantic operations and reject every unknown operation."""

    def __init__(self, scenario: str, allowed: Iterable[str]):
        self.scenario = scenario
        self.allowed = frozenset(allowed)
        self.events: list[dict[str, Any]] = []
        self._call: str | None = None
        self._section: str | None = None
        self.pending_response_reads = 0
        self._callbacks: list[Callable[..., Any]] = []

    def callback_id(self, callback: Callable[..., Any]) -> str:
        for index, known in enumerate(self._callbacks, start=1):
            if known is callback:
                return f"callback-{index}"
        self._callbacks.append(callback)
        return f"callback-{len(self._callbacks)}"

    @contextmanager
    def context(self, call: str, section: str | None = None):
        previous = self._call, self._section
        self._call, self._section = call, section
        try:
            yield
        finally:
            self._call, self._section = previous

    def record(self, kind: str, **values: Any) -> None:
        if kind not in self.allowed:
            raise AssertionError(
                f"{self.scenario}: undeclared operation {kind!r}; "
                f"allowed={sorted(self.allowed)!r}"
            )
        event: dict[str, Any] = {"kind": kind}
        if self._call is not None:
            event["call"] = self._call
        if self._section is not None:
            event["section"] = self._section
        event.update({key: trace_value(value) for key, value in values.items()})
        self.events.append(event)

    def trace(self, call: dict[str, Any], result: Any = None) -> dict[str, Any]:
        value: dict[str, Any] = {
            "schema_version": 1,
            "scenario": self.scenario,
            "call": call,
            "events": self.events,
        }
        if result is not None:
            value["result"] = result
        return value

    def assert_no_pending_reads(self) -> None:
        assert self.pending_response_reads == 0, (
            f"{self.scenario}: {self.pending_response_reads} response body read(s) pending"
        )


class FakeClock:
    """A monotonic clock whose sleeps advance logical time immediately."""

    def __init__(self, recorder: TraceRecorder, start: float = 1000.0):
        self.recorder = recorder
        self.now = start
        self.reason = "sleep"

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds == 0:
            await _REAL_ASYNCIO_SLEEP(0)
            return
        self.recorder.record("sleep", reason=self.reason, seconds=seconds)
        self.now += seconds
        await _REAL_ASYNCIO_SLEEP(0)

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass(slots=True)
class _Outcome:
    value: Any = _MISSING
    error: BaseException | None = None


class Script:
    """A finite queue of scripted outcomes."""

    def __init__(self, values: Iterable[Any] = ()):
        self.values: deque[_Outcome] = deque()
        for value in values:
            if isinstance(value, BaseException):
                self.values.append(_Outcome(error=value))
            else:
                self.values.append(_Outcome(value=value))

    def take(self, operation: str, scenario: str, default: Any = _MISSING) -> Any:
        if not self.values:
            if default is not _MISSING:
                return default
            raise AssertionError(f"{scenario}: no scripted result for {operation}")
        outcome = self.values.popleft()
        if outcome.error is not None:
            raise outcome.error
        value = outcome.value
        return value() if callable(value) else value


class ScriptedLocator:
    """The strict fluent Locator subset used by the extractor."""

    def __init__(self, page: ScriptedPage, semantic_id: str):
        self.page = page
        self.semantic_id = semantic_id

    @property
    def first(self) -> ScriptedLocator:
        return self.page._derived_locator(self.semantic_id, "first")

    @property
    def last(self) -> ScriptedLocator:
        return self.page._derived_locator(self.semantic_id, "last")

    def nth(self, index: int) -> ScriptedLocator:
        return self.page._derived_locator(self.semantic_id, f"nth:{index}")

    def locator(self, selector: str) -> ScriptedLocator:
        return self.page._locator_for(self.semantic_id, selector)

    def filter(self, *, has_text: Any = None, **kwargs: Any) -> ScriptedLocator:
        if kwargs:
            raise AssertionError(
                f"{self.page.recorder.scenario}: unsupported locator filter {kwargs!r}"
            )
        if isinstance(has_text, re.Pattern):
            text = f"{has_text.pattern}/{re.RegexFlag(has_text.flags)}"
        else:
            text = has_text
        return self.page._derived_locator(self.semantic_id, f"filter:{text}")

    async def _operation(self, name: str, **values: Any) -> Any:
        operation = f"locator.{name}"
        self.page.recorder.record(operation, locator=self.semantic_id, **values)
        return self.page._take(f"{self.semantic_id}.{name}", default=_MISSING)

    async def count(self) -> int:
        return int(await self._operation("count"))

    async def is_visible(self) -> bool:
        return bool(await self._operation("is_visible"))

    async def inner_text(self) -> str:
        return str(await self._operation("inner_text"))

    async def get_attribute(self, name: str) -> str | None:
        value = await self._operation("get_attribute", attribute=name)
        return None if value is None else str(value)

    async def wait_for(
        self, *, state: str = "visible", timeout: int | None = None
    ) -> None:
        await self._operation("wait_for", state=state, timeout_ms=timeout)

    async def scroll_into_view_if_needed(self, *, timeout: int | None = None) -> None:
        await self._operation("scroll_into_view", timeout_ms=timeout)

    async def click(self, *, timeout: int | None = None) -> None:
        await self._operation("click", timeout_ms=timeout)

    async def fill(self, value: str, *, timeout: int | None = None) -> None:
        await self._operation("fill", value=value, timeout_ms=timeout)

    async def focus(self) -> None:
        await self._operation("focus")

    async def element_handle(self, *, timeout: float | None = None) -> ScriptedHandle:
        """The one element this locator resolves to, as an element handle.

        Its own document is the page's: the scripted page holds one document,
        so the address it answers for the element is the page's address.
        """
        self.page.recorder.record(
            "locator.element_handle", locator=self.semantic_id, timeout_ms=timeout
        )
        return ScriptedHandle(self.page, self.semantic_id, is_element=True)


class _Mouse:
    def __init__(self, page: ScriptedPage):
        self.page = page

    async def move(self, x: int, y: int) -> None:
        self.page.recorder.record("mouse.move", x=x, y=y)

    async def wheel(self, delta_x: int, delta_y: int) -> None:
        self.page.recorder.record("mouse.wheel", delta_x=delta_x, delta_y=delta_y)
        self.page._take("mouse.wheel", default=None)
        await _REAL_ASYNCIO_SLEEP(0)


class _Keyboard:
    def __init__(self, page: ScriptedPage):
        self.page = page

    async def press(self, key: str) -> None:
        self.page.recorder.record("keyboard.press", key=key)
        self.page._take("keyboard.press", default=None)

    async def type(self, text: str, *, delay: int | None = None) -> None:
        self.page.recorder.record("keyboard.type", text=text, delay_ms=delay)
        self.page._take("keyboard.type", default=None)


class ScriptedHandle:
    """A strict owner handle that keeps browser-node identity across operations."""

    def __init__(
        self,
        page: ScriptedPage,
        semantic_id: str,
        *,
        is_element: bool,
    ):
        self.page = page
        self.semantic_id = semantic_id
        self.is_element = is_element
        self.disposed = False

    @property
    def trace_reference(self) -> dict[str, str]:
        return {"handle": self.semantic_id}

    def _assert_live(self) -> None:
        if self.disposed:
            raise AssertionError(
                f"{self.page.recorder.scenario}: handle {self.semantic_id!r} was disposed"
            )

    def as_element(self) -> ScriptedHandle | None:
        self._assert_live()
        self.page.recorder.record(
            "handle.as_element",
            handle=self.semantic_id,
            present=self.is_element,
        )
        return self if self.is_element else None

    async def evaluate(self, expression: str, arg: Any = _MISSING) -> Any:
        self._assert_live()
        operation = semantic_program_id(expression)
        values: dict[str, Any] = {
            "handle": self.semantic_id,
            "operation": operation,
            "program_digest": program_digest(expression),
        }
        if arg is not _MISSING:
            values["arg"] = arg
        self.page.recorder.record("handle.evaluate", **values)
        if operation == "owner_document_address":
            return self.page.url
        return self.page._take(f"{self.semantic_id}.evaluate:{operation}")

    async def _action(self, name: str, **values: Any) -> Any:
        self._assert_live()
        self.page.recorder.record(f"handle.{name}", handle=self.semantic_id, **values)
        return self.page._take(f"{self.semantic_id}.{name}", default=None)

    async def scroll_into_view_if_needed(self, *, timeout: int | None = None) -> None:
        await self._action("scroll_into_view", timeout_ms=timeout)

    async def click(self, *, timeout: int | None = None) -> None:
        await self._action("click", timeout_ms=timeout)

    async def inner_text(self) -> str:
        return str(await self._action("inner_text"))

    async def dispose(self) -> None:
        self._assert_live()
        self.page.recorder.record("handle.dispose", handle=self.semantic_id)
        self.page._take(f"{self.semantic_id}.dispose", default=None)
        self.disposed = True


class ScriptedSnapshot:
    """The value handle ``wait_for_function`` returns for a confirmation."""

    def __init__(self, page: ScriptedPage, semantic_id: str, value: Any):
        self.page = page
        self.semantic_id = semantic_id
        self.value = value
        self.disposed = False

    @property
    def trace_reference(self) -> dict[str, str]:
        return {"handle": self.semantic_id}

    def _assert_live(self) -> None:
        if self.disposed:
            raise AssertionError(
                f"{self.page.recorder.scenario}: snapshot {self.semantic_id!r} "
                "was disposed"
            )

    async def json_value(self) -> Any:
        self._assert_live()
        self.page.recorder.record(
            "handle.json_value", handle=self.semantic_id, value=self.value
        )
        return self.value

    async def dispose(self) -> None:
        self._assert_live()
        self.page.recorder.record("handle.dispose", handle=self.semantic_id)
        self.page._take(f"{self.semantic_id}.dispose", default=None)
        self.disposed = True


class ScriptedPage:
    """Strict Page subset with semantic JavaScript dispatch and exact listeners."""

    def __init__(
        self,
        recorder: TraceRecorder,
        *,
        url: str = "about:blank",
        viewport_size: dict[str, int] | None = None,
    ):
        self.recorder = recorder
        self.url = url
        self.main_frame = SimpleNamespace(url=url)
        self.viewport_size = viewport_size or {"width": 1280, "height": 720}
        self.mouse = _Mouse(self)
        self.keyboard = _Keyboard(self)
        self.time_origin = 1000.0
        self.scripts: dict[str, Script] = {}
        self.locator_ids: dict[tuple[str | None, str], str] = {}
        self.derived_ids: dict[tuple[str, str], str] = {}
        self.listeners: dict[str, list[Callable[..., Any]]] = defaultdict(list)
        self.goto_landings: deque[str] = deque()
        self.handles: list[ScriptedHandle] = []
        self.snapshots: list[ScriptedSnapshot] = []

    def script(self, operation: str, *values: Any) -> ScriptedPage:
        self.scripts[operation] = Script(values)
        return self

    def declare_locator(
        self, selector: str, semantic_id: str, *, parent: str | None = None
    ) -> ScriptedLocator:
        self.locator_ids[(parent, selector)] = semantic_id
        return ScriptedLocator(self, semantic_id)

    def declare_derived(
        self, parent: str, operation: str, semantic_id: str
    ) -> ScriptedLocator:
        self.derived_ids[(parent, operation)] = semantic_id
        return ScriptedLocator(self, semantic_id)

    def _take(self, operation: str, default: Any = _MISSING) -> Any:
        script = self.scripts.get(operation)
        if script is None:
            if default is not _MISSING:
                return default
            raise AssertionError(
                f"{self.recorder.scenario}: unknown scripted operation {operation!r}"
            )
        return script.take(operation, self.recorder.scenario, default)

    def _locator_for(self, parent: str | None, selector: str) -> ScriptedLocator:
        semantic_id = self.locator_ids.get((parent, selector))
        if semantic_id is None:
            raise AssertionError(
                f"{self.recorder.scenario}: undeclared locator parent={parent!r} "
                f"selector={selector!r}"
            )
        self.recorder.record(
            "locator.create", locator=semantic_id, parent=parent, selector=selector
        )
        return ScriptedLocator(self, semantic_id)

    def _derived_locator(self, parent: str, operation: str) -> ScriptedLocator:
        semantic_id = self.derived_ids.get((parent, operation))
        if semantic_id is None:
            raise AssertionError(
                f"{self.recorder.scenario}: undeclared locator derivation "
                f"{parent!r}.{operation}"
            )
        self.recorder.record(
            "locator.derive", locator=semantic_id, parent=parent, operation=operation
        )
        return ScriptedLocator(self, semantic_id)

    def locator(self, selector: str) -> ScriptedLocator:
        return self._locator_for(None, selector)

    def on(self, event: str, callback: Callable[..., Any]) -> None:
        if callback in self.listeners[event]:
            raise AssertionError(
                f"{self.recorder.scenario}: callback already registered for {event}"
            )
        self.listeners[event].append(callback)
        self.recorder.record(
            "listener.add", event=event, callback_id=self.recorder.callback_id(callback)
        )

    def remove_listener(self, event: str, callback: Callable[..., Any]) -> None:
        if callback not in self.listeners[event]:
            raise AssertionError(
                f"{self.recorder.scenario}: callback identity was not registered "
                f"for {event}"
            )
        self.listeners[event].remove(callback)
        self.recorder.record(
            "listener.remove",
            event=event,
            callback_id=self.recorder.callback_id(callback),
        )

    async def goto(
        self,
        url: str,
        *,
        wait_until: str | None = None,
        timeout: int | None = None,
    ) -> None:
        # Playwright's own defaults, so dropping either argument in production
        # shows up as a changed trace instead of matching the fake by accident.
        landing = self.goto_landings.popleft() if self.goto_landings else url
        self.url = landing
        self.main_frame.url = landing
        self.time_origin += 1.0
        self.recorder.record(
            "navigate",
            requested_url=url,
            landed_url=landing,
            wait_until=wait_until,
            timeout_ms=timeout,
        )
        for callback in tuple(self.listeners["framenavigated"]):
            callback(self.main_frame)
        self._take("goto", default=None)

    async def title(self) -> str:
        self.recorder.record("title")
        return str(self._take("title", default="LinkedIn"))

    async def wait_for_selector(
        self,
        selector: str,
        *,
        state: str = "visible",
        timeout: int | None = None,
    ) -> None:
        operation = semantic_selector_id(selector)
        self.recorder.record(
            "wait_for_selector",
            operation=operation,
            selector=selector,
            state=state,
            timeout_ms=timeout,
        )
        self._take(f"wait_for_selector:{operation}", default=None)

    async def wait_for_function(
        self,
        expression: str,
        *,
        arg: Any = None,
        timeout: int | None = None,
    ) -> ScriptedSnapshot | None:
        operation = semantic_program_id(expression)
        self.recorder.record(
            "wait_for_function",
            operation=operation,
            program_digest=program_digest(expression),
            arg=arg,
            timeout_ms=timeout,
        )
        outcome = self._take(f"wait_for_function:{operation}", default=None)
        if operation != "message_confirmation_ready":
            return None
        snapshot = ScriptedSnapshot(
            self, f"snapshot-{len(self.snapshots) + 1}", outcome
        )
        self.snapshots.append(snapshot)
        return snapshot

    async def wait_for_load_state(
        self, state: str = "load", *, timeout: int | None = None
    ) -> None:
        self.recorder.record("wait_for_load_state", state=state, timeout_ms=timeout)
        self._take("wait_for_load_state", default=None)

    async def evaluate(self, expression: str, arg: Any = _MISSING) -> Any:
        operation = semantic_program_id(expression)
        values: dict[str, Any] = {
            "operation": operation,
            "program_digest": program_digest(expression),
        }
        if arg is not _MISSING:
            values["arg"] = arg
        self.recorder.record("evaluate", **values)
        if operation == "document_origin":
            return self.time_origin
        return self._take(f"evaluate:{operation}")

    async def evaluate_handle(
        self, expression: str, *, arg: Any = _MISSING
    ) -> ScriptedHandle:
        operation = semantic_program_id(expression)
        values: dict[str, Any] = {
            "operation": operation,
            "program_digest": program_digest(expression),
        }
        if arg is not _MISSING:
            values["arg"] = arg
        self.recorder.record("evaluate_handle", **values)
        is_element = self._take(f"evaluate_handle:{operation}")
        if not isinstance(is_element, bool):
            raise AssertionError(
                f"{self.recorder.scenario}: evaluate_handle outcome must be bool"
            )
        handle = ScriptedHandle(
            self,
            f"handle-{len(self.handles) + 1}",
            is_element=is_element,
        )
        self.handles.append(handle)
        return handle

    def emit(self, event: str, value: Any) -> None:
        callbacks = tuple(self.listeners[event])
        if not callbacks:
            raise AssertionError(
                f"{self.recorder.scenario}: no listener registered for {event}"
            )
        self.recorder.record("listener.emit", event=event, count=len(callbacks))
        for callback in callbacks:
            callback(value)

    def assert_clean(self) -> None:
        remaining = {
            name: len(values) for name, values in self.listeners.items() if values
        }
        assert not remaining, f"{self.recorder.scenario}: listeners remain: {remaining}"
        unused = {
            name: len(script.values)
            for name, script in self.scripts.items()
            if script.values
        }
        assert not unused, (
            f"{self.recorder.scenario}: scripted outcomes unused: {unused}"
        )
        live_handles = [
            handle.semantic_id for handle in self.handles if not handle.disposed
        ]
        assert not live_handles, (
            f"{self.recorder.scenario}: browser handles remain: {live_handles}"
        )
        live_snapshots = [
            snapshot.semantic_id for snapshot in self.snapshots if not snapshot.disposed
        ]
        assert not live_snapshots, (
            f"{self.recorder.scenario}: confirmation snapshots remain: {live_snapshots}"
        )
        self.recorder.assert_no_pending_reads()


class ScriptedResponse:
    """A strict response body source with pending-read accounting."""

    def __init__(
        self,
        recorder: TraceRecorder,
        url: str,
        body: bytes | BaseException,
        *,
        release: asyncio.Event | None = None,
        headers: dict[str, str] | None = None,
    ):
        self.recorder = recorder
        self.url = url
        self._body = body
        self.headers = headers or {}
        self._release = release

    async def body(self) -> bytes:
        self.recorder.pending_response_reads += 1
        self.recorder.record("response.body.start", url=self.url)
        try:
            if self._release is not None:
                await self._release.wait()
            if isinstance(self._body, BaseException):
                raise self._body
            return self._body
        finally:
            self.recorder.pending_response_reads -= 1
            self.recorder.record("response.body.finish", url=self.url)


def semantic_selector_id(selector: str) -> str:
    selectors = {
        "main": "main",
        "[role='menu']:visible": "profile_more_menu",
        "main li label[aria-label]": "conversation_rows",
        'li[data-occludable-job-id], [componentkey^="job-card-component-ref-"]': (
            "job_search_cards"
        ),
        'main :is(a[href*="/jobs/view/"], [componentkey^="job-card-component-ref-"])': (
            "job_tracker_cards"
        ),
    }
    if selector in selectors:
        return selectors[selector]
    if "dialog" in selector and "textarea" in selector:
        return "dialog_textarea"
    if "dialog" in selector:
        return "dialog"
    raise AssertionError(f"unrecognized selector program: {selector!r}")


def program_digest(program: str) -> str:
    """Fingerprint a JavaScript program, ignoring only its indentation.

    The operation name alone is matched from a single marker substring, so a
    program can be rewritten around that marker and keep its label. Relocating
    a program between modules changes its indentation and nothing else, which
    is why leading and trailing whitespace per line is dropped before hashing.
    Whitespace inside a line is kept: a literal that collapses runs of
    whitespace to one space behaves differently from one that collapses them
    to two, and both are single-line literals here.
    """

    normalized = "\n".join(line.strip() for line in program.splitlines())
    return sha256(normalized.encode("utf-8")).hexdigest()[:12]


def semantic_program_id(program: str) -> str:
    """Map current JavaScript programs to stable operation names.

    The list is ordered and the first matching marker wins. Composed messaging
    programs inline shared inspectors, so their unique marker must precede any
    marker inherited from the shared program.
    """

    compact = " ".join(program.split())
    checks = (
        ("performance.timeOrigin", "document_origin"),
        ("element.ownerDocument.location.href", "owner_document_address"),
        ("MAX_HEADING_CONTAINERS", "root_content"),
        ("wheelLoadMain", "wheel_load_text_length"),
        ("settleMain", "settle_text_length"),
        ("reason: 'existing_dialog'", "post_schedule_preflight"),
        ("dialog.__linkedinMcpScheduleRead = token", "post_schedule_ui"),
        (
            "if (dialog.__linkedinMcpScheduleRead !== token) return false",
            "post_schedule_cleanup",
        ),
        ("collectPostBoundaries", "feed_post_boundaries"),
        ("SIDEBAR_SECTIONS", "sidebar_profiles"),
        ("showAllUrls", "sidebar_profiles"),
        ("hasInvite", "connection_action_signals"),
        ("expanded === 'false'", "open_more_button"),
        ("hasIncomingActionRow", "incoming_accept"),
        ("threadParticipant", "thread_participant"),
        ("status === 'resolved'", "profile_message_target_ready"),
        ("const validComposeHref", "profile_message_target"),
        ("return inspect(target).status === 'valid'", "message_composer_ready"),
        ("submitUsable", "message_composer_state"),
        ("__linkedinMcpComposer =", "message_composer_owner"),
        ("document.execCommand('insertText'", "message_composer_write"),
        ("return pinned.button.disabled", "message_submit_ready"),
        ("inputType: 'deleteContentBackward'", "message_composer_cleanup"),
        ("pinned.button.click()", "message_submit"),
        ("__linkedinMcpConfirmationCounter", "message_confirmation_prepare"),
        ("const routeContinues", "message_confirmation_ready"),
        ("confirmations?.delete(arg.token)", "message_confirmation_dispose"),
        ("delete owner.__linkedinMcpComposer", "message_composer_dispose"),
        ("names[0][0].setAttribute(mark", "thread_options"),
        ("archiveItems[0].setAttribute(mark", "thread_menu_items"),
        ("addedTotal: added.length", "thread_menu_survey"),
        ("result.dismiss = dismiss.length", "job_search_card"),
        ("menus.push(button)", "job_tracker_card"),
        ("numbered.set(number,", "job_tracker_pager"),
        ("items[0].setAttribute(mark", "job_tracker_menu_item"),
        ("return {ids: ids, scoped", "job_ids"),
        ("promoted.push(id)", "job_promoted_ids"),
        ("control.bounded && (control.save", "job_save_ready"),
        ("saved: saved.length", "job_save_control"),
        ("signals.bounded && (signals.easy_apply", "job_apply_ready"),
        ("descriptionHeadings, closedLines", "job_apply_signals"),
        ("const heading = document.querySelector('main h1')", "profile_display_name"),
        ("main li label[aria-label]", "conversation_thread_refs"),
        ("isScrollable", "scroll_main_region"),
        ("resolvedOptions().timeZone", "page_time_zone"),
        ("jobs-search-pagination__page-state", "job_total_pages"),
        ("artdeco-pagination__pages", "saved_job_total_pages"),
        ("document.body?.innerText", "body_marker"),
        ("(document.querySelector('main') || document.body).innerText", "page_text"),
        ("main.innerText.length > 200", "main_text_200"),
        ("main.innerText.length > 100", "main_text_100"),
        ("minimumLength", "main_text_minimum"),
        ('a[href*="/in/"]', "company_people_ready"),
        ("text.startsWith('Load more')", "profile_details_ready"),
        ("lines.includes(heading)", "job_description_ready"),
        ("premium/", "premium_dialog_text"),
        ('main a[href*="/in/"]', "sidebar_expanded_profiles"),
    )
    for marker, operation in checks:
        if marker in compact:
            return operation
    raise AssertionError(f"unrecognized evaluate program: {compact[:180]!r}")


def bind_effective(
    function: Callable[..., Any], *args: Any, **kwargs: Any
) -> dict[str, Any]:
    """Return a helper call with production defaults applied."""

    bound = inspect.signature(function).bind(*args, **kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)


async def completed(value: Any = None) -> Any:
    return value


AsyncBoundary = Callable[..., Coroutine[Any, Any, Any]]
