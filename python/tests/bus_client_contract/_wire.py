"""A recording TCP proxy in front of the repository's real test broker, and a raw MQTT peer.

The proxy records what the client under test SENDS (CONNECT, PUBLISH, SUBSCRIBE, DISCONNECT), so a
wire scenario judges the bytes and not the client's own account of them.  It can refuse, cut,
answer as a 3.1.1-only broker, and hold each packet the client sends for `delay_s` before passing
it on (a slow hop, as a loaded machine makes one: a peer that talks to the broker directly then
outruns the client under test).
"""
from __future__ import annotations

import json
import socket
import threading
import time

import paho.mqtt.client as paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from composeio.paho_compat import new_paho_client

_WIDTH = {1: (0x01, 0x17, 0x19, 0x24, 0x25, 0x28, 0x29, 0x2A), 2: (0x13, 0x21, 0x22, 0x23),
          4: (0x02, 0x11, 0x18, 0x27)}
_TEXT = (0x03, 0x08, 0x12, 0x15, 0x1A, 0x1C, 0x1F, 0x09, 0x16)


def _varint(b, i):
    value = shift = 0
    while True:
        byte = b[i]
        i += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, i


def _bin(b, i):
    n = int.from_bytes(b[i:i + 2], "big")
    return b[i + 2:i + 2 + n], i + 2 + n


def _props(b, i):
    n, i = _varint(b, i)
    end, out = i + n, {}
    while i < end:
        pid, i = _varint(b, i)
        for width, ids in _WIDTH.items():
            if pid in ids:
                out[pid] = int.from_bytes(b[i:i + width], "big")
                i += width
                break
        else:
            if pid == 0x0B:
                out[pid], i = _varint(b, i)
            elif pid in _TEXT:
                out[pid], i = _bin(b, i)
            elif pid == 0x26:
                _, i = _bin(b, i)
                _, i = _bin(b, i)
            else:
                raise ValueError(f"unknown MQTT property {pid}")
    return out, end


def _parse_will(b, i, cflags, level):
    wprops = {}
    if level == 5:
        wprops, i = _props(b, i)
    topic, i = _bin(b, i)
    payload, i = _bin(b, i)
    return {"topic": topic.decode(), "payload": payload, "qos": (cflags >> 3) & 3,
            "retain": bool(cflags & 0x20), "delay": wprops.get(0x18, 0)}


def _parse_connect(b):
    _, i = _bin(b, 0)
    level, cflags, keepalive = b[i], b[i + 1], int.from_bytes(b[i + 2:i + 4], "big")
    i += 4
    props = {}
    if level == 5:
        props, i = _props(b, i)
    cid, i = _bin(b, i)
    out = {"level": level, "keepalive": keepalive, "clean_start": bool(cflags & 2),
           "session_expiry": props.get(0x11, 0), "client_id": cid.decode(), "will": None}
    if cflags & 4:
        out["will"] = _parse_will(b, i, cflags, level)
    return out


def _parse_publish(flags, b, level):
    qos = (flags >> 1) & 3
    topic, i = _bin(b, 0)
    if qos:
        i += 2
    props = {}
    if level == 5:
        props, i = _props(b, i)
    return {"topic": topic.decode(), "qos": qos, "retain": bool(flags & 1),
            "expiry": props.get(0x02), "alias": props.get(0x23), "payload": b[i:]}


def _parse_subscribe(b, level):
    i = 2
    if level == 5:
        _, i = _props(b, i)
    filters = []
    while i < len(b):
        f, i = _bin(b, i)
        filters.append(f.decode())
        i += 1
    return {"filters": filters}


def parse(kind, flags, b, level):
    if kind == 1:
        return "CONNECT", _parse_connect(b)
    if kind == 3:
        return "PUBLISH", _parse_publish(flags, b, level)
    if kind == 8:
        return "SUBSCRIBE", _parse_subscribe(b, level)
    if kind == 14:
        return "DISCONNECT", {"reason": b[0] if b else 0}
    return f"TYPE{kind}", {}


class Connection:
    def __init__(self):
        self.packets = []           # (name, fields), in arrival order

    def of(self, name):
        return [f for n, f in self.packets if n == name]


class Proxy:
    def __init__(self, broker_port):
        self.broker_port = broker_port
        self.connections = []
        self.refuse = False
        self.refuse_v5 = False
        self.delay_s = 0.0          # held before each packet the client sends is passed on
        self._socks = []
        self._lock = threading.Lock()
        self._server = socket.socket()
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(16)
        self._server.settimeout(0.1)
        self.port = self._server.getsockname()[1]
        self._closing = False
        self._threads = [threading.Thread(target=self._accept, daemon=True)]
        self._threads[0].start()

    @property
    def address(self):
        return f"127.0.0.1:{self.port}"

    def _accept(self):
        while not self._closing:
            try:
                client, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            client.settimeout(None)
            if self.refuse:
                client.close()
                continue
            conn = Connection()
            self.connections.append(conn)
            try:
                up = socket.create_connection(("127.0.0.1", self.broker_port), timeout=2)
            except OSError:
                client.close()
                continue
            up.settimeout(None)
            with self._lock:
                self._socks += [client, up]
            for target, args in ((self._up, (client, up, conn)), (self._down, (up, client))):
                t = threading.Thread(target=target, args=args, daemon=True)
                self._threads.append(t)
                t.start()

    @staticmethod
    def _shut(*socks):
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def _up(self, client, up, conn):
        buf, level = b"", 4
        try:
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                buf, level = self._pass_on(buf + chunk, level, client, up, conn)
                if level is None:
                    return
        except OSError:
            pass
        finally:
            self._shut(client, up)

    def _pass_on(self, buf, level, client, up, conn):
        """Record and pass on each whole packet in `buf` -> (what is left, the protocol level), or
        a level of None once a version 5 CONNECT is refused."""
        while len(buf) >= 2:
            try:
                length, start = _varint(buf, 1)
            except IndexError:
                break
            if len(buf) < start + length:
                break
            packet, body = buf[:start + length], buf[start:start + length]
            buf = buf[start + length:]
            name, fields = parse(packet[0] >> 4, packet[0] & 0x0F, body, level)
            fields["at"] = time.monotonic()
            conn.packets.append((name, fields))
            if name == "CONNECT":
                level = fields["level"]
                if self.refuse_v5 and level == 5:
                    client.sendall(b"\x20\x02\x00\x01")     # 3.1.1: unacceptable version
                    return buf, None
            if self.delay_s:
                time.sleep(self.delay_s)
            up.sendall(packet)
        return buf, level

    def _down(self, up, client):
        try:
            while True:
                chunk = up.recv(65536)
                if not chunk:
                    break
                client.sendall(chunk)
        except OSError:
            pass
        finally:
            self._shut(client, up)

    def cut(self):
        """Close every connection without a DISCONNECT."""
        with self._lock:
            socks, self._socks = self._socks, []
        self._shut(*socks)

    def close(self):
        self._closing = True
        self.cut()
        self._server.close()
        for t in self._threads:
            t.join(2)

    def packets(self, name):
        return [f for c in list(self.connections) for f in c.of(name)]

    def publishes(self, suffix=None):
        out = [p for p in self.packets("PUBLISH")]
        if suffix is not None:
            out = [p for p in out if p["topic"].split("/", 2)[-1] == suffix]
        return out


class RawPeer:
    """A plain paho client talking to the broker itself: no code under test."""

    def __init__(self, port, *, v5=True, listen=None):
        self.got = []               # (topic, payload, retain, qos)
        self.v5 = v5
        self._ready = threading.Event()
        c = new_paho_client(mqtt=paho, client_id=f"raw-{time.monotonic_ns()}",
                            protocol=paho.MQTTv5 if v5 else paho.MQTTv311)

        def on_connect(client, *args):
            if listen:
                client.subscribe(listen, qos=1)
            else:
                self._ready.set()

        c.on_connect = on_connect
        c.on_subscribe = lambda *a: self._ready.set()
        c.on_message = lambda cl, u, m: self.got.append((m.topic, m.payload, bool(m.retain), m.qos))
        c.connect("127.0.0.1", port)
        c.loop_start()
        self.client = c
        assert self._ready.wait(5), "the raw peer did not connect"

    PUBLISH_KEYS = ("scope", "retain", "qos", "expiry")

    def publish(self, ns, envelope, **how):
        """`how` holds the keywords `scope` ("global"), `retain` (False), `qos` (1) and `expiry`."""
        unknown = set(how) - set(self.PUBLISH_KEYS)
        assert not unknown, f"publish() takes no keyword {sorted(unknown)}"
        props = None
        if how.get("expiry") is not None:
            props = Properties(PacketTypes.PUBLISH)
            props.MessageExpiryInterval = how["expiry"]
        kwargs = {"properties": props} if self.v5 else {}
        payload = envelope if isinstance(envelope, bytes) else json.dumps(envelope)
        info = self.client.publish(f"composeio/{how.get('scope', 'global')}/{ns}", payload,
                                   qos=how.get("qos", 1), retain=how.get("retain", False), **kwargs)
        info.wait_for_publish(5)

    def on(self, ns):
        return [(json.loads(p), retain) for t, p, retain, _ in list(self.got)
                if t.split("/", 2)[-1] == ns and p]

    def close(self):
        self.client.disconnect()
        self.client.loop_stop()
