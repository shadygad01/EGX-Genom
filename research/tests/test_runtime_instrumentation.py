"""Runtime instrumentation: memory samples that survive a killed job."""

from __future__ import annotations

import io

from agx_research.runtime.instrumentation import (
    MemoryWatch,
    memory_line,
    peak_rss_mb,
    rss_mb,
)


def test_rss_reads_a_plausible_resident_size():
    value = rss_mb()
    assert value is not None
    assert 1.0 < value < 100_000.0


def test_peak_rss_is_at_least_the_current_size():
    peak = peak_rss_mb()
    current = rss_mb()
    assert peak is not None and current is not None
    # Peak is recorded at page granularity, so allow a small tolerance.
    assert peak >= current - 8.0


def test_memory_line_names_the_label_and_both_figures():
    line = memory_line("stage=collector_execution start")
    assert line.startswith("[memory] stage=collector_execution start")
    assert "rss=" in line and "peak=" in line


def test_watch_prints_samples_until_stopped():
    stream = io.StringIO()
    watch = MemoryWatch(interval_seconds=0.01, stream=stream, label="test")
    watch.start()
    try:
        for _ in range(200):
            if stream.getvalue().count("[memory]") >= 2:
                break
            watch.sample()
    finally:
        watch.stop()

    lines = [line for line in stream.getvalue().splitlines() if line.startswith("[memory]")]
    assert len(lines) >= 2
    assert lines[0].startswith("[memory] test t=")
    assert len(watch.samples) == len(lines)


def test_watch_stops_its_thread():
    watch = MemoryWatch(interval_seconds=0.01, stream=io.StringIO())
    watch.start()
    watch.stop()
    assert watch._thread is not None and not watch._thread.is_alive()
