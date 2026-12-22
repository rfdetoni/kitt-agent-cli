"""Optional idle-only staging; the existing wake scheduler owns its lifetime."""
from __future__ import annotations

import subprocess
import sys
import time
import threading


class IdleEvolutionWorker:
    def __init__(self, root, idle):
        self.root = str(root)
        self.idle = idle
        self.process = None
        self.next_check = 0.0
        self.deadline = 0.0
        self._closed = False
        self._lock = threading.RLock()

    def tick(self):
        with self._lock:
            if not self._closed:
                self._tick()

    def _tick(self):
        now = time.monotonic()
        if self.process is not None:
            if self.process.poll() is not None:
                self.process = None
            elif now >= self.deadline or not self.idle():
                self._stop_process()
            return
        if now < self.next_check or not self.idle():
            return
        self.next_check = now + 3600
        # Installed, operator-owned Python module only. No workspace import,
        # shell, dynamic command or model-controlled environment parameters.
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-m", "kitt.interface.cli.main", "evolve", "auto", "--root", self.root],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.deadline = now + 900

    def close(self):
        with self._lock:
            self._closed = True
            self._stop_process()

    def _stop_process(self):
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)
