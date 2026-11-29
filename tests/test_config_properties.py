"""Properties of the whole configuration load, from environment and command line."""

from __future__ import annotations

import contextlib
import io
import os
import sys
from collections.abc import Callable, Sequence
from unittest.mock import patch

import pytest
from hypothesis import example, given, strategies as st

from linkedin_mcp_server import debug_trace, remote_catalog, update_check
from linkedin_mcp_server.browser_import.discovery import SUPPORTED_BROWSERS
from linkedin_mcp_server.config import loaders
from linkedin_mcp_server.config.schema import (
    PROXY_SCHEMES,
    AppConfig,
    ConfigurationError,
)

Refused = None


def _spellings(words: Sequence[str]) -> st.SearchStrategy[str]:
    return st.builds(
        "{}{}{}".format,
        st.sampled_from(("", " ")),
        st.sampled_from(words).flatmap(
            lambda word: st.sampled_from((word, word.upper(), word.capitalize()))
        ),
        st.sampled_from(("", " ")),
    )


_NUMBERS = st.one_of(
    st.integers(-3, 10**6).map(str),
    st.floats(-3, 10**4, allow_nan=False).map(str),
    st.sampled_from(("0", "1", "05", " 7 ", "1e3", "nan", "inf", "-0")),
)
_TEXT = st.text(
    st.characters(codec="utf-8", exclude_categories=("Cs",), exclude_characters="\x00"),
    max_size=12,
)


_Keys = loaders.EnvironmentKeys
_SHAPES: dict[str, st.SearchStrategy[str]] = {
    _Keys.CHROME_PATH: st.just(sys.executable),
    _Keys.PROXY_SERVER: st.builds(
        "{}://{}:{}".format,
        st.sampled_from(sorted(PROXY_SCHEMES)),
        st.sampled_from(("proxy", "10.0.0.1", "[::1]")),
        st.integers(0, 70000),
    ),
    _Keys.PROXY_USERNAME: st.from_regex(r"[a-z][a-z0-9._-]{0,8}", fullmatch=True),
    _Keys.PROXY_BYPASS: st.from_regex(r"[a-z]{1,6}(\.[a-z]{2,3})?", fullmatch=True),
    _Keys.IMPORT_FROM_BROWSER: _spellings(("auto", *SUPPORTED_BROWSERS)),
}
# Validation refuses a proxy username or bypass list without a proxy.
_ALONGSIDE: dict[str, dict[str, str]] = {
    _Keys.PROXY_USERNAME: {_Keys.PROXY_SERVER: "http://proxy:8080"},
    _Keys.PROXY_BYPASS: {_Keys.PROXY_SERVER: "http://proxy:8080"},
}


def _well_formed(key: str) -> st.SearchStrategy[str]:
    parse = WITH_ENV[key].parse
    if key in _SHAPES:
        return _SHAPES[key]
    if parse is loaders._flag:
        return _spellings(loaders.TRUTHY_VALUES + loaders.FALSY_VALUES)
    if parse is loaders._log_level:
        return _spellings(loaders.LOG_LEVELS)
    if parse is loaders._transport:
        return _spellings(loaders.TRANSPORTS)
    if parse is loaders._trace_mode:
        return _spellings(tuple(loaders.TRACE_MODES))
    if parse is loaders._viewport:
        return st.builds("{}x{}".format, st.integers(-1, 4000), st.integers(-1, 4000))
    if parse is loaders._integer or getattr(parse, "__qualname__", "").startswith(
        "_finite"
    ):
        return _NUMBERS
    return st.sampled_from(("localhost", "/mcp", "linkedin"))


def _values(key: str) -> st.SearchStrategy[str]:
    return st.one_of(_well_formed(key), _TEXT).filter(str.strip)


WITH_ENV: dict[str, loaders.Env] = {
    setting.env.key: setting.env for setting in loaders.SETTINGS if setting.env
}
# The variable holds the token itself and the option names a file holding it.
BOTH: dict[str, loaders.Option] = {
    setting.env.key: setting.cli
    for setting in loaders.SETTINGS
    if setting.env
    and isinstance(setting.cli, loaders.Option)
    and setting.env.key != loaders.EnvironmentKeys.LINKEDIN_MCP_HTTP_TOKEN
}
SWITCHED: dict[str, tuple[str, ...]] = {
    setting.env.key: (setting.cli.on, setting.cli.off)
    if isinstance(setting.cli, loaders.SwitchPair)
    else (setting.cli.flag,)
    for setting in loaders.SETTINGS
    if setting.env and isinstance(setting.cli, loaders.Switch | loaders.SwitchPair)
}


def _load(env: dict[str, str], argv: Sequence[str] = ()) -> AppConfig | None:
    with (
        patch.dict(os.environ, env),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        try:
            return loaders.load_config(list(argv))
        except (ConfigurationError, SystemExit):
            return Refused


def _env_layer(base: AppConfig, env: dict[str, str]) -> AppConfig | None:
    with patch.dict(os.environ, env):
        try:
            return loaders.load_from_env(base)
        except ConfigurationError:
            return Refused


@pytest.mark.parametrize("key", WITH_ENV)
@given(data=st.data())
@example(data=None)
def test_an_accepted_environment_value_decides_its_setting_whatever_came_before(
    key: str, data: st.DataObject | None
) -> None:
    env = WITH_ENV[key]
    if data is None:
        if env.parse is not loaders._flag:
            return
        value, earlier = "flase", "off"
    else:
        value = data.draw(_values(key), label="value")
        earlier = data.draw(_values(key), label="earlier")
    if env.blank == "unset" and not value.strip():
        return

    from_defaults = _env_layer(AppConfig(), {key: value})
    before = _env_layer(AppConfig(), {key: earlier})
    if from_defaults is Refused or before is Refused:
        return

    assert _env_layer(before, {key: value}) == from_defaults


@pytest.mark.parametrize("key", BOTH)
@given(data=st.data())
@example(data=None)
def test_the_option_accepts_no_value_its_variable_refuses_and_applies_it_alike(
    key: str, data: st.DataObject | None
) -> None:
    option = BOTH[key]
    value = "0" if data is None else data.draw(_values(key))

    alongside = _ALONGSIDE.get(key, {})
    through_env = _load({**alongside, key: value})
    through_option = _load(alongside, [f"{option.flag}={value}"])

    if through_env is Refused:
        assert through_option is Refused
    elif through_option is not Refused:
        assert through_option == through_env


@pytest.mark.parametrize("key", BOTH)
@given(data=st.data())
@example(data=None)
def test_a_given_option_beats_its_variable_even_as_zero(
    key: str, data: st.DataObject | None
) -> None:
    option = BOTH[key]
    if data is None:
        from_env, given = "500", "0"
    else:
        from_env = data.draw(_values(key), label="environment")
        given = data.draw(_values(key), label="option")
    argv = [f"{option.flag}={given}"]

    alongside = _ALONGSIDE.get(key, {})
    alone = _load(alongside, argv)
    if alone is Refused or _load({**alongside, key: from_env}) is Refused:
        return

    assert _load({**alongside, key: from_env}, argv) == alone


@pytest.mark.parametrize("key", SWITCHED)
@given(environment=_spellings(loaders.TRUTHY_VALUES + loaders.FALSY_VALUES))
def test_a_given_switch_beats_its_variable(key: str, environment: str) -> None:
    for flag in SWITCHED[key]:
        assert _load({key: environment}, [flag]) == _load({}, [flag])


@given(value=st.one_of(_spellings(tuple(loaders.TRACE_MODES)), _TEXT))
def test_the_trace_mode_in_use_is_the_one_startup_accepted(value: str) -> None:
    key = loaders.EnvironmentKeys.LINKEDIN_TRACE_MODE
    if _load({key: value}) is Refused:
        return

    with patch.dict(os.environ, {key: value}):
        in_use = debug_trace._trace_mode()

    assert in_use == (loaders._trace_mode(value) if value.strip() else "on_error")


@given(value=st.one_of(_spellings(loaders.TRUTHY_VALUES + loaders.FALSY_VALUES), _TEXT))
def test_the_update_check_is_off_exactly_when_startup_read_it_as_off(
    value: str,
) -> None:
    key = loaders.EnvironmentKeys.LINKEDIN_MCP_CHECK_FOR_UPDATES
    if _load({key: value}) is Refused:
        return
    on = loaders._flag(value) if value.strip() else True

    with (
        patch.dict(os.environ, {key: value}),
        patch.object(update_check, "_is_source_install", return_value=False),
        patch.object(update_check, "__version__", "1.0.0"),
    ):
        os.environ.pop("CI", None)
        skipped = update_check._check_disabled()

    assert skipped is not on


Reading = Callable[[str], object]
_SERVES = "serves"
_REFUSAL = object()

_ON_OFF: dict[str, object] = {
    **dict.fromkeys(("1", "true", "yes", "on"), True),
    **dict.fromkeys(("0", "false", "no", "off"), False),
}

MEANINGS: dict[str, dict[str, object]] = {
    _Keys.LOG_LEVEL: {
        "debug": "DEBUG",
        "info": "INFO",
        "warning": "WARNING",
        "error": "ERROR",
    },
    _Keys.TRANSPORT: {"stdio": "stdio", "streamable-http": "streamable-http"},
    _Keys.IMPORT_FROM_BROWSER: {
        "auto": "auto",
        **{browser: browser for browser in SUPPORTED_BROWSERS},
    },
    _Keys.HEADLESS: _ON_OFF,
    _Keys.LINKEDIN_MCP_ALLOW_UNAUTHENTICATED_HTTP: _ON_OFF,
    _Keys.AUTO_IMPORT_FROM_BROWSER: _ON_OFF,
    _Keys.DAEMON_ENABLED: _ON_OFF,
    _Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES: _ON_OFF,
    _Keys.LINKEDIN_TRACE_MODE: {
        "on_error": "on_error",
        "always": "always",
        "keep": "always",
        "persist": "always",
        **{spelling: "on_error" if on else "off" for spelling, on in _ON_OFF.items()},
    },
}

SWITCHES: dict[str, dict[str, object]] = {
    _Keys.HEADLESS: {"--no-headless": False},
    _Keys.AUTO_IMPORT_FROM_BROWSER: {"--auto-import": True, "--no-auto-import": False},
    _Keys.DAEMON_ENABLED: {"--daemon": True, "--no-daemon": False},
}


def _through_variable(key: str, read: Callable[[AppConfig, str], object]) -> Reading:
    def reading(raw: str) -> object:
        config = _load({key: raw})
        return _REFUSAL if config is Refused else read(config, raw)

    return reading


def _through_option(flag: str, read: Callable[[AppConfig, str], object]) -> Reading:
    def reading(raw: str) -> object:
        config = _load({}, [f"{flag}={raw}"])
        return _REFUSAL if config is Refused else read(config, raw)

    return reading


def _where_used(key: str, read: Callable[[str], object]) -> Reading:
    return _through_variable(key, lambda _, raw: read(raw))


def _parsed(key: str, unset: object) -> Callable[[AppConfig, str], object]:
    def read(_: AppConfig, raw: str) -> object:
        return unset if not raw.strip() else WITH_ENV[key].parse(raw)

    return read


def _field(owner: str, name: str) -> Callable[[AppConfig, str], object]:
    return lambda config, _: getattr(getattr(config, owner), name)


def _trace_mode_in_use(raw: str) -> object:
    with patch.dict(os.environ, {_Keys.LINKEDIN_TRACE_MODE: raw}):
        return debug_trace._trace_mode()


def _update_check_runs(raw: str) -> object:
    with (
        patch.dict(os.environ, {_Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES: raw}),
        patch.object(update_check, "_is_source_install", return_value=False),
        patch.object(update_check, "__version__", "1.0.0"),
    ):
        os.environ.pop("CI", None)
        return not update_check._check_disabled()


def _catalog_sees_an_import(config: AppConfig, raw: str) -> object:
    if remote_catalog.launch_serves([], {_Keys.IMPORT_FROM_BROWSER: raw}):
        return _SERVES
    return config.server.import_from_browser


_LOG_LEVEL = _field("server", "log_level")
_TRANSPORT = _field("server", "transport")
_IMPORT = _field("server", "import_from_browser")

CHOICE_PATHS: dict[str, dict[str, Reading]] = {
    _Keys.LOG_LEVEL: {
        _Keys.LOG_LEVEL: _through_variable(_Keys.LOG_LEVEL, _LOG_LEVEL),
        "--log-level": _through_option("--log-level", _LOG_LEVEL),
    },
    _Keys.TRANSPORT: {
        _Keys.TRANSPORT: _through_variable(_Keys.TRANSPORT, _TRANSPORT),
        "--transport": _through_option("--transport", _TRANSPORT),
    },
    _Keys.IMPORT_FROM_BROWSER: {
        _Keys.IMPORT_FROM_BROWSER: _through_variable(
            _Keys.IMPORT_FROM_BROWSER, _IMPORT
        ),
        "--import-from-browser": _through_option("--import-from-browser", _IMPORT),
        "remote_catalog.launch_serves": _through_variable(
            _Keys.IMPORT_FROM_BROWSER, _catalog_sees_an_import
        ),
    },
    _Keys.HEADLESS: {
        _Keys.HEADLESS: _through_variable(
            _Keys.HEADLESS, _field("browser", "headless")
        ),
    },
    _Keys.LINKEDIN_MCP_ALLOW_UNAUTHENTICATED_HTTP: {
        _Keys.LINKEDIN_MCP_ALLOW_UNAUTHENTICATED_HTTP: _through_variable(
            _Keys.LINKEDIN_MCP_ALLOW_UNAUTHENTICATED_HTTP,
            _field("server", "allow_unauthenticated_http"),
        ),
    },
    _Keys.AUTO_IMPORT_FROM_BROWSER: {
        _Keys.AUTO_IMPORT_FROM_BROWSER: _through_variable(
            _Keys.AUTO_IMPORT_FROM_BROWSER,
            _field("browser", "auto_import_from_browser"),
        ),
    },
    _Keys.DAEMON_ENABLED: {
        _Keys.DAEMON_ENABLED: _through_variable(
            _Keys.DAEMON_ENABLED, _field("server", "daemon_enabled")
        ),
        "remote_catalog.launch_serves": _where_used(
            _Keys.DAEMON_ENABLED,
            lambda raw: (
                not remote_catalog.launch_serves([], {_Keys.DAEMON_ENABLED: raw})
            ),
        ),
    },
    _Keys.LINKEDIN_TRACE_MODE: {
        _Keys.LINKEDIN_TRACE_MODE: _through_variable(
            _Keys.LINKEDIN_TRACE_MODE,
            _parsed(_Keys.LINKEDIN_TRACE_MODE, unset="on_error"),
        ),
        "debug_trace": _where_used(_Keys.LINKEDIN_TRACE_MODE, _trace_mode_in_use),
    },
    _Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES: {
        _Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES: _through_variable(
            _Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES,
            _parsed(_Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES, unset=True),
        ),
        "update_check": _where_used(
            _Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES, _update_check_runs
        ),
        "remote_catalog.opted_out": _where_used(
            _Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES,
            lambda raw: (
                not remote_catalog.opted_out(
                    {_Keys.LINKEDIN_MCP_CHECK_FOR_UPDATES: raw}
                )
            ),
        ),
    },
}


def _any_case(word: str) -> st.SearchStrategy[str]:
    return st.lists(st.booleans(), min_size=len(word), max_size=len(word)).map(
        lambda upper: "".join(
            letter.upper() if up else letter for letter, up in zip(word, upper)
        )
    )


def _choice_spellings(key: str) -> st.SearchStrategy[str]:
    word = st.sampled_from(sorted(MEANINGS[key]))
    return st.one_of(
        st.builds(
            "{}{}{}".format,
            st.sampled_from(("", " ", "\t")),
            word.flatmap(_any_case),
            st.sampled_from(("", " ", "\t")),
        ),
        word.map(lambda spelling: spelling + "x"),
        st.sampled_from((" ", "\t")),
        _TEXT,
    ).filter(bool)


def test_every_setting_with_a_fixed_set_of_values_is_held_to_one_reading() -> None:
    for setting in loaders.SETTINGS:
        parses = [
            part.parse
            for part in (setting.env, setting.cli)
            if isinstance(part, loaders.Env | loaders.Option)
        ]
        if not any(isinstance(parse, loaders.Choice) for parse in parses):
            continue
        assert setting.env is not None
        key = setting.env.key
        assert key in MEANINGS and key in CHOICE_PATHS[key]
        if isinstance(setting.cli, loaders.Option):
            assert setting.cli.flag in CHOICE_PATHS[key]
        if isinstance(setting.cli, loaders.Switch):
            assert set(SWITCHES[key]) == {setting.cli.flag}
        if isinstance(setting.cli, loaders.SwitchPair):
            assert set(SWITCHES[key]) == {setting.cli.on, setting.cli.off}


@pytest.mark.parametrize("key", CHOICE_PATHS)
@given(data=st.data())
def test_every_way_to_give_a_choice_reads_a_spelling_alike(
    key: str, data: st.DataObject
) -> None:
    spelling = data.draw(_choice_spellings(key), label="spelling")

    readings = {path: read(spelling) for path, read in CHOICE_PATHS[key].items()}

    if not spelling.strip():
        assert len(set(readings.values())) == 1, readings
    else:
        meaning = MEANINGS[key].get(spelling.strip().lower(), _REFUSAL)
        assert set(readings.values()) == {meaning}, readings


@pytest.mark.parametrize(
    ("key", "spelling"), [(key, word) for key in MEANINGS for word in MEANINGS[key]]
)
def test_every_way_to_give_a_choice_reads_each_spelling_as_its_meaning(
    key: str, spelling: str
) -> None:
    for written in (spelling, f" {spelling.upper()} "):
        readings = {path: read(written) for path, read in CHOICE_PATHS[key].items()}
        assert set(readings.values()) == {MEANINGS[key][spelling]}, readings


@pytest.mark.parametrize(
    ("key", "flag"), [(key, flag) for key in SWITCHES for flag in SWITCHES[key]]
)
def test_a_switch_selects_what_its_variable_means(key: str, flag: str) -> None:
    selected = SWITCHES[key][flag]
    spelling = next(
        word for word, meaning in MEANINGS[key].items() if meaning == selected
    )
    opposite = next(
        word for word, meaning in MEANINGS[key].items() if meaning != selected
    )

    assert _load({key: opposite}, [flag]) == _load({key: spelling})


def test_the_transport_menu_selects_what_the_variable_reads() -> None:
    from linkedin_mcp_server import cli_main

    def choose(value: str | None) -> Callable[[list], dict[str, object]]:
        return lambda questions: {questions[0].name: value}

    with patch.object(cli_main.inquirer, "prompt") as prompt:
        prompt.side_effect = choose(None)
        cli_main.choose_transport_interactive()
    (question,) = prompt.call_args.args[0]
    offered: list[str] = [choice.value for choice in question.choices]
    shown = [str(choice).split()[0].lower() for choice in question.choices]

    read = CHOICE_PATHS[_Keys.TRANSPORT][_Keys.TRANSPORT]
    assert set(offered) == set(MEANINGS[_Keys.TRANSPORT].values())
    assert [MEANINGS[_Keys.TRANSPORT][label] for label in shown] == offered
    for value in offered:
        with patch.object(cli_main.inquirer, "prompt", side_effect=choose(value)):
            assert cli_main.choose_transport_interactive() == read(value) == value
