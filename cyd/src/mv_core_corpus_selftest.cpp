/* The description reader against Python (part of env native_mv_core).
 * test/mv_desc_corpus_generated.h holds descriptions and addresses with the answer composeio.media and the media_view
 * widget's address rules give (python/scripts/gen_mv_desc_corpus_header.py).  The firmware must say the same word and
 * choose the same variant for each; where it differs on purpose the case carries the reason. */
#include "mv_core.h"
#include "net_url.h"

#include "../test/mv_desc_corpus_generated.h"

#include <cstdio>
#include <cstring>
#include <string>
#include <cstdint>

static const char* word_of(MvDescStatus s, const MvDescriptor& d) {
    switch (s) {
    case MvDescStatus::Ok: return d.live ? "ok" : "stopped";
    case MvDescStatus::Unsupported: return "unsupported";
    case MvDescStatus::Gone: return "gone";
    case MvDescStatus::Bad: return "bad";
    }
    return "?";
}

static bool same_choice(const MvCorpusCase& c, const MvDescriptor& d) {
    char host[600] = "";
    if (d.kind == MvKind::Http) mv_desc_host(d, host, sizeof host);
    const char* path = d.kind == MvKind::Http ? d.url + d.path_off : "";
    return !strcmp(d.variant, c.id) && (int)d.kind == c.kind && !strcmp(d.lane, c.lane) && !strcmp(host, c.host) &&
           (d.kind != MvKind::Http || d.port == c.port) && !strcmp(path, c.path) && d.width == c.width && d.height == c.height &&
           d.max_frame_bytes == c.max_frame_bytes && d.rate == (float)c.rate;
}

/* returns the number of failures */
int mv_core_corpus_selftest() {
    int fails = 0, exceptions = 0, by_reason[8] = {0};
    for (int i = 0; i < kMvCorpusCaseCount; ++i) {
        const MvCorpusCase& c = kMvCorpusCases[i];
        const MvCorpusEnv& e = kMvCorpusEnvs[c.env];
        const MvEnvelope env = {(uint16_t)e.max_width, (uint16_t)e.max_height, e.max_frame_bytes, e.http != 0, e.bus != 0};
        MvDescriptor d;
        const MvDescStatus s = mv_desc_parse(c.text, c.len, env, d);
        const char* w = word_of(s, d);
        if (c.exception) { ++exceptions; ++by_reason[c.exception & 7]; }
        const bool chosen = !strcmp(c.word, "ok") || !strcmp(c.word, "stopped");
        if (strcmp(w, c.word) || (chosen && !same_choice(c, d)) || (!chosen && d.supported)) {
            printf("FAIL corpus case %d: firmware says %s, expected %s (python %s)\n  text: %.100s\n", i, w, c.word, c.python_word, c.text);
            ++fails;
        }
    }
    for (int i = 0; i < kMvCorpusAddrCount; ++i)
        if (net_address_allowed(kMvCorpusAddrs[i].text) != (kMvCorpusAddrs[i].allowed != 0)) {
            printf("FAIL address %d: %s\n", i, kMvCorpusAddrs[i].text);
            ++fails;
        }
    for (int i = 0; i < kMvCorpusNameCount; ++i)
        if (net_is_mdns_name(kMvCorpusNames[i].text) != (kMvCorpusNames[i].mdns != 0)) {
            printf("FAIL name %d: %s\n", i, kMvCorpusNames[i].text);
            ++fails;
        }
    printf("corpus: %d descriptions, %d addresses, %d names; %d with an exception:", kMvCorpusCaseCount, kMvCorpusAddrCount, kMvCorpusNameCount, exceptions);
    for (int r = 1; r < 3; ++r) printf(" reason %d: %d;", r, by_reason[r]);
    printf("\n");
    return fails;
}
