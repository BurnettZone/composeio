/*
 * bus_ack_selftest.cpp -- host test for bus_ack.h and the answers built in bus_binding_core.cpp: an acknowledgement is
 * a whole text, a true one, and never longer than the room of the smallest receiver of text (95 bytes).
 *
 *   pio run -e native_bus_ack && .pio/build/native_bus_ack/program
 * Must print "0 failed" and exit 0.
 */
#include "bus_ack.h"
#include "bus_binding_core.h"

#include <cstdio>
#include <cstring>
#include <string>

static int g_checks = 0, g_failed = 0;
#define CHECK(cond, ...)                                  \
    do {                                                  \
        g_checks++;                                       \
        if (!(cond)) {                                    \
            g_failed++;                                   \
            printf("  FAIL line %d: ", __LINE__);         \
            printf(__VA_ARGS__);                          \
            printf("\n");                                 \
        }                                                 \
    } while (0)

static std::string a_name(size_t n) { return std::string(n, 'k'); }

/* A buffer with guard bytes after it: nothing may be written past the size it was given. */
struct Guarded {
    char buf[256];
    size_t cap;
    explicit Guarded(size_t c) : cap(c) { memset(buf, 0x55, sizeof(buf)); }
    bool guard_ok() const {
        for (size_t i = cap; i < sizeof(buf); i++)
            if (buf[i] != 0x55) return false;
        return true;
    }
};

static void room() {
    CHECK(bus_ack_room(0) == 0, "room of 0");
    CHECK(bus_ack_room(1) == 0, "room of 1");
    CHECK(bus_ack_room(64) == 63, "room of 64 is 63");
    CHECK(bus_ack_room(96) == 95, "room of 96 is 95");
    CHECK(bus_ack_room(128) == 95, "room of 128 is still 95: the smallest receiver decides");
    CHECK(bus_ack_whole(95, 128) && !bus_ack_whole(96, 128), "95 is whole, 96 is not, in a large buffer");
    CHECK(bus_ack_whole(63, 64) && !bus_ack_whole(64, 64), "63 is whole in 64, 64 is not");
    CHECK(!bus_ack_whole(-1, 96), "an snprintf error is not whole");
}

static void echo_fits_and_does_not() {
    char out[96];
    size_t n = bus_ack_selected(out, sizeof(out), "transport", "mqtt", 4, true, false);
    CHECK(n == strlen(out) && strcmp(out, "transport=mqtt next boot") == 0, "known name: '%s'", out);
    n = bus_ack_selected(out, sizeof(out), "transport", "nope", 4, false, false);
    CHECK(strcmp(out, "transport=nope REFUSED") == 0, "refused name: '%s'", out);
    n = bus_ack_selected(out, sizeof(out), "transport", "can", 3, true, true);
    CHECK(strcmp(out, "transport=can next boot (UNKNOWN KEY IGNORED)") == 0, "bad key: '%s'", out);
    n = bus_ack_selected(out, sizeof(out), "config_source", "cache", 5, true, false);
    CHECK(strcmp(out, "config_source=cache next boot") == 0, "config source: '%s'", out);

    /* The edge: the echo that makes the answer exactly 95 bytes is shown; one more byte is not. */
    const size_t fixed = strlen("config_source=") + strlen(" REFUSED");
    std::string fits = a_name(95 - fixed), over = a_name(96 - fixed);
    n = bus_ack_selected(out, sizeof(out), "config_source", fits.c_str(), fits.size(), false, false);
    CHECK(n == 95 && strstr(out, fits.c_str()) != nullptr, "an answer of exactly 95 shows the name (n=%u)", (unsigned)n);
    n = bus_ack_selected(out, sizeof(out), "config_source", over.c_str(), over.size(), false, false);
    CHECK(strstr(out, over.c_str()) == nullptr, "an answer of 96 does not show the name: '%s'", out);
    char want[96];
    snprintf(want, sizeof(want), "config_source (name of %u bytes) REFUSED", (unsigned)over.size());
    CHECK(strcmp(out, want) == 0 && n == strlen(want), "the answer without the echo: '%s'", out);
}

static void whole_for_every_length() {
    /* Every name length from 0 to 400 and several buffer sizes: the answer is whole (it ends in its verdict), fits
     * the room, never overruns, and says the true length when the name is not shown. */
    const size_t caps[] = {64, 80, 96, 128};
    for (size_t cap : caps) {
        for (size_t len = 0; len <= 400; len++) {
            for (int ok = 0; ok < 2; ok++) {
                std::string name = a_name(len);
                Guarded g(cap);
                size_t n = bus_ack_selected(g.buf, cap, "transport", name.c_str(), len, ok != 0, ok != 0);
                const char* verdict = ok ? "next boot (UNKNOWN KEY IGNORED)" : "REFUSED";
                const size_t L = strlen(g.buf);
                const bool wrote = n > 0;
                CHECK(g.guard_ok(), "cap %u len %u: written past the buffer", (unsigned)cap, (unsigned)len);
                CHECK(n == L, "cap %u len %u: result %u, text %u", (unsigned)cap, (unsigned)len, (unsigned)n, (unsigned)L);
                CHECK(L <= bus_ack_room(cap), "cap %u len %u: %u bytes over the room", (unsigned)cap, (unsigned)len, (unsigned)L);
                CHECK(wrote, "cap %u len %u: nothing written", (unsigned)cap, (unsigned)len);
                if (!wrote) continue;
                CHECK(L >= strlen(verdict) && strcmp(g.buf + L - strlen(verdict), verdict) == 0,
                      "cap %u len %u: the verdict is cut: '%s'", (unsigned)cap, (unsigned)len, g.buf);
                const bool shown = strstr(g.buf, "transport=") == g.buf;
                if (shown) {
                    CHECK(strstr(g.buf, name.c_str()) != nullptr, "cap %u len %u: shown but not whole", (unsigned)cap, (unsigned)len);
                } else {
                    char want[40];
                    snprintf(want, sizeof(want), "(name of %u bytes)", (unsigned)len);
                    CHECK(strstr(g.buf, want) != nullptr, "cap %u len %u: the length is not true: '%s'", (unsigned)cap, (unsigned)len, g.buf);
                }
            }
        }
    }
}

static void echo_longer_than_it_claims() {
    /* An echo whose length is not the length the caller says (a cut copy) is never shown. */
    char out[96];
    bus_ack_selected(out, sizeof(out), "transport", "abcdefghijklmno", 40, false, false);
    CHECK(strcmp(out, "transport (name of 40 bytes) REFUSED") == 0, "a cut copy is not echoed: '%s'", out);
    bus_ack_selected(out, sizeof(out), "transport", nullptr, 120, false, false);
    CHECK(strcmp(out, "transport (name of 120 bytes) REFUSED") == 0, "no echo given: '%s'", out);
}

static void nothing_fits() {
    Guarded g(20);
    size_t n = bus_ack_selected(g.buf, 20, "config_source", "x", 1, false, false);
    CHECK(n == 0 && g.buf[0] == '\0' && g.guard_ok(), "a buffer too small for either form: nothing is written");
    CHECK(bus_ack_selected(nullptr, 20, "a", "b", 1, true, false) == 0, "null buffer");
    CHECK(bus_ack_selected(g.buf, 0, "a", "b", 1, true, false) == 0, "zero buffer");
}

/* the answers of the binding core */
static BusBinding named(const std::string& name) {
    BusBinding b;
    binding_clear(&b);
    snprintf(b.name, sizeof(b.name), "%s", name.c_str());
    snprintf(b.mqtt, sizeof(b.mqtt), "mqtt://192.0.2.9:1883");
    snprintf(b.store, sizeof(b.store), "http://192.0.2.9:8420");
    return b;
}

static void binding_answers_worst_case() {
    const std::string longest = a_name(kBindNameMax - 1);
    const char* whys[] = {"unreachable", "store-unreachable", "broker-no-echo", "store-http-503", "aaaaaaaaaaaaaaaaaaaaaaa"};
    for (const char* why : whys) {
        char ack[96];
        /* 3 reverts: the target is latched */
        BindRecord r;
        memset(&r, 0, sizeof(r));
        BusBinding b = named(longest);
        r.deny = binding_fingerprint(&b);
        snprintf(r.why, sizeof(r.why), "%s", why);
        BindArm a = binding_arm_trial(&r, &b, ack, sizeof(ack), true);
        CHECK(a == BindArm::RefusedDeny, "the latched target is refused");
        CHECK(strlen(ack) <= 95 && strstr(ack, "REFUSED (3 reverts: ") != nullptr && strstr(ack, why) != nullptr &&
                  ack[strlen(ack) - 1] == ')',
              "3 reverts: whole: '%s'", ack);
        CHECK(strstr(ack, "(UNKNOWN KEY IGNORED)") != nullptr && strlen(ack) <= 95, "its unknown-key mark is there: '%s'", ack);
    }
    char ack[96];
    BindRecord r;
    memset(&r, 0, sizeof(r));
    BusBinding b = named(longest);
    r.state = BindState::Trial;
    r.seq = 4294967295u;
    binding_arm_trial(&r, &b, ack, sizeof(ack), true);
    CHECK(strlen(ack) <= 95 && strstr(ack, "REFUSED (trial in progress, seq 4294967295)") != nullptr, "trial in progress: '%s'", ack);
    CHECK(strstr(ack, "(UNKNOWN KEY IGNORED)") != nullptr, "its unknown-key mark is there: '%s'", ack);
    memset(&r, 0, sizeof(r));
    r.seq = 4294967294u;
    BindArm armed = binding_arm_trial(&r, &b, ack, sizeof(ack), true);
    CHECK(armed == BindArm::Armed && strlen(ack) <= 95 && strstr(ack, "trial (seq 4294967295) (UNKNOWN KEY IGNORED)") != nullptr, "armed with its mark: '%s'", ack);

    memset(&r, 0, sizeof(r));
    r.state = BindState::Confirmed;
    r.cur = b;
    BindArm noop = binding_arm_trial(&r, &b, ack, sizeof(ack), true);
    CHECK(noop == BindArm::NoOp && strstr(ack, "unchanged (no-op) (UNKNOWN KEY IGNORED)") != nullptr && strlen(ack) <= 95,
          "no-op with its mark: '%s'", ack);

    size_t n = binding_ack_reverted(ack, sizeof(ack), longest.c_str(), "aaaaaaaaaaaaaaaaaaaaaaa");
    CHECK(n > 0 && n <= 95 && strncmp(ack, "bus REVERTED from ", 18) == 0 && strstr(ack, ": aaaaaaaaaaaaaaaaaaaaaaa") != nullptr,
          "reverted: '%s'", ack);
    n = binding_ack_confirmed(ack, sizeof(ack), longest.c_str(), false, "aaaaaaaaaaaaaaa");
    CHECK(n > 0 && n <= 95 && strstr(ack, "confirmed (broker only, config_source=aaaaaaaaaaaaaaa)") != nullptr, "confirmed: '%s'", ack);
    n = binding_ack_confirmed(ack, sizeof(ack), "maker", true, "");
    CHECK(strcmp(ack, "bus=maker confirmed") == 0, "confirmed, both planes: '%s'", ack);
    n = binding_ack_cached(ack, sizeof(ack), longest.c_str(), true);
    CHECK(n > 0 && n <= 95 && strstr(ack, "cached (global; per-device pinned) (UNKNOWN KEY IGNORED)") != nullptr, "cached with its mark: '%s'", ack);
    n = binding_ack_refused(ack, sizeof(ack), "bus= only is a RENAME — refused (need mqtt/store/docs)");
    CHECK(n > 0 && n <= 95 && strncmp(ack, "bus REFUSED: bus= only is a RENAME", 34) == 0, "refused: '%s'", ack);
    /* the answers of a command or a trial that could not be stored, and of one turned away: whole, with the mark where the
     * command was read */
    n = binding_ack_refused(ack, sizeof(ack), "not stored (nvs)", true);
    CHECK(n == strlen(ack) && strcmp(ack, "bus REFUSED: not stored (nvs) (UNKNOWN KEY IGNORED)") == 0, "not stored, with its mark: '%s'", ack);
    n = binding_ack_refused(ack, sizeof(ack), "not stored (nvs)");
    CHECK(n == strlen(ack) && strcmp(ack, "bus REFUSED: not stored (nvs)") == 0, "not stored: '%s'", ack);
    n = binding_ack_refused(ack, sizeof(ack), "busy");
    CHECK(n == strlen(ack) && strcmp(ack, "bus REFUSED: busy") == 0, "busy: '%s'", ack);
    n = binding_ack_refused(ack, sizeof(ack), "confirm not stored (nvs)");
    CHECK(n == strlen(ack) && strcmp(ack, "bus REFUSED: confirm not stored (nvs)") == 0, "confirm not stored: '%s'", ack);
    n = binding_ack_refused(ack, sizeof(ack), "revert not stored (nvs)");
    CHECK(n == strlen(ack) && strcmp(ack, "bus REFUSED: revert not stored (nvs)") == 0, "revert not stored: '%s'", ack);
}

static void binding_answers_for_a_name_that_does_not_fit() {
    /* A name over the room is not echoed: the answer keeps its words and gives the length. */
    char ack[96];
    std::string big = a_name(120);
    size_t n = binding_ack_reverted(ack, sizeof(ack), big.c_str(), "timeout");
    CHECK(n > 0 && strcmp(ack, "bus REVERTED from (name of 120 bytes): timeout") == 0, "reverted: '%s'", ack);
    n = binding_ack_cached(ack, sizeof(ack), big.c_str(), false);
    CHECK(strcmp(ack, "bus (name of 120 bytes) cached (global; per-device pinned)") == 0, "cached: '%s'", ack);
    /* the parse refuses a label of 32 bytes or more: it is never kept cut */
    BindParseResult p = binding_parse((std::string("bus=") + a_name(kBindNameMax) + " mqtt=mqtt://192.0.2.9:1883").c_str());
    CHECK(p.status == BindParse::Refused && strstr(p.error, "bus= too long") != nullptr, "a label of %u bytes is refused: '%s'", (unsigned)kBindNameMax, p.error);
    p = binding_parse((std::string("bus=") + a_name(kBindNameMax - 1) + " mqtt=mqtt://192.0.2.9:1883").c_str());
    CHECK(p.status == BindParse::Ok && strlen(p.fields.name) == kBindNameMax - 1, "a label of %u bytes is kept whole", (unsigned)(kBindNameMax - 1));
}

/* A reason or a note that does not fit its room is not shown cut: the answer says how long it was. */
static void binding_answers_for_a_reason_or_note_that_does_not_fit() {
    char ack[96];
    /* the reason: 37 bytes are whole, 38 are not */
    std::string r37(37, 'r'), r38(38, 'r'), r60(60, 'r'), r300(300, 'r');
    size_t n = binding_ack_reverted(ack, sizeof(ack), "maker", r37.c_str());
    CHECK(n > 0 && strcmp(ack, ("bus REVERTED from maker: " + r37).c_str()) == 0, "a reason of 37 bytes is whole: '%s'", ack);
    n = binding_ack_reverted(ack, sizeof(ack), "maker", r38.c_str());
    CHECK(n > 0 && strcmp(ack, "bus REVERTED from maker: (reason of 38 bytes)") == 0, "a reason of 38 bytes: '%s'", ack);
    n = binding_ack_reverted(ack, sizeof(ack), "maker", r60.c_str());
    CHECK(n > 0 && strcmp(ack, "bus REVERTED from maker: (reason of 60 bytes)") == 0, "a reason of 60 bytes: '%s'", ack);
    n = binding_ack_reverted(ack, sizeof(ack), "maker", r300.c_str());
    CHECK(n > 0 && strcmp(ack, "bus REVERTED from maker: (reason of 300 bytes)") == 0, "a reason of 300 bytes: '%s'", ack);
    n = binding_ack_reverted(ack, sizeof(ack), "maker", nullptr);
    CHECK(strcmp(ack, "bus REVERTED from maker: timeout") == 0, "no reason: '%s'", ack);
    /* the note: 23 bytes are whole, 24 are not; a trial that needs the store has no note */
    std::string n23(23, 'n'), n24(24, 'n'), n50(50, 'n');
    n = binding_ack_confirmed(ack, sizeof(ack), "maker", false, n23.c_str());
    CHECK(n > 0 && strcmp(ack, ("bus=maker confirmed (broker only, config_source=" + n23 + ")").c_str()) == 0, "a note of 23 bytes is whole: '%s'", ack);
    n = binding_ack_confirmed(ack, sizeof(ack), "maker", false, n24.c_str());
    CHECK(n > 0 && strcmp(ack, "bus=maker confirmed (broker only, config_source=(note of 24 bytes))") == 0, "a note of 24 bytes: '%s'", ack);
    n = binding_ack_confirmed(ack, sizeof(ack), "maker", false, n50.c_str());
    CHECK(n > 0 && strcmp(ack, "bus=maker confirmed (broker only, config_source=(note of 50 bytes))") == 0, "a note of 50 bytes: '%s'", ack);
    n = binding_ack_confirmed(ack, sizeof(ack), "maker", false, "");
    CHECK(strcmp(ack, "bus=maker confirmed (broker only, config_source=bus)") == 0, "empty note: '%s'", ack);
    n = binding_ack_confirmed(ack, sizeof(ack), "maker", true, n50.c_str());
    CHECK(strcmp(ack, "bus=maker confirmed") == 0, "the store plane needs no note: '%s'", ack);
}

int main() {
    room();
    echo_fits_and_does_not();
    whole_for_every_length();
    echo_longer_than_it_claims();
    nothing_fits();
    binding_answers_worst_case();
    binding_answers_for_a_name_that_does_not_fit();
    binding_answers_for_a_reason_or_note_that_does_not_fit();
    printf("bus_ack: %d checks, %d failed\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}
