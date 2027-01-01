/*
 * controller_config.cpp — lower a .compose.yaml into the device model.
 * PURE C++ (uses cyd/src/yaml_min by reference); see controller_config.h.
 */

#include "controller_config.h"

#include "yaml_min.h"

#include <cstdlib>
#include <cstring>

int controller_parse_gpio(const char* token) {
    if (!token) return -1;
    const char* g = strstr(token, "GPIO");
    if (g) {
        g += 4;
        if (*g >= '0' && *g <= '9') return atoi(g);
        return -1;
    }
    /* bare token: accept only when it is entirely digits ("5"), so a rail
     * like "3V3" is rejected rather than misread as pin 3. */
    if (!*token) return -1;
    for (const char* q = token; *q; q++)
        if (*q < '0' || *q > '9') return -1;
    return atoi(token);
}

/* state_engine name -> the engine's numeric full-scale output. */
static int out_max_for_engine(const char* engine) {
    if (engine && strcmp(engine, "continuous_0_100") == 0) return 100;
    /* continuous_0_255 and the unknown/default case: 0..255 */
    return 255;
}

static const char* engine_for_ns(const YamlNode* root, const char* ns) {
    if (!root || !ns) return nullptr;
    const YamlNode* nss = root->get("namespaces");
    if (!nss) return nullptr;
    for (const YamlNode* it = nss->first_child; it; it = it->next_sibling) {
        const char* name = it->get_str("name", nullptr);
        if (name && strcmp(name, ns) == 0)
            return it->get_str("state_engine", nullptr);
    }
    return nullptr;
}

/* A stored-speed key of the `relay_actuator:` block: absent = keep `out` (the
 * default, open); `open` or `apply` exactly (lower case) = that; anything else,
 * a key with no value or a list included, = false (the config is refused). */
static bool parse_stored_speed(const YamlNode* block, const char* key,
                               StoredSpeed& out) {
    const YamlNode* n = block->get(key);
    if (!n) return true;
    if (n->type != YamlNode::Type::Scalar || !n->scalar) return false;
    if (strcmp(n->scalar, "open") == 0) { out = StoredSpeed::Open; return true; }
    if (strcmp(n->scalar, "apply") == 0) { out = StoredSpeed::Apply; return true; }
    return false;
}

/* A whole-number key of the `relay_actuator:` block: absent = keep `out` (the
 * default); otherwise an unquoted plain decimal number, digits only (no sign, no
 * point, no exponent, no underscore, no leading zero, no hex), 0..hi.  Anything
 * else (a fraction, `nan`, `5m`, `off`, an empty value, a list, a number out of
 * range) = false: the config is refused, never read as 0 or as the default.  A
 * quoted number is refused by relay_numbers_quoted below (the parser does not tell
 * a quoted scalar from a plain one).  The Python parser (relay_actuator.py) gives
 * the same verdict for the forms the host tests list (test_config_numbers_are_strict
 * and python/tests/render/test_relay_actuator.py), not for every possible input:
 * the known differences are named at relay_numbers_quoted below. */
static bool parse_whole_number(const YamlNode* block, const char* key, int hi,
                               int& out) {
    const YamlNode* n = block->get(key);
    if (!n) return true;
    if (n->type != YamlNode::Type::Scalar || !n->scalar) return false;
    const char* s = n->scalar;
    const size_t len = strlen(s);
    if (len == 0 || len > 9) return false;
    if (len > 1 && s[0] == '0') return false;
    long v = 0;
    for (size_t i = 0; i < len; i++) {
        if (s[i] < '0' || s[i] > '9') return false;
        v = v * 10 + (s[i] - '0');
    }
    if (v > hi) return false;
    out = (int)v;
    return true;
}

ControllerConfig controller_config_from_yaml(const YamlNode* root) {
    ControllerConfig cfg;
    if (!root) {
        cfg.error = "empty config (no root node)";
        return cfg;
    }

    /* --- PHYSICAL half: hookup wires with a `publishes:` slot -> sensors -- */
    const YamlNode* hookup = root->get("hookup");
    if (hookup) {
        const YamlNode* wires = hookup->get("wires");
        if (wires) {
            for (const YamlNode* w = wires->first_child; w;
                 w = w->next_sibling) {
                const char* pub = w->get_str("publishes", nullptr);
                if (!pub || !*pub) continue;         /* not a slot wire   */
                const int pin = controller_parse_gpio(w->get_str("to", nullptr));
                if (pin < 0) continue;               /* not an MCU GPIO   */
                SensorSpec s;
                s.ns = pub;
                s.pin = pin;
                s.adc_max = 4095;                    /* 12-bit ADC        */
                const char* eng = engine_for_ns(root, pub);
                s.state_engine = eng ? eng : "";
                s.out_max = out_max_for_engine(eng);
                s.sample_hz = 20;
                /* leaf-owned conditioning, declared on the wire (config, not
                 * firmware): invert any pot, deadband (default denoiser) and
                 * optional EMA smoothing. */
                s.invert    = w->get_bool("invert", false);
                s.deadband  = w->get_int("deadband", 2);
                s.ema_alpha = w->get_float("ema", 0.0f);
                /* Output-scale level quantization: snap to multiples of `step`
                 * and publish only on a level change.  Default 0 = disabled,
                 * so a wire that omits it is byte-identical. [CXC-HAL-CONDITION-STEP] */
                s.step      = w->get_int("step", 0);
                /* Calibration / safety bands, in RAW ADC CODES — the INPUT
                 * half of the same in_min..in_max -> 0..out_max map the
                 * OUTPUT half runs.  Absent = 0/0 = no band = today's
                 * behaviour exactly.  [CXC-HAL-CONDITION-BANDS] */
                s.in_min    = w->get_int("in_min", 0);
                s.in_max    = w->get_int("in_max", 0);
                cfg.sensors.push_back(s);
            }
        }
    }

    /* --- S6 AUDIO half: the DY-SV5F cover block -> AudioCoverConfig ------- */
    const YamlNode* ac = root->get("audio_cover");
    if (ac) {
        cfg.audio.present = true;
        const YamlNode* uart = ac->get("uart");
        if (uart) {
            cfg.audio.tx_pin =
                controller_parse_gpio(uart->get_str("tx_pin", nullptr));
            cfg.audio.busy_pin =
                controller_parse_gpio(uart->get_str("busy_pin", nullptr));
            cfg.audio.baud = uart->get_int("baud", 9600);
        }
        const YamlNode* subs = ac->get("subscribes");
        if (subs) {
            for (const YamlNode* s = subs->first_child; s; s = s->next_sibling)
                if (s->scalar && *s->scalar)
                    cfg.audio.subscribes.push_back(s->scalar);
        }
        const YamlNode* cues = ac->get("cues");
        if (cues) {
            for (const YamlNode* c = cues->first_child; c; c = c->next_sibling) {
                const char* cue = c->get_str("cue", nullptr);
                const char* source = c->get_str("source", nullptr);
                const int track = c->get_int("track", 0);
                if (!cue || !source) continue;
                if (strcmp(cue, "condition_one") == 0) {
                    cfg.audio.contacts_ns = source;
                    cfg.audio.condition_one_track = track;
                } else if (strcmp(cue, "jump") == 0) {
                    cfg.audio.jump_ns = source;
                    cfg.audio.jump_track = track;
                }
            }
        }
        /* Belt-and-suspenders: if the explicit subscribe list was absent,
         * derive it from the cue sources so the shell still subscribes. */
        if (cfg.audio.subscribes.empty()) {
            if (!cfg.audio.contacts_ns.empty())
                cfg.audio.subscribes.push_back(cfg.audio.contacts_ns);
            if (!cfg.audio.jump_ns.empty())
                cfg.audio.subscribes.push_back(cfg.audio.jump_ns);
        }
    }

    /* --- OUTPUT half: the relay-bank actuator -> RelayActuatorSpec ------- */
    /* Top-level `relay_actuator:` block (the direct dual of audio_cover:) —
     * subscribe an enum ns, drive a set of relay pins via a value->pin map,
     * break-before-make with a dead-time.  See relay_actuator.{h,cpp}. */
    const YamlNode* ra = root->get("relay_actuator");
    if (ra) {
        RelayActuatorSpec& r = cfg.relay;
        const char* rns = ra->get_str("subscribes", nullptr);
        if (!rns || !*rns) {
            cfg.error = "relay_actuator: missing `subscribes:` namespace";
            return cfg;
        }
        r.ns = rns;
        r.active_high  = ra->get_bool("active_high", true);
        const char* dv = ra->get_str("default", nullptr);
        r.default_value = (dv && *dv) ? dv : "off";
        if (!parse_stored_speed(ra, "stored_speed_at_start",
                                r.stored_speed_at_start) ||
            !parse_stored_speed(ra, "stored_speed_at_return",
                                r.stored_speed_at_return)) {
            cfg.error = "relay_actuator: stored_speed_at_start and "
                        "stored_speed_at_return must each be `open` or `apply`";
            return cfg;
        }
        /* The three numbers are each a whole decimal number in range or the
         * config is refused (the board then drives no relay from this file),
         * never read as "off", as 0, or as the default. */
        if (!parse_whole_number(ra, "link_loss_off_s", 86400, r.link_loss_off_s) ||
            !parse_whole_number(ra, "retained_settle_ms", 60000, r.retained_settle_ms) ||
            !parse_whole_number(ra, "dead_time_ms", 60000, r.dead_time_ms)) {
            cfg.error = "relay_actuator: link_loss_off_s must be a whole number "
                        "0..86400, retained_settle_ms and dead_time_ms a whole "
                        "number 0..60000";
            return cfg;
        }

        /* ALL owned relay pins (break de-energizes every one). */
        const YamlNode* pins = ra->get("pins");
        if (pins) {
            for (const YamlNode* p = pins->first_child; p; p = p->next_sibling)
                if (p->scalar) {
                    int gp = controller_parse_gpio(p->scalar);
                    if (gp >= 0) r.pins.push_back(gp);
                }
        }

        /* value -> energized pin map ("none"/absent pin -> -1 = all open). */
        const YamlNode* states = ra->get("states");
        if (states) {
            for (const YamlNode* s = states->first_child; s;
                 s = s->next_sibling) {
                const char* val = s->get_str("value", nullptr);
                if (!val || !*val) continue;
                RelayState st;
                st.value = val;
                st.pin = controller_parse_gpio(s->get_str("pin", nullptr));
                r.states.push_back(st);
            }
        }

        if (r.states.empty()) {
            cfg.error = "relay_actuator: no `states:` value->pin rows";
            return cfg;
        }
        /* Every state pin must be one of the owned pins (or -1); a state that
         * energizes an unlisted pin is a config error, not a silent pass —
         * break-before-make must own every pin it can close. */
        for (const RelayState& st : r.states) {
            if (st.pin < 0) continue;
            bool owned = false;
            for (int p : r.pins) if (p == st.pin) { owned = true; break; }
            if (!owned) {
                cfg.error = "relay_actuator: state '" + st.value +
                            "' energizes a pin not in `pins:`";
                return cfg;
            }
        }
        r.present = true;
    }

    if (cfg.sensors.empty() && !cfg.audio.present && !cfg.relay.present)
        cfg.error = "config has no hookup sensors, relay_actuator, or "
                    "audio_cover";
    return cfg;
}

/* True when one of the three numeric keys of the `relay_actuator:` block is
 * written with a quote (`link_loss_off_s: "300"`, also inside a flow block).
 * yaml_min keeps no mark of a quote, and a quoted number is refused like any
 * other thing that is not a plain whole decimal number, so the text is read: one
 * line at a time, a comment (a `#` at the start or after a blank, outside
 * quotes) cut off, then each key as a whole word followed by `:` and a quote.
 * The whole text is read, not only the relay block, and that is why this and the
 * Python parser differ.  Known differences, not tested as equal: a quoted key
 * (`"link_loss_off_s": "0"`, in a block or a flow map) and a quoted value on the
 * next line of a flow map are not seen here, so the board reads the number (0 = the
 * rule off) and Python refuses; one of the three keys with a quoted value outside the
 * relay block, or in a comment after an apostrophe, is refused here (the board
 * drives nothing) and Python accepts it. */
static bool relay_numbers_quoted(const char* text, size_t len) {
    static const char* const kKeys[3] = {"link_loss_off_s", "retained_settle_ms",
                                         "dead_time_ms"};
    size_t i = 0;
    while (i < len) {
        size_t j = i;
        while (j < len && text[j] != '\n') j++;
        /* the line is text[i..e): cut at a comment outside quotes */
        size_t e = i;
        char quote = 0;
        for (; e < j; e++) {
            const char c = text[e];
            if (quote) { if (c == quote) quote = 0; continue; }
            if (c == '"' || c == '\'') { quote = c; continue; }
            if (c == '#' && (e == i || text[e - 1] == ' ' || text[e - 1] == '\t')) break;
        }
        for (const char* key : kKeys) {
            const size_t kl = strlen(key);
            for (size_t p = i; p + kl <= e; p++) {
                if (memcmp(text + p, key, kl) != 0) continue;
                if (p > i) {
                    const char b = text[p - 1];
                    if (b != ' ' && b != '\t' && b != '{' && b != ',') continue;
                }
                size_t q = p + kl;
                while (q < e && (text[q] == ' ' || text[q] == '\t')) q++;
                if (q >= e || text[q] != ':') continue;
                q++;
                while (q < e && (text[q] == ' ' || text[q] == '\t')) q++;
                if (q < e && (text[q] == '"' || text[q] == '\'')) return true;
            }
        }
        i = j + 1;
    }
    return false;
}

ControllerConfig controller_config_parse(const char* text, size_t len) {
    YamlDoc doc;
    const YamlNode* root = doc.parse(text, len);
    if (!root) {
        ControllerConfig cfg;
        const char* e = doc.error();
        cfg.error = (e && *e) ? e : "yaml parse failed";
        return cfg;
    }
    /* from_yaml COPIES every string into std::string, so the config is safe
     * after this transient YamlDoc arena is destroyed on return. */
    ControllerConfig cfg = controller_config_from_yaml(root);
    if (cfg.ok() && cfg.relay.present && relay_numbers_quoted(text, len)) {
        ControllerConfig bad;
        bad.error = "relay_actuator: link_loss_off_s, retained_settle_ms and "
                    "dead_time_ms must be plain whole numbers, not quoted";
        return bad;
    }
    return cfg;
}
