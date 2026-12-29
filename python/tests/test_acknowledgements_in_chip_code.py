"""The answers a board publishes on its status name are built by cyd/src/bus_ack.h, never by a bare snprintf.

bus_ack.h and the answers of bus_binding_core.cpp are run by the host test native_bus_ack.  The chip files that publish
them (bus_binding.cpp, bus_transport_select.cpp, config_source.cpp) cannot be run on the host, so these tests read them
as text and check the shape that makes an answer whole: each builds its answer with the shared builder, none puts a
name into an answer with snprintf (which would cut it), and a refused transport name is answered before any wiring key
of the refused command is applied.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "cyd" / "src"


def _text(name: str) -> str:
    return (SRC / name).read_text()


def test_the_transport_answer_comes_from_the_builder():
    text = _text("bus_transport_select.cpp")
    assert 'bus_ack_selected(ack, sizeof(ack), "transport", name, name_len, ok, ok && bad_key)' in text
    assert not re.search(r'snprintf\(\s*ack\b', text), "an answer built with snprintf is cut when the name is long"


def test_the_config_source_answer_comes_from_the_builder():
    text = _text("config_source.cpp")
    assert 'bus_ack_selected(ack, sizeof(ack), "config_source", str, strlen(str), ok, false)' in text
    assert not re.search(r'snprintf\(\s*ack\b', text)


def test_the_binding_answers_come_from_the_core():
    text = _text("bus_binding.cpp")
    for builder in ("binding_ack_reverted(", "binding_ack_confirmed(", "binding_ack_cached(", "binding_ack_refused("):
        assert builder in text, builder
    assert "p.unknown_key)" in text
    assert not re.search(r'snprintf\(\s*msg\b', text), "an answer built with snprintf is cut when the name is long"
    assert "ack_mark_unknown_key(" not in text.replace("binding_ack_mark_unknown_key", "")


def test_a_binding_that_was_not_stored_is_answered_so_before_any_restart():
    """The command path stores the trial first; only a stored trial is answered "trial" and restarted onto.  The host test
    native_bus_binding_nvs runs this; the chip file's order is read here."""
    text = _text("bus_binding.cpp")
    assert 'binding_ack_refused(msg, sizeof(msg), "not stored (nvs)", p.unknown_key)' in text
    stored = text.index("if (a == BindArm::Armed && !store_record(target, &r, StoreMode::Command))")
    answered = text.index("if (ackbuf[0]) ack(ackbuf);", stored)
    restarted = text.index("s_reboot();", answered)
    assert stored < answered < restarted


def test_a_confirm_or_a_revert_that_was_not_stored_is_not_answered_as_done():
    """The confirm and the revert of a trial store before they answer; a revert restarts only after its store.  The host
    test native_bus_binding_nvs runs this; the chip file's order is read here."""
    text = _text("bus_binding.cpp")
    confirm = text[text.index("static void try_confirm(void)"):text.index("void bus_binding_note_store_ok(void)")]
    assert confirm.index("store_record(s_active_tier, &r, StoreMode::Confirm)") < confirm.index("if (!kept) {") < confirm.index("binding_ack_confirmed(")
    assert '"confirm not stored (nvs)"' in confirm
    revert = text[text.index("static void revert_callback(void*)"):text.index("void bus_binding_boot_init(")]
    assert revert.index("store_record(s_active_tier, &rr, StoreMode::Revert)") < revert.index("if (!stored) {") < revert.index("binding_ack_reverted(")
    assert revert.index("binding_ack_reverted(") < revert.rindex("s_reboot();")
    assert '"revert not stored (nvs)"' in revert
    assert "s_reboot();" not in revert[revert.index("if (!stored) {"):revert.index("binding_ack_reverted(")]
    # once both planes held, the revert call looks at that before it stores or starts its timer again
    assert revert.index("s_trial_proven.load()") < revert.index("s_cmd_busy.exchange(true)") < revert.index("store_record(")
    assert "s_trial_proven.store(true)" in confirm and confirm.index("s_trial_proven.store(true)") < confirm.index("store_record(")


def test_a_revert_that_restarts_keeps_the_flag_until_the_restart_has_been_asked():
    """A command taken between the revert's answer and its restart could be cut by that restart, and the board that said
    "reverted" would boot the compiled address.  So the flag is given back before the answer only when no restart follows
    (a revert that was not stored, or no trial left); otherwise only after the restart.  The host test native_bus_binding_nvs
    runs this (the command is answered busy); the chip file's order is read here."""
    text = _text("bus_binding.cpp")
    revert = text[text.index("static void revert_callback(void*)"):text.index("void bus_binding_boot_init(")]
    given = "s_cmd_busy.store(false)"
    first = revert.index(given)
    assert revert[revert.rindex("\n", 0, first) + 1:first].strip() == "if (!trial || !stored)"
    assert first < revert.index("binding_ack_reverted(")
    assert revert.count(given) == 2 and revert.index(given, first + 1) > revert.rindex("s_reboot();")


def test_an_answer_that_could_not_be_built_is_not_published():
    """The builders return 0 and write nothing when no form fits: the chip code publishes only a non-empty answer."""
    transport = _text("bus_transport_select.cpp")
    assert re.search(r"if \(bus_ack_selected\(ack, .*\) && s_status_ns\[0\]\)", transport)
    assert re.search(r"if \(bus_ack_selected\(refused, .*\) && s_status_ns\[0\]\)", transport)
    assert re.search(r"if \(bus_ack_selected\(ack, .*\) && s_status_ns\[0\] && s_publish\)", _text("config_source.cpp"))
    binding = _text("bus_binding.cpp")
    assert "if (ackbuf[0]) ack(ackbuf);" in binding
    assert "if (binding_ack_refused(msg, sizeof(msg), p.error)) ack(msg);" in binding


def test_a_refused_transport_name_applies_no_wiring():
    text = _text("bus_transport_select.cpp")
    refused = text.index("if (name_len >= sizeof(name))")
    first_wiring = min(text.index(f) for f in ("bus_can_set_config(", "bus_uart_set_config("))
    assert refused < first_wiring, "the refusal for a long name must come before any wiring is stored"
    block = text[refused:first_wiring]
    assert "return true;" in block
    assert "nullptr, name_len, false, false" in block
    assert "set_selection" not in block


def test_the_transport_name_is_measured_whole_and_never_kept_cut():
    text = _text("bus_transport_select.cpp")
    assert "while (p[n] && p[n] != ' ') n++;" in text
    assert "while (p[n] && p[n] != ' ' && n < sizeof(name) - 1) n++;" not in text
