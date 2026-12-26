"""Self-check for the blank-screen logic: python test_engine.py  (no lights or screen needed)"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np

import engine

BRIGHT = np.full((40, 100, 4), 200, np.uint8)
BLACK = np.zeros((40, 100, 4), np.uint8)
CLOCK = BLACK.copy()
CLOCK[0, :50] = 255     # lit, but outside the zones
screen = {"image": BRIGHT, "error": False}
sent, posts = [], []


class FakeCapture:
    def __init__(self, *_):
        self.last = None

    def grab(self, timeout_ms):
        if screen["error"]:
            raise engine.CaptureError("locked")
        if screen["image"] is self.last:    # like Windows: silent while nothing changes
            time.sleep(min(timeout_ms, 50) / 1000)
            return None
        self.last = screen["image"]
        return self.last

    def close(self):
        pass


class FakeDevice:
    failing = False

    def __init__(self, ip, sku=None):
        self.ip = ip

    def turn(self, on): sent.append("turn")
    def brightness(self, v): pass
    def dreamview(self, on): sent.append(on)
    def segments(self, colors): sent.append("colors")


class Webhook(BaseHTTPRequestHandler):
    def do_POST(self):
        posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["active"])
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_): pass


def until(condition, seconds=5):
    end = time.time() + seconds
    while not condition():
        assert time.time() < end, (e.status, e.error, sent[-5:], posts)
        time.sleep(0.02)


assert not engine.is_blank(CLOCK) and engine.is_blank(BLACK)
r, g, b = engine.zone_color(BRIGHT, {"x": 0.99, "y": 0.99, "w": 0.01, "h": 0.01}, 1.3)
assert round(r) == round(g) == round(b) == 200

# upright bars: sections 3,4,5 on the left and 0,1,2 on the right, bottom to top
SIDES = np.zeros((90, 100, 4), np.uint8)
SIDES[60:, :50], SIDES[:30, 50:] = 100, 200     # bottom left, top right
lit = [round(engine.zone_color(SIDES, s, 1.0)[0]) for s in engine.generate_upright_segments([3, 4, 5, 0, 1, 2])]
assert lit == [0, 0, 200, 100, 0, 0], lit

# "enter DreamView mode" makes the lights blink, so repeats must not reach them
real = engine.GoveeDevice("127.0.0.1")
packets = []
real._sock.close()
real._sock = type("Sock", (), {"sendto": lambda self, data, addr: packets.append(data)})()
real.dreamview(True); real.dreamview(True)
assert len(packets) == 1
real.dreamview(False); real.dreamview(True)
assert len(packets) == 3, "taking the lights back must switch the mode on again"

server = HTTPServer(("127.0.0.1", 0), Webhook)
threading.Thread(target=server.serve_forever, daemon=True).start()
engine.ScreenCapture, engine.GoveeDevice = FakeCapture, FakeDevice
e = engine.SyncEngine()
e.cfg = dict(engine.DEFAULTS, blank_release_sec=0.5, ha_webhook=f"http://127.0.0.1:{server.server_port}/",
             devices=[{"ip": "x", "segments": engine.generate_segments(6, range(6), 0.6, 0.4)}])
e.start()
until(lambda: posts == [True] and "colors" in sent)

time.sleep(1); sent.clear(); time.sleep(1)
assert len(sent) <= 8, f"a still picture must not keep sending: {sent}"

screen["image"] = CLOCK; time.sleep(1.2)
assert posts == [True], "something is on screen, keep the lights"

for blank in ({"image": BLACK}, {"error": True}):       # black picture, then locked screen
    posts.clear(); screen.update(blank)
    until(lambda: posts == [False] and sent[-1] is False)
    sent.clear(); time.sleep(1)
    assert not sent, f"released lights must be left alone: {sent}"
    screen.update(image=BRIGHT.copy(), error=False)
    until(lambda: posts == [False, True] and "turn" in sent)

e.stop()
until(lambda: posts[-1] is False and sent[-1] is False)
assert e.error is None
print("ok")
