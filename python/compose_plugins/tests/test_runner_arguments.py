"""What a caller sees of ``SubprocessPlugin`` before it runs: the arguments, the checks, the
attributes, and that no text of the object shows the configuration or the token of the page."""
from __future__ import annotations

import copy
import inspect
import pickle
import pprint
import time

import pytest

from compose_plugins import runner as R

NEEDED = ("domain", "entry", "sys_path", "config", "bus", "publishes", "subscribes", "on_status")
DEFAULTS = {"start_timeout": 15.0, "socketpair": R.make_socketpair, "ui_port_arg": None,
            "ui_port": None, "notice_publishes": (), "notice_subscribes": (),
            "queue_limit": 1000, "queue_bytes": 64 * 1024 * 1024, "write_timeout_s": 300.0,
            "audiences_limit": 64, "steady": time.monotonic,
            # (0.7) request and reply: where a line under verbs/ or replies/ goes, and the reply
            # namespace told in configure; None for a plug-in without ``verbs``
            "requests": None, "reply_to": None}
TOKEN, PASSWORD = "tok-5a1d", "pw-77e0"


def needed() -> dict:
    return dict(domain="printer", entry="printer.plugin:P", sys_path=["/x"],
                config={"password": PASSWORD}, bus=None, publishes={("plugins/printer/a", "STATE")},
                subscribes={("plugins/printer/b", "EVENT")}, on_status=print)


def made(cls=R.SubprocessPlugin, **more):
    return cls(**needed(), **more)


def test_the_names_the_order_and_the_defaults():
    got = dict(inspect.signature(R.SubprocessPlugin).parameters)
    assert tuple(got) == NEEDED + tuple(DEFAULTS)
    assert {p.kind for p in got.values()} == {inspect.Parameter.KEYWORD_ONLY}
    assert {n for n, p in got.items() if p.default is inspect.Parameter.empty} == set(NEEDED)
    assert {n: got[n].default for n in DEFAULTS} == DEFAULTS


@pytest.mark.parametrize("name", NEEDED)
def test_a_needed_argument_is_missing(name):
    args = needed()
    del args[name]
    with pytest.raises(TypeError, match=name):
        R.SubprocessPlugin(**args)


def test_an_argument_by_place_and_an_unknown_one_are_refused():
    with pytest.raises(TypeError):
        R.SubprocessPlugin("printer", **{k: v for k, v in needed().items() if k != "domain"})
    for name in ("given", "level", "status", "surprise"):
        with pytest.raises(TypeError, match=name):
            made(**{name: 1})


def test_the_limits_are_checked_before_the_port():
    with pytest.raises(ValueError, match="queue_limit"):
        made(queue_limit=0, ui_port=8000)
    with pytest.raises(ValueError, match="write_timeout_s"):
        made(write_timeout_s=0, ui_port=8000)
    for half in ({"ui_port": 8000}, {"ui_port_arg": ["--port", "{port}"]}):
        with pytest.raises(R.RunnerRefused, match="together or not at all"):
            made(**half)


def test_the_attributes_are_what_was_given():
    args = needed()
    plugin = R.SubprocessPlugin(**args)
    assert all(getattr(plugin, n) is args[n] for n in NEEDED)
    assert (plugin.start_timeout, plugin.ui_port_arg, plugin.ui_port, plugin.queue_limit,
            plugin.write_timeout_s) == (15.0, None, None, 1000, 300.0)
    assert (plugin.level, plugin.tag, plugin.status) == ("subprocess", "plugin:printer", "stopped")
    assert (plugin.proc, plugin.sock, plugin.pid, plugin.is_up()) == (None, None, None, False)
    assert plugin.counts() == {"states_replaced": 0, "events_dropped": 0, "publishes_refused": 0}
    more = made(ui_port_arg=["{port}"], ui_port=8000, start_timeout=2, queue_limit=3,
                write_timeout_s=4, notice_publishes=iter(["mail", "mail"]),
                notice_subscribes=iter(["notice/*"]))
    assert (more.ui_port_arg, more.ui_port, more.start_timeout, more.queue_limit,
            more.write_timeout_s) == (["{port}"], 8000, 2, 3, 4)
    assert (more.notice_publishes, more.notice_subscribes) == (frozenset(["mail"]), ("notice/*",))


def test_two_plugins_share_nothing_that_changes():
    one, two = made(), made()
    one.refused_frames.append("x:STATE")
    one.given = {"ui_home": {"host": "192.0.2.1", "token": TOKEN}}
    assert two.refused_frames == [] and two.given == {} == R.SubprocessPlugin.given
    assert one._log is not two._log and one._status_lock is not two._status_lock


def test_the_given_link_and_clock_are_used():
    class Asked(Exception):
        pass

    def link():
        raise Asked

    with pytest.raises(Asked):
        made(socketpair=link).start()
    times = iter([5.0])
    made(steady=lambda: next(times))._log.note("n", "refused", "a line")
    assert list(times) == []


def test_no_text_of_it_shows_the_configuration_or_the_token():
    plugin = made()
    plugin.given = {"data_dir": "/d", "ui_home": {"host": "192.0.2.1", "token": TOKEN}}
    texts = [repr(plugin), str(plugin), f"{plugin}", "%r" % [plugin], pprint.pformat(plugin),
             pprint.pformat({"run": plugin})]
    assert PASSWORD in repr(plugin.config) and TOKEN in repr(plugin.given)      # the look works
    for text in texts:
        assert "SubprocessPlugin object at" in text
        assert PASSWORD not in text and TOKEN not in text and "config" not in text


def test_it_is_equal_to_itself_alone_and_can_be_a_key():
    args = needed()
    one, two = R.SubprocessPlugin(**args), R.SubprocessPlugin(**args)
    assert one == one and one != two
    assert {one: 1, two: 2}[one] == 1 and hash(one) == object.__hash__(one)


def test_it_still_cannot_be_pickled():
    with pytest.raises(TypeError, match="pickle"):
        pickle.dumps(made())
    assert copy.copy(made()).domain == "printer"


class Fixed(R.SubprocessPlugin):
    """A host's own one, with an ``__init__`` of its own and other fixed values."""
    level = "subprocess-fixed"
    given = {"data_dir": "/fixed"}
    REFUSED_KEPT = 1

    def __init__(self, domain: str, **more):
        super().__init__(**dict(needed(), domain=domain), **more)
        self.extra = True


def test_a_subclass_with_its_own_init():
    plugin = Fixed("scanner", queue_limit=7)
    assert (plugin.domain, plugin.tag, plugin.queue_limit) == ("scanner", "plugin:scanner", 7)
    assert (plugin.level, plugin.given, plugin.extra) == ("subprocess-fixed",
                                                           {"data_dir": "/fixed"}, True)
    for name in "ab":
        plugin._refuse(name, "STATE")
    assert plugin.refused_frames == ["a:STATE"]
    assert PASSWORD not in repr(plugin) and "Fixed object at" in repr(plugin)
    with pytest.raises(ValueError, match="queue_limit"):
        Fixed("scanner", queue_limit=0)
