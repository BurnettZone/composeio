"""Spec 108: the stream description (IF-MEDIA-STREAM-DESCRIPTION, IF-MEDIA-VARIANT),
REQ-MEDIA-DESCRIPTION-VALIDATION and REQ-MEDIA-DESCRIPTION-PUBLICATION.

The golden description is `golden/golden-description.json`: the spec's 391 bytes, copied from
the spec text, one line, no trailing newline.
"""
from __future__ import annotations

import copy
import dataclasses
import json

import pytest

from composeio.media import (DescriptionPublisher, DescriptionPublisherOptions, MediaDescriptor,
                             MediaDescriptorError, VariantTransport, publish_description)

from .conftest import GOLDEN

GOLDEN_TEXT = (GOLDEN / "golden-description.json").read_text(encoding="utf-8")
NS = "mltest/camera/feed/porch/stream"


def golden():
    return json.loads(GOLDEN_TEXT)


def compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def _refusal_cases():
    """(label, input, a token the message must hold). 27 copies, as the scenario lists."""
    cases = []

    def case(label, token, mutate=None, text=None):
        if text is not None:
            cases.append((label, text, token))
            return
        d = golden()
        mutate(d)
        cases.append((label, d, token))

    case("top-level key password", "password", lambda d: d.update(password="hunter2"))
    case("schema composeio.media/2", "schema", lambda d: d.update(schema="composeio.media/2"))
    case("live 1", "live", lambda d: d.update(live=1))
    case("variants empty", "variants", lambda d: d.update(variants=[]))

    def nine(d):
        base = d["variants"][0]
        d["variants"] = []
        for i in range(9):
            v = copy.deepcopy(base)
            v["id"] = f"v{i}"
            d["variants"].append(v)
    case("nine variants", "variants", nine)

    def dup_id(d):
        d["variants"][1]["id"] = d["variants"][0]["id"]
    case("two variants with one id", "id", dup_id)
    case("id Big", "id", lambda d: d["variants"][0].update(id="Big"))
    case("width 0", "width", lambda d: d["variants"][0].update(width=0))
    case("width 16385", "width", lambda d: d["variants"][0].update(width=16385))
    case("width 640.0", "width", lambda d: d["variants"][0].update(width=640.0))
    case("max_fps 0", "max_fps", lambda d: d["variants"][0].update(max_fps=0))
    case("max_fps 241", "max_fps", lambda d: d["variants"][0].update(max_fps=241))
    case("max_fps text 30", "max_fps", lambda d: d["variants"][0].update(max_fps="30"))
    case("max_frame_bytes 16777217", "max_frame_bytes",
         lambda d: d["variants"][0].update(max_frame_bytes=16777217))
    case("codec png", "codec", lambda d: d["variants"][0].update(codec="png"))
    case("transport.kind ftp", "kind",
         lambda d: d["variants"][1].update(transport={"kind": "ftp", "url": "ftp://h/x"}))
    case("bus transport with no lane", "lane",
         lambda d: d["variants"][0].update(transport={"kind": "bus"}))
    case("url with a user part", "url",
         lambda d: d["variants"][1]["transport"].update(url="http://cam:secret@host/x"))
    case("url with ?token=abc", "url",
         lambda d: d["variants"][1]["transport"].update(url="http://host/x?token=abc"))
    case("url with scheme ftp", "url",
         lambda d: d["variants"][1]["transport"].update(url="ftp://host/x"))
    long_url = "http://host/" + "a" * (513 - len("http://host/"))
    assert len(long_url) == 513
    case("url of 513 characters", "url",
         lambda d: d["variants"][1]["transport"].update(url=long_url))
    case("broker user@host", "broker",
         lambda d: d["variants"][0]["transport"].update(broker="user@host"))
    case("broker port 70000", "broker",
         lambda d: d["variants"][0]["transport"].update(broker="host:70000"))
    case("unknown key in a variant", "bitrate",
         lambda d: d["variants"][0].update(bitrate=5))
    dup_text = GOLDEN_TEXT.replace('"live":true,', '"live":true,"live":true,', 1)
    assert dup_text != GOLDEN_TEXT
    case("duplicate key in the JSON text", "live", text=dup_text)
    nan_text = GOLDEN_TEXT.replace('"max_fps":30', '"max_fps":NaN', 1)
    assert nan_text != GOLDEN_TEXT
    case("NaN as max_fps", "max_fps", text=nan_text)
    case("a description of 4097 bytes", "4096", text=None, mutate=lambda d: _to_size(d, 4097))
    return cases


def _to_size(d, size):
    """Make `d` a VALID-shaped description whose compact JSON is exactly `size` bytes: eight
    http-mjpeg variants whose URLs are padded (each URL stays at or under 512 characters)."""
    base = d["variants"][1]
    d["variants"] = []
    for i in range(8):
        v = copy.deepcopy(base)
        v["id"] = f"m{i}"
        v["transport"]["url"] = "http://h/"
        d["variants"].append(v)
    short = len(compact(d).encode())
    need = size - short
    assert 0 < need <= 8 * (512 - len("http://h/"))
    i = 0
    while need > 0:
        add = min(need, 512 - len(d["variants"][i]["transport"]["url"]))
        d["variants"][i]["transport"]["url"] += "p" * add
        need -= add
        i += 1
    assert len(compact(d).encode()) == size


def test_scen_media_description_validation_refusals():
    """SCEN-MEDIA-DESCRIPTION-VALIDATION-REFUSALS."""
    from composeio.media import MediaDescriptor, MediaDescriptorError

    d = MediaDescriptor.parse(GOLDEN_TEXT)
    assert d.to_json() == golden()                       # key for key
    assert compact(d.to_json()) == GOLDEN_TEXT           # and byte for byte
    assert list(d.to_json()) == list(golden())           # in the golden's key order
    assert MediaDescriptor.parse(golden()) == d          # a parsed object and the text agree

    cases = _refusal_cases()
    assert len(cases) == 27
    for label, given, token in cases:
        with pytest.raises(MediaDescriptorError) as info:
            MediaDescriptor.parse(given)
        assert token in str(info.value), f"{label}: {info.value}"

    # the control: the golden description with only `live` changed to false is accepted
    off = golden()
    off["live"] = False
    assert MediaDescriptor.parse(off).live is False
    # and the size limit is at 4096, not below it: 4096 bytes are accepted
    edge = golden()
    _to_size(edge, 4096)
    assert len(MediaDescriptor.parse(edge).variants) == 8


def test_the_refusal_rules_beyond_the_scenario():
    """IF-MEDIA-STREAM-DESCRIPTION / IF-MEDIA-VARIANT rules the scenario's 27 copies do not
    name: each refused, naming the key; the golden accepted beside them (the control)."""
    from composeio.media import MediaDescriptor, MediaDescriptorError

    def v0(d):
        return d["variants"][0]

    def v1(d):
        return d["variants"][1]

    refusals = [
        ("updated_at", lambda d: d.update(updated_at=-1)),
        ("updated_at", lambda d: d.update(updated_at=True)),
        ("updated_at", lambda d: d.pop("updated_at")),
        ("height", lambda d: v0(d).update(height=16385)),
        ("max_frame_bytes", lambda d: v0(d).update(max_frame_bytes=0)),
        ("max_frame_bytes", lambda d: v0(d).update(max_frame_bytes=True)),
        ("width", lambda d: v0(d).update(width=True)),
        ("live", lambda d: d.update(live="true")),
        ("url", lambda d: v1(d)["transport"].update(url="http://host/x#frag")),
        ("url", lambda d: v1(d)["transport"].update(url="http:///x")),
        ("url", lambda d: v1(d)["transport"].update(url="http://host/x?API_KEY=1")),
        ("url", lambda d: v1(d).update(transport={"kind": "rtsp", "url": "http://h/x"})),
        ("lane", lambda d: v0(d)["transport"].update(lane="Camera")),
        ("broker", lambda d: v0(d)["transport"].update(broker="")),
        ("broker", lambda d: v0(d)["transport"].update(broker="host:0")),
        ("broker", lambda d: v0(d)["transport"].update(broker="ho st")),
        ("url", lambda d: v0(d)["transport"].update(url="http://h/x")),     # not a bus key
        ("id", lambda d: v0(d).update(id="v\n1")),
        ("variants", lambda d: d.update(variants={"id": "x"})),
        ("transport", lambda d: v0(d).update(transport="bus")),
    ]
    for token, mutate in refusals:
        d = golden()
        mutate(d)
        with pytest.raises(MediaDescriptorError) as info:
            MediaDescriptor.parse(d)
        assert token in str(info.value), (token, str(info.value))
    for not_an_object in ([], "x", 1, None):
        with pytest.raises(MediaDescriptorError):
            MediaDescriptor.parse(not_an_object)
    # the controls: a broker of host:port, an rtsp url and a reserved h264 codec are accepted
    d = golden()
    v0(d)["transport"]["broker"] = "media-broker.local:1884"
    v1(d)["codec"] = "h264"
    v1(d)["transport"] = {"kind": "rtsp", "url": "rtsps://cam.local:322/live?profile=1"}
    parsed = MediaDescriptor.parse(d)
    assert parsed.variants[0].transport.broker == "media-broker.local:1884"
    assert parsed.to_json() == d


def test_scen_media_description_validation_republish_round_trip(recording_pair):
    """SCEN-MEDIA-DESCRIPTION-VALIDATION-REPUBLISH-ROUND-TRIP."""
    from composeio.media import MediaDescriptor, publish_description

    producer, receiver, link = recording_pair
    d = MediaDescriptor.parse(GOLDEN_TEXT)
    publish_description(producer, NS, d)
    sent = [m for m in link.sent if m.namespace == NS]
    assert len(sent) == 1
    back = MediaDescriptor.parse(receiver.get_state(NS))
    assert back == d
    # the control: a copy with one variant's width changed differs
    changed = golden()
    changed["variants"][0]["width"] = 320
    assert MediaDescriptor.parse(changed) != back


@pytest.fixture
def recording_pair():
    """Two buses in one process on one in-process link that records what was sent, sharing a
    fake monotonic clock (the receiver's freshness clock)."""
    from composebus.bus import ComposeIOBus
    from composebus.transport_local import LocalTransport

    class RecordingLink(LocalTransport):
        def __init__(self):
            super().__init__(transport_id="rec")
            self.sent = []

        def send(self, message):
            self.sent.append(message)
            super().send(message)

    mono = FakeClock(1000.0)
    link = RecordingLink()
    producer = ComposeIOBus(bus_id="producer", global_transport=link, clock=mono)
    receiver = ComposeIOBus(bus_id="receiver", global_transport=link, clock=mono)
    producer.start(announce_time=False)
    receiver.start(announce_time=False)
    producer.mono = receiver.mono = mono
    yield producer, receiver, link
    producer.stop()
    receiver.stop()


def test_scen_media_description_publication_periodic(recording_pair):
    """SCEN-MEDIA-DESCRIPTION-PUBLICATION-PERIODIC."""
    from composebus.namespace import Scope
    from composeio.media import DescriptionPublisher, MediaDescriptor, DescriptionPublisherOptions

    producer, receiver, link = recording_pair
    mono = producer.mono
    wall = FakeClock(1798148400.0)
    t0 = mono.t
    d = MediaDescriptor.parse(GOLDEN_TEXT)
    control_ns = NS + "-control"
    for ns in (NS, control_ns):                    # the receiver's declared freshness
        receiver.register_namespace(ns, "json", scope=Scope.GLOBAL, refresh_interval=5.0)
    pub = DescriptionPublisher(producer, NS, d,
                               options=DescriptionPublisherOptions(wall=wall, monotonic=mono))
    control = DescriptionPublisher(producer, control_ns, d,
                                   options=DescriptionPublisherOptions(wall=wall, monotonic=mono))
    pub.start(run_thread=False)
    control.start(run_thread=False)

    def advance_to(seconds):
        while mono.t < t0 + seconds - 1e-9:
            mono.t = round(mono.t + 1.0, 6)
            wall.t = round(wall.t + 1.0, 6)
            pub.poll()
            control.poll()

    advance_to(12)
    pub.set_live(False)                            # at once when `live` changes
    sends = [m for m in link.sent if m.namespace == NS]
    at = [round(m.value["updated_at"] - 1798148400.0) for m in sends]
    assert at == [0, 5, 10, 12]
    assert [m.value["live"] for m in sends] == [True, True, True, False]
    for m in sends:
        assert m.retain is True
        assert m.type.name == "STATE"
        MediaDescriptor.parse(m.value)             # each valid

    pub.stop()
    stopped_at = mono.t
    verdicts = {}
    for k in range(1, 17):                         # the clock advances 16 seconds
        mono.t = stopped_at + k
        wall.t += 1.0
        control.poll()
        verdicts[k] = receiver.get_namespace(NS).verdict.value
        assert receiver.get_namespace(control_ns).verdict.value == "fresh", k
    assert all(verdicts[k] == "fresh" for k in range(1, 15)), verdicts
    assert verdicts[15] == "stale" and verdicts[16] == "stale", verdicts
    control.stop()


def test_scen_media_description_publication_invalid_not_sent(recording_pair):
    """SCEN-MEDIA-DESCRIPTION-PUBLICATION-INVALID-NOT-SENT."""
    from composeio.media import (DescriptionPublisher, MediaDescriptorError,
                                 publish_description, DescriptionPublisherOptions)

    producer, receiver, link = recording_pair
    bad = golden()
    bad["variants"][1]["transport"] = {"kind": "ftp", "url": "ftp://h/x"}
    with pytest.raises(MediaDescriptorError, match="kind"):
        publish_description(producer, NS, bad)
    with pytest.raises(MediaDescriptorError, match="kind"):
        DescriptionPublisher(producer, NS, bad)
    assert [m for m in link.sent if m.namespace == NS] == []
    # the control: the same call path sends a valid description
    publish_description(producer, NS, golden())
    assert len([m for m in link.sent if m.namespace == NS]) == 1


def test_a_change_of_variants_is_published_at_once(recording_pair):
    """REQ-MEDIA-DESCRIPTION-PUBLICATION: 'at once when live or any variant changes';
    the control: the same descriptor given again is not a change."""
    from composeio.media import DescriptionPublisher, MediaDescriptor, DescriptionPublisherOptions

    producer, receiver, link = recording_pair
    mono = producer.mono
    wall = FakeClock(1798148400.0)
    pub = DescriptionPublisher(producer, NS, MediaDescriptor.parse(GOLDEN_TEXT),
                               options=DescriptionPublisherOptions(wall=wall, monotonic=mono))
    pub.start(run_thread=False)
    n0 = len([m for m in link.sent if m.namespace == NS])
    pub.update(MediaDescriptor.parse(GOLDEN_TEXT))               # no change
    assert len([m for m in link.sent if m.namespace == NS]) == n0
    smaller = golden()
    smaller["variants"][0]["width"] = 320
    pub.update(MediaDescriptor.parse(smaller))
    sends = [m for m in link.sent if m.namespace == NS]
    assert len(sends) == n0 + 1
    assert sends[-1].value["variants"][0]["width"] == 320
    pub.stop()


# ------------------------------------------------- a description built by hand ------------ #

def _bad_descriptors():
    good = MediaDescriptor.parse(golden())
    v = good.variants[0]
    bus_variant = dataclasses.replace(v, transport=VariantTransport("bus", lane="cam"))
    return {
        "every_field_wrong": MediaDescriptor("composeio.media/9", 1, (), float("nan")),
        "schema": dataclasses.replace(good, schema="composeio.media/9"),
        "live_not_a_boolean": dataclasses.replace(good, live=1),
        "no_variants": dataclasses.replace(good, variants=()),
        "updated_at_nan": dataclasses.replace(good, updated_at=float("nan")),
        "updated_at_negative": dataclasses.replace(good, updated_at=-5.0),
        "duplicate_id": dataclasses.replace(good, variants=(v, v)),
        "bad_width": dataclasses.replace(good, variants=(dataclasses.replace(v, width=0),)),
        "bad_lane": dataclasses.replace(good, variants=(dataclasses.replace(
            bus_variant, transport=VariantTransport("bus", lane="Bad Lane")),)),
        "variants_not_variants": dataclasses.replace(good, variants=("v",)),
    }


@pytest.mark.parametrize("name", sorted(_bad_descriptors()))
def test_a_descriptor_built_by_hand_is_validated_like_json(name, recording_pair):
    bad = _bad_descriptors()[name]
    producer, _receiver, link = recording_pair
    with pytest.raises(MediaDescriptorError):
        MediaDescriptor.parse(bad)
    before = len(link.sent)
    with pytest.raises(MediaDescriptorError):
        publish_description(producer, "mltest/hand/bad", bad)
    with pytest.raises(MediaDescriptorError):
        DescriptionPublisher(producer, "mltest/hand/bad", bad)
    assert len(link.sent) == before and "mltest/hand/bad" not in producer.namespaces


def test_a_good_descriptor_built_by_hand_is_published(recording_pair):
    producer, _receiver, _sent = recording_pair
    good = MediaDescriptor.parse(golden())
    assert publish_description(producer, "mltest/hand/good", good) == good
    assert producer.get_state("mltest/hand/good") == good.to_json()


@pytest.mark.parametrize("wall", [-5.0, float("nan"), float("inf")])
def test_a_clock_giving_a_bad_updated_at_publishes_nothing(wall, recording_pair):
    producer, _receiver, link = recording_pair
    now = [wall]
    publisher = DescriptionPublisher(
        producer, "mltest/hand/clock", golden(),
        options=DescriptionPublisherOptions(wall=lambda: now[0]))
    before = len(link.sent)
    with pytest.raises(MediaDescriptorError, match="updated_at"):
        publisher.start(run_thread=False)
    assert len(link.sent) == before
    now[0] = 7.0                                             # the control: a good clock
    publisher.poll()
    publisher.set_live(False)
    assert producer.get_state("mltest/hand/clock")["updated_at"] == 7.0
    publisher.stop()
