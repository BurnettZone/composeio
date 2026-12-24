"""HTTP servers that bind and listen WITHOUT a name lookup ([CXC-NL-HTTP-BIND-NAME-LOOKUP]).

``http.server.HTTPServer.server_bind`` calls ``socket.getfqdn(host)`` between ``bind()`` and ``listen()`` to fill
``server_name``, which nothing reads. While a slow resolver (a CI runner's) answers, the port is BOUND BUT NOT
LISTENING, and on macOS a client's connect to it is met with silence (``urlopen error timed out``), not a refusal.
These classes skip the lookup; ``server_name`` is the bound host, ``server_port`` the bound port.
"""
from __future__ import annotations

import socketserver
from http.server import HTTPServer, ThreadingHTTPServer


class _NoLookup:
    def server_bind(self):  # noqa: D401 - replaces HTTPServer.server_bind
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class NoLookupHTTPServer(_NoLookup, HTTPServer):
    """``HTTPServer`` whose bind never asks a resolver."""


class NoLookupThreadingHTTPServer(_NoLookup, ThreadingHTTPServer):
    """``ThreadingHTTPServer`` whose bind never asks a resolver."""
