"""The deploy is only done when the live page says so.

A deploy that reports success while the site still serves the previous bundle is
the same failure as a skipped collection, one layer further down. These tests
drive the post-deploy read with a doctored live value.
"""

from __future__ import annotations

from agx_research.ops import skip_report, verify_deploy


def test_a_live_page_serving_the_published_session_passes(capsys):
    exit_code = verify_deploy.verify("2026-12-10", "2026-12-10")

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "::notice::" in out
    assert "2026-12-10" in out


def test_a_live_page_on_an_older_session_fails_naming_both(capsys):
    exit_code = verify_deploy.verify("2026-12-10", "2026-12-09")

    assert exit_code == 1
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "2026-12-09" in out
    assert "2026-12-10" in out


def test_an_unreadable_page_fails_rather_than_passing(capsys):
    exit_code = verify_deploy.verify("2026-12-10", skip_report.UNREACHABLE)

    assert exit_code == 1
    assert "could not be read" in capsys.readouterr().out


def test_a_page_with_no_session_date_fails(capsys):
    exit_code = verify_deploy.verify("2026-12-10", skip_report.MISSING)

    assert exit_code == 1
    assert "no session date" in capsys.readouterr().out


def test_main_refuses_to_run_without_a_published_session(capsys):
    assert verify_deploy.main([]) == 1
    assert "No published session" in capsys.readouterr().err


def test_main_reads_the_live_page(monkeypatch, capsys):
    monkeypatch.setattr(verify_deploy, "live_session", lambda _url: "2026-12-10")
    monkeypatch.setattr(verify_deploy.time, "sleep", lambda _s: None)

    assert verify_deploy.main(["2026-12-10"]) == 0
    assert "::notice::" in capsys.readouterr().out


def test_a_page_that_lags_the_deploy_passes_once_it_catches_up(capsys):
    reads = iter(["2026-12-09", "2026-12-09", "2026-12-10"])
    slept: list[float] = []

    exit_code = verify_deploy.verify_after_deploy(
        "2026-12-10", lambda: next(reads), sleep=slept.append
    )

    assert exit_code == 0
    assert slept == [10.0, 10.0]
    assert "::notice::" in capsys.readouterr().out


def test_a_page_that_never_catches_up_is_still_red(capsys):
    slept: list[float] = []

    exit_code = verify_deploy.verify_after_deploy(
        "2026-12-10", lambda: "2026-12-09", attempts=3, sleep=slept.append
    )

    assert exit_code == 1
    assert len(slept) == 2
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "2026-12-09" in out and "2026-12-10" in out


def test_an_unreadable_page_is_retried_before_it_is_red():
    reads = iter([skip_report.UNREACHABLE, skip_report.UNREACHABLE, "2026-12-10"])

    exit_code = verify_deploy.verify_after_deploy(
        "2026-12-10", lambda: next(reads), sleep=lambda _s: None
    )

    assert exit_code == 0
