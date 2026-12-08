"""The intent namespaces that are COMMANDS, by their shape ([CXC-CBK-COMMAND-NAMESPACE]).

`_app/<target>/open` and `_app/<target>/curate` (open a window, edit the graph) and
`_app/console/<instance>/lifecycle` (stop, restart a console) START something, and so does
`intelligence/<instance>/compose` (the human's composed message, which the channel relay forwards to the
Intelligence: a relay restart must not send the last one again). They are
published as STATE values, so a broker keeps the last one and every restarted consumer
would run it again. The kernel declaration (`ComposeIOBus.declare_command`) stops that;
this module is the ONE place that says which names are commands by convention, so a
source that declares such a namespace (`source_bus.declare`) and a widget that publishes
one (the render engine's publish) are covered without a line of their own, and a new
launcher on the same convention is covered the day it is written.

Anything outside the convention declares itself with `bus.declare_command(name)`.
The state namespaces beside them (`_app/console/<id>/state`, `.../registry`,
`_app/<target>/answered`, the bbox, the decisions projection, and the Intelligence's `in`, `out`,
`channel/alive` and `config/*`) are facts for readers and stay retained.
"""
from __future__ import annotations

import re

_COMMAND_SHAPE = re.compile(
    r"^(?:_app/(?:[^/]+/(?:open|curate)|console/[^/]+/lifecycle)|intelligence/[^/]+/compose)$")


def is_command_shape(namespace: str) -> bool:
    """True when `namespace` follows the intent convention above."""
    return bool(_COMMAND_SHAPE.match(namespace))
