"""The CHILD side of the subprocess runner. Run as
``python -m compose_plugins._child --fd N`` by the runner only.

It reads ``configure`` then ``start``, builds a PRIVATE in-process ComposeBus
(never started: no clock, no heartbeat, no connector), starts the plug-in on
it, and bridges: every message the plug-in emits on a declared publish, and every
STATE under ``notice/`` (the host holds it to the declared kinds), becomes a bus
frame to the host; every bus frame from the host is replayed with source ``_host``
(never echoed back). It polls ``health_reason()`` and reports
``_ctl: health`` / ``_ctl: degraded`` on change. ``stop`` stops the plug-in and
exits 0. An exception in the plug-in exits non-zero with the reason on stderr.
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import traceback
from typing import Any, Callable

from composebus.transport import BusMessage, MessageType

from .derive import resolve_entry
from .requests import ChildLink, is_request_name
from .runner import (CTL_TO_CHILD, HOST_SOURCE, RunnerRefused, ctl_frame,
                     frame_from_message, give, recover_ui_port, replay_in_child,
                     survive_poll)

HEALTH_POLL_S = 0.2

#: the runner's own command-line options: name -> required
RUNNER_OPTIONS = {"--fd": True}


def _leading_options(words: "list[str]") -> "tuple[dict[str, str], int] | None":
    """The runner's own options at the front of ``words``, each read once, and how many words
    they took. None, with the reason on stderr, when one has no value or the first word is an
    option the runner does not know."""
    given: "dict[str, str]" = {}
    i = 0
    while i < len(words) and words[i] in RUNNER_OPTIONS and words[i] not in given:
        if i + 1 >= len(words):
            print(f"runner option {words[i]} needs a value", file=sys.stderr)
            return None
        given[words[i]] = words[i + 1]
        i += 2
    if i == 0 and words and words[0].startswith("-"):
        print(f"unknown runner option {words[0]!r} (the options are {sorted(RUNNER_OPTIONS)})",
              file=sys.stderr)
        return None
    return given, i


def _runner_words(words: "list[str]") -> "tuple[argparse.Namespace, list[str]] | None":
    """The runner's own options as a namespace, and the words after them (what a host
    appended). None, with the reason on stderr, when the options are refused."""
    leading = _leading_options(words)
    if leading is None:
        return None
    given, i = leading
    missing = [o for o, required in RUNNER_OPTIONS.items() if required and o not in given]
    if missing:
        print(f"runner option {missing[0]} is required", file=sys.stderr)
        return None
    try:
        args = argparse.Namespace(fd=int(given["--fd"]))
    except ValueError:
        print(f"runner option --fd {given['--fd']!r} is not an int", file=sys.stderr)
        return None
    return args, words[i:]


def _handshake(read_obj) -> "dict | None":
    """Read ``configure`` then ``start``; the configure frame, or None, with the reason on
    stderr, when either frame is another one."""
    cfg = read_obj()
    if cfg.get("_ctl") != "configure":
        print("protocol: first frame must be _ctl=configure", file=sys.stderr)
        return None
    if read_obj().get("_ctl") != "start":
        print("protocol: second frame must be _ctl=start", file=sys.stderr)
        return None
    return cfg


def _extra_word_refused(template: "list[str] | None", appended: "list[str]") -> bool:
    """True, with the reason on stderr, when a word stands before the port tokens (or, with no
    ``ui`` declared, anywhere after the runner's own options)."""
    extra = appended[:len(appended) - len(template)] if template else appended
    if not extra:
        return False
    # a word before the port tokens that is not a runner option
    what = "duplicate" if extra[0] in RUNNER_OPTIONS else "unknown"
    # the ui-port heading only when the plug-in declares a ui (otherwise there are no
    # port tokens to speak of)
    why = ("ui port not recovered: " if template else "") + \
        f"{what} runner option {extra[0]!r}" + (" before the port tokens" if template else "")
    print(f"{why} (the options are {sorted(RUNNER_OPTIONS)})", file=sys.stderr)
    return True


def _recovered_ui_port(template: "list[str] | None", appended: "list[str]",
                       from_sys_argv: bool) -> "int | None":
    """The port a host appended for a declared ``ui``, or None when the manifest declares
    none. Raises ``RunnerRefused`` when the tokens do not give one."""
    if template is None:
        return None
    ui_port = recover_ui_port(template, appended)
    if from_sys_argv:       # the plug-in must not see the port tokens in sys.argv
        del sys.argv[len(sys.argv) - len(template):]
    return ui_port


def _tell(plugin, cfg: dict, ui_port: "int | None", bus=None) -> None:
    """Set what the plug-in is told BEFORE its start. (0.7) A plug-in that the host gave a
    reply namespace gets ``request_link``, its link for request and reply."""
    if cfg.get("ui_port_arg") is not None:
        plugin.ui_port = ui_port            # an int
    give(plugin, cfg.get("given", {}))      # nothing from a host before 0.6
    if cfg.get("reply_to") and bus is not None:
        give(plugin, {"request_link": ChildLink(bus, cfg["reply_to"])})


class _Link:
    """The child's end of the link: one thread reads the host's frames, any thread may send."""

    def __init__(self, fd: int):
        self._sock = socket.socket(fileno=fd)
        self._rfile = self._sock.makefile("rb")
        self._wlock = threading.Lock()

    def send(self, data: bytes) -> None:
        with self._wlock:
            self._sock.sendall(data)

    def read_obj(self) -> dict:
        raw = self._rfile.readline()
        if not raw:
            raise SystemExit(0)   # host closed the link
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("frame is not a JSON object")
        if "_ctl" in obj and obj["_ctl"] not in CTL_TO_CHILD:
            print(f"protocol: _ctl {obj['_ctl']!r} refused", file=sys.stderr)
            raise SystemExit(4)
        return obj


def _bridge_to_host(bus, link: _Link, publishes: "set[tuple[str, str]]") -> None:
    """What the plug-in says on ``bus`` goes to the host, as far as it may."""
    def forward(msg: BusMessage) -> None:
        if msg.source == HOST_SOURCE:
            return
        # every notice goes on, also one of an undeclared kind: the host refuses and names it;
        # (0.7) so does every STATE under verbs/ and replies/, which the host's guard decides
        if (msg.namespace, msg.type.name) in publishes or (
                msg.type is MessageType.STATE and (msg.namespace.startswith("notice/")
                                                   or is_request_name(msg.namespace))):
            link.send(frame_from_message(msg))

    bus.on_message(forward)


def _started(cfg: dict, bus, ui_port: "int | None") -> Any:
    """The plug-in, made, told and started; None, with the reason on stderr, when that raised."""
    try:
        cls = resolve_entry(cfg["entry"])
        plugin = cls(config=cfg["config"])
        _tell(plugin, cfg, ui_port, bus)
        plugin.start(bus)
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        where = f" (ui_port {ui_port})" if ui_port is not None else ""
        print(f"start raised {type(exc).__name__}: {exc}{where}", file=sys.stderr)
        return None
    return plugin


def _report_health(plugin, send: "Callable[[bytes], None]") -> threading.Event:
    """Report the health now, and from a thread of its own on each change, until the event
    that this returns is set."""
    stop = threading.Event()
    last: "list[object]" = [object()]

    def report() -> None:
        probe = getattr(plugin, "health_reason", None)
        reason = probe() if callable(probe) else None
        if reason != last[0]:
            last[0] = reason
            send(ctl_frame("health", state="running") if reason is None
                 else ctl_frame("degraded", reason=reason))

    report()

    def poll() -> None:
        # one failed probe or send is logged and the next poll runs: the child's health is
        # reported for the life of the child, not until the first failure
        tick = survive_poll(report, "child health poll")
        while not stop.wait(HEALTH_POLL_S):
            tick()

    threading.Thread(target=poll, daemon=True).start()
    return stop


def _serve(plugin, bus, link: _Link, stop: threading.Event) -> int:
    """Replay what the host sends, until its ``stop``."""
    while True:
        obj = link.read_obj()
        if obj.get("_ctl") == "stop":
            stop.set()
            plugin.stop()
            return 0
        if "_ctl" in obj:
            continue   # configure/start again: ignored
        replay_in_child(bus, BusMessage.from_json(obj), HOST_SOURCE)


def main(argv: "list[str] | None" = None) -> int:
    # the runner's OWN options, by name; each is read once, from the front. Whatever follows
    # them is the tokens a host appended for a declared ``ui``: read once, below, to recover
    # the port, and passed to nothing else. A valid port declaration such as "--fd {port}" or
    # "-h {port}" therefore cannot collide (its words come after the runner's own).
    parsed = _runner_words(list(sys.argv[1:] if argv is None else argv))
    if parsed is None:
        return 2
    args, appended = parsed
    link = _Link(args.fd)
    cfg = _handshake(link.read_obj)
    if cfg is None:
        return 4
    for p in reversed(cfg["sys_path"]):
        sys.path.insert(0, p)
    publishes = {tuple(x) for x in cfg["publishes"]}
    template = cfg.get("ui_port_arg")      # None: the manifest declares no ``ui``
    if _extra_word_refused(template, appended):
        return 2
    try:
        ui_port = _recovered_ui_port(template, appended, from_sys_argv=argv is None)
    except RunnerRefused as exc:
        print(str(exc), file=sys.stderr)
        return 3

    from composebus.bus import ComposeIOBus
    bus = ComposeIOBus(bus_id=f"child-{cfg['domain']}")
    _bridge_to_host(bus, link, publishes)
    plugin = _started(cfg, bus, ui_port)
    if plugin is None:
        return 3
    health = _report_health(plugin, link.send)
    try:
        return _serve(plugin, bus, link, health)
    finally:
        health.set()     # the poll lives through a failed probe, so it must end with the serving


if __name__ == "__main__":
    sys.exit(main())
