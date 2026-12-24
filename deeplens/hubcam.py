#!/usr/bin/env python3
"""hubcam: turns an AWS DeepLens (after AWS ended the service) into a motion camera for the smart home hub.

Runs on the DeepLens itself (Ubuntu 16.04, Python 3.5: no f-strings, standard library plus the OpenCV and numpy
already on the device). Motion is detected here, on the camera, at about 2 frames a second on small greyscale
frames, so the hub and its AI Macs do nothing until something moves.

The hub connects to this program; the camera never connects out. Every request must carry the token from
config.json ("Authorization: Bearer <token>").

  GET /health                      what's running
  GET /snapshot.jpg                the latest frame
  GET /events?after=ID&wait=25     motion events newer than ID (waits up to `wait` seconds for one)
  GET /events/ID.jpg               the snapshot taken for that event

Config: /home/aws_cam/hubcam/config.json  {"token": "...", "port": 8085}
"""

import collections
import hmac
import json
import logging
import os
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("HUBCAM_CONFIG", os.path.join(HERE, "config.json"))
log = logging.getLogger("hubcam")

DEFAULTS = {
    "port": 8085,
    "fps": 2.0,                 # frames examined a second
    "changed_fraction": 0.02,   # share of the picture that must change to count as motion
    "pixel_delta": 25,          # how much brighter or darker (0-255) a spot must get to count as changed
    "min_gap_s": 10,            # at most one event this often
    "keep_events": 60,          # snapshots kept in memory
    "jpeg_quality": 80,
    "max_width": 1280,
}


class Frames(object):
    """The camera: awscam's getLastFrame when the DeepLens software is there, else the MJPEG pipe it writes, else
    the first video device."""

    def __init__(self):
        self.source, self._awscam, self._cap = None, None, None
        try:
            import awscam  # noqa: F401 - present on a DeepLens
            self._awscam = awscam
            self.source = "awscam"
        except ImportError:
            for dev in ("/opt/awscam/out/ch2_out.mjpeg", 0):
                cap = cv2.VideoCapture(dev)
                if cap.isOpened():
                    self._cap, self.source = cap, str(dev)
                    break
        if self.source is None:
            raise RuntimeError("No camera found (awscam, /opt/awscam/out/ch2_out.mjpeg or /dev/video0)")

    def read(self):
        if self._awscam is not None:
            ok, frame = self._awscam.getLastFrame()
        else:
            ok, frame = self._cap.read()
        return frame if ok and frame is not None else None


class Camera(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.frames = Frames()
        self.lock = threading.Condition()
        self.latest_jpeg = None
        self.events = collections.deque(maxlen=cfg["keep_events"])
        self.next_id = int(time.time())          # ids keep growing across restarts
        self.started = time.time()
        self.examined = 0
        self.last_error = None

    def _jpeg(self, frame):
        h, w = frame.shape[:2]
        if w > self.cfg["max_width"]:
            frame = cv2.resize(frame, (self.cfg["max_width"], int(h * self.cfg["max_width"] / w)))
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.cfg["jpeg_quality"]])
        return buf.tobytes() if ok else None

    def run(self):
        background, last_event, period = None, 0.0, 1.0 / self.cfg["fps"]
        while True:
            t0 = time.time()
            try:
                frame = self.frames.read()
                if frame is None:
                    time.sleep(1)
                    continue
                small = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY), (5, 5), 0)
                small = small.astype("float32")
                if background is None:
                    background = small.copy()
                diff = cv2.absdiff(small, background)
                changed = float(np.count_nonzero(diff > self.cfg["pixel_delta"])) / diff.size
                cv2.accumulateWeighted(small, background, 0.05)   # slowly follows light changes
                self.examined += 1
                jpeg = None
                if self.examined % max(1, int(self.cfg["fps"] * 5)) == 0 or self.latest_jpeg is None:
                    jpeg = self._jpeg(frame)                     # refresh the snapshot every ~5 s
                if changed >= self.cfg["changed_fraction"] and t0 - last_event >= self.cfg["min_gap_s"]:
                    jpeg = jpeg or self._jpeg(frame)
                    last_event = t0
                    with self.lock:
                        self.next_id += 1
                        self.events.append({"id": self.next_id, "t": t0, "changed": round(changed, 3), "jpeg": jpeg})
                        self.lock.notify_all()
                    log.info("motion %.1f%%", changed * 100)
                if jpeg:
                    self.latest_jpeg = jpeg
                self.last_error = None
            except Exception as exc:  # keep watching
                self.last_error = "{}: {}".format(type(exc).__name__, exc)
                log.warning("frame: %s", self.last_error)
                time.sleep(2)
            time.sleep(max(0.0, period - (time.time() - t0)))

    def newer(self, after, wait):
        deadline = time.time() + wait
        with self.lock:
            while True:
                found = [e for e in self.events if e["id"] > after]
                left = deadline - time.time()
                if found or left <= 0:
                    return [{"id": e["id"], "t": e["t"], "changed": e["changed"]} for e in found]
                self.lock.wait(left)

    def event_jpeg(self, event_id):
        with self.lock:
            return next((e["jpeg"] for e in self.events if e["id"] == event_id), None)


def make_handler(cam, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "hubcam/1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            given = (self.headers.get("Authorization") or "").replace("Bearer ", "", 1).encode()
            if not hmac.compare_digest(given, token.encode()):
                return self._send(401, {"error": "token required"})
            path, _, query = self.path.partition("?")
            params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            if path == "/health":
                return self._send(200, {"ok": True, "source": cam.frames.source, "uptime_s": int(time.time() - cam.started),
                                        "frames_examined": cam.examined, "events": len(cam.events),
                                        "error": cam.last_error, "version": 1})
            if path == "/snapshot.jpg":
                return self._send(200, cam.latest_jpeg, "image/jpeg") if cam.latest_jpeg else self._send(503, {"error": "no frame yet"})
            if path == "/events":
                try:
                    after, wait = int(params.get("after", 0)), min(30.0, float(params.get("wait", 0)))
                except ValueError:
                    return self._send(400, {"error": "bad after or wait"})
                return self._send(200, {"events": cam.newer(after, wait)})
            if path.startswith("/events/") and path.endswith(".jpg"):
                try:
                    jpeg = cam.event_jpeg(int(path[len("/events/"):-4]))
                except ValueError:
                    jpeg = None
                return self._send(200, jpeg, "image/jpeg") if jpeg else self._send(404, {"error": "no such event"})
            return self._send(404, {"error": "not found"})
    return Handler


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with open(CONFIG) as f:
        cfg = dict(DEFAULTS, **json.load(f))
    if len(cfg.get("token") or "") < 24:
        sys.exit("config.json needs a token of at least 24 characters")
    cam = Camera(cfg)
    threading.Thread(target=cam.run, daemon=True).start()
    log.info("hubcam on port %s, camera %s", cfg["port"], cam.frames.source)
    Server(("0.0.0.0", cfg["port"]), make_handler(cam, cfg["token"])).serve_forever()


if __name__ == "__main__":
    main()
