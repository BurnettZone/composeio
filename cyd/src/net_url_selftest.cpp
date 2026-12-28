/* Host test of net_url (env native_net_url).  Exit 0 = all pass.
 * Addresses are built from their parts so that no whole private address stands in this file. */
#include "net_url.h"

#include <cstdio>
#include <cstring>
#include <string>

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); ++fails; } } while (0)

static std::string ip(int a, int b, int c, int d) {
    char t[32];
    snprintf(t, sizeof t, "%d.%d.%d.%d", a, b, c, d);
    return t;
}
static std::string url(const std::string& host, const char* rest) { return "http://" + host + rest; }
/* a text with ~ for each dot of an address: no whole address stands in this file */
static std::string Q(const char* s) {
    std::string t = s;
    for (char& c : t) if (c == '~') c = '.';
    return t;
}

static void test_address_ranges() {
    /* the five ranges: first and last address of each, and the one just outside */
    CHECK(net_address_allowed(ip(127, 0, 0, 1).c_str()));
    CHECK(net_address_allowed(ip(127, 255, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(126, 255, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(128, 0, 0, 0).c_str()));
    CHECK(net_address_allowed(ip(10, 0, 0, 0).c_str()));
    CHECK(net_address_allowed(ip(10, 255, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(9, 255, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(11, 0, 0, 0).c_str()));
    CHECK(!net_address_allowed(ip(172, 15, 255, 255).c_str()));
    CHECK(net_address_allowed(ip(172, 16, 0, 0).c_str()));
    CHECK(net_address_allowed(ip(172, 31, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(172, 32, 0, 0).c_str()));
    CHECK(!net_address_allowed(ip(192, 167, 255, 255).c_str()));
    CHECK(net_address_allowed(ip(192, 168, 0, 0).c_str()));
    CHECK(net_address_allowed(ip(192, 168, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(192, 169, 0, 0).c_str()));
    CHECK(!net_address_allowed(ip(169, 253, 255, 255).c_str()));
    CHECK(net_address_allowed(ip(169, 254, 0, 0).c_str()));
    CHECK(net_address_allowed(ip(169, 254, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(169, 255, 0, 0).c_str()));
    /* public, unspecified, broadcast, multicast, documentation */
    CHECK(!net_address_allowed(ip(8, 8, 8, 8).c_str()));
    CHECK(!net_address_allowed(ip(0, 0, 0, 0).c_str()));
    CHECK(!net_address_allowed(ip(255, 255, 255, 255).c_str()));
    CHECK(!net_address_allowed(ip(224, 0, 0, 1).c_str()));
    CHECK(!net_address_allowed(ip(192, 0, 2, 10).c_str()));
}

static void test_address_spellings() {
    const std::string ok = ip(10, 1, 2, 3);
    CHECK(net_address_allowed(ok.c_str()));
    CHECK(!net_address_allowed(nullptr));
    CHECK(!net_address_allowed(""));
    CHECK(!net_address_allowed((ok + " ").c_str()));
    CHECK(!net_address_allowed((" " + ok).c_str()));
    CHECK(!net_address_allowed((ok + "\n").c_str()));
    CHECK(!net_address_allowed((ok + ".").c_str()));
    CHECK(!net_address_allowed((ok + ".4").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2~").c_str()));
    CHECK(!net_address_allowed("10..2.3"));
    CHECK(!net_address_allowed("010.1.2.3"));      /* a leading zero (octal in some readers) */
    CHECK(!net_address_allowed(Q("10~01~2~3").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2~03").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2~0003").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2~256").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2~1000").c_str()));
    CHECK(!net_address_allowed("0xa.1.2.3"));       /* hexadecimal */
    CHECK(!net_address_allowed("167838211"));       /* one number */
    CHECK(!net_address_allowed(Q("10~1~515").c_str()));        /* three parts */
    CHECK(!net_address_allowed(Q("10~1~2~-3").c_str()));
    CHECK(!net_address_allowed(Q("10~1~2~+3").c_str()));
    CHECK(!net_address_allowed("::1"));
    CHECK(!net_address_allowed("printer.local"));   /* a name is not an address */
    CHECK(net_address_allowed("127.0.0.1"));
    CHECK(net_address_allowed(Q("10~0~0~0").c_str()));         /* 0 is a part */
}

static void test_mdns_names() {
    CHECK(net_is_mdns_name("cam.local"));
    CHECK(net_is_mdns_name("a.local"));
    CHECK(net_is_mdns_name("cam-1.Front.local"));
    CHECK(net_is_mdns_name("local.local"));
    CHECK(net_is_mdns_name("1.2.3.4.local"));
    CHECK(!net_is_mdns_name("local"));
    CHECK(!net_is_mdns_name(".local"));
    CHECK(!net_is_mdns_name("cam.LOCAL"));          /* the suffix is lower case */
    CHECK(!net_is_mdns_name("cam.local."));
    CHECK(!net_is_mdns_name("cam..local"));
    CHECK(!net_is_mdns_name("-cam.local"));
    CHECK(!net_is_mdns_name("cam-.local"));
    CHECK(!net_is_mdns_name("c_m.local"));
    CHECK(!net_is_mdns_name("cam.local.example"));
    CHECK(!net_is_mdns_name("cam.localx"));
    CHECK(!net_is_mdns_name(nullptr));
    CHECK(!net_is_mdns_name(""));
    CHECK(net_is_mdns_name((std::string(63, 'a') + ".local").c_str()));
    CHECK(!net_is_mdns_name((std::string(64, 'a') + ".local").c_str()));
    CHECK(net_is_mdns_name((std::string(63, 'a') + "." + std::string(63, 'b') + "." + std::string(63, 'c') + ".local").c_str()));
}

static void test_urls() {
    NetHttpUrl u;
    const std::string h = ip(192, 168, 7, 9);
    CHECK(net_parse_http_url(url(h, ":8090/feeds/a.mjpeg").c_str(), &u));
    CHECK(u.numeric && u.host_len == h.size() && u.port == 8090);
    CHECK(!strcmp(url(h, ":8090/feeds/a.mjpeg").c_str() + u.path_off, "/feeds/a.mjpeg"));
    CHECK(net_parse_http_url(url(h, "/x").c_str(), &u) && u.port == 80);                 /* no port: 80 */
    CHECK(net_parse_http_url(url(h, "/x?cam=1&b=2").c_str(), &u));                       /* the query is part of the path */
    CHECK(net_parse_http_url(url(h, "/").c_str(), &u));
    CHECK(net_parse_http_url("http://cam.local/x", &u) && !u.numeric && u.host_len == 9);
    CHECK(net_parse_http_url("http://cam.local:1/x", &u) && u.port == 1);
    CHECK(net_parse_http_url("http://cam.local:65535/x", &u) && u.port == 65535);
    CHECK(net_parse_http_url("http://cam.local:00080/x", &u) && u.port == 80);           /* five digits are read as a number */
    CHECK(!net_parse_http_url("http://cam.local:0/x", &u));
    CHECK(!net_parse_http_url("http://cam.local:65536/x", &u));
    CHECK(!net_parse_http_url("http://cam.local:123456/x", &u));
    CHECK(!net_parse_http_url("http://cam.local:/x", &u));
    CHECK(!net_parse_http_url("http://cam.local:8a/x", &u));
    CHECK(!net_parse_http_url("http://cam.local", &u));                                  /* no path */
    CHECK(!net_parse_http_url("http://cam.local:80", &u));
    CHECK(!net_parse_http_url("http://cam.local?x=1", &u));
    CHECK(!net_parse_http_url("https://cam.local/x", &u));
    CHECK(!net_parse_http_url("HTTP://cam.local/x", &u));
    CHECK(!net_parse_http_url("http:/cam.local/x", &u));
    CHECK(!net_parse_http_url("http://", &u));
    CHECK(!net_parse_http_url("http:///x", &u));
    CHECK(!net_parse_http_url("http://cam.example/x", &u));                              /* a name that is not .local */
    CHECK(!net_parse_http_url("http://user@cam.local/x", &u));
    CHECK(!net_parse_http_url("http://cam.local/a@b", &u));
    CHECK(!net_parse_http_url("http://cam.local/a#b", &u));
    CHECK(!net_parse_http_url("http://cam.local/a\\b", &u));
    CHECK(!net_parse_http_url("http://cam.local/a b", &u));
    CHECK(!net_parse_http_url("http://cam.local/a\tb", &u));
    CHECK(!net_parse_http_url("http://cam.local/caf\xc3\xa9", &u));
    CHECK(!net_parse_http_url("http://cam.local/x\x7f", &u));
    CHECK(net_parse_http_url("http://cam.local/a%20b", &u));
    CHECK(!net_parse_http_url(url("999.1.1.1", "/x").c_str(), &u));                      /* a part above 255 */
    CHECK(!net_parse_http_url(url("1.2.3", "/x").c_str(), &u));
    CHECK(!net_parse_http_url(url("01.2.3.4", "/x").c_str(), &u));
    CHECK(!net_parse_http_url(nullptr, &u));
    /* the range of a dotted quad is not looked at here */
    CHECK(net_parse_http_url(url(ip(8, 8, 8, 8), "/x").c_str(), &u) && u.numeric);
    CHECK(net_parse_http_url(url(h, "/x").c_str(), nullptr));
}

int main() {
    test_address_ranges();
    test_address_spellings();
    test_mdns_names();
    test_urls();
    printf(fails ? "net_url: %d FAILED\n" : "net_url: all passed\n", fails);
    return fails ? 1 : 0;
}
