#!/usr/bin/env python3
"""Write the copies of python/composeio/listen_policy.py, the one place that decides where a service listens.

The programs that are deployed without the composeio package each carry its text: a file beside their server.py, and,
in the hub, which is deployed as one file, a block at the top of hub.py between two marker lines. Run this after you change the
first file; tests/test_listen_register.py fails while a copy differs.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "python" / "composeio" / "listen_policy.py"
COPIES = [*(ROOT / "services" / d / "listen_policy.py"
            for d in ("bus_storage", "fingerprint_template_store", "coordination_relay", "print_services")),
          ROOT / "python/composebus/composebus/peer/listen_policy.py"]
HUB = ROOT / "services" / "service_hub" / "hub.py"
BEGIN = "# --- listen_policy: begin (a copy, word for word: scripts/sync_listen_policy.py writes it)\n"
END = "# --- listen_policy: end\n"


def main() -> None:
    canonical = CANONICAL.read_text()
    for path in COPIES:
        path.write_text(canonical)
    before, rest = HUB.read_text().split(BEGIN, 1)
    HUB.write_text(before + BEGIN + canonical + END + rest.split(END, 1)[1])


if __name__ == "__main__":
    main()
