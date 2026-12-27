"""Bounded idle work after Hub setup and the first local ASR decode."""
import http.client
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)


def _local(port, path, snapshot=False):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("status unavailable")
        if snapshot:
            for _ in range(6):
                line = response.readline(262144)
                if line.startswith(b"data:"):
                    return json.loads(line[5:])
            raise ValueError("missing snapshot")
        return json.loads(response.read(65536))
    finally:
        conn.close()


def _idle():
    from core.admin.connections import all_connections

    rt = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if any((rt / name).exists() for name in (
        "uxplay-audio-active", "uxplay-mirroring-active", "intercom-call-active"
    )):
        return False
    music = _local(8091, "/api/music/status?omit_heavy=1")
    if "playing" not in music or any(music.get(k) for k in ("playing", "buffering", "alarm_ringing")):
        return False
    event = _local(8090, "/events?once=1", snapshot=True)
    state = event["status"]
    if state["state"] not in ("idle", "sleeping") or event["alarms"].get("ringing"):
        return False
    if any(state.get(k) for k in ("wake_busy", "uploading", "recognising", "muse_call")):
        return False
    return not any(
        getattr(c, "_client_listening", False)
        or getattr(c, "client_is_speaking", False)
        or getattr(c, "_remote_pcm", None) is not None
        for c in all_connections()
    )


class IdleTrim:
    """Coalesce boot and first decode. Never wait for GC from an audio thread."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.last_decode = 0.0
        self.first = True
        self.pending = False
        self.trim = None
        self.next_allowed = 0.0

    def start(self, trim):
        with self.lock:
            self.trim = trim
            self._schedule()

    @contextmanager
    def decoding(self):
        with self.lock:
            self.active += 1
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            with self.lock:
                self.active -= 1
                self.last_decode = time.monotonic()
                if succeeded and self.first and self.trim:
                    self.first = False
                    self._schedule()

    def _schedule(self):
        if self.pending:
            return
        self.pending = True
        self.deadline = time.monotonic() + 120
        self._arm(8)

    def _arm(self, delay):
        try:
            t = threading.Timer(delay, self._check)
            t.name = "hub-idle-trim"
            t.daemon = True
            t.start()
        except Exception:
            self.pending = False
            log.warning("Hub idle trim timer unavailable")

    def _check(self):
        try:
            idle = _idle()
        except Exception:
            idle = False
        with self.lock:
            now = time.monotonic()
            if now >= self.deadline:
                self.pending = False
                return
            wait = max(self.last_decode + 8, self.next_allowed) - now
            if not idle or self.active or wait > 0:
                self._arm(max(4, wait))
                return
            self.pending = False
            self.next_allowed = now + 31
        # No lock around trim. Decoders continue using the same recognizer.
        try:
            if self.trim():
                log.info("Hub idle trim completed in %.1f ms", (time.monotonic() - now) * 1000)
        except Exception:
            log.warning("Hub idle trim unavailable")


idle_trim = IdleTrim()
