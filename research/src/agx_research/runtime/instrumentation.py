"""Runtime instrumentation: resident memory and stage progress on stdout.

The hosted runner has shut jobs down mid-run four times without leaving a log
line, so the only way to tell a memory death from a platform cut is to print
memory as the run goes, flushed, often enough that the last line before a kill
still says something. Everything here is deliberately dependency-free and
cheap enough to run inside the pipeline's own thread.
"""

from __future__ import annotations

import os
import sys
import threading
import time


def _page_size() -> int:
    try:
        return os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):  # pragma: no cover - non-POSIX
        return 4096


def rss_mb() -> float | None:
    """Current resident set size in MiB, or None where /proc is unavailable."""
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            fields = handle.read().split()
        return int(fields[1]) * _page_size() / (1024 * 1024)
    except (OSError, IndexError, ValueError):
        return None


def peak_rss_mb() -> float | None:
    """Peak resident set size in MiB for this process, or None if unknown."""
    try:
        import resource
    except ImportError:  # pragma: no cover - non-POSIX
        return None
    try:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (ValueError, OSError):  # pragma: no cover
        return None
    # Linux reports KiB, macOS reports bytes.
    return peak / 1024 if sys.platform != "darwin" else peak / (1024 * 1024)


def memory_line(label: str) -> str:
    """One line, formatted for a GitHub Actions log: label plus both figures."""
    current = rss_mb()
    peak = peak_rss_mb()
    current_text = f"{current:.0f}MB" if current is not None else "unknown"
    peak_text = f"{peak:.0f}MB" if peak is not None else "unknown"
    return f"[memory] {label} rss={current_text} peak={peak_text}"


class MemoryWatch:
    """Print a memory sample on a fixed interval until stopped.

    A run that is killed leaves no traceback, so a sample taken every
    `interval_seconds` is the evidence: if the samples climb monotonically the
    process is accumulating, and if they are flat the kill came from outside.
    """

    def __init__(self, interval_seconds: float = 30.0, stream=None, label: str = "sample"):
        self.interval_seconds = interval_seconds
        self.stream = stream if stream is not None else sys.stdout
        self.label = label
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.started_at = time.monotonic()
        self.samples: list[float | None] = []

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self.sample()

    def sample(self) -> str:
        elapsed = int(time.monotonic() - self.started_at)
        line = memory_line(f"{self.label} t={elapsed}s")
        self.samples.append(rss_mb())
        print(line, file=self.stream, flush=True)
        return line

    def start(self) -> "MemoryWatch":
        self._thread = threading.Thread(target=self._loop, name="memory-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "MemoryWatch":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()
