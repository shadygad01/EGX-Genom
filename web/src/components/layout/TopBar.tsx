import { useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Badge } from "../primitives/Badge";
import { useArtifact } from "../../hooks/useArtifact";
import { useFormatters } from "../../hooks/useFormatters";
import { LanguageToggle } from "./LanguageToggle";
import styles from "./TopBar.module.css";

const PAGE_TITLE_KEYS: Record<string, string> = {
  "/": "nav.cioDesk",
  "/portfolio": "nav.portfolio",
  "/cases": "nav.investmentCases",
  "/monitoring": "nav.monitoring",
  "/market": "nav.market",
  "/research": "nav.research",
  "/knowledge-graph": "nav.knowledgeGraph",
  "/sources": "nav.sourceIntelligence",
  "/settings": "nav.settings",
};

/** Global status strip -- pipeline health, always visible, so a portfolio
 * manager never wonders whether what they're reading is stale.
 *
 * The date shown is the oldest input this page depends on, and it is printed
 * as an absolute date rather than "today". `status.pipeline_run_date` is the
 * research/decision data's as-of date, not the automation's execution
 * timestamp, and it can legitimately be yesterday on a non-trading day. But a
 * pipeline that ran today can still be carrying prices from an earlier
 * session -- the source has not published the latest close -- and a green
 * "Data as of today" above three-day-old prices is a lie in the one place a
 * reader looks first. So when the published price date is older than the run
 * date, the badge shows the price date and turns to the warning state. */
export function TopBar() {
  const { t } = useTranslation("common");
  const { formatDate } = useFormatters();
  const location = useLocation();
  const { data: status } = useArtifact((p) => p.getSystemStatus());
  const { data: holdings } = useArtifact((p) => p.getHoldingsValuation());

  const hasFailures = (status?.failed ?? 0) > 0;
  const runDate = status?.pipeline_run_date ?? null;
  // Same rule as the holdings table: when the published artifact predates the
  // price-date block, read the dates off the rows rather than falling back to
  // the run date, which would put "today" over older prices.
  const priceDate =
    holdings?.price_dates?.latest ??
    holdings?.rows?.map((row) => row.price_date).filter((value): value is string => Boolean(value)).sort().pop() ??
    null;
  const dataDate = priceDate && runDate ? (priceDate < runDate ? priceDate : runDate) : (priceDate ?? runDate);
  const pricesBehindSession = (holdings?.price_dates?.holdings_behind_last_session ?? 0) > 0;
  const titleKey = PAGE_TITLE_KEYS[location.pathname];
  const title = titleKey
    ? t(titleKey)
    : location.pathname.startsWith("/cases/")
      ? t("nav.investmentCaseDetail")
      : t("app.fallbackTitle");

  return (
    <header className={styles.topbar}>
      <span className={styles.title}>{title}</span>
      <div className={styles.status}>
        {status && (
          <>
            <Badge variant={hasFailures || pricesBehindSession ? "warning" : "positive"} dot>
              {hasFailures ? t("topbar.degraded") : t("topbar.nominal")}
            </Badge>
            {dataDate && (
              <span
                className={styles.timestamp}
                title={
                  pricesBehindSession
                    ? t("topbar.pricesBehindSession", { date: priceDate ?? dataDate })
                    : undefined
                }
              >
                {t("topbar.dataAsOf", { time: formatDate(dataDate) })}
              </span>
            )}
          </>
        )}
        <LanguageToggle />
      </div>
    </header>
  );
}
