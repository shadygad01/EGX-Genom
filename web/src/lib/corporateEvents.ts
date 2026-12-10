import type { CorporateEvent } from "../types";

/** A corporate action is only a fact about a company when the record carries a
 * structured payload: a split ratio or a dividend amount.
 *
 * Headline-classified events are produced by keyword-matching a news title.
 * They carry `details: {}` by design, and the match can attach a market-wide
 * story to a single ticker -- one such record, "Middle East dividends hit USD
 * 30.2 bn in 3Q as underlying growth holds up", was shown on the dashboard as a
 * DIVIDEND event for EAST. Nothing else supplies a numeric payload while the
 * corporate-action feed is dead (see the `egx_price_composite` and
 * `yahoo_finance` notes in the research catalog), so this module withholds
 * every event that has no payload rather than presenting an inference as a
 * recorded action.
 */
export function isRecordedCorporateAction(event: CorporateEvent): boolean {
  return Object.keys(event.details ?? {}).length > 0;
}

export function recordedCorporateActions<T extends CorporateEvent>(events: T[]): T[] {
  return events.filter(isRecordedCorporateAction);
}
