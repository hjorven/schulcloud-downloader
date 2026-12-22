"""Kleine Helfer für die Ausgabe: Größen, Zeiten und eine Statuszeile im Terminal."""

from __future__ import annotations

import sys
import threading
import time
from typing import TextIO


def human_size(n: int | float | None) -> str:
    if n is None:
        return "?"
    size = float(n)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def files_word(n: int) -> str:
    return "1 Datei" if n == 1 else f"{n} Dateien"


def human_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}:{sec:02d} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d} h"


class SpeedMeter:
    """Geschwindigkeit über die letzten Sekunden, damit die Restzeit nicht springt."""

    def __init__(self, window: float = 5.0):
        self.window = window
        self._samples: list[tuple[float, int]] = []

    def update(self, total_bytes: int, now: float | None = None) -> float:
        now = time.monotonic() if now is None else now
        self._samples.append((now, total_bytes))
        while len(self._samples) > 2 and now - self._samples[0][0] > self.window:
            self._samples.pop(0)
        t0, b0 = self._samples[0]
        return (total_bytes - b0) / (now - t0) if now > t0 else 0.0


class StatusLine:
    """Eine Zeile, die sich im Terminal selbst überschreibt. Ohne Terminal (Datei, Pipe) bleibt sie stumm."""

    def __init__(self, stream: TextIO | None = None):
        self.stream = stream or sys.stderr
        self.enabled = bool(getattr(self.stream, "isatty", lambda: False)())
        self._lock = threading.Lock()
        self._text = ""
        self._last = 0.0

    def update(self, text: str, force: bool = False) -> None:
        if not self.enabled:
            return
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last < 0.1:
                return
            self._last = now
            self._text = text[:110]
            self.stream.write("\r\x1b[2K" + self._text)
            self.stream.flush()

    def println(self, msg: str, stream: TextIO | None = None) -> None:
        """Gibt eine normale Zeile aus und setzt die Statuszeile darunter wieder hin."""
        with self._lock:
            if self.enabled and self._text:
                self.stream.write("\r\x1b[2K")
                self.stream.flush()
            print(msg, file=stream or sys.stdout, flush=True)
            if self.enabled and self._text:
                self.stream.write(self._text)
                self.stream.flush()

    def clear(self) -> None:
        with self._lock:
            if self.enabled and self._text:
                self.stream.write("\r\x1b[2K")
                self.stream.flush()
            self._text = ""
