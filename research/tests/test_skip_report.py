"""The skip gate's failure half, tested without waiting for a bad day.

A run that skips is allowed to stand only when the LIVE page already carries the
last completed session. When it is behind, unreadable, or carries no date, the
run must fail and say which, because a green tick over a stale page is the shape
that hid for five days.
"""

from __future__ import annotations

import io

from agx_research.ops import skip_report


def test_a_page_behind_the_session_is_an_error_naming_both_dates(capsys):
    exit_code = skip_report.report("2026-12-09", "2026-12-10")

    assert exit_code == 1
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "2026-12-09" in out
    assert "2026-12-10" in out
    assert "live_session=2026-12-09 last_completed_session=2026-12-10" in out


def test_a_page_already_on_the_session_is_a_warning_not_a_failure(capsys):
    exit_code = skip_report.report("2026-12-10", "2026-12-10")

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "::notice::" not in out
    assert "2026-12-10" in out


def test_an_unreadable_page_is_an_error_not_a_silent_pass():
    verdict = skip_report.assess(skip_report.UNREACHABLE, "2026-12-10")

    assert verdict.ok is False
    assert verdict.level == "error"
    assert skip_report.LIVE_BUNDLE_URL in verdict.message
    assert "2026-12-10" in verdict.message


def test_a_page_with_no_session_date_is_an_error():
    verdict = skip_report.assess(skip_report.MISSING, "2026-12-10")

    assert verdict.ok is False
    assert "no session date" in verdict.message


def test_the_verdict_levels_are_the_ones_the_workflow_relies_on():
    behind = skip_report.assess("2026-12-09", "2026-12-10")
    current = skip_report.assess("2026-12-10", "2026-12-10")

    assert behind.level == "error"
    assert current.level == "warning"


def test_live_session_reads_the_as_of_from_the_page(monkeypatch):
    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _fake_urlopen(_request, timeout=None):
        assert timeout == 5
        return _Response(b'{"as_of": "2026-12-10"}')

    monkeypatch.setattr(skip_report, "urlopen", _fake_urlopen)

    assert skip_report.live_session("https://example.invalid/x.json", timeout=5) == "2026-12-10"


def test_live_session_reports_unreachable_rather_than_a_date(monkeypatch):
    def _boom(_request, timeout=None):
        raise OSError("connection reset")

    monkeypatch.setattr(skip_report, "urlopen", _boom)

    assert skip_report.live_session("https://example.invalid/x.json") == skip_report.UNREACHABLE


def test_live_session_reports_missing_when_the_page_carries_no_date(monkeypatch):
    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(skip_report, "urlopen", lambda *_a, **_k: _Response(b'{"rows": []}'))

    assert skip_report.live_session("https://example.invalid/x.json") == skip_report.MISSING


def test_the_run_id_is_on_the_query_string_so_the_cdn_cannot_answer_from_cache():
    url = skip_report.cache_busted_url("https://example.invalid/x.json", run_id="48740131168")

    assert url == "https://example.invalid/x.json?run=48740131168"
    assert (
        skip_report.cache_busted_url("https://example.invalid/x.json")
        == "https://example.invalid/x.json"
    )
