import json, re, copy, pytest
from .support import *
from composeio.media import *
from composeio.bus import ComposeIOBus

def golden_text():
    return re.search(r"x-golden-description: (\{.*\})\n", SPEC.read_text()).group(1)

def test_golden_and_refusals():
    t = golden_text(); assert len(t.encode()) == 391
    g = json.loads(t); d = MediaDescriptor.parse(t); assert d.to_json() == g
    def m(f):
        c = copy.deepcopy(g); f(c); return c
    V = lambda k, v: (lambda c: c["variants"][0].__setitem__(k, v))
    T = lambda v: (lambda c: c["variants"][0].__setitem__("transport", v))
    U = lambda u: (lambda c: c["variants"][1]["transport"].__setitem__("url", u))
    cases = [("password", lambda c: c.__setitem__("password", "x")), ("schema", lambda c: c.__setitem__("schema", "composeio.media/2")),
      ("live", lambda c: c.__setitem__("live", 1)), ("variants", lambda c: c.__setitem__("variants", [])),
      ("variants", lambda c: c.__setitem__("variants", [dict(c["variants"][0], id=f"a{i}") for i in range(9)])),
      ("id", lambda c: c["variants"][1].__setitem__("id", "v640")), ("id", V("id", "Big")), ("id", V("id", "a\n")),
      ("width", V("width", 0)), ("width", V("width", 16385)), ("width", V("width", 640.0)), ("width", V("width", True)),
      ("max_fps", V("max_fps", 0)), ("max_fps", V("max_fps", 241)), ("max_fps", V("max_fps", "30")), ("max_fps", V("max_fps", float("nan"))),
      ("max_frame_bytes", V("max_frame_bytes", 16777217)), ("codec", V("codec", "png")), ("kind", T({"kind": "ftp"})),
      ("lane", T({"kind": "bus"})), ("url", U("http://cam:secret@host/x")), ("token", U("http://h/x?token=abc")),
      ("token", U("http://h/x?To%6Ben=abc")), ("url", U("ftp://h/x")), ("url", U("http://h/" + "a" * 505)), ("url", U("http://h/x#f")),
      ("broker", T({"kind": "bus", "lane": "c", "broker": "user@host"})), ("broker", T({"kind": "bus", "lane": "c", "broker": "h:70000"})),
      ("extra", V("extra", 1)), ("updated_at", lambda c: c.__setitem__("updated_at", -1))]
    bad = []
    for key, f in cases:
        try: MediaDescriptor.parse(m(f)); bad.append((key, "accepted"))
        except MediaDescriptorError as e:
            if key not in str(e).lower(): bad.append((key, str(e)))
    for name, txt in [("duplicate", t.replace('"live":true', '"live":true,"live":true')), ("NaN", t.replace('"max_fps":30', '"max_fps":NaN'))]:
        with pytest.raises(MediaDescriptorError): MediaDescriptor.parse(txt)
    c = m(U("http://h/x")); pad = 4097 - len(json.dumps(c, separators=(",", ":")).encode())
    big = copy.deepcopy(c); big["variants"] = [dict(g["variants"][1], id=f"a{i}", transport={"kind": "http-mjpeg", "url": "http://h/" + "a" * 500}) for i in range(8)]
    with pytest.raises(MediaDescriptorError, match="4096"): MediaDescriptor.parse(big)
    assert MediaDescriptor.parse(m(lambda c: c.__setitem__("live", False))).live is False
    print("DESC", bad); assert not bad

def test_weird_inputs_raise_only_descriptor_error():
    g = json.loads(golden_text()); odd = []
    for label, f in [("url http://[", lambda c: c["variants"][1]["transport"].__setitem__("url", "http://[")),
                     ("unhashable schema", lambda c: c.__setitem__("schema", [])),
                     ("huge int updated_at", lambda c: c.__setitem__("updated_at", 10 ** 400)),
                     ("surrogate url", lambda c: c["variants"][1]["transport"].__setitem__("url", "http://h/\ud800")),
                     ("int key", lambda c: c.__setitem__(1, 2))]:
        c = copy.deepcopy(g); f(c)
        try: MediaDescriptor.parse(c); odd.append((label, "accepted"))
        except MediaDescriptorError: pass
        except Exception as e: odd.append((label, type(e).__name__))
    print("ODD", odd)

def test_choice():
    D = MediaDescriptor.parse(desc(variant("a", 640, 480), variant("b", 360, 360), variant("c", 360, 360, 15),
                                   dict(variant("d", 1920, 1080, kind="rtsp", url="rtsp://h/x"), codec="h264")))
    e = Envelope({"jpeg"}, 400, 400, 30, 70000, {"bus"}); ch = choose_variant(D, e)
    r = dict(ch.rejected); assert ch.variant.id == "b" and r["a"] == "width" and r["d"] == "codec" and set(r) == {"a", "c", "d"}
    assert choose_variant(D, Envelope({"jpeg"}, 640, 480, 30, 70000, {"bus"})).variant.id == "a"
    n = choose_variant(D, Envelope({"jpeg"}, 100, 100, 30, 70000, {"bus"})); assert n.variant is None and len(n.rejected) == 4
    E = MediaDescriptor.parse(desc(variant("z"), variant("a"))); assert choose_variant(E, Envelope({"jpeg"}, 640, 480, 30, 70000, {"bus"})).variant.id == "z"

def test_demand_fake_clock_lapse_and_per_variant():
    bus = ComposeIOBus(bus_id="fk"); now = [0.0]; ns = "mlqa/x"
    tr = DemandTracker(bus, ns, desc(variant("v640"), variant("v360")), monotonic=lambda: now[0])
    a = DemandPublisher(bus, ns, "a", "v640",
                        options=DemandPublisherOptions(monotonic=lambda: now[0])).start(run_thread=False)
    b = DemandPublisher(bus, ns, "b", "v360",
                        options=DemandPublisherOptions(monotonic=lambda: now[0])).start(run_thread=False)
    DemandPublisher(bus, ns, "c", "nope", options=DemandPublisherOptions(monotonic=lambda: now[0])).start(run_thread=False)
    b.stop()
    seen = {}
    for s in range(0, 31):
        now[0] = float(s); a.poll(); b.poll(); seen[s] = (tr.wanted("v640"), tr.wanted("v360"), tr.wanted("nope"))
    print("DEMAND", seen[14], seen[15], seen[30], "ignored", tr.ignored_demand)
    assert seen[14] == (True, True, False) and seen[15] == (True, False, False) and seen[30] == (True, False, False) and tr.ignored_demand >= 1
