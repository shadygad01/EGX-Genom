"""After a deploy, check the live page is serving the bundle that was published.

A deploy can report success and the site still not update: a stale CDN edge, a
deployment that lands on an older artifact, a step that quietly did nothing. The
skip gate catches that at the next run, which leaves the page wrong for a day.
This is the same read, made straight after the deploy, so the run that published
is the run that says the site did not take it.
"""

from __future__ import annotations

import os
import sys
import time

from agx_research.ops.skip_report import (
    LIVE_BUNDLE_URL,
    MISSING,
    UNREACHABLE,
    cache_busted_url,
    live_session,
)


def verify(published: str, live: str, stream=None) -> int:
    """Compare what this run published against what the site is serving."""
    out = sys.stdout if stream is None else stream
    if live == published:
        print(
            f"::notice::The live page is serving {published}, the session this run published.",
            file=out,
        )
        return 0
    if live == UNREACHABLE:
        print(
            "::error::The deploy reports success but the live page could not be "
            f"read at {LIVE_BUNDLE_URL}, so nothing confirms it is serving "
            f"{published}.",
            file=out,
        )
        return 1
    if live == MISSING:
        print(
            "::error::The deploy reports success but the live page carries no "
            f"session date; this run published {published}.",
            file=out,
        )
        return 1
    print(
        f"::error::The deploy reports success but the live page is serving {live} "
        f"while this run published {published}.",
        file=out,
    )
    return 1


def verify_after_deploy(
    published: str,
    fetch,
    *,
    attempts: int = 12,
    interval: float = 10.0,
    sleep=time.sleep,
    stream=None,
) -> int:
    """Poll the live page before calling the deploy failed.

    Pages propagation is asynchronous: for seconds to a couple of minutes after
    a good deploy the published JSON still carries the previous session, and a
    transient network error looks the same as a stale site. Failing on the first
    read would red a healthy run, and an alarm that cries wolf is worse than no
    alarm. Twelve reads ten seconds apart covers about two minutes; the final
    answer is still red.
    """
    live = None
    for attempt in range(1, attempts + 1):
        live = fetch()
        if live == published:
            break
        if attempt < attempts:
            sleep(interval)
    return verify(published, live, stream)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or not args[0]:
        print("::error::No published session was given to verify against.", file=sys.stderr)
        return 1
    published = args[0]
    url = cache_busted_url(run_id=os.environ.get("GITHUB_RUN_ID"))
    return verify_after_deploy(published, lambda: live_session(url))


if __name__ == "__main__":
    raise SystemExit(main())
