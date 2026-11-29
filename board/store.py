"""Persistent board state: failures already alarmed and 24 h of device samples
(temperature, battery, CPU and memory).

Survives process restarts. Missing or corrupt file = start clean.
"""
import json
import os
import tempfile
import time
from pathlib import Path

SAMPLE_EVERY = 300      # s between device samples
WINDOW = 86400          # s of device history
SEEN_CAP = 500          # seen failures kept (most recent)


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.seen_failures = set()
        self.device = []
        self.initialized = False
        self._seen_t = {}

    def load(self):
        self.initialized = self.path.exists()
        try:
            data = json.loads(self.path.read_text())
            seen = data.get("seen_failures", [])
            self._seen_t = {k: t for k, t in seen} if seen and isinstance(seen[0], list) else {k: 0 for k in seen}
            self.seen_failures = set(self._seen_t)
            self.device = [d for d in data.get("device", []) if isinstance(d, dict) and "t" in d]
        except (OSError, ValueError, TypeError, AttributeError):
            # corrupt counts as first run: don't vibrate for failures that already exist
            self.seen_failures, self._seen_t, self.device = set(), {}, []
            self.initialized = False

    def save(self):
        now = time.time()
        for k in self.seen_failures:
            self._seen_t.setdefault(k, now)
        self._seen_t = {k: t for k, t in self._seen_t.items() if k in self.seen_failures}
        keep = sorted(self._seen_t.items(), key=lambda kv: (kv[1], kv[0]))[-SEEN_CAP:]
        self._seen_t = dict(keep)
        self.seen_failures = set(self._seen_t)
        data = {"seen_failures": [list(kv) for kv in keep], "device": self.device}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".board-state.")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)
        self.initialized = True

    def add_device_sample(self, t, temp, battery, cpu=None, mem=None):
        """Keeps one sample per SAMPLE_EVERY seconds for WINDOW seconds. True when this one was kept.

        cpu is the average % of all cores since the previous kept sample; mem is % used at time t.
        Samples written before cpu and mem existed have no such keys.
        """
        if self.device and t - self.device[-1]["t"] < SAMPLE_EVERY:
            return False
        self.device.append({"t": int(t), "temp": temp, "battery": battery, "cpu": cpu, "mem": mem})
        self.device = [d for d in self.device if d["t"] >= t - WINDOW]
        return True
