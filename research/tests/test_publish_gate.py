"""Stage 4 refuses a bundle whose stage-3 marker is older than the session.

The point of the gate is that a stale bundle cannot reach the page looking
current. These tests drive it with a doctored marker rather than a real run.
"""

from __future__ import annotations

import json

from agx_research.ops import publish_gate, skip_report


def test_a_marker_behind_the_session_withholds_and_names_both_dates():
    verdict = publish_gate.evaluate({"session": "2026-12-09"}, "2026-12-10", run_id="42")

    assert verdict.withheld is True
    assert verdict.payload["status"] == "withheld"
    assert verdict.payload["bundle_session"] == "2026-12-09"
    assert verdict.payload["last_completed_session"] == "2026-12-10"
    assert "2026-12-09" in verdict.reason
    assert "2026-12-10" in verdict.reason


def test_a_marker_on_the_session_publishes():
    verdict = publish_gate.evaluate({"session": "2026-12-10"}, "2026-12-10")

    assert verdict.withheld is False
    assert verdict.payload["status"] == "published"
    assert verdict.payload["reason"] is None


def test_a_missing_marker_withholds_rather_than_guessing():
    verdict = publish_gate.evaluate(None, "2026-12-10")

    assert verdict.withheld is True
    assert "no stage-3 marker" in verdict.reason


def test_a_marker_without_a_session_withholds():
    verdict = publish_gate.evaluate({"generated_at": "2026-12-11T07:00:00Z"}, "2026-12-10")

    assert verdict.withheld is True


def test_the_status_file_is_written_beside_the_bundle(tmp_path):
    path = publish_gate.write_status(
        tmp_path, {"status": "withheld", "bundle_session": "2026-12-09"}
    )

    assert path.name == publish_gate.STATUS_NAME
    assert json.loads(path.read_text(encoding="utf-8"))["bundle_session"] == "2026-12-09"


def test_the_marker_is_read_from_the_bundle_directory(tmp_path):
    (tmp_path / publish_gate.MARKER_NAME).write_text(
        json.dumps({"session": "2026-12-09"}), encoding="utf-8"
    )

    assert publish_gate.read_marker(tmp_path) == {"session": "2026-12-09"}


def test_no_marker_file_reads_as_no_marker(tmp_path):
    assert publish_gate.read_marker(tmp_path) is None


def test_main_withholds_on_a_doctored_bundle_and_leaves_the_run_to_fail(
    tmp_path, monkeypatch, capsys
):
    bundle = tmp_path / "data"
    bundle.mkdir()
    (bundle / publish_gate.MARKER_NAME).write_text(
        json.dumps({"session": "2026-12-09"}), encoding="utf-8"
    )
    output_file = tmp_path / "github_output"
    output_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(skip_report, "current_session", lambda: "2026-12-10")

    exit_code = publish_gate.main([str(bundle), str(output_file)])

    # The publish goes ahead so the page can carry the banner; the run goes red
    # in the guard job that reads this output.
    assert exit_code == 0
    status = json.loads((bundle / publish_gate.STATUS_NAME).read_text(encoding="utf-8"))
    assert status["status"] == "withheld"
    assert status["bundle_session"] == "2026-12-09"
    assert status["last_completed_session"] == "2026-12-10"
    assert "withheld=true" in output_file.read_text(encoding="utf-8")
    assert "::error::" in capsys.readouterr().out


def test_main_publishes_a_current_bundle(tmp_path, monkeypatch):
    bundle = tmp_path / "data"
    bundle.mkdir()
    (bundle / publish_gate.MARKER_NAME).write_text(
        json.dumps({"session": "2026-12-10"}), encoding="utf-8"
    )
    output_file = tmp_path / "github_output"
    output_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(skip_report, "current_session", lambda: "2026-12-10")

    publish_gate.main([str(bundle), str(output_file)])

    status = json.loads((bundle / publish_gate.STATUS_NAME).read_text(encoding="utf-8"))
    assert status["status"] == "published"
    assert "withheld=false" in output_file.read_text(encoding="utf-8")
