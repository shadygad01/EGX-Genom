// Stage 4's publish gate (agx_research/ops/publish_gate.py). When the bundle
// the page is serving was built from a session older than the last completed
// one, the deploy still publishes it, but says so: the page must never read as
// current when it is not. Kept as a small pure function so every branch is
// trivial to unit-test.

import type { PublishStatus } from "../types";

export interface WithheldNotice {
  bundleSession: string;
  lastCompletedSession: string;
}

/** What the banner has to say, or null when there is nothing to say.
 *
 * A missing record is not a warning: bundles published before the gate existed
 * carry no publish_status.json, and the page already names its own price date.
 * Only an explicit "withheld" is a claim that the page is behind. */
export function withheldNotice(status: PublishStatus | null): WithheldNotice | null {
  if (status == null) return null;
  if (status.status !== "withheld") return null;
  return {
    bundleSession: status.bundle_session || "unknown",
    lastCompletedSession: status.last_completed_session || "unknown",
  };
}
