/*
 * bus_publish_tsan_selftest.cpp -- publish() from several tasks, and from the client's own task (env native_bus_build_tsan).
 *
 * The stand-in client keeps what esp-mqtt keeps that matters here: a lock of its own that its task holds while it runs a
 * handler, and a publish that takes that lock.  Three things are checked, under the thread sanitizer:
 *   1. four tasks publish at once through one BusPublishCore: every message that reaches the client is whole and one
 *      task's own, the sequence numbers are consecutive in the order the client got the messages, and the counts add up;
 *   2. the client's task calls publish() from inside its handler while the other tasks publish: each such call is
 *      refused and counted, nothing waits, and the others' messages still all arrive;
 *   3. publish() before start (no lock) and with the client not connected, from several tasks at once;
 *   4. broken messages from several tasks at once, before start, after start with the client not connected and connected: each
 *      is refused and counted, the total is exactly the number of calls (the counter is shared by tasks with and without
 *      the publish lock, and has a guard of its own), and a good message is told what the connection says.
 * A deadlock would hang, so a watchdog thread ends the run with a failure after 30 seconds.
 *
 *   pio run -e native_bus_build_tsan && .pio/build/native_bus_build_tsan/program      Exit 0 = every check passed.
 */
#include "bus_publish_core.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <mutex>
#include <string>
#include <thread>
#include <vector>
#include <cstdint>

static std::atomic<int> g_fail{0}, g_checks{0};
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static thread_local bool tl_client_task = false;

struct TsanPort {
    std::mutex pub;                       /* the publish lock */
    std::mutex cnt;                       /* the refusal counter's guard: it exists before start, the publish lock does not */
    std::recursive_mutex api;             /* the client's own lock */
    std::atomic<bool> up{true};
    std::atomic<bool> lock_exists{true};
    std::atomic<int64_t> clock{1000000};
    unsigned long seq = 0;                /* written only with the publish lock held */
    std::vector<std::string> got;         /* written only with the client's lock held */

    void count_lock() { cnt.lock(); }
    void count_unlock() { cnt.unlock(); }
    void login(size_t* user, size_t* pass) { *user = 0; *pass = 0; }
    bool lock() { if (!lock_exists) return false; pub.lock(); return true; }
    void unlock() { pub.unlock(); }
    bool on_client_task() { return tl_client_task; }
    bool connected() { return up; }
    const char* client_id() { return "iwbox"; }
    unsigned long seq_next() { return seq + 1; }
    void seq_commit() { seq++; }
    int client_send(const char*, const char* payload, int, int) {
        std::lock_guard<std::recursive_mutex> g(api);
        got.push_back(payload);
        std::this_thread::yield();
        return 1;
    }
    int64_t now_us() { return clock.fetch_add(1000); }
};

typedef BusPublishCore<TsanPort, 256, 0> Core;

static BusPublish message(int task, int i, std::string& val) {
    val = "{\"t\":" + std::to_string(task) + ",\"i\":" + std::to_string(i) + "}";
    BusPublish m;
    static thread_local std::string ns;
    ns = "t/" + std::to_string(task);
    m.ns = ns.c_str();
    m.val_json = val.c_str();
    return m;
}

static void publishers(Core& core, int tasks, int each, std::atomic<int>& refused_here) {
    std::vector<std::thread> ts;
    for (int t = 0; t < tasks; t++) {
        ts.emplace_back([&, t] {
            for (int i = 0; i < each; i++) {
                std::string val;
                const BusPublish m = message(t, i, val);
                const BusPublishResult r = core.publish(m);
                if (r.send != BusSend::Handed) ++refused_here;
            }
        });
    }
    for (auto& th : ts) th.join();
}

/* every message in `got` is a whole message of one task: its ns and its val agree, and the seq counts up by one */
static void check_whole(const TsanPort& port, int tasks, int each) {
    unsigned long want_seq = 1;
    std::vector<int> next(tasks, 0);
    for (const std::string& s : port.got) {
        const size_t a = s.find("{\"ns\":\"t/");
        CHECK(a == 0);
        if (a != 0) continue;
        const int t = atoi(s.c_str() + 9);
        CHECK(t >= 0 && t < tasks);
        if (t < 0 || t >= tasks) continue;
        const std::string head = "{\"ns\":\"t/" + std::to_string(t) + "\",\"type\":\"state\",\"src\":\"iwbox\",\"scope\":\"global\",\"seq\":" + std::to_string(want_seq) + ",\"val\":{\"t\":" + std::to_string(t) + ",\"i\":" + std::to_string(next[t]) + "}}";
        CHECK(s == head);                                                            /* one task's own, in its own order, with the next seq */
        next[t]++;
        want_seq++;
    }
    for (int t = 0; t < tasks; t++) CHECK(next[t] == each);
}

int main() {
    std::thread([] { std::this_thread::sleep_for(std::chrono::seconds(30)); printf("FAIL: no end after 30 s, a deadlock\n"); fflush(stdout); std::_Exit(3); }).detach();
    const int kTasks = 4, kEach = 2500;

    /* 1. four tasks at once */
    {
        TsanPort port; BusTextRefusals refused; Core core(port, "composeio", refused);
        std::atomic<int> not_handed{0};
        publishers(core, kTasks, kEach, not_handed);
        CHECK(not_handed == 0 && core.handed() == (uint32_t)(kTasks * kEach));
        CHECK(port.got.size() == (size_t)(kTasks * kEach) && port.seq == (unsigned long)(kTasks * kEach));
        check_whole(port, kTasks, kEach);
    }

    /* 2. the client's task publishes from inside its handler while the others publish */
    {
        TsanPort port; BusTextRefusals refused; Core core(port, "composeio", refused);
        std::atomic<bool> stop{false};
        std::atomic<int> calls{0}, wrong{0}, said{0};
        std::thread client([&] {
            tl_client_task = true;
            while (!stop) {
                std::lock_guard<std::recursive_mutex> g(port.api);          /* the client holds its lock while its handler runs */
                std::string val;
                const BusPublish m = message(9, calls, val);
                const BusPublishResult r = core.publish(m);
                if (r.send != BusSend::Refused || r.code != kBusPublishFromClientTask) ++wrong;
                if (r.say) ++said;
                ++calls;
            }
        });
        std::atomic<int> not_handed{0};
        publishers(core, kTasks, kEach, not_handed);
        stop = true;
        client.join();
        CHECK(calls > 0 && wrong == 0);
        CHECK(core.refused_on_client_task() == (uint32_t)calls);               /* each one counted, by the task that made it */
        CHECK(said >= 1 && said <= (calls + kTasks * kEach) / 10000 + 2);       /* a line now and then, not one for each: the clock runs 1000 us a call, a line is due every 10 s */
        CHECK(not_handed == 0 && core.handed() == (uint32_t)(kTasks * kEach));
        check_whole(port, kTasks, kEach);
    }

    /* 3. before start, and not connected */
    {
        TsanPort port; BusTextRefusals refused; Core core(port, "composeio", refused);
        port.lock_exists = false;
        std::atomic<int> not_handed{0};
        publishers(core, kTasks, 500, not_handed);
        CHECK(not_handed == kTasks * 500 && core.handed() == 0 && port.got.empty());
        port.lock_exists = true; port.up = false;
        std::atomic<int> not_handed2{0};
        publishers(core, kTasks, 500, not_handed2);
        CHECK(not_handed2 == kTasks * 500 && core.not_connected() == (uint32_t)(2 * kTasks * 500) && port.got.empty() && port.seq == 0);   /* before start counts too */
        port.up = true;
        std::atomic<int> not_handed3{0};
        publishers(core, kTasks, 500, not_handed3);
        CHECK(not_handed3 == 0 && port.got.size() == (size_t)(kTasks * 500));
    }

    /* 4. broken messages from several tasks at once: refused and counted, started or not, connected or not */
    for (int started = 0; started < 2; started++) {
        for (int connected = 0; connected < 2; connected++) {
            TsanPort port; BusTextRefusals refused; Core core(port, "composeio", refused);
            port.lock_exists = started != 0; port.up = connected != 0;
            const int each = 1500;
            std::atomic<int> answered_refused{0}, wrong_code{0}, said{0};
            std::vector<std::thread> ts;
            for (int t = 0; t < kTasks; t++) {
                ts.emplace_back([&, t] {
                    for (int i = 0; i < each; i++) {
                        BusPublish m;
                        m.ns = (i % 2) ? "t/#" : "t/x";
                        m.val_json = (i % 2) ? "1" : "{\"a\":1,}";                   /* a wildcard in the name, a broken value */
                        const BusPublishResult r = core.publish(m);
                        if (r.send == BusSend::Refused) ++answered_refused;
                        if (r.code != ((i % 2) ? kBusTopicWildcard : kBusPublishBadValue)) ++wrong_code;
                        if (r.say) ++said;
                        (void)t;
                    }
                });
            }
            for (auto& th : ts) th.join();
            CHECK(answered_refused == kTasks * each && wrong_code == 0);
            CHECK(refused.total == (uint32_t)(kTasks * each));                           /* none lost, none counted twice */
            CHECK(said >= 1 && said <= 1 + (kTasks * each) / 10000);                     /* the clock runs 1000 us a call: a line each 10 s */
            CHECK(core.not_connected() == 0 && core.handed() == 0 && port.got.empty() && port.seq == 0);
        }
    }

    /* 5. no room for a message in this build: every call is a counted refusal, from every task */
    {
        TsanPort port; BusTextRefusals refused;
        BusPublishCore<TsanPort, 0, 256> core(port, "composeio", refused);
        const int each = 1500;
        std::atomic<int> answered{0}, wrong{0};
        std::vector<std::thread> ts;
        for (int t = 0; t < kTasks; t++) {
            ts.emplace_back([&] {
                for (int i = 0; i < each; i++) {
                    BusPublish m;
                    m.ns = "t/x";
                    const BusPublishResult r = core.publish(m);
                    if (r.send == BusSend::Refused) ++answered;
                    if (r.code != kBusPublishNoRoom) ++wrong;
                }
            });
        }
        for (auto& th : ts) th.join();
        CHECK(answered == kTasks * each && wrong == 0 && refused.total == (uint32_t)(kTasks * each));
    }
    printf("%d checks, %d failed\n", (int)g_checks, (int)g_fail);
    return g_fail ? 1 : 0;
}
