#!/usr/bin/env python3
"""Copy python/composeio/listen_policy.py to the services that are deployed on their own.

The services are separate programs, so each carries the text of the one shared decision
([REQ-NET-LISTEN-LOCAL-DEFAULT]): a file beside server.py, and, for the hub that is deployed as one
file, a block between two marker lines in hub.py. Run this after you change the canonical file;
tests/test_listen_on_this_machine.py fails while a copy differs.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "python" / "composeio" / "listen_policy.py"
COPIES = [ROOT / "services" / d / "listen_policy.py"
          for d in ("bus_storage", "fingerprint_template_store", "coordination_relay", "print_services")]
HUB = ROOT / "services" / "service_hub" / "hub.py"
BEGIN = "# --- listen_policy: begin (verbatim copy; tests/test_listen_on_this_machine.py)\n"
END = "# --- listen_policy: end\n"


def hub_text(hub: str, canonical: str) -> str:
    """`hub` with the block between the markers replaced by `canonical`."""
    head, rest = hub.split(BEGIN, 1)
    return head + BEGIN + canonical + END + rest.split(END, 1)[1]


def main() -> None:
    canonical = CANONICAL.read_text()
    for path in COPIES:
        path.write_text(canonical)
    HUB.write_text(hub_text(HUB.read_text(), canonical))


if __name__ == "__main__":
    main()
