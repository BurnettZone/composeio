"""Every bus subscription names a namespace that is declared a command or declared state.

[SPEC:CXC-COMPOSEBUS-KERNEL] [CXC-CBK-COMMAND-NAMESPACE] [CXC-SCL-COMMAND-NAMESPACE-DECLARED].

THE RULE, BY NAMESPACE (not by file, not by verb). For every `subscribe(...)` and
`subscribe_pattern(...)` call in the product sources whose first argument can be resolved to a
namespace string, ONE of these must hold:

  1. the namespace is declared a COMMAND somewhere: a `declare_command(<that namespace>)` anywhere
     in the scanned sources, or it follows the intent convention that `source_bus.declare` and the
     render publish funnel declare for you (`composeio.command_shape`);
  2. an entry in SUBSCRIPTIONS names this file and this namespace and says either
     `("state", why)`: it is a fact for readers, nobody acts on it; or
     `("command", [names], why)`: a pattern subscriber that acts on the listed names, each of
     which must itself be covered by rule 1.

Anything else is a failure. A planted consumer of `unit/robot/play` (any verb), or of a second
namespace in a file that declares a first, turns the real scan red (see the controls below).

WHAT THE SCAN CANNOT SEE, stated so nobody reads green as "no restart runs a stale command":
  * a namespace passed through a variable the scan cannot resolve (an attribute, a call, a
    parameter): those files are listed in DYNAMIC, each with the reason, and the count is
    printed. A new unresolvable subscription in a file NOT in DYNAMIC is also a failure, so a
    new file cannot hide there, but a second dynamic call in a file already listed can;
  * namespaces that live only in a YAML scene (the render engine declares and subscribes them
    from the scene file, `composeio/render/engine/runtime.py`);
  * pattern subscribers (the table says what they act on; it is a human claim, checked only
    for the names it lists);
  * `subscribe_events` (an EVENT is never retained by the transport: RETAIN_BY_TYPE), and
    `subscribe_foreign` (raw broker topics that a bus does not decode; whether the publisher
    retains them is outside the kernel);
  * code outside the scanned directories, other repositories, and a consumer that is not Python.
"""
from __future__ import annotations

import ast
import fnmatch
import functools
import os
import subprocess
from pathlib import Path

import pytest

from composeio.command_shape import is_command_shape

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("compose_projects", "python/composeio", "services")
SUBSCRIBE_CALLS = ("subscribe", "subscribe_pattern", "subscribe_receipts", "_sub")
#: Where the topic is when it is not the first argument: the MQTT transport subscribes through its
#: `_sub(client, topic, options)` helper (one place for the subscription options), and the topic is
#: the SECOND argument.
TOPIC_ARG = {"_sub": 1}

_CP = "compose_projects/intelligence"
_PC = "python/composeio"

#: (file, namespace-or-pattern) -> ("state", why)
#:                              | ("command", [names it acts on], why)
#:                              | ("callee", file, why): the object it subscribes through declares it
#: A name the scan resolves AND finds declared a command needs no entry. Every entry is checked
#: against the sources by `test_every_table_entry_is_still_true_so_the_tables_cannot_rot`.
SUBSCRIPTIONS: dict[tuple[str, str], tuple] = {
    (f"{_CP}/console/console_supervisor.py", "_app/console/*"): (
        "command", ["_app/console/c1/lifecycle"],
        "acts only on the lifecycle name of its own instance; the state and registry names under the "
        "same pattern are facts for readers and stay retained"),
    (f"{_CP}/publisher/channel_bridge.py", "intelligence/*/*"): (
        "command", ["intelligence/zz/compose"],
        "relays the human's composed message to the Intelligence; it filters to `<id>/compose` and ignores "
        "its own `/in`, `/out` and `/channel/alive` echoes (state)"),
    (f"{_CP}/publisher/deliverable_opener.py", "_app/*"): (
        "command", ["_app/deliverable/open", "_app/fs/open"], "acts on the two open intents it names"),
    (f"{_CP}/tools/app_launcher.py", "_app/*"): (
        "command", ["_app/doc/open"], "routes each `_app/<target>/open` intent; the family is the intent convention"),
    (f"{_CP}/tools/away_watch_publisher.py", "_app/*"): (
        "command", ["_app/away_watch/open"], "acts on its relaunch intent; the console bbox it also reads is state"),
    (f"{_CP}/tools/beepout_viewer_launcher.py", "_app/*"): ("command", ["_app/beepout/open"], "its open intent"),
    (f"{_CP}/tools/decisions_viewer_launcher.py", "_app/*"): ("command", ["_app/decisions/open"], "its open intent"),
    (f"{_CP}/tools/doc_viewer_launcher.py", "_app/*"): ("command", ["_app/doc/open"], "its open intent"),
    (f"{_CP}/tools/dsd_viewer_launcher.py", "_app/*"): ("command", ["_app/dsd/open"], "its open intent"),
    (f"{_CP}/tools/hookup_viewer_launcher.py", "_app/*"): ("command", ["_app/hookup/open"], "its open intent"),
    (f"{_CP}/tools/decisions_curator.py", "_app/decisions/*"): (
        "command", ["_app/decisions/curate"],
        "acts only on the curation intent; the decisions projection beside it is state"),
    ("services/print_services/server.py", "print_services/*/submit"): (
        "callee", "services/print_services/bus.py",
        "its bus is the BusClient, whose `subscribe` declares the namespace a command before it subscribes"),
    # --- readers: nobody acts on a value they are handed ---------------------------------------
    (f"{_CP}/console/chat.py", "thread/*/*"): ("state", "displays the Intelligence's narration lines"),
    (f"{_CP}/host/poc_driver.py", "self/*"): ("state", "a witness that only OBSERVES the self readings (its own comment)"),
    (f"{_PC}/render/widgets/terminal.py", "intelligence/*/out"): (
        "state", "renders the Intelligence's replies in a terminal pane; it acts on nothing it reads"),
    (f"{_PC}/composer/discovery.py", "*"): ("state", "the composer's own local design bus: it lists what it hears"),
    (f"{_PC}/agent_door/attachment.py", "*"): (
        "state", "the agent's door ([SPEC:CXC-AGENT-DOOR]) records every message of an attached bus for "
                 "`observe`, and reads the dictionaries `_dict/<app_id>`, its own `agent/<id>/rules` and "
                 "`alive`, and `<root>/health` and `<root>/cmd/_refused` as state or events; it executes no "
                 "command it hears, and declares each announced tell a command on its own bus"),
    (f"{_PC}/composer/monitor.py", "_bus/headless/*"): ("state", "reads headless-bus traces for display"),
    (f"{_PC}/composer/ui.py", "composer/selection/widget_id"): ("state", "composer UI selection (local, in-process bus)"),
    (f"{_PC}/composer/ui.py", "composer/wc/active_tab"): ("state", "composer UI tab (local, in-process bus)"),
    (f"{_PC}/composer/ui.py", "composer/ww/mode"): ("state", "composer UI mode (local, in-process bus)"),
    (f"{_PC}/composer/ui.py", "composer/flow/selected"): ("state", "composer UI selection (local, in-process bus)"),
    (f"{_PC}/device_control.py", "_device/*"): (
        "state", "a TRANSPORT subscription: reads device heartbeats and restart acks, acts on no restart"),
    (f"{_PC}/fleet.py", "_device/*"): ("state", "a TRANSPORT subscription: reads device announces and status for a report"),
    (f"{_PC}/transport_mqtt.py", "*/+/*"): (
        "state", "the MQTT transport's own broker topic filters, each subscribed through `_sub` with its "
                 "subscription identifier: a namespace's, a pattern's, and the bus's infrastructure topics "
                 "(`_bus/#`: `_bus/time`, liveness, states, never a command); the bus's dispatch drops a "
                 "retained command it delivers"),
    (f"{_PC}/bus_contract/mqtt.py", "composeio/local/_device/*/_subscribed"): (
        "state", "spec 109's reassert barrier: a SUBSCRIBE of a topic no one publishes on, whose "
                 "SUBACK the broker writes after the retained copies of the earlier SUBSCRIBEs; it "
                 "delivers nothing and is unsubscribed at its SUBACK"),
    ("services/can_mqtt_bridge/bridge.py", "*/#"): (
        "state", "OPEN ITEM, not a claim of safety: a bus-less bridge hands a broker-retained copy of a wired "
                 "namespace to the CAN side as a fresh frame ([CXC-CBK-COMMAND-NAMESPACE] open items)"),
}

#: file -> why its subscriptions (namespace not readable from the source) are not a gap.
DYNAMIC: dict[str, str] = {
    f"{_CP}/launcher/launcher.py": (
        "raw paho on the Intelligence's own channel topic (`out_topic`), not a bus namespace; the channel "
        "publisher sets no retain flag (grep of channel.mjs: no `retain`)"),
    f"{_CP}/publisher/config_persister.py": "persists config STATE values (`config/*`); acts on no command",
    f"{_PC}/adaptors/wled/adaptor.py": "maps configured STATE namespaces to LED effects; the list is the mapping file's",
    f"{_PC}/app.py": "the app framework: the namespaces are its subclasses' arguments, read at their own call sites",
    f"{_PC}/audio/binding.py": "config bindings of a STATE value to a clip (equals / map); not examined as a command consumer",
    f"{_PC}/bus_client.py": "a raw MQTT client helper taking a topic filter from its caller",
    f"{_PC}/bus_contract/client.py": (
        "spec 109's client: the names are its callers' arguments, read at their own call sites; it "
        "subscribes its transport to their filters. A retained command is the control spec's (not yet "
        "written), and `declare_command` is its hook"),
    f"{_PC}/bus_contract/mqtt.py": "spec 109's MQTT transport: the broker filters its client hands it",
    f"{_PC}/composer/chrome.py": "the composer's own local design bus: the names are the design's bindings",
    f"{_PC}/hal/drivers.py": "peripheral STATE namespaces from the descriptor; the transactional `cmd` namespace is "
                             "declared with `declare_command(self.cmd_ns)` and so is not in this count",
    f"{_PC}/hal/rules.py": "namespaces a rule condition reads (state); not examined as command consumers",
    f"{_PC}/render/engine/headless.py": "scene trigger namespaces and the trace-control namespace: declared by the scene file",
    f"{_PC}/render/engine/runtime.py": "scene (YAML) bindings: declared in the scene, published through the funnel "
                                       "that declares an intent by shape",
    f"{_PC}/transport_mqtt.py": "the transport's own per-namespace broker subscriptions",
    f"{_PC}/media.py": "spec 108 DemandTracker: the demand records under `<stream namespace>/demand/*` are "
                       "retained STATE (IF-MEDIA-DEMAND), read for their arrival time; no command",
    f"{_PC}/media_lane_mqtt.py": "spec 108's MQTT media lane: raw `_media/<lane>/<variant>` frame topics on its "
                                 "own connection, never a bus namespace and never retained",
    f"{_PC}/web.py": "watched namespaces a subclass names (state for the page)",
    "services/time_service/service.py": "`time/base`, a state",
    "services/uart_mqtt_bridge/bridge.py": "namespaces from the bridge config, handed to a bus-less raw transport: "
                                           "OPEN ITEM, the same one as the CAN bridge",
    "services/uart_mqtt_bridge/config_server.py": "serves a CONFIG_REQUEST (a message type that is never retained)",
}


# --------------------------------------------------------------------------- #
# The scan: pure functions of {path: source text}, so the same code runs over the
# repository and over a planted tree.
# --------------------------------------------------------------------------- #
def _const_table(trees: dict[str, ast.AST]):
    """Per-file and repo-wide simple string assignments (`NAME = "x"`, `NAME = f"a/{b}"`)."""
    per_file: dict[str, dict[str, str]] = {}
    seen: dict[str, set[str]] = {}
    for rel, tree in trees.items():
        local: dict[str, set[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                val = _text(node.value, {})
                if val is not None:
                    local.setdefault(node.targets[0].id, set()).add(val)
        per_file[rel] = {k: next(iter(v)) for k, v in local.items() if len(v) == 1}
        for k, v in per_file[rel].items():
            seen.setdefault(k, set()).add(v)
    repo = {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}
    return per_file, repo


def _text(node: ast.AST, names: dict[str, str]) -> str | None:
    """The namespace string an expression stands for, `*` for a part that is computed; None when
    the expression cannot be read statically."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            else:
                # only a CONSTANT (UPPER_CASE name) is read inside an f-string; a lowercase name is a
                # variable, and a same-named assignment elsewhere in the repo must not stand in for it
                inner = (_text(v.value, names) if isinstance(v, ast.FormattedValue)
                         and isinstance(v.value, ast.Name) and v.value.id.isupper() else None)
                parts.append(inner if inner is not None else "*")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left, names), _text(node.right, names)
        return left + right if left is not None and right is not None else None
    return None


def _loop_values(tree: ast.AST, names: dict[str, str]) -> dict[str, list[str]]:
    """`for ns in (A, B, ...)` over literal names: the loop variable stands for each of them."""
    out: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) \
                and isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)):
            vals = [_text(e, names) for e in node.iter.elts]
            if vals and all(v is not None for v in vals):
                out.setdefault(node.target.id, []).extend(vals)
    return out


def _symbol(node: ast.AST) -> str:
    """A namespace the scan cannot read, as the expression that names it: a declaration and a
    subscription that spell the same expression in the same file are the same namespace."""
    return "<" + ast.unparse(node) + ">"


def _calls(tree: ast.AST):
    """(call name, topic argument, line) of every `x.name(arg, ...)` in a module. The topic is the
    first argument, except for the helpers in TOPIC_ARG."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            at = TOPIC_ARG.get(node.func.attr, 0)
            if len(node.args) > at:
                yield node.func.attr, node.args[at], node.lineno


def _values(arg: ast.AST, names: dict[str, str], loops: dict[str, list[str]]) -> list[str]:
    """The namespaces an argument stands for: a loop variable is each of its values."""
    if isinstance(arg, ast.Name) and arg.id in loops:
        return loops[arg.id]
    one = _text(arg, names)
    return [one] if one is not None else []


def _one_file(rel: str, tree: ast.AST, names: dict[str, str]):
    """-> (subscriptions, declared, symbols declared, symbols subscribed that could not be read)."""
    loops = _loop_values(tree, names)
    subs: list[tuple[str, int, str]] = []
    declared: set[str] = set()
    declared_syms: set[tuple[str, str]] = set()
    unread: list[tuple[str, str]] = []
    for fn, arg, line in _calls(tree):
        if fn not in SUBSCRIBE_CALLS and fn != "declare_command":
            continue
        values = _values(arg, names, loops)
        if fn == "declare_command":
            declared.update(values)
            if not values:
                declared_syms.add((rel, _symbol(arg)))
        elif values:
            subs.extend((rel, line, v) for v in values)
        else:
            unread.append((rel, _symbol(arg)))
    return subs, declared, declared_syms, unread


def analyse(sources: dict[str, str]):
    """-> (subscriptions, declared, dynamic_files, symbols).

    subscriptions: list of (file, line, namespace-or-pattern) that resolved;
    declared: set of command names (may hold `*` for a computed part);
    dynamic_files: {file: number of subscriptions that could not be resolved and are not
    declared a command under the same expression in the same file};
    symbols: (file, expression) of every command declaration the scan could not read.
    """
    trees = {}
    for rel, text in sources.items():
        try:
            trees[rel] = ast.parse(text)
        except SyntaxError:
            continue
    per_file, repo = _const_table(trees)
    subs: list[tuple[str, int, str]] = []
    declared: set[str] = set()
    symbols: set[tuple[str, str]] = set()
    unread: list[tuple[str, str]] = []
    for rel, tree in trees.items():
        got = _one_file(rel, tree, {**repo, **per_file[rel]})
        subs += got[0]
        declared |= got[1]
        symbols |= got[2]
        unread += got[3]
    dynamic: dict[str, int] = {}
    for rel, sym in unread:
        if (rel, sym) not in symbols:
            dynamic[rel] = dynamic.get(rel, 0) + 1
    return subs, declared, dynamic, symbols


def covered(name: str, declared: set[str]) -> bool:
    """True when `name` is declared a command: by shape, or by a declaration (which may carry `*`)."""
    return (is_command_shape(name) or name in declared
            or any("*" in d and fnmatch.fnmatchcase(name, d) for d in declared))


def _problems_of(sub: tuple[str, int, str], entry, declared: set[str], symbols) -> list[str]:
    """What is wrong with one resolved subscription (nothing: an empty list)."""
    rel, line, ns = sub
    if entry is None:
        if ns in declared or ("*" not in ns and covered(ns, declared)):
            return []
        return [f"{rel}:{line} subscribes {ns!r}: neither declared a command (declare_command "
                f"or the intent convention) nor listed as state in SUBSCRIPTIONS"]
    if entry[0] == "command":
        return [f"{rel}:{line} acts on {name!r} through {ns!r}, which is not declared a command"
                for name in entry[1] if not covered(name, declared)]
    if entry[0] == "callee":
        if any(f == entry[1] for f, _s in symbols):
            return []
        return [f"{rel}:{line} says {entry[1]} declares {ns!r}, but that file declares no command"]
    if entry[0] != "state":
        return [f"{rel}: SUBSCRIPTIONS entry for {ns!r} is neither 'state', 'command' nor 'callee'"]
    return []


def violations(sources: dict[str, str], subscriptions=None, dynamic=None) -> list[str]:
    subscriptions = SUBSCRIPTIONS if subscriptions is None else subscriptions
    dynamic = DYNAMIC if dynamic is None else dynamic
    subs, declared, dyn, symbols = analyse(sources)
    bad: list[str] = []
    for rel, line, ns in subs:
        bad += _problems_of((rel, line, ns), subscriptions.get((rel, ns)), declared, symbols)
    for rel in sorted(dyn):
        if rel not in dynamic:
            bad.append(f"{rel}: {dyn[rel]} subscription(s) whose namespace the scan cannot resolve; "
                       f"declare it in a way it can read, or list the file in DYNAMIC with the reason")
    return bad


def _sources_of(root: Path, files: list[str]) -> dict[str, str]:
    out = {}
    for rel in files:
        parts = rel.split("/")
        if not rel.endswith(".py") or "tests" in parts or parts[-1].startswith("test_"):
            continue
        out[rel] = (root / rel).read_text(errors="replace")
    return out


def _tracked(root: Path, env: dict | None = None) -> list[str]:
    out = subprocess.run(["git", "-C", str(root), "ls-files", *SCAN_DIRS], capture_output=True,
                         text=True, timeout=60, check=True, env=env).stdout
    return out.splitlines()


@functools.lru_cache(maxsize=1)
def _repo_sources_cached():
    return tuple(_sources_of(ROOT, _tracked(ROOT)).items())


def repo_sources() -> dict[str, str]:
    return dict(_repo_sources_cached())


# --------------------------------------------------------------------------- #
# The repository.
# --------------------------------------------------------------------------- #
def test_the_scan_sees_the_repository_and_says_what_it_cannot_see():
    subs, declared, dyn, _sym = analyse(repo_sources())
    assert len(subs) >= 30, f"the scan resolved almost no subscriptions ({len(subs)}): the instrument is blind"
    assert len(declared) >= 5, declared
    print(f"\ncommand scan: {len(subs)} subscriptions resolved, {sum(dyn.values())} in "
          f"{len(dyn)} files unresolved (DYNAMIC), {len(declared)} command declarations read")


def test_every_subscription_names_a_declared_command_or_declared_state():
    bad = violations(repo_sources())
    assert not bad, (
        "a subscription names a namespace that is not declared a command (a restart would run its "
        "last message again) and is not listed as state:\n  " + "\n  ".join(sorted(bad)))


def test_the_intent_convention_names_exactly_the_commands():
    for ns in ("_app/doc/open", "_app/dsd/open", "_app/deliverable/open", "_app/fs/open",
               "_app/away_watch/open", "_app/graph/open", "_app/decisions/curate",
               "_app/graph/curate", "_app/console/c1/lifecycle", "intelligence/architect/compose"):
        assert is_command_shape(ns), ns
    for ns in ("_app/console/c1/state", "_app/console/c1/registry", "_app/dsd/answered",
               "_app/mode", "self/decisions", "_app/console/c1/open", "unit/job/submit",
               "x_app/doc/open", "intelligence/architect/in", "intelligence/architect/out",
               "intelligence/architect/channel/alive", "intelligence/architect/config/retention",
               "intelligence/architect/compose/extra", "xintelligence/a/compose"):
        assert not is_command_shape(ns), ns


def test_every_table_entry_is_still_true_so_the_tables_cannot_rot():
    sources = repo_sources()
    subs, declared, dyn, _sym = analyse(sources)
    seen = {(rel, ns) for rel, _line, ns in subs}
    for (rel, ns), entry in SUBSCRIPTIONS.items():
        assert (rel, ns) in seen, f"{rel} no longer subscribes {ns!r}: remove its SUBSCRIPTIONS entry"
        assert entry[-1].strip(), f"{rel} {ns!r}: an entry needs its reason"
    for rel, why in DYNAMIC.items():
        assert rel in dyn, f"{rel} has no unresolvable subscription any more: remove it from DYNAMIC"
        assert why.strip()
    # a state entry for a namespace that IS declared a command is a contradiction
    for (rel, ns), entry in SUBSCRIPTIONS.items():
        if entry[0] == "state" and "*" not in ns:
            assert not covered(ns, declared), f"{rel}: {ns!r} is listed as state and declared a command"


# --------------------------------------------------------------------------- #
# The controls: the SAME scan, over the real sources plus a planted file, must go red.
# --------------------------------------------------------------------------- #
def _with(plant: dict[str, str]) -> dict[str, str]:
    return {**repo_sources(), **plant}


@pytest.mark.parametrize("verb", ["play", "run", "reset", "start", "stop", "compose", "go", "submit"])
def test_a_planted_consumer_of_any_verb_turns_the_scan_red(verb):
    ns = f"unit/robot/{verb}"
    plant = {"python/composeio/zz_planted.py": f'def f(bus, cb):\n    bus.subscribe("{ns}", cb)\n'}
    bad = violations(_with(plant))
    assert any("zz_planted.py" in b and ns in b for b in bad), bad
    # control: the same consumer, declared, is clean
    fixed = {"python/composeio/zz_planted.py":
             f'def f(bus, cb):\n    bus.declare_command("{ns}")\n    bus.subscribe("{ns}", cb)\n'}
    assert not [b for b in violations(_with(fixed)) if "zz_planted" in b]


def test_a_planted_consumer_through_the_sub_helper_is_seen_by_its_second_argument():
    """`_sub(client, topic, options)` carries the topic second: the scan reads it there, and not
    the client in front of it."""
    plant = {"python/composeio/zz_planted.py":
             'def f(t, client):\n    t._sub(client, "unit/robot/play", None)\n'}
    assert any("unit/robot/play" in v for v in violations(_with(plant)))
    declared = {"python/composeio/zz_planted.py":
                'def f(t, client, bus):\n    bus.declare_command("unit/robot/play")\n'
                '    t._sub(client, "unit/robot/play", None)\n'}
    assert not any("zz_planted" in v for v in violations(_with(declared)))


def test_one_declaration_does_not_cover_another_consumer_in_the_same_file():
    plant = {"python/composeio/zz_planted.py":
             'def f(bus, cb):\n    bus.declare_command("unit/robot/open")\n'
             '    bus.subscribe("unit/robot/open", cb)\n'
             '    bus.subscribe("unit/robot/submit", cb)\n'}
    bad = [b for b in violations(_with(plant)) if "zz_planted" in b]
    assert len(bad) == 1 and "unit/robot/submit" in bad[0], bad


def test_a_planted_consumer_through_a_constant_and_a_fstring_is_seen():
    plant = {"python/composeio/zz_planted.py":
             'GO = "unit/robot/go"\n'
             'def f(bus, cb, rid):\n    bus.subscribe(GO, cb)\n    bus.subscribe(f"unit/{rid}/halt", cb)\n'}
    bad = [b for b in violations(_with(plant)) if "zz_planted" in b]
    assert any("unit/robot/go" in b for b in bad) and any("unit/*/halt" in b for b in bad), bad


def test_an_unresolvable_subscription_in_a_new_file_is_a_failure():
    plant = {"python/composeio/zz_planted.py": "def f(bus, cb, ns):\n    bus.subscribe(ns, cb)\n"}
    bad = [b for b in violations(_with(plant)) if "zz_planted" in b]
    assert bad and "cannot resolve" in bad[0], bad


def test_a_pattern_consumer_must_name_declared_commands():
    plant = {"python/composeio/zz_planted.py": 'def f(bus, cb):\n    bus.subscribe_pattern("unit/*", cb)\n'}
    table = {("python/composeio/zz_planted.py", "unit/*"): ("command", ["unit/robot/play"], "acts on play")}
    assert any("unit/robot/play" in b for b in violations(_with(plant), {**SUBSCRIPTIONS, **table}))
    plant2 = {"python/composeio/zz_planted.py": plant["python/composeio/zz_planted.py"]
              + 'def g(bus):\n    bus.declare_command("unit/robot/play")\n'}
    assert not [b for b in violations(_with(plant2), {**SUBSCRIPTIONS, **table}) if "zz_planted" in b]


def test_the_scan_over_a_planted_git_tree_goes_red_and_green(tmp_path):
    """The repository scan's own entry point, on a throwaway git repository with a planted file
    (hooks off, HOME and the global git config inside tmp_path, every subprocess bounded)."""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": str(home / "gitconfig"),
           "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    assert Path(env["HOME"]).resolve().is_relative_to(tmp_path.resolve())
    assert Path(env["GIT_CONFIG_GLOBAL"]).resolve().is_relative_to(tmp_path.resolve())
    repo = tmp_path / "tree"
    (repo / "services").mkdir(parents=True)

    def git(*a):
        subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *a], check=True,
                       capture_output=True, timeout=30, env=env)

    git("init", "-q")
    planted = repo / "services" / "robot.py"
    planted.write_text('def f(bus, cb):\n    bus.subscribe("unit/robot/play", cb)\n')
    git("add", "services/robot.py")
    red = violations(_sources_of(repo, _tracked(repo, env)), {}, {})
    assert red and "unit/robot/play" in red[0]
    planted.write_text('def f(bus, cb):\n    bus.declare_command("unit/robot/play")\n'
                       '    bus.subscribe("unit/robot/play", cb)\n')
    git("add", "services/robot.py")
    assert violations(_sources_of(repo, _tracked(repo, env)), {}, {}) == []


def test_scen_bus_receipt_subscription_scan():
    """SCEN-BUS-RECEIPT-SUBSCRIPTION-SCAN ([SPEC:CXC-INTENT-DELIVERY] [REQ-BUS-RECEIPT-SUBSCRIPTION]):
    `subscribe_receipts` is a subscription to the scan. A planted file that calls it on an undeclared
    name fails; the tree passes, and the scan's count of subscriptions is above zero. Control: the
    same planted call on a declared command is clean, and it is counted as one more subscription."""
    tree = repo_sources()
    subs, _declared, _dyn, _sym = analyse(tree)
    assert len(subs) > 0, "the scan counted no subscription in the tree: the instrument is blind"
    assert violations(tree) == [], "the tree does not pass the scan"
    print(f"\ncommand scan over the tree: {len(subs)} subscriptions")
    ns = "unit/robot/goto"
    plant = {"python/composeio/zz_planted.py":
             f'def f(bus, cb):\n    bus.subscribe_receipts("{ns}", cb)\n'}
    planted_subs, *_ = analyse(_with(plant))
    assert len(planted_subs) == len(subs) + 1, "the planted subscribe_receipts was not counted"
    bad = [b for b in violations(_with(plant)) if "zz_planted" in b]
    assert len(bad) == 1 and ns in bad[0], bad
    fixed = {"python/composeio/zz_planted.py":
             f'def f(bus, cb):\n    bus.declare_command("{ns}")\n    bus.subscribe_receipts("{ns}", cb)\n'}
    assert not [b for b in violations(_with(fixed)) if "zz_planted" in b]
