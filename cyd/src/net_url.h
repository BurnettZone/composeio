/*
 * net_url.h -- which addresses a device may connect to, and the http addresses it reads.
 *
 * Pure C++, no allocation, no ESP-IDF: host-tested by env native_net_url.
 *
 * ONE function answers for an address (net_address_allowed), and the same function is the one to ask of every
 * address a host name resolves to, so that a name cannot lead outside the ranges.  The rules are those of
 * address_allowed and parse_http_url in python/composeio/render/widgets/media_view.py, and a test compares the two
 * on a generated list of addresses and URLs.
 */
#ifndef NET_URL_H
#define NET_URL_H

#include <cstddef>
#include <cstdint>

/* true for a numeric IPv4 address in 127/8, 10/8, 172.16/12, 192.168/16 or 169.254/16, written as four decimal
 * parts, each 0 or a number without a leading zero, none above 255.  Everything else is false: a public address,
 * 0.0.0.0, 255.255.255.255, multicast, any other way of writing an address, a name, text with a space or a new line
 * after it, and nullptr. */
bool net_address_allowed(const char* text);

/* true for a name of at least two labels whose last label is exactly "local" (lower case).  A label is 1 to 63
 * letters, digits and hyphens, and does not begin or end with a hyphen. */
bool net_is_mdns_name(const char* host);

/* The pieces of "http://host[:port]/path".  The host starts at offset kNetHttpHostOffset of the text and is
 * `host_len` bytes; the path (with its query, if any) is the rest of the text, from `path_off`. */
static constexpr size_t kNetHttpHostOffset = 7;   /* strlen("http://") */
struct NetHttpUrl {
    size_t host_len = 0;
    uint16_t port = 80;
    size_t path_off = 0;
    bool numeric = false;       /* the host is a dotted quad (its parts are at most 255; the range is not looked at) */
};

/* Reads an address of the form http://host[:port]/path with a lower-case scheme, a host that is a dotted quad or a
 * .local name (net_is_mdns_name), an optional port of one to five digits whose value is 1 to 65535, and a path that
 * starts with '/' and holds only the printable ASCII characters except '#', '@' and '\'.  It does not look at the range
 * of a dotted quad: ask net_address_allowed of the host for that.  false for anything else. */
bool net_parse_http_url(const char* url, NetHttpUrl* out);

#endif /* NET_URL_H */
