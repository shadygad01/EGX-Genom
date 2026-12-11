"""What a run that collected nothing has to say, and when it has to fail.

`deploy-pages.yml`'s gate decides whether a run collects anything. When it
decides no, every later step is skipped, and the workflow used to conclude
success having executed nothing at all: a green tick over a page that may be a
session behind, which is the shape that hid for five days.

The check reads the LIVE page, not the bundle in the repo. The repo copy only
says what this workflow would publish; a deploy that failed, or one that
reported success without landing, leaves the two disagreeing, and the site is
what the reader sees.

The judgement lives here rather than in a shell heredoc so the failure half can
be tested against a doctored response instead of waiting for a bad day. A run
that skipped because the live page already carries the last completed session is
a warning, not a success: it shows in the run list without failing a legitimate
duplicate. A page that is behind, or one that cannot be read at all, is an error.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from urllib.request import Request, urlopen

LIVE_BUNDLE_URL = "https://shadygad01.github.io/EGX-Genom/data/holdings_valuation.json"

MISSING = "missing"
UNREACHABLE = "unreachable"


def live_session(url: str = LIVE_BUNDLE_URL, timeout: int = 30) -> str:
    """The session the live page is serving, or a named failure.

    `missing` means the page answered but carried no `as_of`; `unreachable`
    means it could not be read at all. They are kept apart because one is a bad
    artifact and the other is a site that may not be up.
    """
    request = Request(url, headers={"User-Agent": "agx-skip-gate", "Cache-Control": "no-cache"})
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URL
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return UNREACHABLE
    return payload.get("as_of") or MISSING


@dataclass(frozen=True)
class Verdict:
    """Whether a skip may stand, and the line the run reports for it."""

    ok: bool
    # "warning" when there was nothing to collect, "error" when the page is
    # behind or unreadable. A warning shows in the Actions run list; a notice
    # does not.
    level: str
    message: str


def assess(published: str, session: str) -> Verdict:
    if published == UNREACHABLE:
        return Verdict(
            False,
            "error",
            f"Could not read the live page at {LIVE_BUNDLE_URL}. The site may be "
            f"down, or the last deploy did not land, so nothing here can confirm "
            f"what it is serving against the last completed session {session}.",
        )
    if published == MISSING:
        return Verdict(
            False,
            "error",
            "The live page answered but carries no session date, so nothing says "
            f"which session it is serving; the last completed session is {session}.",
        )
    if published != session:
        return Verdict(
            False,
            "error",
            f"Collected nothing: the live page is on {published} while the last "
            f"completed session is {session}, so the site is a session behind.",
        )
    return Verdict(
        True,
        "warning",
        f"Collected nothing because the live page already carries {session}; "
        "nothing to do.",
    )


def report(published: str, session: str, stream=None) -> int:
    """Print the verdict for the run log and return the process exit code."""
    out = sys.stdout if stream is None else stream
    verdict = assess(published, session)
    print(f"live_session={published} last_completed_session={session}", file=out)
    print(f"::{verdict.level}::{verdict.message}", file=out)
    return 0 if verdict.ok else 1


def current_session() -> str:
    """The last session the exchange has completed, in Cairo terms."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from agx_research.collectors.egx_prices import last_completed_session

    return last_completed_session(datetime.now(ZoneInfo("Africa/Cairo"))).isoformat()


def cache_busted_url(url: str = LIVE_BUNDLE_URL, run_id: str | None = None) -> str:
    """The live URL with the run id on the query string.

    Pages sits behind a CDN that will happily serve the previous run's JSON to
    the next run's check; the query string is what makes each run read the page
    as it is now rather than as it was cached.
    """
    if not run_id:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}run={run_id}"


def main() -> int:
    import os

    url = cache_busted_url(run_id=os.environ.get("GITHUB_RUN_ID"))
    return report(live_session(url), current_session())


if __name__ == "__main__":
    raise SystemExit(main())
