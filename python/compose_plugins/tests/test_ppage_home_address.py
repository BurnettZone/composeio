"""``ui_home``: given only to a plug-in that asks for it with ``home_network``, and never with an
address that other devices of the home network can't open."""
from __future__ import annotations

import pytest

from compose_plugins.errors import PluginContractRefusal

from ppage_helpers import (  # noqa: F401 - desk and logs are fixtures
    DOMAIN, HOME_UI, MARK, UI, Addresses, HomeHost, desk, logs,
)

TOKEN = MARK + "home-word"


def at(host) -> dict:
    return {"host": host, "token": TOKEN}


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
@pytest.mark.parametrize("keys", [{}, {"ui": UI}], ids=["no-ui", "ui"])
def test_a_plugin_without_home_network_gets_no_ui_home(desk, keys, level):  # noqa: F811
    d = desk(level=level, host=HomeHost, home=Addresses())
    d.install(d.source(**keys))
    got = d.enable()
    assert "ui_home" not in got, "it was given a ui_home it didn't ask for"
    assert "data_dir" in got
    assert d.host.asked == []


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_a_plugin_with_home_network_still_gets_it(desk, level):  # noqa: F811
    d = desk(level=level, host=HomeHost, home=Addresses())
    d.install(d.source(ui=HOME_UI))
    got = d.enable()
    assert "ui_home" in got
    assert got["ui_home"] == (None if level == "inprocess" else d.host.given[-1])


# --------------------------------------------------------------------------- #
# Addresses that other devices can't open
# --------------------------------------------------------------------------- #
REFUSED = {"127.0.0.1": "loopback", "127.9.8.7": "loopback", "224.0.0.1": "multicast",
           "239.255.255.250": "multicast", "255.255.255.255": "broadcast",
           "0.0.0.0": "all of them"}


def refusal_at_enable(d) -> str:
    try:
        status = d.pm.enable(DOMAIN, operator="op")
    except PluginContractRefusal as exc:
        return str(exc)
    assert status.startswith("failed("), f"it passed: {status}"
    return status


@pytest.mark.parametrize("host", REFUSED)
def test_home_network_refuses_an_address_others_cannot_open(desk, logs, host):  # noqa: F811
    d = desk(host=HomeHost, home=lambda: at(host))
    d.install(d.source(ui=HOME_UI))
    why = refusal_at_enable(d)
    assert "ui_home" in why and REFUSED[host] in why, why
    assert TOKEN not in why
    assert d.starts() == [] and not d.is_up()
    assert not logs.find(TOKEN)


@pytest.mark.parametrize("host", ["192.0.2.1", ".".join(("192", "168", "1", "20")), ".".join(("10", "0", "0", "255")),
                  ".".join(("172", "16", "0", "1"))])
def test_home_network_takes_an_address_of_the_home_network(desk, host):  # noqa: F811
    d = desk(host=HomeHost, home=lambda: at(host))
    d.install(d.source(ui=HOME_UI))
    assert d.enable()["ui_home"] == at(host)
