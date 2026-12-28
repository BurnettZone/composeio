/*
 * bus_mqtt.cpp — ComposeBus MQTT client (ESP-IDF esp-mqtt), R3.
 * See bus_mqtt.h.  Wire format parity with R1's mqttCallback:
 * payload ns wins, else strip {prefix}/{scope}/ off the topic;
 * loop-guard on src; state messages only.
 *
 * 2026-08-12: this became the first implementation BEHIND the
 * `BusTransport` seam (bus_transport.h).  The protocol code below is
 * unchanged — the file-scope state, the JSON scanner, the event handler,
 * the subscription bookkeeping and the publish payloads are all as they
 * were; MqttTransport at the bottom is a facade over them.  That is
 * deliberate: a refactor whose acceptance bar is SAMENESS should be
 * readable as "nothing moved" in the diff.
 */

#include "bus_mqtt.h"
#include "announce_pack.h"
#include "bus_wire_codes.h"
#include "restart.h"
#include "bus_binding.h"   /* [CXC-REPOINT] active broker URI + binding intercept */
#include "wifi_config.h"

#include <cstdio>
#include <cstring>
#include <cstdlib>

#include "esp_log.h"
#include "esp_timer.h"
#include "mqtt_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include "bus_mailbox.h"
#include "bus_value_span.h"
#include "bus_route.h"
#include "bus_name.h"
#include "bus_head.h"
#include "bus_mqtt_read.h"
#include "bus_text_refusal.h"
#include "bus_mqtt_json.h"
#include "bus_mqtt_build.h"
#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0
#include "bus_publish_core.h"
#endif

static const char* TAG = "bus_mqtt";

#ifndef MQTT_BROKER_URI
/* Ecosystem broker (Composer / render smokes / headless all ride it). */
#define MQTT_BROKER_URI "mqtt://mqtt-broker.local:1883"
#endif
#ifndef CIO_TOPIC_PREFIX
#define CIO_TOPIC_PREFIX "composeio"
#endif

static constexpr int kMaxSubs = 16;
/* A name is kept in 96 bytes (95 and the terminator) and a subscription topic is `<prefix>/+/<name>` in 128: the longest
 * name that is kept must fit, or a subscription would be to a cut name. */
static constexpr size_t kMaxNsBytes = kBusNameBytes;

static esp_mqtt_client_handle_t s_client = nullptr;
/* esp_timer stamp of the arrival that made the mailbox non-empty (0 when
 * idle) — the bus->glass latency origin.  Preserved verbatim from the FIFO
 * era: written volatile, read without the lock, exactly as before. */
static volatile int64_t s_pending_since_us = 0;
static volatile bool s_connected = false;
static char s_client_id[32] = "cyd-display";
static char s_subs[kMaxSubs][kMaxNsBytes];
static int s_sub_count = 0;
/* Persistent control-plane subscriptions (the `_device/` restart
 * namespaces) — kept across scene swaps, re-subscribed on reconnect.
 *
 * ⛔ SIZED WITH HEADROOM, NOT TO FIT.  4 was the paid-for
 * `kMaxPersist`-sized-for-today defect ([60-board-hardware-inventory]
 * firmware-subscription-cap; [insights-and-warts]): "one short the moment a
 * config namespace joined ... a leaf asking for something it had made itself
 * structurally unable to receive," whose only symptom was one WARN line at
 * boot.  That fix reached bus_uart.cpp and bus_can.cpp (now 8) but NOT this
 * MQTT transport, which was left at 4 while the MQTT control plane ALREADY
 * subscribes ~9 persistent namespaces (restart x2, transport, announce x2,
 * config_source, bus_binding x2 + confirm) — so entries past the 4th were being
 * silently dropped here.  This baseline adds a 10th (the asset-change-notify
 * event, [CXC-DEVICE-BASELINE-CAP-ASSET-RELOAD]).  12 = the ~10-namespace MQTT
 * control plane plus headroom, so the control plane can grow by a namespace per
 * feature without silently dropping the most important one.  ⚠ BENCH-VERIFY:
 * confirm on a real MQTT board that every control-plane namespace AND the
 * asset-change event now actually land (this cap only binds when a real board
 * subscribes its real set — no host test can catch it). */
static constexpr int kMaxPersist = 12;
static char s_persist[kMaxPersist][kMaxNsBytes];
static int s_persist_count = 0;
static uint32_t s_seq = 0;

/* THE COALESCING MAILBOX — replaces the 16-deep FIFO ([bus_mailbox.h]).  CAP
 * is the SCENE subscription width plus the persistent control-plane set plus
 * headroom: occupancy can never exceed the number of distinct namespaces this
 * client subscribes, so the retained-flood width-overflow that silently
 * dropped the 17th arrival is structurally impossible. */
static constexpr int kMailboxSlots = kMaxSubs + kMaxPersist + 4;
typedef BusEventT<BUS_EVENT_STR_CAP_MQTT> MqttEvent;    /* this transport's own cap (bus_transport.h) */
static BusMailbox<kMailboxSlots, BUS_MAILBOX_STR_MQTT, BUS_MAILBOX_BIG_SLOTS_MQTT, BUS_EVENT_STR_CAP_MQTT> s_mailbox;
/* The writer (esp-mqtt event task) and the reader (render loop) shared the
 * FIFO's built-in sync; the mailbox has none, so this SHORT mutex guards the
 * slot write and the drain read.  A MUTEX, not a binary semaphore: it carries
 * priority inheritance, which is what keeps the render task from an unbounded
 * inversion behind the mqtt task. */
static SemaphoreHandle_t s_lock = nullptr;

/* A text longer than the room of an event is dropped whole (the board keeps its last value).  It is counted and said:
 * the first time and then at most once every 10 seconds, with the total, so a sender cannot fill the log. */
static BusTextRefusals s_refused;
/* A message this board would send but cannot build whole (its value or its name does not fit the buffer) is not sent:
 * counted, and said the first time and then at most once every 10 seconds, with the total, as a refusal on the way in. */
static BusTextRefusals s_send_refused;
/* Both parts of a publish fit, or the refusal is counted, said by the rule above, and false comes back. */
static bool publish_fits(const char* ns, int n_payload, size_t payload_cap, int n_topic, size_t topic_cap) {
    int needed = 0; size_t room = 0; bool say = false;
    if (bus_mqtt_send_ok(s_send_refused, esp_timer_get_time(), n_payload, payload_cap, n_topic, topic_cap, &needed,
                         &room, &say))
        return true;
    if (!say) return false;
    if (needed == kBusJsonInvalidText)
        ESP_LOGW(TAG, "%.60s: a text or a name to publish is not well-formed UTF-8 - not sent (%lu refused in total; one "
                 "line every 10 s at most)", ns, (unsigned long)s_send_refused.total);
    else if (needed == kBusJsonNotFinite)
        ESP_LOGW(TAG, "%.60s: a number to publish is not finite (JSON has no nan or inf) - not sent (%lu refused in "
                 "total; one line every 10 s at most)", ns, (unsigned long)s_send_refused.total);
    else if (needed == kBusTopicWildcard)
        ESP_LOGW(TAG, "%.60s: a name with + or # cannot be published to (MQTT topics may not hold a wildcard) - not sent "
                 "(%lu refused in total; one line every 10 s at most)", ns, (unsigned long)s_send_refused.total);
    else
        ESP_LOGW(TAG, "%.60s: a part of the message to publish needs %d bytes and this board builds at most %u - not "
                 "sent (%lu refused in total; one line every 10 s at most)",
                 ns, needed, (unsigned)room, (unsigned long)s_send_refused.total);
    return false;
}

/* ------------------------------------------------------------------ */
/* The publish of a BusPublish and the last will (bus_publish.h)       */
/* ------------------------------------------------------------------ */

/* Built only when the build sets CXC_BUS_PUBLISH_CAP or CXC_BUS_WILL_CAP above zero (bus_mqtt_build.h); with both at zero
 * none of this exists and MqttTransport keeps the answers of a transport that has no publish. */
#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0
static SemaphoreHandle_t s_pub_lock = nullptr;
static portMUX_TYPE s_count_mux = portMUX_INITIALIZER_UNLOCKED;

/* What bus_publish_core.h asks of the chip.  The esp-mqtt task is called "mqtt_task" (esp-mqtt creates it with that
 * name); a publish made on it is refused, because the client's own lock is held there while a handler runs. */
struct EspPublishPort {
    bool lock() { return s_pub_lock && xSemaphoreTake(s_pub_lock, portMAX_DELAY) == pdTRUE; }
    void unlock() { xSemaphoreGive(s_pub_lock); }
    /* the refusal counter's own guard: it exists before start (the publish lock does not) and is held for a few instructions */
    void count_lock() { portENTER_CRITICAL(&s_count_mux); }
    void count_unlock() { portEXIT_CRITICAL(&s_count_mux); }
    /* the login the client will take out of the broker's address: it takes room in the CONNECT message beside the will */
    void login(size_t* user, size_t* pass) { bus_mqtt_uri_login(bus_binding_active_mqtt(), user, pass); }
    bool on_client_task() { return strcmp(pcTaskGetName(nullptr), "mqtt_task") == 0; }
    bool connected() { return s_client && s_connected; }
    const char* client_id() { return s_client_id; }
    unsigned long seq_next() { return s_seq + 1; }
    void seq_commit() { s_seq++; }
    int client_send(const char* topic, const char* payload, int qos, int retain) {
        return esp_mqtt_client_publish(s_client, topic, payload, 0, qos, retain);
    }
    int64_t now_us() { return esp_timer_get_time(); }
};
static EspPublishPort s_pub_port;
static BusPublishCore<EspPublishPort, CXC_BUS_PUBLISH_CAP, CXC_BUS_WILL_CAP> s_pub(s_pub_port, CIO_TOPIC_PREFIX, s_send_refused);

/* The line for a refusal of publish() or set_will(), when its answer says it is due. */
static void say_publish_refused(const char* ns, const BusPublishResult& r) {
    if (!r.say) return;
    if (r.needed > 0)
        ESP_LOGW(TAG, "%.60s: a part of the message to publish needs %d bytes and this board builds at most %u - not sent "
                 "(%lu refused in total; one line every 10 s at most)", ns ? ns : "?", r.needed, (unsigned)r.room,
                 (unsigned long)r.total);
    else
        ESP_LOGW(TAG, "%.60s: publish refused, %s - not sent (%lu refused in total; one line every 10 s at most)",
                 ns ? ns : "?", bus_publish_why(r.code), (unsigned long)r.total);
}
#endif

/* The lines for a refusal of the incoming message.  bus_mqtt_read (bus_mqtt_read.h) has dropped the message and counted
 * it once, and says when its line is due; nothing below counts.  Only a subscription (further down) counts here. */

/* A text that arrived with an escape this board cannot take, with bytes that are not UTF-8, or that does not end. */
static void say_text_unreadable(const char* ns, BusJsonRead why) {
    ESP_LOGW(TAG, "%.60s: text %s - dropped, the last value stays (%lu refused in total; one line every 10 s at most)",
             ns, why == BusJsonRead::BadEscape ? "with an escape that is not JSON, or one this board cannot hold (\\u0000, a lone surrogate)"
                 : why == BusJsonRead::Unterminated ? "that does not end" : "with bytes that are not UTF-8",
             (unsigned long)s_refused.total);
}

/* A message whose name is over the room, or cannot be read.  Its name is not known, so the line gives the topic it came on. */
static void say_name_refused(const char* topic, int topic_len, BusNsFrom why) {
    char shown[64];
    bus_topic_for_log(topic, topic_len, shown, sizeof(shown));
    ESP_LOGW(TAG, "message on topic %s: its name %s - dropped (%lu refused in total; one line every 10 s at most)", shown,
             why == BusNsFrom::TooLong ? "has more than the 95 bytes this board keeps"
                                       : "has an escape, bytes or an end this board cannot read",
             (unsigned long)s_refused.total);
}

/* A message whose head (bus_head.h) held a refused text.  Its name is not read yet, so the line gives the field and the topic. */
static void say_head_refused(const char* topic, int topic_len, BusHeadField f, BusJsonRead w) {
    char shown[64];
    bus_topic_for_log(topic, topic_len, shown, sizeof(shown));
    const char* field = f == BusHeadField::Src ? "src" : f == BusHeadField::Type ? "type" : "scope";
    const char* why = w == BusJsonRead::TooLong ? "is longer than this board holds"
                    : w == BusJsonRead::Unterminated ? "does not end"
                    : w == BusJsonRead::BadEscape ? "has an escape that is not JSON, or one this board cannot hold"
                                                      : "has bytes that are not UTF-8";
    ESP_LOGW(TAG, "message on topic %s: its %s field %s - dropped (%lu refused in total; one line every 10 s at most)",
             shown, field, why, (unsigned long)s_refused.total);
}

/* A subscription for a name over the room is not made: counted and said by the same rule (it is asked for when a scene
 * is set up, not on traffic, so the rule is a formality here). */
static void note_subscription_refused(size_t name_len) {
    if (!s_refused.note(esp_timer_get_time())) return;
    ESP_LOGW(TAG, "subscription: a name of %u bytes does not fit the %u this board keeps - not subscribed (%lu refused in "
             "total; one line every 10 s at most)", (unsigned)name_len, (unsigned)(kBusNameBytes - 1),
             (unsigned long)s_refused.total);
}

/* A value text longer than the room of an event's text (a string, or a structured value). */
static void say_text_refused(const char* ns, size_t room) {
    ESP_LOGW(TAG, "%s: text longer than the %u bytes this board holds - dropped, the last value stays "
             "(%lu refused in total; one line every 10 s at most)",
             ns, (unsigned)room, (unsigned long)s_refused.total);
}

/* The line a refusal of bus_mqtt_read is owed, when its answer says it is due.  `ns` is the event's name, which a refused
 * value has by then. */
static void say_refused(const char* topic, int topic_len, const char* ns, size_t room, const BusReadResult& r) {
    if (!r.log_due) return;
    if (r.field == BusHeadField::Ns) say_name_refused(topic, topic_len, r.ns_why);
    else if (r.field != BusHeadField::Val) say_head_refused(topic, topic_len, r.field, r.why);
    else if (r.why == BusJsonRead::TooLong) say_text_refused(ns, room);
    else say_text_unreadable(ns, r.why);
}

/* ------------------------------------------------------------------ */
/* Inbound: MQTT data event -> BusEvent queue                          */
/* ------------------------------------------------------------------ */

/* Payload capacity mirrors BUS_EVENT_STR_CAP's tiering (bus_mqtt.h):
 * the Qualia tier accepts structured states (contact arrays); the CYD
 * band tier keeps its original budget. */
#ifdef QUALIA_DISPLAY
#ifdef CXC_BUS_PAYLOAD_CAP
#error "CXC_BUS_PAYLOAD_CAP is ignored on qualia_display (its payload buffer is fixed at 2048 bytes): remove the setting"
#endif
#ifdef CXC_BUS_MQTT_BUFFER
#error "CXC_BUS_MQTT_BUFFER is ignored on qualia_display (its client buffer is fixed at 4096 bytes): remove the setting"
#endif
#define BUS_PAYLOAD_CAP 2048
#elif defined(CXC_BUS_PAYLOAD_CAP)
#define BUS_PAYLOAD_CAP CXC_BUS_PAYLOAD_CAP     /* a build setting: a larger structured state */
#else
#define BUS_PAYLOAD_CAP 512
#endif
/* The payload holds the whole JSON envelope (ns, type, src, scope, seq, about 250 bytes) around a value of up to
 * BUS_EVENT_STR_CAP_MQTT bytes: a build that raises one without the other would drop its large values unseen. */
static_assert(BUS_PAYLOAD_CAP >= BUS_EVENT_STR_CAP_MQTT + 256, "BUS_PAYLOAD_CAP must leave room for the JSON envelope around the largest value");

/* The line for a message refused before its name could be read (too large, or in parts): what is known is the topic
 * it came on and its size, and the room of the buffer when it was read whole.  The total is the one of every refusal. */
static void note_message_refused(BusMqttSize why, const char* topic, int topic_len, int size) {
    char t[64];
    bus_topic_for_log(topic, topic_len, t, sizeof(t));
    if (why == BusMqttSize::TooLarge)
        ESP_LOGW(TAG, "message of %d bytes on topic %s is longer than the %d this board reads - dropped, the last value "
                 "stays (%lu refused in total; one line every 10 s at most)",
                 size, t, BUS_PAYLOAD_CAP - 1, (unsigned long)s_refused.total);
    else
        ESP_LOGW(TAG, "message of %d bytes on topic %s arrives in parts, more than this board's receive buffer holds - "
                 "dropped, the last value stays (%lu refused in total; one line every 10 s at most)",
                 size, t, (unsigned long)s_refused.total);
}

/* Publish the cumulative genuine-overflow drop count on
 * `_device/<id>/bus_dropped`.  A drop that only reaches ESP_LOGW is invisible
 * in the field; a drop that publishes ONCE PER DROP adds bus load to a bus
 * already congested enough to drop — the "diagnostic that causes the failure
 * it reports" shape.  So this is RATE-LIMITED to at most one publish / 5 s and
 * only when the count actually moved, and it rides QoS 0: it is a best-effort
 * cumulative gauge (a missed sample self-heals on the next), and QoS 0 never
 * blocks the esp-mqtt event task it is called from. */
static void publish_drop_count(uint32_t total) {
    if (!s_client || !s_connected) return;
    static int64_t last_us = 0;
    static uint32_t last_total = 0;
    if (total == last_total) return;
    int64_t now = esp_timer_get_time();
    if (last_us && now - last_us < 5 * 1000000LL) return;
    last_us = now;
    last_total = total;
    char ns[96];
    snprintf(ns, sizeof(ns), "_device/%s/bus_dropped", s_client_id);
    char payload[192];
    char topic[128];
    const int np = bus_mqtt_state_number(payload, sizeof(payload), ns, (double)total, s_client_id, s_seq + 1);
    const int nt = bus_mqtt_topic(topic, sizeof(topic), CIO_TOPIC_PREFIX, ns);
    if (!publish_fits(ns, np, sizeof(payload), nt, sizeof(topic))) return;      /* cannot happen with a 31-byte client id */
    s_seq++;
    esp_mqtt_client_publish(s_client, topic, payload, 0, 0, 0);
}

/* Hand one arrival to the mailbox under the lock, then — OUTSIDE the critical
 * section — preserve the latency stamp and emit any genuine drop.  The lock
 * holds only a bounded slot scan plus one BusEvent copy; no parse, no publish,
 * no log runs inside it. */
static void mailbox_post(const MqttEvent& ev) {
    if (!s_lock) return;
    const int64_t now = esp_timer_get_time();
    xSemaphoreTake(s_lock, portMAX_DELAY);
    const bool was_empty = (s_mailbox.pending() == 0);
    const bool stored = s_mailbox.post(ev);
    const uint32_t drops = s_mailbox.dropped();
    xSemaphoreGive(s_lock);
    /* Stamp the arrival that WAKES an idle mailbox — the origin of the
     * bus->glass latency the render loop reports, unchanged from the FIFO. */
    if (was_empty && stored) s_pending_since_us = now;
    if (!stored) {
        ESP_LOGW(TAG, "bus mailbox full (%d slots) — %s dropped (%lu total)",
                 kMailboxSlots, ev.ns, (unsigned long)drops);
        publish_drop_count(drops);
    }
}

/* The receive-time control-plane intercepts, in their order.  True: the event was a command and is consumed.  Asked
 * only for an event that bus_route() sends to the Sieve: a null is never asked. */
static bool rx_intercepted(const MqttEvent& ev) {
    /* Control-plane intercept ([CXC-ER-RESTART-BUS]): a restart command
     * is consumed HERE, at receive time — so the boot-loop guard sees the
     * true arrival time (a command queued during boot and processed later
     * would defeat the window) and a restart works even if the render
     * loop is wedged.  now_ms = ms since boot (esp_timer). */
    if (restart_on_bus_value(ev.ns, (int)ev.kind, ev.num, ev.b, ev.str,
                             (uint32_t)(esp_timer_get_time() / 1000)))
        return true;

    /* [CXC-REPOINT] the bus BINDING is retained STATE the device reacts to —
     * consumed HERE at receive time, beside restart, so a differing value on
     * the active tier arms a trial (writes NVS, restarts) reliably and so a
     * pre-scene arrival still lands.  An identical retained value is absorbed
     * (value-compare, [CXC-REPOINT-RETAINED-STATE]); never routed to a scene. */
    if (bus_binding_on_bus_value(ev.ns, (int)ev.kind, ev.num, ev.b, ev.str))
        return true;

    /* [CXC-REPOINT-CONFIRM] the broker round-trip echo: our own confirm
     * publication comes straight back (MQTT 3.1.1 has no no-local), and its
     * arrival — carrying our own seq — is one of the two planes a trial needs. */
    if (ev.ns[0] && bus_binding_confirm_namespace()[0] &&
        strcmp(ev.ns, bus_binding_confirm_namespace()) == 0) {
        /* The confirm seq rides as a JSON STRING ("5"), because it is
         * published through the string-only BusBindingPublishFn ->
         * mqtt_publish_state, which quotes `val`.  Accept the actual kind:
         * parse a String seq as well as a Number, or the echo plane never
         * arms (the second half of the Finding-1 dead-code break). */
        if (ev.kind == BusEvent::Kind::Number)
            bus_binding_note_echo((uint32_t)ev.num);
        else if (ev.kind == BusEvent::Kind::String)
            bus_binding_note_echo((uint32_t)strtoul(ev.str, nullptr, 10));
        return true;
    }

    return false;
}

static void handle_data(const char* topic, int topic_len,
                        const char* data, int data_len) {
    /* STATIC buffers: handle_data runs only on the esp-mqtt event task
     * (single-threaded), and its stack (5 KB) cannot carry the enlarged
     * structured-state buffers. */
    static char payload[BUS_PAYLOAD_CAP];
    if (data_len < 0 || data_len >= (int)sizeof(payload)) return;   /* mqtt_event has refused and counted it already */
    memcpy(payload, data, data_len);
    payload[data_len] = '\0';

    /* One step (bus_mqtt_read.h) turns the message into the event: it reads the head (bus_head.h: who sent it, what kind
     * it is and its scope), then the name, then the value, decides what is dropped and counts a refused text once.  This
     * function copies the payload, writes the line the step says is due, returns on a drop, and hands the event on.
     *
     * Loop guard: our own publishes are never re-ingested off the broker echo, with ONE scoped exception.
     * [CXC-REPOINT-CONFIRM]: the commit-confirmed broker plane REQUIRES the device to receive its OWN confirm
     * publication fanned back by the broker (that round-trip is the proof of a LIVE, fanning broker, not just a TCP
     * accept).  That echo carries src == s_client_id, so the blanket guard was dropping it before the confirm handler
     * ran.  The exception is for the confirm name ALONE; every OTHER self-publish is still dropped.
     *
     * Only states and heartbeats go on (events carry no value); the type NAME comes from the one table
     * (bus_wire_codes.h), so MQTT and the framed transports agree on the vocabulary; an unrecognised name is dropped,
     * never treated as a state ([BP-TYPE-CODES]).  Heartbeats pass too: see the long note at the same filter in
     * bus_uart.cpp (dropping them made NODE_SILENT unreachable, [CXC-FRESH-HEARTBEAT-RX]); the drain's control-plane
     * sieve consumes them before scene_on_bus_value().  ON MQTT THERE IS NO `unknown` REPRESENTATION: 0xFD is a
     * FRAMED-wire tag and JSON has no member of the value domain that means it, so only the receiver's own expiry
     * produces it.
     *
     * The topic is `{prefix}/{scope}/{ns}`: segment 2 IS the scope on this substrate (a framed transport carries it
     * in two bits); a payload `"scope"` is the fallback (transport_mqtt.py builds the topic FROM the scope). */
    static_assert(sizeof(s_client_id) <= kBusHeadSrcCap, "the board's own id always fits the room of src");
    static MqttEvent ev;              /* mqtt-task-only, like payload */
    BusReadResult r;
    {
        const BusHeadIn in = { payload, topic, topic_len, s_client_id, bus_binding_confirm_namespace() };
        bus_mqtt_read(in, s_refused, esp_timer_get_time(), ev, r);
    }
    say_refused(topic, topic_len, ev.ns, sizeof(ev.str) - 1, r);
    if (r.go == BusHeadGo::Drop) return;

    if (bus_route(BusStage::Receive, ev.unknown, ev.kind).dest == BusDest::Sieve && rx_intercepted(ev)) return;

    mailbox_post(ev);
}

/* ------------------------------------------------------------------ */
/* Subscription management                                             */
/* ------------------------------------------------------------------ */

static void subscribe_all(void) {
    for (int i = 0; i < s_sub_count; i++) {
        char topic[128];
        snprintf(topic, sizeof(topic), "%s/+/%s", CIO_TOPIC_PREFIX,
                 s_subs[i]);
        esp_mqtt_client_subscribe(s_client, topic, 1);
        ESP_LOGI(TAG, "subscribed %s", topic);
    }
    /* Persistent control-plane subs (restart namespaces) — always
     * re-subscribed, including on every broker reconnect. */
    for (int i = 0; i < s_persist_count; i++) {
        char topic[128];
        snprintf(topic, sizeof(topic), "%s/+/%s", CIO_TOPIC_PREFIX,
                 s_persist[i]);
        esp_mqtt_client_subscribe(s_client, topic, 1);
        ESP_LOGI(TAG, "subscribed %s (persistent)", topic);
    }
}

static_assert(sizeof(CIO_TOPIC_PREFIX) + 3 + kMaxNsBytes <= 128, "a subscription topic for the longest kept name must fit its 128-byte buffer");

static void mqtt_add_subscription(const char* ns) {
    if (!ns || !ns[0]) return;
    if (!bus_name_whole(ns)) {
        note_subscription_refused(strlen(ns));
        return;
    }
    for (int i = 0; i < s_persist_count; i++)
        if (strcmp(s_persist[i], ns) == 0) return;   /* already present */
    if (s_persist_count >= kMaxPersist) {
        ESP_LOGW(TAG, "persistent subscription set full — %s dropped", ns);
        return;
    }
    snprintf(s_persist[s_persist_count], sizeof(s_persist[0]), "%s", ns);
    s_persist_count++;
    if (s_client && s_connected) {
        char topic[128];
        snprintf(topic, sizeof(topic), "%s/+/%s", CIO_TOPIC_PREFIX, ns);
        esp_mqtt_client_subscribe(s_client, topic, 1);
        ESP_LOGI(TAG, "subscribed %s (persistent)", topic);
    }
}

static void mqtt_set_subscriptions(const char* const* namespaces,
                                   size_t count) {
    /* Unsubscribe the outgoing set (scene swap). */
    if (s_client && s_connected) {
        for (int i = 0; i < s_sub_count; i++) {
            char topic[128];
            snprintf(topic, sizeof(topic), "%s/+/%s", CIO_TOPIC_PREFIX,
                     s_subs[i]);
            esp_mqtt_client_unsubscribe(s_client, topic);
        }
    }
    s_sub_count = 0;
    for (size_t i = 0; i < count && s_sub_count < kMaxSubs; i++) {
        if (!namespaces[i] || !namespaces[i][0]) continue;
        if (!bus_name_whole(namespaces[i])) {
            note_subscription_refused(strlen(namespaces[i]));
            continue;
        }
        snprintf(s_subs[s_sub_count], sizeof(s_subs[0]), "%s",
                 namespaces[i]);
        s_sub_count++;
    }
    if ((int)count > kMaxSubs)
        ESP_LOGW(TAG, "subscription set truncated to %d (asked %u)",
                 kMaxSubs, (unsigned)count);
    if (s_client && s_connected) subscribe_all();
}

/* ------------------------------------------------------------------ */
/* Client lifecycle                                                    */
/* ------------------------------------------------------------------ */

static void mqtt_event(void*, esp_event_base_t, int32_t event_id,
                       void* event_data) {
    auto* ev = (esp_mqtt_event_handle_t)event_data;
    switch ((esp_mqtt_event_id_t)event_id) {
        case MQTT_EVENT_CONNECTED:
            s_connected = true;
#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0
            s_pub.note_connected();
#endif
            ESP_LOGI(TAG, "connected to %s as %s", MQTT_BROKER_URI,
                     s_client_id);
            subscribe_all();
            break;
        case MQTT_EVENT_DISCONNECTED:
            s_connected = false;
            ESP_LOGW(TAG, "disconnected (auto-reconnect)");
            break;
        case MQTT_EVENT_DATA:
            /* States are small.  A message too large for the payload buffer, or one that arrives in parts (larger than
             * the client buffer), is dropped whole, counted once and said, like a text too long for its event: its
             * name cannot be read, so the line gives its topic and size (bus_text_refusal.h). */
            {
                const BusMqttSize sz = bus_mqtt_size_route(ev->current_data_offset, ev->data_len, ev->total_data_len,
                                                           BUS_PAYLOAD_CAP);
                bool say = false;
                if (bus_mqtt_drop_oversize(sz, s_refused, esp_timer_get_time(), &say)) {
                    if (say) note_message_refused(sz, ev->topic, ev->topic_len, ev->total_data_len);
                    break;
                }
            }
            handle_data(ev->topic, ev->topic_len, ev->data, ev->data_len);
            break;
        default:
            break;
    }
}

/* The client: its configuration, its creation and its start.  Built with a will, the core counts as started only when this
 * returns true (bus_publish_core.h start_client): a client that cannot be made or started leaves the will open to change and
 * a second start tries again. */
static bool mqtt_client_up(void) {
    esp_mqtt_client_config_t cfg = {};
    /* [CXC-REPOINT] the broker is the ACTIVE tier's binding (per-device >
     * global > compiled floor), resolved once through bus_binding.  On a TRIAL
     * boot this is the trial broker — that is what makes it testable.
     * MQTT_BROKER_URI is now the rescue floor alone. */
    cfg.broker.address.uri = bus_binding_active_mqtt();
    cfg.credentials.client_id = s_client_id;
    cfg.session.keepalive = 30;
#if CXC_BUS_WILL_CAP > 0
    {
        const BusWillView w = s_pub.will();
        if (w.topic) {
            cfg.session.last_will.topic = w.topic;
            cfg.session.last_will.msg = w.msg;
            cfg.session.last_will.msg_len = w.msg_len;
            cfg.session.last_will.qos = w.qos;
            cfg.session.last_will.retain = w.retain;
        }
    }
#endif
    /* the client builds its CONNECT message (the will in it) in this one buffer: kBusMqttBuffer is the number the will's size check uses */
    cfg.buffer.size = (int)kBusMqttBuffer;
    cfg.task.stack_size = 5120;

    s_client = esp_mqtt_client_init(&cfg);
    if (!s_client) {
        ESP_LOGE(TAG, "client init failed");
        return false;
    }
    esp_mqtt_client_register_event(s_client, MQTT_EVENT_ANY, mqtt_event,
                                   nullptr);
#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0
    if (esp_mqtt_client_start(s_client) != ESP_OK) {
        ESP_LOGE(TAG, "client start failed");
        esp_mqtt_client_destroy(s_client);
        s_client = nullptr;
        return false;
    }
#else
    esp_mqtt_client_start(s_client);
#endif
    ESP_LOGI(TAG, "starting: %s (client id %s)", bus_binding_active_mqtt(),
             s_client_id);
    return true;
}

static bool mqtt_init(const char* client_id) {
    if (s_client) return true;
    if (client_id && *client_id)
        snprintf(s_client_id, sizeof(s_client_id), "%s", client_id);

    if (!s_lock) s_lock = xSemaphoreCreateMutex();
#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0
    if (!s_pub.may_start(s_client_id)) {
        ESP_LOGE(TAG, "the last will was built for another client id than %s - not started", s_client_id);
        return false;
    }
    if (!s_pub_lock) s_pub_lock = xSemaphoreCreateMutex();
    return s_pub.start_client(s_client_id, mqtt_client_up);
#else
    return mqtt_client_up();
#endif
}

static bool mqtt_connected(void) { return s_connected; }

static bool mqtt_poll(BusEvent* out) {
    if (!s_lock || !out) return false;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool got = s_mailbox.poll(out);
    if (got && s_mailbox.pending() == 0) s_pending_since_us = 0;
    xSemaphoreGive(s_lock);
    return got;
}

/* Advisory, and read WITHOUT the lock on purpose: the render loop samples this
 * every pass to cut a touch-poll burst short, `pending()` is a single aligned
 * word (an atomic read on this part), and a one-pass-stale count only ever
 * costs one extra touch poll — never correctness. */
static size_t mqtt_pending(void) {
    return s_mailbox.pending();
}

static int64_t mqtt_pending_since_us(void) { return s_pending_since_us; }

static void mqtt_publish_state(const char* ns, const char* value) {
    if (!s_client || !s_connected || !ns || !value) return;
    char payload[256];
    char topic[128];
    const int np = bus_mqtt_state_text(payload, sizeof(payload), ns, value, s_client_id, s_seq + 1);
    const int nt = bus_mqtt_topic(topic, sizeof(topic), CIO_TOPIC_PREFIX, ns);
    /* A value or a name that does not fit is refused, never cut: a cut message is JSON without its end, a cut topic is
     * another name. */
    if (!publish_fits(ns, np, sizeof(payload), nt, sizeof(topic))) return;
    s_seq++;
    esp_mqtt_client_publish(s_client, topic, payload, 0, 1, 0);
    ESP_LOGI(TAG, "PUBLISH %s = %s", ns, value);
}

static void mqtt_publish_number(const char* ns, double value) {
    if (!s_client || !s_connected || !ns) return;
    char payload[256];
    char topic[128];
    /* %.10g -> compact ("87", "87.3"); UNQUOTED val so the receiver parses
     * it as BusEvent::Kind::Number.
     *
     * ⚠ WHY .10 AND NOT THE DEFAULT.  Plain %g is SIX significant digits, so
     * an integer above 999999 was silently reformatted: uptime in seconds
     * became "1e+06" after 11.5 days, and a 32-bit word became "4.29497e+09".
     * That is a value the receiver parses cleanly into the WRONG number — the
     * worst shape of failure, because nothing anywhere reports an error.
     * Found while wiring `_device/<id>/heartbeat` (announce.cpp).
     *
     * .10 is the smallest width that makes every integer this fleet publishes
     * exact, and it does NOT make ordinary values ugly: %.10g of 0.1 is still
     * "0.1" and of 87.3 still "87.3".  It is still not 32 significant BITS,
     * which is why the 32-bit words in the announcement ride as hex strings —
     * see the ⚠ block in announce_pack.h. */
    const int np = bus_mqtt_state_number(payload, sizeof(payload), ns, value, s_client_id, s_seq + 1);
    const int nt = bus_mqtt_topic(topic, sizeof(topic), CIO_TOPIC_PREFIX, ns);
    if (!publish_fits(ns, np, sizeof(payload), nt, sizeof(topic))) return;
    s_seq++;
    esp_mqtt_client_publish(s_client, topic, payload, 0, 1, 0);
}

/* ------------------------------------------------------------------ */
/* The seam ([SPEC:CXC-BOARD-HW] [CXC-BOARD-HW-UART-SLAVE], DP-CIO-6)  */
/* ------------------------------------------------------------------ */

/* A facade over the module state above — the MQTT client is a process
 * singleton (one esp-mqtt handle, one arrival queue), so the object holds
 * no state of its own.  Everything it forwards to is byte-for-byte the
 * code that was here before the seam existed. */
class MqttTransport final : public BusTransport {
public:
    const char* name() const override { return "mqtt"; }

    /* MQTT rides TCP over WiFi on every board in this tree: no IP, no bus.
     * This is the ONE transport for which wifi_init() is mandatory. */
    bool needs_network() const override { return true; }

    /* TRUE means the CLIENT came up, not that the broker answered:
     * esp-mqtt connects asynchronously and reconnects forever.  The
     * distinction transport_registry.py draws — "we don't know what you
     * asked for" (bug) vs "we know, and it isn't reachable right now"
     * (environment) — puts an unreachable broker firmly in the second
     * class, so this must not report failure for a down broker. */
    bool start(const char* client_id) override { return mqtt_init(client_id); }

    void stop() override {
        if (s_client) {
            esp_mqtt_client_stop(s_client);
            s_connected = false;
            ESP_LOGI(TAG, "stopped");
        }
    }

    bool connected() const override { return mqtt_connected(); }

    void subscribe(const char* ns) override { mqtt_add_subscription(ns); }

    void set_subscriptions(const char* const* ns, size_t count) override {
        mqtt_set_subscriptions(ns, count);
    }

    bool poll(BusEvent* out) override { return mqtt_poll(out); }
    size_t pending() const override { return mqtt_pending(); }
    int64_t pending_since_us() const override { return mqtt_pending_since_us(); }

    void publish_state(const char* ns, const char* value) override {
        mqtt_publish_state(ns, value);
    }
    void publish_number(const char* ns, double value) override {
        mqtt_publish_number(ns, value);
    }

    /* NOT SUPPORTED, AND IT SAYS SO ([SPEC:CXC-CONFIG-BUS]).
     *
     * This transport speaks JSON on a topic; it has no type field on the wire
     * and no way to carry opaque bytes without inventing an encoding (base64
     * in a JSON string) that NOTHING on the head side would produce or
     * consume.  Inventing it here would create a config path that exists in
     * the firmware and nowhere else — a declaration that looks obeyed and is
     * not, which is the whole defect class this seam was built against.
     *
     * So `config: bus` over MQTT is a KNOWN strategy whose backend cannot
     * carry it, and per transport_registry.py's second rule it degrades
     * LOUDLY: this returns false, config_bus announces "no config", and the
     * board says so on its glass.  It does NOT silently fall back to HTTP —
     * a device that quietly ignores its own configuration is rule 1's defect.
     * A WiFi board wanting config over the air uses `config: http`, which is
     * the default and unchanged. */
    bool publish_raw(const char* ns, BusMessageType type,
                     const uint8_t* value, size_t len) override {
        (void)value;
        static int64_t last_us = 0;
        int64_t now = esp_timer_get_time();
        if (!last_us || now - last_us > 10 * 1000000LL) {
            last_us = now;
            ESP_LOGE(TAG, "publish_raw(%s, type %s, %u bytes) REFUSED: the "
                     "MQTT transport carries JSON states, not typed opaque "
                     "frames.  Config over the BUS needs a framed substrate "
                     "(uart, can); on WiFi use `config: http`.", ns,
                     bus_message_type_name(type) ? bus_message_type_name(type)
                                                 : "?",
                     (unsigned)len);
        }
        return false;
    }

    size_t max_raw_value() const override { return 0; }

#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0
    /* publish(), set_will() and connect_count() are bus_publish_core.h; the Port above is the chip's side of it. */
    BusSend publish(const BusPublish& m) override {
        const BusPublishResult r = s_pub.publish(m);
        say_publish_refused(m.ns, r);
        return r.send;
    }
    bool set_will(const char* client_id, const BusPublish& m) override {
        BusPublishResult r;
        const bool ok = s_pub.set_will(client_id, m, &r);
        if (!ok && r.needed > 0)
            ESP_LOGW(TAG, "%.60s: the last will is refused, %s (%d bytes needed, room for %u)", m.ns ? m.ns : "?",
                     bus_publish_why(r.code), r.needed, (unsigned)r.room);
        else if (!ok)
            ESP_LOGW(TAG, "%.60s: the last will is refused, %s", m.ns ? m.ns : "?", bus_publish_why(r.code));
        return ok;
    }
    uint32_t connect_count() const override { return s_pub.connect_count(); }
#endif

    /* MQTT is the one substrate here with a genuine SESSION, so it is the one
     * that can answer this honestly without inventing anything: the broker
     * either has us connected or it does not.
     *
     * Note it can disagree with `connected()` only in the STOPPED case, which
     * is the useful distinction — "nobody ever called start()" and "start()
     * ran and the broker is unreachable" produce the same `false` from
     * connected() and different values here. */
    uint8_t link_health() const override {
        if (!s_client) return kAnnLinkStopped;
        return s_connected ? kAnnLinkOk : kAnnLinkDown;
    }
};

BusTransport& bus_mqtt_transport() {
    static MqttTransport t;
    return t;
}
