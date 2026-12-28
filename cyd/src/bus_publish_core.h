/*
 * bus_publish_core.h -- publish() and set_will() of the MQTT transport, written against a Port so that a host test can
 * run the same code with a stand-in client, threads and a stand-in broker (env native_bus_build, and the same test under
 * the thread sanitizer, env native_bus_build_tsan).  bus_mqtt.cpp supplies the Port of the chip.
 *
 * Port (what the transport gives this code):
 *   bool lock(); void unlock();         the publish lock; lock() is false when there is none yet (before start)
 *   void count_lock(); void count_unlock();   a short guard of the refusal counter alone, which exists before start and is
 *                                       never held across a call of the client (a spin guard or a critical section)
 *   void login(size_t* user, size_t* pass);   the lengths of the user name and the password the client will connect with
 *                                       (0 for none): they take room in the CONNECT message beside the will
 *   bool on_client_task();              true on the task that runs the MQTT client's event handler
 *   bool connected();                   the broker connection is up
 *   const char* client_id();            this board's id, the `src` of a message
 *   unsigned long seq_next();           the number the next message takes; seq_commit() takes it
 *   void seq_commit();
 *   int client_send(topic, payload, qos, retain);   the client's publish: a message id, or a negative number
 *   int64_t now_us();
 *
 * THREADS.  publish() is called from several tasks at once in native_bus_build_tsan, and from the client's own task there.  It holds the publish lock while it builds
 * the message in the one buffer and hands it to the client, and the client's publish takes the client's own lock, which
 * the client's task holds while it runs a handler.  A publish made from that handler would wait for the publish lock
 * that another task holds while it waits for the client's lock: so publish() asks on_client_task() before it takes the
 * lock, and a call from the client's task is refused and counted (the count is written by that task alone).  The client's
 * publish may wait as long as the client waits on the network (its own documentation says up to 10 s), with the publish
 * lock held.  set_will() is for the task that calls start(), before it: it takes no lock.
 *
 * A MESSAGE THAT BREAKS A RULE IS REFUSED AND COUNTED WHETHER OR NOT THE CLIENT IS STARTED OR CONNECTED.  The message is checked
 * first (its rules, its text, its topic, its size) and the connection afterwards.  With the publish lock (after start) the check
 * is a build into the one buffer; before start there is no lock and no shared buffer to write, so the message is measured with
 * no buffer at all, from the id and the sequence number as they stand (nothing writes either before start).  The refusal counter
 * is shared by every task that publishes, with or without the publish lock, so it is changed under count_lock() alone.
 *
 * LIMIT, BEFORE start().  The message carries the board's id as its `src`, and before start() the port still has the board's
 * default id ("cyd-display" on the chip), not the id start() will set.  When set_will() was called, its client id is the one
 * start() accepts, and publish() measures with it.  When no will was set the id is not known yet: the default is used, so a
 * message within a few bytes of the room (the difference of the two ids' lengths) can be found to fit before start and be
 * refused after it, or the other way round.
 *
 * REFUSALS FROM THE CLIENT'S OWN TASK are counted apart (refused_on_client_task()), by that task alone, and are not in the
 * shared refusal counter.  The string and number publishers of bus_mqtt.cpp (publish_state, publish_number) are not part of
 * this core: they change the shared counter without count_lock(), as the one task that publishes with them.
 *
 * The counters below are written under the publish lock, under count_lock(), or by the client's task alone, and read from any
 * task.  Pure C++ (no ESP-IDF).
 */
#ifndef BUS_PUBLISH_CORE_H
#define BUS_PUBLISH_CORE_H

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>

#include "bus_mqtt_build.h"
#include "bus_text_refusal.h"

struct BusPublishResult {
    BusSend send = BusSend::Refused;
    int code = 0;              /* the refusal code (kBusPublish..., kBusJson..., or the size of a part in `needed`) when send is Refused */
    int needed = 0;            /* a part that did not fit: the size it needed, or a negative code */
    size_t room = 0;           /* and the room it had */
    bool say = false;          /* the line for this refusal is due now (the first, then one in 10 s) */
    uint32_t total = 0;        /* refusals counted so far */
};

struct BusWillView {
    const char* topic = nullptr;
    const char* msg = nullptr;
    int msg_len = 0;
    int qos = 1;
    int retain = 1;
};

template <class Port, size_t kPayload, size_t kWill, size_t kClientBuf = kBusMqttBuffer>
class BusPublishCore {
public:
    BusPublishCore(Port& port, const char* prefix, BusTextRefusals& refused) : port_(port), prefix_(prefix), refused_(refused) {}

    BusPublishResult publish(const BusPublish& m) {
        BusPublishResult r;
        if constexpr (kPayload == 0) {
            refuse_code(kBusPublishNoRoom, 0, 0, r);       /* no room for a message in this build: a refusal like another, counted and said */
            return r;
        } else {
            if (port_.on_client_task()) return refuse_on_client_task();
            if (!port_.lock()) { publish_unstarted(m, r); return r; }     /* before start: no lock, no client */
            publish_locked(m, r);
            port_.unlock();
            return r;
        }
    }

    /* The will: a retained state, built now with `client_id` as its source.  False when it is refused (why->code says
     * why), and then the will set before stands as it was: the message, its topic and the client id are all found
     * good and to fit before the first byte of the kept will is written.  A will that does not fit the client's CONNECT
     * message (kClientBuf, with the id, the topic and the login: bus_mqtt_connect_size) is refused too, because the client
     * could never connect with it.  A refusal is counted (and its line is the caller's, when why->say). */
    bool set_will(const char* client_id, const BusPublish& m, BusPublishResult* why = nullptr) {
        BusPublishResult r;
        bool ok = false;
        if constexpr (kWill == 0) {
            refuse_code(kBusPublishNoRoom, 0, 0, r);
        } else if (started_) {
            r.code = kBusPublishWillStarted;
        } else if (m.type != BusMessageType::State || !m.retain) {
            r.code = kBusPublishWillShape;
        } else {
            ok = set_will_whole(client_id ? client_id : "", m, r);
        }
        if (why) *why = r;
        return ok;
    }

    /* May the client start with this id?  False when a will was set for another client id (start() then refuses). */
    bool may_start(const char* client_id) const { return !will_set_ || strcmp(will_id_, client_id ? client_id : "") == 0; }

    /* The core counts as started only once the client has really started: `bring_up` makes the client and starts it and says
     * whether it did.  A start that is refused (another id) or fails leaves the core as it was: a will may still be set, and
     * a second start tries again.  A start that succeeded is final: set_will is refused from then on, and a second start
     * answers true and does not bring the client up again (the client is there, as bus_mqtt.cpp's mqtt_init answers). */
    template <class F>
    bool start_client(const char* client_id, F&& bring_up) {
        if (started_) return true;
        if (!may_start(client_id)) return false;
        if (!bring_up()) return false;
        started_ = true;
        return true;
    }
    bool started() const { return started_; }

    BusWillView will() const {
        BusWillView v;
        if (!will_set_) return v;
        v.topic = will_topic_; v.msg = will_msg_; v.msg_len = will_len_;
        return v;
    }

    /* written by the client's task, once for each connect */
    void note_connected() { connects_.store(connects_.load(std::memory_order_relaxed) + 1, std::memory_order_release); }
    uint32_t connect_count() const { return connects_.load(std::memory_order_acquire); }

    uint32_t handed() const { return handed_.load(std::memory_order_acquire); }
    uint32_t not_connected() const { return not_connected_.load(std::memory_order_acquire); }
    uint32_t declined() const { return declined_.load(std::memory_order_acquire); }
    uint32_t refused_on_client_task() const { return task_refused_.load(std::memory_order_acquire); }

private:
    BusPublishResult refuse_on_client_task() {
        BusPublishResult r;
        r.code = kBusPublishFromClientTask;
        const uint32_t n = task_refused_.load(std::memory_order_relaxed) + 1;
        task_refused_.store(n, std::memory_order_release);
        r.total = n;
        const int64_t now = port_.now_us();
        if (!task_logged_ || now - task_last_log_us_ >= kBusRefusalLogIntervalUs) {
            task_logged_ = true;
            task_last_log_us_ = now;
            r.say = true;
        }
        return r;
    }

    /* The will into its own buffers, once the message, the topic, the client id and the CONNECT message are all known to be good
     * and to fit.  A refusal is counted once, by the first part that fails (the message, the topic, the client id, the connect). */
    bool set_will_whole(const char* client_id, const BusPublish& m, BusPublishResult& r) {
        const int np = bus_mqtt_publish_text(nullptr, 0, m, client_id, 0);          /* the length it needs; nothing is written */
        const int nt = np < 0 ? 0 : bus_mqtt_topic(nullptr, 0, prefix_, m.ns);
        if (!send_ok(np, kWill, nt, r)) return false;
        const size_t id_len = strlen(client_id);
        if (id_len >= sizeof will_id_) {
            refuse_code(kBusPublishNoRoom, (int)id_len + 1, sizeof will_id_ - 1, r);
            return false;
        }
        size_t user = 0, pass = 0;
        port_.login(&user, &pass);
        const size_t need = bus_mqtt_connect_size(id_len, (size_t)nt, (size_t)np, user, pass);
        if (need > kClientBuf) {
            refuse_code(kBusPublishWillTooBig, (int)need, kClientBuf, r);
            return false;
        }
        bus_mqtt_publish_text(will_msg_, kWill, m, client_id, 0);
        bus_mqtt_topic(will_topic_, kBusTopicCap, prefix_, m.ns);
        will_len_ = (int)strlen(will_msg_);
        memcpy(will_id_, client_id, id_len + 1);
        will_set_ = true;
        return true;
    }

    /* count one refusal, under the counter's own guard: its line is due now (*say) and the total after it */
    uint32_t note_refusal(bool* say) {
        const int64_t now = port_.now_us();
        port_.count_lock();
        *say = refused_.note(now);
        const uint32_t total = refused_.total;
        port_.count_unlock();
        return total;
    }

    /* True when a message of np bytes fits payload_cap and a topic of nt bytes fits its own room; else r is filled and
     * the refusal is counted once. */
    bool send_ok(int np, size_t payload_cap, int nt, BusPublishResult& r) {
        int needed = 0; size_t room = 0; bool say = false;
        const int64_t now = port_.now_us();
        port_.count_lock();
        const bool ok = bus_mqtt_send_ok(refused_, now, np, payload_cap, nt, kBusTopicCap, &needed, &room, &say);
        const uint32_t total = refused_.total;
        port_.count_unlock();
        if (ok) return true;
        r.send = BusSend::Refused;
        r.needed = needed; r.room = room; r.say = say; r.total = total;
        r.code = needed < 0 ? needed : kBusPublishNoRoom;
        return false;
    }

    /* a refusal with its own code (and the size it needed and the room it had, when it has them), counted once */
    void refuse_code(int code, int needed, size_t room, BusPublishResult& r) {
        bool say = false;
        r.total = note_refusal(&say);
        r.send = BusSend::Refused;
        r.code = code; r.needed = needed; r.room = room; r.say = say;
    }

    /* the message and its topic into the buffers given; false (with r filled) when either is refused */
    bool build(char* payload, size_t payload_cap, char* topic, const BusPublish& m, const char* src, unsigned long seq,
               BusPublishResult& r) {
        const int np = bus_mqtt_publish_text(payload, payload_cap, m, src, seq);
        const int nt = np < 0 ? 0 : bus_mqtt_topic(topic, kBusTopicCap, prefix_, m.ns);
        return send_ok(np, payload_cap, nt, r);
    }

    /* Before start: there is no lock and no buffer to share, so the message is measured and not built; a message that breaks
     * a rule is refused and counted as it is after start, and a good one is told NotConnected.  The id in the message is the
     * id of the will when one was set (start() accepts no other), else the port's id, which before start is still the
     * board's default: the size is then measured with that id, and a message within (real id length - default id length)
     * bytes of the room can be answered differently after start. */
    void publish_unstarted(const BusPublish& m, BusPublishResult& r) {
        const int np = bus_mqtt_publish_text(nullptr, 0, m, will_set_ ? will_id_ : port_.client_id(), port_.seq_next());
        const int nt = np < 0 ? 0 : bus_mqtt_topic(nullptr, 0, prefix_, m.ns);
        if (!send_ok(np, kPayload, nt, r)) return;
        r.send = BusSend::NotConnected;
        not_connected_.fetch_add(1, std::memory_order_acq_rel);
    }

    void publish_locked(const BusPublish& m, BusPublishResult& r) {
        if (!build(payload_, kPayload, topic_, m, port_.client_id(), port_.seq_next(), r)) return;
        if (!port_.connected()) {
            r.send = BusSend::NotConnected;
            not_connected_.fetch_add(1, std::memory_order_acq_rel);
            return;
        }
        const int id = port_.client_send(topic_, payload_, bus_publish_qos(m), m.retain ? 1 : 0);
        if (id < 0) {
            r.send = BusSend::ClientDeclined;
            declined_.store(declined_.load(std::memory_order_relaxed) + 1, std::memory_order_release);
            return;
        }
        port_.seq_commit();
        r.send = BusSend::Handed;
        handed_.store(handed_.load(std::memory_order_relaxed) + 1, std::memory_order_release);
    }

    Port& port_;
    const char* prefix_;
    BusTextRefusals& refused_;
    char payload_[kPayload ? kPayload : 1];
    char topic_[kBusTopicCap];
    char will_msg_[kWill ? kWill : 1];
    char will_topic_[kBusTopicCap];
    char will_id_[32] = "";
    int will_len_ = 0;
    bool will_set_ = false;
    bool started_ = false;
    std::atomic<uint32_t> handed_{0}, not_connected_{0}, declined_{0}, task_refused_{0}, connects_{0};
    int64_t task_last_log_us_ = 0;
    bool task_logged_ = false;
};

#endif /* BUS_PUBLISH_CORE_H */
