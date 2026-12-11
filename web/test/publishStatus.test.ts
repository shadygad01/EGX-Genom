// Stage 4's publish gate, from the page's side: the banner must say both dates
// when the publish was withheld, and must say nothing at all when it was not.

import { describe, expect, it } from "vitest";
import { withheldNotice } from "../src/lib/publishStatus";
import type { PublishStatus } from "../src/types";

function status(overrides: Partial<PublishStatus> = {}): PublishStatus {
  return {
    status: "published",
    bundle_session: "2026-12-10",
    last_completed_session: "2026-12-10",
    reason: null,
    workflow_run_id: "48739738278",
    generated_at: "2026-12-11T07:52:00+00:00",
    ...overrides,
  };
}

describe("withheldNotice", () => {
  it("says nothing when the publish went through", () => {
    expect(withheldNotice(status())).toBeNull();
  });

  it("says nothing when the bundle predates the gate and carries no record", () => {
    expect(withheldNotice(null)).toBeNull();
  });

  it("names both dates when the publish was withheld", () => {
    const notice = withheldNotice(
      status({
        status: "withheld",
        bundle_session: "2026-12-09",
        last_completed_session: "2026-12-10",
        reason: "Publish withheld: the bundle is on session 2026-12-09 ...",
      }),
    );

    expect(notice).toEqual({ bundleSession: "2026-12-09", lastCompletedSession: "2026-12-10" });
  });

  it("never invents a date it was not given", () => {
    const notice = withheldNotice(
      status({ status: "withheld", bundle_session: "", last_completed_session: "" }),
    );

    expect(notice).toEqual({ bundleSession: "unknown", lastCompletedSession: "unknown" });
  });
});
