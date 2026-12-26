"""The second process of SCEN-MEDIA-FRAME-DELIVERY-SECOND-PROCESS (not a test module).

usage: python _media_peer.py <port> <lane> <variant>

Subscribes the variant on its own MQTT lane, prints READY once connected, records each frame's
sequence and whether its bytes equal `frame_bytes(sequence)`, and when stdin closes prints one
JSON line: {"sequences": [...], "mismatched": n, "counters": {...}, "waiting": 0|1}.
"""
from __future__ import annotations

import json
import sys
import time


def frame_bytes(seq: int, size: int = 32768) -> bytes:
    body = seq.to_bytes(4, "little") * (size // 4)
    return (b"\xff\xd8" + body)[: size - 2] + b"\xff\xd9"


def main() -> int:
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    port, lane_name, variant = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    lane = MQTTMediaLane("127.0.0.1", port, media_bytes_per_s=2e6,
                         options=MQTTMediaLaneOptions(client_id="mltest-peer"))
    lane.start()
    seqs, bad = [], [0]

    def cb(frame):
        seqs.append(frame.sequence)
        if frame.data != frame_bytes(frame.sequence):
            bad[0] += 1

    sub = lane.subscribe_media(lane_name, variant, cb, max_frame_bytes=65536)
    end = time.monotonic() + 10
    while not lane.is_connected(lane_name) and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.5)                                # the SUBSCRIBE reaches the broker
    print("READY", flush=True)
    sys.stdin.read()                               # the parent closes stdin when it is done
    sub.wait_idle(5)
    out = {"sequences": seqs, "mismatched": bad[0], "counters": sub.counters(),
           "waiting": sub.waiting()}
    sub.close()
    lane.stop()
    print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
