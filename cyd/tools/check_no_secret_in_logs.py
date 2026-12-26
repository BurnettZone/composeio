#!/usr/bin/env python3
"""No Wi-Fi network name or password in any log or print call.

    python3 -I cyd/tools/check_no_secret_in_logs.py [repo_root]

Exit 0: clean.  Exit 1: a leak (every one is printed as "FAIL file:line reason").  Exit 2: the check could not run (no
cyd/src and no firmware/ under the root): an errored check is never a passed one.

It reads every .c, .cpp, .h, .hpp and .ino file under <root>/cyd/src and <root>/firmware, folders below included (not .pio or
.git), strips comments, drops the code inside "#if 0" ... "#endif" (the "#else" branch of an "#if 0" stays live; no other
condition is evaluated), and reads the code as tokens, not as text:

  * a call to a log or print function (ESP_LOGx, ESP_EARLY_LOGx, ESP_DRAM_LOGx, esp_log_write, the Arduino log_e/log_w/log_i/
    log_d/log_v/log_n/log_printf, the printf family, puts, fputs, print/println/printf on any object (Serial, USBSerial, or a
    Print* parameter called out), and write on an object whose name contains "Serial") is found as a name followed by "(", and its argument list is cut at
    the matching ")", so a ";" or a ")" inside a string or a nested call cannot end it early;
  * an argument is a leak if it names WIFI_SSID, WIFI_PASS*, any member called ssid or password (x.ssid, p->ssid, cfg.sta.password:
    on any object, so the event structures of the driver count), WiFi.SSID() or WiFi.psk(), or a variable that was assigned or
    copied from one of those, directly or through another variable;
  * the driver's own log tag "wifi" prints the network name at INFO.  The check parses every esp_log_level_set("tag", LEVEL)
    call: cyd/src/wifi.cpp must set "wifi" to ERROR, WARN or NONE, nothing under cyd/src may set it to INFO, DEBUG or VERBOSE,
    and nothing under cyd/src may use "wifi" as a log tag of its own (it would be quieted with the driver's lines): TAG = "wifi",
    ESP_LOGx("wifi", ...), TAG[] = "wifi" and #define <name> "wifi" are all caught.  A call esp_log_level_set("*", INFO/DEBUG/
    VERBOSE) anywhere under cyd/src is also a failure: IDF resets every tag with it, the "wifi" tag too, whatever the order.

What it does NOT catch:
  * a wrapper: a function of our own that takes the name and prints it (say(WIFI_SSID)); only the calls listed above are read;
  * a copy into a C++ object (std::string s(WIFI_SSID), String) whose use is not itself a listed call with the object in it;
  * the name arriving under another macro, such as CONFIG_EXAMPLE_WIFI_SSID from an sdkconfig, or any name that is not one of
    those above;
  * conditions other than a literal "#if 0": "#ifdef", "#if defined(X)" and "#if 1 ... #else" are all read as live;
  * a log call built by a macro of our own, or a format string that is itself the secret;
  * write() on an object whose name has no "Serial" in it (a file, a socket and a log sink look alike);
  * "wifi" as a log tag held in a variable whose name has no TAG in it (static const char* LOGNAME = "wifi";): the own-tag rule
    looks for TAG in the name, so such a tag is quieted with the driver's lines and not reported;
  * a stream: std::cout << WIFI_SSID (and any other << or >> output) is not one of the calls listed above;
  * a log level for all tags set to ERROR, WARN or NONE (harmless, and not read), or the level set through a variable or macro
    instead of the names ESP_LOG_*.

It does not read wifi_config.h or any other file for the real login.
"""
import pathlib
import re
import sys

SECRET_NAMES = re.compile(r"^(WIFI_SSID|WIFI_PASS\w*)$")
SECRET_MEMBERS = {"ssid", "password"}   # any object: x.ssid, p->ssid, cfg.sta.password
LOG_CALL = re.compile(
    r"^(ESP_(EARLY_|DRAM_)?LOG[A-Z_]*|esp_log_write|esp_rom_printf|ets_printf|"
    r"printf|vprintf|fprintf|vfprintf|dprintf|puts|fputs|putchar|perror|syslog|log_[ewidvn]|log_printf)$")
SERIAL_OBJECT = re.compile(r"^\w*Serial\w*$")
PRINT_METHOD = re.compile(r"^(print|println|printf)$")
COPY_CALL = {"strcpy", "strncpy", "strlcpy", "strcat", "strncat", "memcpy", "memmove", "snprintf", "sprintf"}
TYPE_WORDS = {"const", "char", "unsigned", "signed", "uint8_t", "int8_t", "void", "static", "volatile", "struct", "size_t", "auto"}
QUIET = {"ESP_LOG_NONE", "ESP_LOG_ERROR", "ESP_LOG_WARN"}
LOUD = {"ESP_LOG_INFO", "ESP_LOG_DEBUG", "ESP_LOG_VERBOSE"}
SKIP_DIRS = {".pio", ".git", "node_modules"}

TOKEN = re.compile(r'''
    (?P<str>"(?:\\.|[^"\\\n])*")
  | (?P<chr>'(?:\\.|[^'\\\n])*')
  | (?P<id>[A-Za-z_]\w*)
  | (?P<num>\d[\w.]*)
  | (?P<op>->|==|!=|<=|>=|&&|\|\||::|[-+*/%&|^~!<>=?:;,.(){}\[\]#])
''', re.X)


def strip_comments(text):
    """Remove // and /* */ comments, keep strings and line numbers."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"' or c == "'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("\n" * text.count("\n", i, j))
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def drop_if0(text):
    """Blank the lines of "#if 0" ... "#endif".  Keeps line numbers.  The "#else" (or an "#elif", whose condition is not read) of
    an "#if 0" is live; every other condition is live."""
    out, stack = [], []          # one [dead_now, still_in_the_if0_part] per open #if
    for ln in text.split("\n"):
        m = re.match(r"^\s*#\s*(\w+)\s*(.*)$", ln)
        d = m.group(1) if m else ""
        if d in ("if", "ifdef", "ifndef"):
            parent_dead = any(g[0] for g in stack)
            is0 = d == "if" and re.match(r"^\(?\s*0\s*\)?\s*$", m.group(2)) is not None
            stack.append([parent_dead or is0, is0])
            out.append("" if stack[-1][0] else ln)
            continue
        if d in ("else", "elif") and stack:
            g = stack[-1]
            if g[1]:
                g[1] = False
                g[0] = any(x[0] for x in stack[:-1])
            out.append("" if g[0] else ln)
            continue
        if d == "endif" and stack:
            was_dead = stack[-1][0]
            stack.pop()
            out.append("" if was_dead else ln)
            continue
        out.append("" if any(g[0] for g in stack) else ln)
    return "\n".join(out)


def tokenize(text):
    toks, line, pos = [], 1, 0
    for m in TOKEN.finditer(text):
        line += text.count("\n", pos, m.start())
        pos = m.start()
        toks.append((m.lastgroup, m.group(), line))
    return toks


def match_paren(toks, i):
    """toks[i] is "("; return the index of its matching ")" (or len(toks))."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j][1] == "(" and toks[j][0] == "op":
            depth += 1
        elif toks[j][1] == ")" and toks[j][0] == "op":
            depth -= 1
            if depth == 0:
                return j
    return len(toks)


def split_args(toks, lo, hi):
    """Split toks[lo:hi] on top-level commas."""
    args, cur, depth = [], [], 0
    for t in toks[lo:hi]:
        if t[0] == "op" and t[1] in "([{":
            depth += 1
        elif t[0] == "op" and t[1] in ")]}":
            depth -= 1
        if t[0] == "op" and t[1] == "," and depth == 0:
            args.append(cur)
            cur = []
        else:
            cur.append(t)
    args.append(cur)
    return args


def secret_in(arg, tainted):
    """Name the secret an argument (a token list) reaches, or None."""
    for k, (kind, s, _) in enumerate(arg):
        if kind != "id":
            continue
        if SECRET_NAMES.match(s):
            if k >= 2 and arg[k - 1][1] == "(" and arg[k - 2][1] == "sizeof":
                continue      # the size of the name is not the name
            return s
        if s in tainted:
            return s + " (copied from a secret)"
        prev = arg[k - 1][1] if k else ""
        if prev in (".", "->") and s in SECRET_MEMBERS:
            return (arg[k - 2][1] if k >= 2 and arg[k - 2][0] == "id" else "?") + prev + s
        if prev == "." and s in ("SSID", "psk") and k >= 2 and arg[k - 2][1] == "WiFi":
            return "WiFi." + s + "()"
    return None


def statements(toks):
    cur = []
    for t in toks:
        if t[0] == "op" and t[1] in (";", "{", "}"):
            if cur:
                yield cur
            cur = []
        else:
            cur.append(t)
    if cur:
        yield cur


def _assigned_name(st, tainted):
    """name = <secret expression>   (also "type name = ..." and "name[..] = ...").  Only the first top-level "=" is read."""
    depth = 0
    for k, t in enumerate(st):
        if t[0] == "op" and t[1] in "([{":
            depth += 1
        elif t[0] == "op" and t[1] in ")]}":
            depth -= 1
        elif t[1] == "=" and depth == 0:
            return _assignment_target(st, k, tainted)
    return None


def _assignment_target(st, k, tainted):
    """st[k] is the "=": the name assigned to when the right side reaches a secret, else None."""
    ids = [x[1] for x in st[:k] if x[0] == "id"]
    if ids and secret_in(st[k + 1:], tainted) and "." not in [x[1] for x in st[:k]]:
        return ids[-1]
    return None


def _constructed_name(st, tainted):
    """type name(<secret>);"""
    if len(st) >= 4 and st[0][0] == "id" and st[1][0] == "id" and st[2][1] == "(" \
            and st[0][1] != "return" and secret_in(st[3:], tainted):
        return st[1][1]
    return None


def _copied_name(st, tainted):
    """strncpy(name, <secret>, n).  Only the first copy call of the statement is read."""
    for k, t in enumerate(st):
        if t[0] == "id" and t[1] in COPY_CALL and k + 1 < len(st) and st[k + 1][1] == "(":
            return _copy_target(st, k, tainted)
    return None


def _copy_target(st, k, tainted):
    """st[k] is a copy call: the name copied into when a later argument reaches a secret, else None."""
    end = match_paren(st, k + 1)
    args = split_args(st, k + 2, end)
    if len(args) >= 2 and any(secret_in(a, tainted) for a in args[1:]):
        first = [x for x in args[0] if x[0] == "id" and x[1] not in TYPE_WORDS]
        if first and not any(x[1] in (".", "->") for x in args[0]):
            return first[-1][1]
    return None


def find_tainted(toks):
    """Names assigned or copied from a secret, to a fixed point."""
    tainted = set()
    stmts = list(statements(toks))
    changed = True
    while changed:
        changed = False
        for st in stmts:
            new = _assigned_name(st, tainted) or _constructed_name(st, tainted) or _copied_name(st, tainted)
            if new and new not in tainted:
                tainted.add(new)
                changed = True
    return tainted


def _is_print_method(toks, i):
    """toks[i] is a name followed by "(": is it obj.print(, obj->println( or obj.printf(, or obj.write( on a *Serial* object?"""
    if i < 2 or toks[i - 1][1] not in (".", "->"):
        return False
    s = toks[i][1]
    return bool(PRINT_METHOD.match(s)) or (s == "write" and bool(SERIAL_OBJECT.match(toks[i - 2][1])))


def check_leaks(path, toks, report):
    tainted = find_tainted(toks)
    for i, (kind, s, line) in enumerate(toks):
        if kind != "id" or i + 1 >= len(toks) or toks[i + 1][1] != "(":
            continue
        if not (LOG_CALL.match(s) or _is_print_method(toks, i)):
            continue
        end = match_paren(toks, i + 1)
        for arg in split_args(toks, i + 2, end):
            hit = secret_in(arg, tainted)
            if hit:
                report(path, line, f"{s}() prints {hit}")
                break


def _level_set_quiets(path, toks, i, wifi_cpp, report):
    """toks[i] is an esp_log_level_set call.  Report a raise of the "wifi" tag; True when it quiets the tag in wifi.cpp."""
    args = split_args(toks, i + 2, match_paren(toks, i + 1))
    tag = args[0][0][1] if len(args) >= 2 and len(args[0]) == 1 else ""
    if tag not in ('"wifi"', '"*"'):
        return False
    lvl = args[1][0][1] if args[1] else ""
    if lvl in LOUD:
        what = 'the driver tag "wifi" is raised to ' if tag == '"wifi"' else 'every tag, "wifi" with them, is raised to '
        report(path, toks[i][2], what + lvl + " (it prints the network name)")
        return False
    return tag == '"wifi"' and lvl in QUIET and path == wifi_cpp


def _is_call(toks, i, name):
    return toks[i][0] == "id" and toks[i][1] == name and i + 1 < len(toks) and toks[i + 1][1] == "("


def _after_brackets(toks, j):
    """The index after any "[ ... ]" that starts at toks[j] (TAG[] = ...)."""
    while j < len(toks) and toks[j][1] == "[":
        while j < len(toks) and toks[j][1] != "]":
            j += 1
        j += 1
    return j


def _own_tag_reason(toks, i):
    """Why toks[i] makes a log tag of our own named "wifi" (quieted with the driver's), or None."""
    kind, s, _ = toks[i]
    if kind != "id":
        return None
    j = _after_brackets(toks, i + 1)
    if "TAG" in s.upper() and j + 1 < len(toks) and toks[j][1] == "=" and toks[j + 1][1] == '"wifi"':
        return 'this file logs under the driver\'s tag "wifi", which is quieted: its lines would not print'
    if s == "define" and i >= 1 and toks[i - 1][1] == "#" and i + 2 < len(toks) \
            and toks[i + 1][0] == "id" and toks[i + 2][1] == '"wifi"':
        return 'this file defines a log tag "wifi" of its own, which is quieted: its lines would not print'
    if re.match(r"^ESP_(EARLY_)?LOG[EWIDV]$", s) and i + 2 < len(toks) \
            and toks[i + 1][1] == "(" and toks[i + 2][1] == '"wifi"':
        return 'logs under the driver\'s tag "wifi", which is quieted: its lines would not print'
    return None


def _check_file_tags(path, toks, wifi_cpp, report):
    """The "wifi" tag in one file under cyd/src; True when a live call in it quiets the tag (wifi.cpp only)."""
    quieted = False
    for i, (kind, s, line) in enumerate(toks):
        if _is_call(toks, i, "esp_log_level_set") and _level_set_quiets(path, toks, i, wifi_cpp, report):
            quieted = True
        # a log tag of our own named "wifi": TAG = "wifi", or ESP_LOGx("wifi", ...)
        why = _own_tag_reason(toks, i)
        if why:
            report(path, line, why)
    return quieted


def check_tags(root, files, report):
    """The driver's "wifi" tag: quiet in cyd/src/wifi.cpp, never loud, never a tag of our own."""
    wifi_cpp = root / "cyd" / "src" / "wifi.cpp"
    quieted = False
    for path, toks in files:
        if (root / "cyd" / "src") in path.parents and _check_file_tags(path, toks, wifi_cpp, report):
            quieted = True
    if wifi_cpp.exists() and not quieted:
        report(wifi_cpp, 1, 'the driver tag "wifi" is not set to ERROR, WARN or NONE by a live esp_log_level_set call')


def main(argv):
    root = pathlib.Path(argv[1]).resolve() if len(argv) > 1 else pathlib.Path(__file__).resolve().parent.parent.parent
    dirs = [d for d in (root / "cyd" / "src", root / "firmware") if d.is_dir()]
    if not dirs:
        print(f"ERROR check_no_secret_in_logs: neither cyd/src nor firmware/ under {root}")
        return 2
    fails = []

    def report(path, line, why):
        fails.append(f"FAIL {path.relative_to(root)}:{line} {why}")

    files, count = [], 0
    for d in dirs:
        for p in sorted(d.rglob("*")):
            if not p.is_file() or p.suffix not in (".c", ".cpp", ".h", ".hpp", ".ino"):
                continue
            if SKIP_DIRS & set(p.relative_to(root).parts):
                continue
            toks = tokenize(drop_if0(strip_comments(p.read_text(errors="replace"))))
            files.append((p, toks))
            count += 1
            check_leaks(p, toks, report)
    check_tags(root, files, report)
    for f in fails:
        print(f)
    print(f"check_no_secret_in_logs: {'FAILED' if fails else 'ok'} ({count} files)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
