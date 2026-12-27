"""Spec 108, REQ-MEDIA-VARIANT-CHOICE: the subscriber chooses the variant it can realize."""
from __future__ import annotations


def _description():
    from composeio.media import MediaDescriptor

    def bus(vid, w, h, fps, nbytes):
        return {"id": vid, "codec": "jpeg", "width": w, "height": h, "max_fps": fps,
                "max_frame_bytes": nbytes, "transport": {"kind": "bus", "lane": "camera"}}

    return MediaDescriptor.parse({
        "schema": "composeio.media/1", "live": True, "updated_at": 1798148400.0,
        "variants": [
            bus("v640", 640, 480, 30, 65536),
            bus("v360", 360, 360, 30, 32768),
            bus("v360s", 360, 360, 15, 32768),
            {"id": "rtsp", "codec": "h264", "width": 1920, "height": 1080, "max_fps": 30,
             "max_frame_bytes": 1048576,
             "transport": {"kind": "rtsp", "url": "rtsp://porch-cam.local/live"}},
        ]})


def test_scen_media_variant_choice_largest_that_fits():
    """SCEN-MEDIA-VARIANT-CHOICE-LARGEST-THAT-FITS."""
    from composeio.media import Envelope, MediaDescriptor, choose_variant

    d = _description()
    small = Envelope(codecs={"jpeg"}, max_width=400, max_height=400, max_fps=30,
                     max_frame_bytes=40000, transports={"bus"})
    c = choose_variant(d, small)
    assert c.variant.id == "v360"
    rejected = dict(c.rejected)
    assert set(rejected) == {"v640", "v360s", "rtsp"}
    assert rejected["v640"] == "width"
    assert rejected["v360s"] == "outranked"             # it fits; the order of ties put it lower
    assert rejected["rtsp"] == "codec"

    big = Envelope(codecs={"jpeg"}, max_width=640, max_height=480, max_fps=30,
                   max_frame_bytes=65536, transports={"bus"})
    assert choose_variant(d, big).variant.id == "v640"

    # the control: a variant of the same area at the same frame rate listed earlier wins
    j = d.to_json()
    twin = dict(j["variants"][1], id="v360b")
    j["variants"].insert(2, twin)
    c2 = choose_variant(MediaDescriptor.parse(j), small)
    assert c2.variant.id == "v360"
    j["variants"][1], j["variants"][2] = j["variants"][2], j["variants"][1]
    assert choose_variant(MediaDescriptor.parse(j), small).variant.id == "v360b"


def test_scen_media_variant_choice_none_fits():
    """SCEN-MEDIA-VARIANT-CHOICE-NONE-FITS."""
    from composeio.media import Envelope, choose_variant

    d = _description()
    tiny = Envelope(codecs={"jpeg"}, max_width=100, max_height=100, max_fps=30,
                    max_frame_bytes=40000, transports={"bus"})
    c = choose_variant(d, tiny)
    assert c.variant is None
    assert dict(c.rejected) == {"v640": "width", "v360": "width", "v360s": "width",
                                "rtsp": "codec"}
    # the control: widening the envelope to 360 by 360 chooses one
    wider = Envelope(codecs={"jpeg"}, max_width=360, max_height=360, max_fps=30,
                     max_frame_bytes=40000, transports={"bus"})
    assert choose_variant(d, wider).variant.id == "v360"


def test_each_fit_rule_is_named_and_the_transport_rule_holds():
    """REQ-MEDIA-VARIANT-CHOICE's six fit rules, each the first broken rule of one variant;
    Envelope.transports keeps an RTSP variant from a display with only the bus (the writer's
    addition). The control: the envelope that allows everything chooses the largest."""
    from composeio.media import Envelope, choose_variant

    d = _description()
    full = dict(codecs={"jpeg", "h264"}, max_width=1920, max_height=1080, max_fps=30,
                max_frame_bytes=1048576, transports={"bus", "rtsp"})
    assert choose_variant(d, Envelope(**full)).variant.id == "rtsp"
    for change, rule in ((dict(transports={"bus"}), "transport"),
                         (dict(max_height=1000), "height"),
                         (dict(max_fps=29), "max_fps"),
                         (dict(max_frame_bytes=1048575), "max_frame_bytes")):
        c = choose_variant(d, Envelope(**{**full, **change}))
        assert dict(c.rejected)["rtsp"] == rule, (change, c.rejected)
        assert c.variant is not None and c.variant.id != "rtsp"


def test_the_higher_max_fps_wins_before_the_earlier_place():
    """REQ-MEDIA-VARIANT-CHOICE: largest area, then the highest max_fps, then the earliest.
    The 15 fps variant is listed first, so only the fps rule chooses the 30 fps one."""
    from composeio.media import Envelope, MediaDescriptor, choose_variant
    d = MediaDescriptor.parse({
        "schema": "composeio.media/1", "live": True, "updated_at": 1.0,
        "variants": [{"id": vid, "codec": "jpeg", "width": 360, "height": 360, "max_fps": fps,
                      "max_frame_bytes": 1000, "transport": {"kind": "bus", "lane": "cam"}}
                     for vid, fps in (("slow", 15), ("fast", 30))]})
    choice = choose_variant(d, Envelope({"jpeg"}, 400, 400, 30, 40000, {"bus"}))
    assert choice.variant.id == "fast"
    assert ("slow", "outranked") in choice.rejected
