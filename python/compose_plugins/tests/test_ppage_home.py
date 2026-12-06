"""The address in the home network: what the plug-in gets, what the operator is asked, and
where the token never stands (PPAGE-R-HOME)."""
from __future__ import annotations

import logging

import pytest

from compose_plugins.errors import ConsentDenied, ManifestRefused, PluginContractRefusal
from compose_plugins.host import Host
from compose_plugins.manifest import schema_for

from ppage_helpers import (  # noqa: F401 - desk and logs are fixtures
    DOMAIN, HOME_UI, LEVELS, MARK, REASON, UI, Addresses, HomeHost, HostOfToday,
    HostWithoutTheMethod, check, command_line, content, desk, environment, line_of, logs,
    manifest,
)

TOKEN = f"{MARK}0000-word"


class NoAddress(RuntimeError):
    pass


def no_address():
    raise NoAddress("the table of addresses is gone")


def token_is_nowhere(d, logs, token=MARK) -> None:  # noqa: F811
    """Not in a log record, a status, or what the library keeps (its install log too)."""
    assert logs.find(token) == []
    assert not [s for s in d.statuses if token in s[1]]
    assert token not in d.pm.status(DOMAIN)
    assert token not in d.kept()


# --------------------------------------------------------------------------- #
# The value
# --------------------------------------------------------------------------- #
def test_ui_home(desk, logs):  # noqa: F811
    """There in ``start``, as the host gave it for this start; the token stands nowhere."""
    home = Addresses()
    d = desk(host=HomeHost, home=home)
    d.install(d.source(ui=HOME_UI))

    def look():
        """After each start: what the plug-in had, and the three looks for the token."""
        got, pid, token = d.starts()[-1], d.pm.running(DOMAIN).pid, home.tokens[-1]
        assert got["ui_home"] == d.host.given[-1]
        assert got["ui_home"]["token"] == token
        assert type(got["ui_port"]) is int and got["ui_port"] == d.pm.ui_port(DOMAIN)
        assert token not in command_line(pid) and not got["token_in_words"]
        assert token not in environment(pid) and not got["token_in_environment"]
        token_is_nowhere(d, logs)

    assert d.enable().get("ui_home"), "it isn't there in `start`"
    look()
    d.disable()
    d.enable()
    look()
    d.again()
    assert d.pm.resume(DOMAIN) == "running"
    look()
    d.update(d.source(version="1.1.0", ui=HOME_UI))
    look()
    d.disable()
    token_is_nowhere(d, logs)
    tokens = [s["ui_home"]["token"] for s in d.starts()]
    assert len(tokens) == 4 == len(set(tokens)), "an old token was used again"
    assert set(d.host.asked) == {DOMAIN}


def test_ui_home_a_start_that_fails_does_not_tell_the_token(desk, logs):  # noqa: F811
    d = desk(host=HomeHost, home=Addresses())
    d.install(d.source(ui=HOME_UI), fail=True)
    status = d.pm.enable(DOMAIN, operator="op")
    assert status.startswith("failed(") and "out of paper" in status
    assert d.starts()[-1].get("ui_home") == d.host.given[-1]
    token_is_nowhere(d, logs)


@pytest.mark.parametrize("host", [HomeHost, HostOfToday, HostWithoutTheMethod])
def test_ui_home_none_or_an_old_host(desk, host):  # noqa: F811
    d = desk(host=host)
    d.install(d.source(ui=HOME_UI))
    got = d.enable()
    assert "ui_home" in got, "it isn't there in `start`"
    assert got["ui_home"] is None and type(got["ui_port"]) is int


def test_ui_home_the_default_of_a_host(tmp_path):
    assert Host("testhost", state_root=tmp_path).ui_home(DOMAIN) is None


def test_ui_home_a_raise_counts_as_none_and_is_logged(desk, logs):  # noqa: F811
    d = desk(host=HomeHost, home=no_address)
    d.install(d.source(ui=HOME_UI))
    got = d.enable()
    assert d.host.asked, "the host wasn't asked"
    assert "ui_home" in got and got["ui_home"] is None
    assert logs.find("NoAddress") or logs.find("the table of addresses is gone")


@pytest.mark.parametrize("keys", [{}, {"ui": UI}, {"ui": UI, "contract": "0.5"}],
                         ids=["no-ui", "ui", "ui-0.5"])
def test_ui_home_is_not_for_a_plugin_that_does_not_ask(desk, keys):  # noqa: F811
    """With contract 0.5 it is green before the build too: it stays, for a build that gives
    the address to each plug-in with a page."""
    d = desk(host=HomeHost, home=Addresses())
    d.install(d.source(**keys))
    assert d.enable().get("ui_home") is None


def test_ui_home_inside_the_host_is_none(desk):  # noqa: F811
    d = desk(level="inprocess", host=HomeHost, home=Addresses())
    d.install(d.source(ui=HOME_UI))
    got = d.enable()
    assert "ui_home" in got and "ui_port" in got
    assert got["ui_home"] is None and got["ui_port"] is None


# --------------------------------------------------------------------------- #
# Another value
# --------------------------------------------------------------------------- #
def at(host) -> dict:
    return {"host": host, "token": TOKEN}


WRONG = {
    "empty text": "", "false": False, "zero": 0, "empty list": [], "empty object": {},
    "true": True, "text": "192.0.2.1", "pair": ("192.0.2.1", "a-word"),
    "no token": {"host": "192.0.2.1"}, "no host": {"token": TOKEN},
    "one more key": {**at("192.0.2.1"), "port": 8080},
    "token None": {"host": "192.0.2.1", "token": None},
    "token a number": {"host": "192.0.2.1", "token": 5},
    "token bytes": {"host": "192.0.2.1", "token": b"a-word"},
    "host None": at(None), "host a number": at(3221225985), "host empty": at(""),
    "host a name": at("printer.example"), "host IPv6": at("2001:db8::1"),
    "host too high": at("192.0.2.256"), "host three parts": at("192.0.2"),
    "host with a port": at("192.0.2.1:80"), "host with a line end": at("192.0.2.1\n"),
    "host with a mask": at("192.0.2.0/24")}


def refusal_at_enable(d) -> str:
    """Why the start is refused. The spec leaves open whether `enable` raises or fails."""
    try:
        status = d.pm.enable(DOMAIN, operator="op")
    except PluginContractRefusal as exc:
        return str(exc)
    assert status.startswith("failed("), f"it passed: {status}"
    return status


@pytest.mark.parametrize("case", WRONG)
def test_ui_home_a_wrong_value_refuses_the_start(desk, logs, case):  # noqa: F811
    d = desk(host=HomeHost, home=lambda: WRONG[case])
    d.install(d.source(ui=HOME_UI))
    why = refusal_at_enable(d)
    assert "ui_home" in why
    assert d.starts() == [] and not d.is_up()
    assert MARK not in why, "the refusal tells the token"
    token_is_nowhere(d, logs)


def test_ui_home_a_wrong_value_at_a_restart(desk, logs):  # noqa: F811
    """`resume` never raises for the plug-in: here the reason stands in the status."""
    answers = [None]
    d = desk(host=HomeHost, home=lambda: answers[0])
    d.install(d.source(ui=HOME_UI))
    d.enable()
    d.again()
    answers[0] = at("printer.example")
    status = d.pm.resume(DOMAIN)
    assert status.startswith("failed(") and "ui_home" in status
    assert len(d.starts()) == 1 and not d.is_up()
    token_is_nowhere(d, logs)
    answers[0] = at("192.0.2.7")
    assert d.pm.resume(DOMAIN) == "running"
    assert d.starts()[-1]["ui_home"] == answers[0]


# --------------------------------------------------------------------------- #
# The controls: each of the three looks finds a token that does stand there. They need nothing
# new, so they are green before the build too, and stay.
# --------------------------------------------------------------------------- #
def child_of(d, port_arg) -> "tuple[dict, int]":
    """A usual plug-in with a page, in a child that the library starts as any other."""
    d.install(d.source(contract="0.5", ui={"port_arg": port_arg, "ui_path": "/"}))
    return d.enable(), d.pm.running(DOMAIN).pid


def test_ui_home_control_the_look_at_the_command_line(desk):  # noqa: F811
    got, pid = child_of(desk(), ["--port", "{port}", f"--word={TOKEN}"])
    assert TOKEN in command_line(pid) and got["token_in_words"]
    assert TOKEN not in environment(pid) and not got["token_in_environment"]


def test_ui_home_control_the_look_at_the_environment(desk, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PAGE_WORD", TOKEN)
    got, pid = child_of(desk(), ["--port", "{port}"])
    assert TOKEN in environment(pid) and got["token_in_environment"]
    assert TOKEN not in command_line(pid) and not got["token_in_words"]


def raised_with(text: str) -> Exception:
    try:
        raise ValueError(text)
    except ValueError as exc:
        return exc


@pytest.mark.parametrize("how, args, kw", [
    ("in the text", (f"page at {TOKEN}",), {}),
    ("as an argument", ("page at %s", {"host": "192.0.2.1", "token": TOKEN}), {}),
    ("beside it", ("page",), {"extra": {"home": at("192.0.2.1")}}),
    ("in a traceback", ("page",), {"exc_info": raised_with(TOKEN)})], ids=lambda x: str(x)[:14]
    if isinstance(x, str) else "")
@pytest.mark.parametrize("logger", ["compose_plugins.runner", "compose_plugins.lifecycle",
                                    "compose_plugins.quiet", "another"])
def test_ui_home_control_the_look_at_the_log(logs, logger, how, args, kw):  # noqa: F811
    log = logging.getLogger(logger)
    log.debug("page opened")
    assert logs.records and logs.find(MARK) == []
    log.debug(*args, **kw)
    assert len(logs.find(TOKEN)) == 1, how


# --------------------------------------------------------------------------- #
# The consent
# --------------------------------------------------------------------------- #
WORDS = "can be opened from other devices in your home network: "


@pytest.mark.parametrize("reason", [REASON, "x", "é" * 120])
@pytest.mark.parametrize("level", LEVELS)
def test_home_consent(level, reason):
    data = manifest(ui={**UI, "home_network": reason})
    assert line_of(content(data, level), "ui.home_network") == WORDS + reason


@pytest.mark.parametrize("reason", ["", "x" * 121, "a\nb", "a\rb", "a b", "a\n", None, 5,
                                    True, [REASON]], ids=lambda x: ascii(x)[:12])
def test_home_consent_needs_a_reason_of_one_line(reason):
    with pytest.raises(ManifestRefused) as ei:
        check(manifest(ui={**UI, "home_network": reason}))
    assert set(ei.value.fields) == {"ui.home_network"}
    assert check(manifest(ui=HOME_UI)).data["ui"] == HOME_UI


def test_home_consent_in_the_schema_file():
    jsonschema = pytest.importorskip("jsonschema")
    reader = jsonschema.Draft202012Validator(schema_for({"contract": "0.6"}))
    assert list(reader.iter_errors(manifest(ui=HOME_UI))) == []
    for bad in ("", "x" * 121, 5):
        assert list(reader.iter_errors(manifest(ui={**UI, "home_network": bad}))), bad


@pytest.mark.parametrize("old", [{"ui": UI}, {}, {"ui": UI, "contract": "0.5"}],
                         ids=["ui", "no-ui", "ui-0.5"])
def test_home_consent_an_update_that_adds_it_is_asked(desk, old):  # noqa: F811
    d = desk(host=HomeHost, home=Addresses())
    d.install(d.source(**old))
    d.enable()
    src = d.source(version="1.1.0", ui=HOME_UI)
    d.host.decision = "refused"
    with pytest.raises(ConsentDenied):
        d.update(src)
    d.host.decision = "granted"
    d.disable()
    assert d.enable().get("ui_home") is None, "a refused update gave the address"
    prompt = d.update(src)
    assert prompt.gate and len(d.host.gate_calls) == 3, "it passed without the gate"
    shown = d.host.gate_calls[2].content
    assert [x.value for x in shown.lines if x.added] == [WORDS + REASON]
    assert "ui.home_network" in d.pm.record(DOMAIN)["granted"]
    assert d.starts()[-1]["ui_home"] == d.host.given[-1]


@pytest.mark.parametrize("new", [HOME_UI, UI], ids=["keeps", "drops"])
def test_home_consent_an_update_that_adds_nothing_is_not_asked(desk, new):  # noqa: F811
    d = desk()
    d.install(d.source(ui=HOME_UI))
    prompt = d.update(d.source(version="1.1.0", ui=new))
    assert not prompt.gate and len(d.host.gate_calls) == 1
