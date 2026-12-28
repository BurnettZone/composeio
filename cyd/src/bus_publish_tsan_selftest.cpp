/*
 * bus_publish_tsan_selftest.cpp -- publish() from several tasks, and from the client's own task (env native_bus_build_tsan).
 *
 * The stand-in client keeps what esp-mqtt keeps that matters here: a lock of its own that its task holds while it runs a
 * handler, and a publish that takes that lock.  Three things are checked, under the thread sanitizer:
 *   1. four tasks publish at once through one BusPublishCore: every message that reaches the client is whole and one
 *      task's own, the sequence numbers are consecutive in the order the client got the messages, and the counts add up;
 *   2. the client's task calls publish() from inside its handler while the other tasks publish: each such call is
 *      refused and counted, nothing waits, and the others' messages still all arrive;
 *   3. publish() before start (no lock) and with the client not connected, from several tasks at once.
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

static std::atomic<int> g_fail{0}, g_checks{0};
#define CHECK(c) do { ++g_checks; if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++g_fail; } } while (0)

static thread_local bool tl_client_task = false;

struct TsanPort {
    std::mutex pub;                       /* the publish lock */
    std::recursive_mutex api;             /* the client's own lock */
    std::atomic<bool> up{true};
    std::atomic<bool> lock_exists{true};
    std::atomic<int64_t> clock{1000000};
    unsigned long seq = 0;                /* written only with the publish lock held */
    std::vector<std::string> got;         /* written only with the client's lock held */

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
        const std::string head = "{\"ns\":\"t/" + std::to_string(t) + "\",\"type\":\"state\",\"val\":{\"t\":" + std::to_string(t) + ",\"i\":" + std::to_string(next[t]) + "},";
        CHECK(s.compare(0, head.size(), head) == 0);                                  /* one task's own, in its own order */
        const std::string tail = ",\"src\":\"iwbox\",\"scope\":\"global\",\"seq\":" + std::to_string(want_seq) + "}";
        CHECK(s.size() >= tail.size() && s.compare(s.size() - tail.size(), tail.size(), tail) == 0);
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
        CHECK(not_handed2 == kTasks * 500 && core.not_connected() == (uint32_t)(kTasks * 500) && port.got.empty() && port.seq == 0);
        port.up = true;
        std::atomic<int> not_handed3{0};
        publishers(core, kTasks, 500, not_handed3);
        CHECK(not_handed3 == 0 && port.got.size() == (size_t)(kTasks * 500));
    }
    printf("%d checks, %d failed\n", (int)g_checks, (int)g_fail);
    return g_fail ? 1 : 0;
}
