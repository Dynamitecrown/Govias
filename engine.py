"""Sync engine: a controllable, threaded wrapper around screen capture +
Govee DreamView output. The GUI drives this; the capture loop runs in a
background thread and never touches the UI (it only updates plain data).
"""
import colorsys
import json
import os
import sys
import threading
import time
import urllib.request

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")   # else numpy reserves memory for every CPU thread
import numpy as np

from capture import BLACK_LEVEL, CaptureError, ScreenCapture, list_monitors
from govee_lan import discover, GoveeDevice
from winutil import DisplayPower, use_e_cores_only

DEFAULTS = {
    "mode": "segments",   # "segments" | "ambient" | "iracing"
    "fps": 30,
    "brightness": 90,
    "smoothing": 0.5,
    "saturation": 1.3,
    "keepalive_sec": 0.5,         # resend the colours this often while the picture stands still
    "monitor_id": None,           # None = primary monitor
    "processing": "gpu",          # "gpu" | "cpu": what shrinks each frame
    "e_cores_only": False,
    "blank_release_sec": 15,      # release the lights after this long with nothing on screen, 0 = never
    "ha_webhook": "",             # Home Assistant webhook URL, told when the lights are in use
    "segment_y": 0.60,
    "segment_h": 0.40,
    "bars_upright": False,        # one bar standing on each side of the screen
    "shift_rpm_fallback": 7500,   # iracing mode: used if the car's value is absent
    "devices": [],   # [{"ip","sku","segments":[{x,y,w,h}...]}]
}


def config_path():
    """Store config next to the EXE when frozen, else next to this file."""
    base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) \
        else os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "config.json")


SIDE_WIDTH = 0.25        # share of the screen width an upright bar follows
BLANK_LIT_SHARE = 0.002  # a screen with fewer lit pixels than this shows "nothing"


def is_blank(image):
    return np.count_nonzero(image[..., :3].max(axis=2) > BLACK_LEVEL) < image[..., 0].size * BLANK_LIT_SHARE


def zone_color(image, rect, saturation):
    """Average colour (r, g, b) of a fractional rect {x,y,w,h}, with a saturation boost."""
    h, w = image.shape[:2]
    x0, y0 = max(0, int(rect["x"] * w)), max(0, int(rect["y"] * h))
    x1, y1 = int((rect["x"] + rect["w"]) * w), int((rect["y"] + rect["h"]) * h)
    region = image[y0:max(y0 + 1, y1), x0:max(x0 + 1, x1), :3]
    if region.size == 0:
        return 0.0, 0.0, 0.0
    b, g, r = (float(c) / 255.0 for c in region.reshape(-1, 3).mean(axis=0))
    hue, sat, val = colorsys.rgb_to_hsv(r, g, b)
    return tuple(c * 255.0 for c in colorsys.hsv_to_rgb(hue, min(1.0, sat * saturation), val))


class HomeAssistantNotifier:
    """Tells a Home Assistant webhook whether the sync is using the lights.

    Repeats "active" every minute, so Home Assistant can take over by itself if
    this PC crashes or loses its network."""

    def __init__(self, url):
        self._url = url
        self._active = False
        self._closing = False
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        if url:
            self._thread.start()

    def set(self, active):
        if active != self._active:
            self._active = active
            self._wake.set()

    def close(self):
        self._active, self._closing = False, True
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=4.0)

    def _run(self):
        while True:
            changed = self._wake.wait(60)
            self._wake.clear()
            closing = self._closing
            if changed or self._active:
                try:
                    body = json.dumps({"active": self._active}).encode()
                    req = urllib.request.Request(self._url, body, {"Content-Type": "application/json"})
                    urllib.request.urlopen(req, timeout=3).close()
                except (OSError, ValueError):
                    pass   # Home Assistant is down: the next heartbeat tries again
            if closing:
                return


def generate_segments(count, order, y, h):
    """Build a `segments` list (indexed by physical segment) where `order` is
    the left-to-right arrangement of segment indices on screen."""
    seg_w = 1.0 / max(1, count)
    segs = [None] * count
    for pos, seg_index in enumerate(order):
        if 0 <= seg_index < count:
            segs[seg_index] = {"x": pos * seg_w, "y": y, "w": seg_w, "h": h}
    # Fill any gaps (in case order was incomplete) so we never send None.
    for i, s in enumerate(segs):
        if s is None:
            segs[i] = {"x": i * seg_w, "y": y, "w": seg_w, "h": h}
    return segs


def generate_upright_segments(order):
    """Like generate_segments, for a bar standing on each side of the screen.
    `order` is the left bar from bottom to top, then the right bar likewise."""
    half = len(order) // 2
    segs = [None] * len(order)
    for x, bar in ((0.0, order[:half]), (1.0 - SIDE_WIDTH, order[half:])):
        for pos, seg_index in enumerate(bar):
            h = 1.0 / len(bar)
            segs[seg_index] = {"x": x, "y": 1.0 - (pos + 1) * h, "w": SIDE_WIDTH, "h": h}
    return segs


class SyncEngine:
    def __init__(self):
        self.cfg = dict(DEFAULTS)
        self.load()
        self._thread = None
        self._stop = threading.Event()
        self.status = "stopped"
        self.preview = {}     # ip -> list[(r,g,b)]
        self.error = None
        self._test_stop = None   # holds a running segment-test stream

    # ── config ──────────────────────────────────────────────────────────────
    def load(self):
        path = config_path()
        if os.path.exists(path):
            try:
                with open(path) as f:
                    self.cfg.update(json.load(f))
            except ValueError:
                pass
        return self.cfg

    def save(self):
        with open(config_path(), "w", encoding="utf-8", newline="\n") as f:
            json.dump(self.cfg, f, indent=2)

    # ── helpers the UI calls ────────────────────────────────────────────────
    @staticmethod
    def list_monitors():
        return list_monitors()

    @staticmethod
    def discover_devices(timeout=2.0):
        return sorted(discover(timeout=timeout), key=lambda d: d.get("ip", ""))

    def primary_device(self):
        if self.cfg["devices"]:
            d = self.cfg["devices"][0]
            return GoveeDevice(d["ip"], d.get("sku"))
        return None

    def segment_count(self):
        if self.cfg["devices"] and self.cfg["devices"][0].get("segments"):
            return len(self.cfg["devices"][0]["segments"])
        return 0

    def _cancel_test(self):
        if self._test_stop:
            self._test_stop.set()
            self._test_stop = None

    def light_one_segment(self, index, count, hold_sec=30.0):
        """Calibration: light a single segment white and HOLD it by streaming
        with keep-alive, so DreamView mode doesn't revert (a single packet makes
        the bar fall back to its default scene). Stays lit until the next test,
        Start, Stop, or until hold_sec elapses."""
        if self.is_running:
            return
        dev = self.primary_device()
        if not dev:
            return
        self._cancel_test()
        stop = threading.Event()
        self._test_stop = stop
        colors = [(0, 0, 0)] * count
        if 0 <= index < count:
            colors[index] = (255, 255, 255)

        def run():
            try:
                dev.turn(True)
                dev.brightness(100)
                end = time.time() + hold_sec
                while not stop.is_set() and time.time() < end:
                    dev.dreamview(True)   # re-arm so the stream stays in DreamView
                    dev.segments(colors)
                    time.sleep(0.4)
            except OSError:
                pass

        threading.Thread(target=run, daemon=True).start()

    # ── run loop ────────────────────────────────────────────────────────────
    @property
    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self.is_running:
            return
        if not self.cfg["devices"]:
            self.error = "No device configured. Discover and set up a device first."
            return
        self._cancel_test()
        self.error = None
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._cancel_test()
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self.status = "stopped"

    def _run(self):
        self.status = "running"
        use_e_cores_only(self.cfg["e_cores_only"])
        ha = HomeAssistantNotifier(self.cfg["ha_webhook"])
        try:
            if self.cfg.get("mode") == "iracing":
                ha.set(True)
                self._run_iracing()
            else:
                self._run_screen(ha)
        except Exception as e:  # surface to the UI rather than dying silently
            self.error = str(e)
        finally:
            ha.close()
            self.status = "stopped"

    def _run_screen(self, ha):
        cfg = self.cfg
        targets = [(GoveeDevice(d["ip"], d.get("sku")), d.get("segments") or [])
                   for d in cfg["devices"]]
        zones = [z for _dev, segs in targets for z in segs]
        smoothing, sat = float(cfg["smoothing"]), float(cfg["saturation"])
        frame_time = 1.0 / max(1, int(cfg["fps"]))
        keepalive = float(cfg["keepalive_sec"])
        release_after = float(cfg["blank_release_sec"])

        cap = None
        display = DisplayPower()
        goal = None           # colours of the last picture, one per zone
        shown = None          # smoothed colours on their way to `goal`
        dark = False          # was the last picture blank?
        synced = False        # do we hold the lights?
        blank_since = None    # when the screen last went blank
        last_arm = 0.0

        try:
            while not self._stop.is_set():
                t0 = time.monotonic()
                image, unavailable = None, False
                moving = synced and shown is not None and np.abs(goal - shown).max() >= 0.5
                try:
                    if cap is None:
                        cap = ScreenCapture(cfg["monitor_id"], cfg["processing"], zones)
                    # Sleeps inside Windows until the picture changes.
                    image = cap.grab(int(frame_time * 1000) if moving else 500)
                except CaptureError:
                    # Locked, monitor gone or resolution change: rebuild it below.
                    unavailable = True
                    if cap:
                        cap.close()
                        cap = None

                if image is not None:
                    goal = np.array([zone_color(image, z, sat) for z in zones])
                    dark = is_blank(image)
                if dark or unavailable or not display.on:
                    blank_since = blank_since or t0
                else:
                    blank_since = None

                nothing = not display.on or (blank_since is not None and t0 - blank_since >= release_after)
                if release_after > 0 and nothing:
                    if synced:
                        for dev, _segs in targets:
                            dev.dreamview(False)
                    synced = False
                    ha.set(False)
                    self.status = "released (nothing on screen)"
                    self.preview = {}
                    self._stop.wait(2.0 if unavailable else 0.5)
                    continue

                if unavailable:
                    self._stop.wait(1.0)
                    continue
                if goal is None:
                    continue

                if not synced:
                    ha.set(True)
                    for dev, _segs in targets:
                        dev.turn(True)
                        dev.brightness(cfg["brightness"])
                    synced, shown, last_arm = True, goal, 0.0
                elif moving or image is not None:
                    shown = shown * smoothing + goal * (1 - smoothing)

                rearm = t0 - last_arm >= keepalive
                if rearm or moving or image is not None:
                    first = 0
                    for dev, segs in targets:
                        colors = shown[first:first + len(segs)]
                        first += len(segs)
                        if rearm:
                            dev.dreamview(True)
                        dev.segments(colors)
                        self.preview[dev.ip] = [tuple(int(c) for c in rgb) for rgb in colors]
                    if rearm:
                        last_arm = t0

                if any(dev.failing for dev, _segs in targets):
                    # Lights unreachable (network hiccup / wake from sleep):
                    # keep going, retry gently, re-arm DreamView on recovery.
                    self.status = "waiting for lights"
                    last_arm = 0.0
                    if self._stop.wait(0.5):
                        break
                else:
                    self.status = "running"

                self._stop.wait(max(0.0, frame_time - (time.monotonic() - t0)))
        finally:
            display.close()
            if cap:
                cap.close()
            if synced:
                for dev, _segs in targets:
                    dev.dreamview(False)

    def _run_iracing(self):
        """iRacing telemetry mode. Imported lazily so engine.py never requires
        irsdk to be installed just to import."""
        status = [None]
        try:
            import sim_mode
            sim_mode.run(self.cfg, self._stop, self.preview, status)
        except Exception as e:
            status[0] = str(e)
        finally:
            if status[0]:
                self.error = status[0]
