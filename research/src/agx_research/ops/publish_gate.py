"""Stage 4's refusal: never publish a bundle whose stage-3 marker is stale.

Stage 3 writes `stage3_marker.json` beside the bundle it validated, naming the
session the bundle was built from. Stage 4 compares that against the last
completed session before anything reaches the site.

When they disagree the publish is withheld: the bundle is still deployed, but
with a `publish_status.json` that says so and names both dates, and the run goes
red. Leaving the previous page standing silently would be worse, because the
page would look current and nothing anywhere would say otherwise.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

MARKER_NAME = "stage3_marker.json"
STATUS_NAME = "publish_status.json"


@dataclass(frozen=True)
class GateVerdict:
    """Whether the bundle may be published as current, and why not if not."""

    withheld: bool
    reason: str
    payload: dict


def evaluate(
    marker: dict | None,
    last_completed_session: str,
    *,
    run_id: str | None = None,
    generated_at: str | None = None,
) -> GateVerdict:
    bundle_session = (marker or {}).get("session")
    payload = {
        "bundle_session": bundle_session or "unknown",
        "last_completed_session": last_completed_session,
        "workflow_run_id": run_id,
        "generated_at": generated_at,
    }
    if not bundle_session:
        reason = (
            "Publish withheld: this run produced no stage-3 marker, so nothing "
            "says which session the bundle was built from."
        )
        return GateVerdict(True, reason, {**payload, "status": "withheld", "reason": reason})
    if bundle_session != last_completed_session:
        reason = (
            f"Publish withheld: the bundle is on session {bundle_session} while "
            f"the last completed session is {last_completed_session}, so "
            "publishing it would put a page in front of the reader that reads "
            "as current and is not."
        )
        return GateVerdict(True, reason, {**payload, "status": "withheld", "reason": reason})
    return GateVerdict(
        False,
        f"Publishing the bundle built from session {bundle_session}, which is "
        "the last completed session.",
        {**payload, "status": "published", "reason": None},
    )


def read_marker(bundle_dir: Path) -> dict | None:
    path = Path(bundle_dir) / MARKER_NAME
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_status(bundle_dir: Path, payload: dict) -> Path:
    path = Path(bundle_dir) / STATUS_NAME
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    """Run the gate over the bundle in the working directory.

    Always exits 0: the publish itself must go ahead so the page can carry the
    withheld banner. The run goes red in the guard job that reads the
    `withheld` output this writes.
    """
    args = sys.argv[1:] if argv is None else argv
    bundle_dir = Path(args[0]) if args else Path("../web/public/data")
    output_file = args[1] if len(args) > 1 else os.environ.get("GITHUB_OUTPUT")

    from datetime import datetime, timezone

    from agx_research.ops.skip_report import current_session

    marker = read_marker(bundle_dir)
    session = current_session()
    verdict = evaluate(
        marker,
        session,
        run_id=os.environ.get("GITHUB_RUN_ID"),
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    write_status(bundle_dir, verdict.payload)
    print(verdict.reason)
    if verdict.withheld:
        print(f"::error::{verdict.reason}")
    else:
        print(f"::notice::{verdict.reason}")
    if output_file:
        with open(output_file, "a", encoding="utf-8") as handle:
            handle.write(f"withheld={'true' if verdict.withheld else 'false'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
