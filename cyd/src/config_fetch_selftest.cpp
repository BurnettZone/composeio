/* Host test (env native_config_fetch): the REAL config_fetch() and http_fetch() of config_fetch.cpp against a scripted fake HTTP
 * store.  Only esp_http_client is faked (test/fetch_stubs); what is checked is which files are asked for and what the status
 * says afterwards.  The rule: a board's own file leads to the default file only when the store answers 404 for it. */
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <set>
#include <string>
#include <cstdint>
/* The real bus_binding.h pulls in the board; this test needs one function of it. */
#define BUS_BINDING_H
const char* bus_binding_active_store(void) { return "http://192.0.2.1:8420"; }
#include "config_fetch.h"
#include "esp_http_client.h"

struct Ans { int status; std::string body; bool open_fails; bool chunked; bool read_error; };
static std::map<std::string, Ans> store;
static std::map<std::string, int> getcount;
static std::set<std::string> init_fails;    /* urls for which the client cannot even be created */
struct fake_client { std::string url; Ans a; size_t pos; };
esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t* c) {
    ++getcount[c->url];
    if (init_fails.count(c->url)) return nullptr;
    auto* f = new fake_client; f->url = c->url; f->pos = 0;
    auto it = store.find(f->url); f->a = it == store.end() ? Ans{0, "", true, false, false} : it->second; return f; }
esp_err_t esp_http_client_open(esp_http_client_handle_t f, int) { return f->a.open_fails ? ESP_FAIL : ESP_OK; }
int64_t esp_http_client_fetch_headers(esp_http_client_handle_t f) { return f->a.chunked ? -1 : (int64_t)f->a.body.size(); }
int esp_http_client_get_status_code(esp_http_client_handle_t f) { return f->a.status; }
esp_err_t esp_http_client_get_header(esp_http_client_handle_t, const char*, char**) { return ESP_FAIL; }
int esp_http_client_read(esp_http_client_handle_t f, char* b, int n) {
    if (f->a.read_error) return -1;
    size_t k = f->a.body.size() - f->pos; if ((size_t)n < k) k = n; if (k > 3) k = 3;   /* small reads, as a slow link gives */
    memcpy(b, f->a.body.data() + f->pos, k); f->pos += k; return (int)k; }
esp_err_t esp_http_client_close(esp_http_client_handle_t) { return ESP_OK; }
esp_err_t esp_http_client_cleanup(esp_http_client_handle_t f) { delete f; return ESP_OK; }
#include "config_fetch.cpp"

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)
#ifdef QUALIA_DISPLAY
static const std::string DEF = "http://192.0.2.1:8420/api/v1/assets/displays/default-qualia.compose.yaml";
#else
static const std::string DEF = "http://192.0.2.1:8420/api/v1/assets/displays/default.compose.yaml";
#endif
static std::string OWN;
static const Ans SCENE_OWN{200, "type: app\nname: own\n", false, false, false}, SCENE_DEF{200, "type: app\nname: default\n", false, false, false};
static const Ans EMPTY{200, "", false, false, false}, WHITE{200, " \n\t\r\n", false, false, false}, NF{404, "", false, false, false},
                 E500{500, "oops", false, false, false}, E403{403, "no", false, false, false}, E410{410, "gone", false, false, false},
                 E503{503, "", false, false, false}, NOANS{0, "", true, false, false},
                 S201{201, "type: app\nname: made\n", false, false, false}, S204{204, "", false, false, false}, S204B{204, "type: app\nname: odd\n", false, false, false},
                 S206{206, "type: app\nname: part\n", false, false, false},          /* a success that is not a 200: no scene */
                 BIG{200, std::string(40 * 1024, 'a'), false, false, false},          /* over the 32 KB limit */
                 BIGCH{200, std::string(40 * 1024, 'a'), false, true, false},         /* chunked, grows past the limit */
                 RDERR{200, "type: app\n", false, false, true};                       /* the body cannot be read */
struct Result { std::string text; int default_gets; int own_gets; int status; };
static Result run(const char* name, Ans own, Ans def) {
    store.clear(); getcount.clear(); store[OWN] = own; store[DEF] = def;
    printf("[%s]\n", name);
    size_t len = 12345; char* t = config_fetch(&len);
    Result r{t ? std::string(t, len) : std::string("<null>"), getcount[DEF], getcount[OWN], config_fetch_last_status()};
    if (t) CHECK(strlen(t) == len);
    if (!t) CHECK(len == 0);
    free(t);
    printf("  -> %s (own GETs %d, default GETs %d, last status %d)\n", t ? "text" : "nullptr", r.own_gets, r.default_gets, r.status);
    return r;
}
int main() {
    OWN = std::string("http://192.0.2.1:8420/api/v1/assets/displays/") + device_id() + ".compose.yaml";
    Result r;
    /* the own file is a scene: the default is not asked */
    r = run("own scene, default present", SCENE_OWN, SCENE_DEF);   CHECK(r.text == SCENE_OWN.body && r.default_gets == 0 && r.status == 200);
    Ans lead{200, "\n\n  type: app\n", false, false, false};
    r = run("own scene with leading white space", lead, SCENE_DEF); CHECK(r.text == lead.body && r.default_gets == 0);
    /* the own file is missing (404): the default is asked, as before */
    r = run("own 404, default scene", NF, SCENE_DEF);              CHECK(r.text == SCENE_DEF.body && r.default_gets == 1 && r.status == 200);
    /* the answers of the default file: only a scene runs */
    r = run("own 404, default 404", NF, NF);                       CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 404);
    r = run("own 404, default 500", NF, E500);                     CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 500);
    r = run("own 404, default 403", NF, E403);                     CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 403);
    r = run("own 404, default no answer", NF, NOANS);              CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 0);
    r = run("own 404, default empty", NF, EMPTY);                  CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 200);
    r = run("own 404, default white space", NF, WHITE);            CHECK(r.text == "<null>" && r.default_gets == 1);
    r = run("own 404, default over the limit", NF, BIG);           CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 200);
    /* any other failure of the own file: a failed fetch, the default is NOT asked, the status is the own file's */
    r = run("own 500, default scene", E500, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.own_gets == 1 && r.status == 500);
    r = run("own 503, default scene", E503, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 503);
    r = run("own 403, default scene", E403, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 403);
    r = run("own 410, default scene", E410, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 410);
    /* only a 200 with a body is a scene: another success status (even with a body) is a failed fetch, and not a missing file */
    r = run("own 201, default scene", S201, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.own_gets == 1 && r.status == 201);
    r = run("own 204, default scene", S204, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 204);
    r = run("own 204 with a body, default scene", S204B, SCENE_DEF); CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 204);
    r = run("own 206, default scene", S206, SCENE_DEF);            CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 206);
    r = run("own 404, default 204", NF, S204);                     CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 204);
    r = run("own 404, default 206", NF, S206);                     CHECK(r.text == "<null>" && r.default_gets == 1 && r.status == 206);
    r = run("own no answer, default scene", NOANS, SCENE_DEF);     CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 0);
    r = run("own 200 over the limit, default scene", BIG, SCENE_DEF);       CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 200);
    r = run("own 200 chunked over the limit, default scene", BIGCH, SCENE_DEF); CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 200);
    r = run("own 200 read error, default scene", RDERR, SCENE_DEF);         CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 200);
    /* an empty or white-space own file: failed, the default is not asked */
    r = run("own empty, default scene", EMPTY, SCENE_DEF);         CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 200);
    r = run("own white space, default scene", WHITE, SCENE_DEF);   CHECK(r.text == "<null>" && r.default_gets == 0 && r.status == 200);
    /* a status left over from an earlier request never counts: a 404 for one fetch, then a request that does not even start */
    store.clear(); store[OWN] = NF; store[DEF] = NF; getcount.clear();
    { size_t n; char* t = config_fetch(&n); CHECK(!t && config_fetch_last_status() == 404); }
    init_fails.insert(OWN); getcount.clear();
    { size_t n; char* t = config_fetch(&n);
      CHECK(!t && getcount[DEF] == 0 && config_fetch_last_status() == 0);       /* not a missing file: the default is not asked */
      printf("stale status: after a 404, a request that cannot start: default GETs %d, status %d\n", getcount[DEF], config_fetch_last_status()); }
    init_fails.clear();
    /* http_fetch alone: the status is the request's own, also for an unreadable 200 and after a 404 */
    store[OWN] = SCENE_OWN; size_t n = 0; char* t = http_fetch(OWN.c_str(), &n, 1024); CHECK(t && config_fetch_last_status() == 200); free(t);
    store[OWN] = NF; t = http_fetch(OWN.c_str(), &n, 1024); CHECK(!t && config_fetch_last_status() == 404);
    store[OWN] = NOANS; t = http_fetch(OWN.c_str(), &n, 1024); CHECK(!t && config_fetch_last_status() == 0);   /* a stale 404 must not stay */
    printf(fails ? "fetch: %d FAILED\n" : "fetch: all pass\n", fails);
    return fails ? 1 : 0;
}
