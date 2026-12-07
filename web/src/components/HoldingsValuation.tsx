import { useTranslation } from "react-i18next";
import { Badge, type BadgeVariant } from "./primitives/Badge";
import { Card } from "./primitives/Card";
import { EmptyState, ErrorState, LoadingState } from "./primitives/States";
import { useArtifact } from "../hooks/useArtifact";
import type { HoldingsValuationRow } from "../types";
import styles from "./HoldingsValuation.module.css";

const QUALITY_VARIANT: Record<string, BadgeVariant> = {
  ok: "positive",
  partial: "warning",
  insufficient: "negative",
};

const POSITION_VARIANT: Record<string, BadgeVariant> = {
  below_model_range: "positive",
  inside_model_range: "neutral",
  above_model_range: "warning",
};

function money(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return value.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function multiple(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return value.toFixed(2);
}

function percent(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${value > 0 ? "+" : ""}${value.toFixed(1)}%`;
}

/** The investor's own book, one row per holding: what he pays, what the
 * reported fundamentals say, the model's fair-value range, and -- explicitly --
 * where the data is too weak to publish a value at all. Rows are ranked by
 * margin of safety; a row without one sorts last rather than being hidden. */
export function HoldingsValuation() {
  const { t } = useTranslation("portfolio");
  const { data, loading, error } = useArtifact((provider) => provider.getHoldingsValuation());

  if (loading && !data) return <LoadingState />;
  if (error) return <ErrorState detail={error.message} />;
  if (!data || data.rows.length === 0) {
    return (
      <Card title={t("holdingsValuation.title")}>
        <EmptyState title={t("holdingsValuation.emptyTitle")} detail={t("holdingsValuation.emptyDetail")} />
      </Card>
    );
  }

  // A published artifact can be older than this bundle (a code deploy lands
  // before the next pipeline run), so every price-date field is optional and
  // the table falls back to the run date rather than failing to render.
  const priceDates = data.price_dates ?? null;

  return (
    <Card
      title={t("holdingsValuation.title")}
      subtitle={t("holdingsValuation.subtitle", {
        from: priceDates?.earliest ?? data.as_of,
        to: priceDates?.latest ?? data.as_of,
        priced: priceDates?.holdings_priced ?? data.rows.length,
        session: priceDates?.last_session ?? data.as_of,
        pe: data.market_multiples.price_to_earnings ?? "—",
        pb: data.market_multiples.price_to_book ?? "—",
      })}
    >
      {priceDates !== null && priceDates.holdings_behind_last_session > 0 && (
        <p className={styles.warning}>
          {t("holdingsValuation.priceLag", {
            count: priceDates.holdings_behind_last_session,
            priced: priceDates.holdings_priced,
            session: priceDates.last_session,
          })}
        </p>
      )}
      <div className={styles.tableWrap}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>{t("holdingsValuation.columns.rank")}</th>
              <th>{t("holdingsValuation.columns.holding")}</th>
              <th>{t("holdingsValuation.columns.price")}</th>
              <th>{t("holdingsValuation.columns.weight")}</th>
              <th>{t("holdingsValuation.columns.pe")}</th>
              <th>{t("holdingsValuation.columns.pb")}</th>
              <th>{t("holdingsValuation.columns.yield")}</th>
              <th>{t("holdingsValuation.columns.fairValue")}</th>
              <th>{t("holdingsValuation.columns.marginOfSafety")}</th>
              <th>{t("holdingsValuation.columns.quality")}</th>
            </tr>
          </thead>
          <tbody>
            {data.rows.map((row: HoldingsValuationRow) => (
              <tr key={row.ticker}>
                <td>{row.rank}</td>
                <td>
                  <span className={styles.ticker}>{row.ticker}</span>
                  <span className={styles.name}>{row.name_en ?? ""}</span>
                </td>
                <td>
                  {money(row.price)}
                  <span className={styles.sub}>{row.price_date ?? ""}</span>
                </td>
                <td>
                  {row.weight_pct === null ? "—" : `${row.weight_pct.toFixed(1)}%`}
                  {row.weight_source === "assumed" && (
                    <Badge variant="neutral" title={t("holdingsValuation.assumedWeight")}>
                      {t("holdingsValuation.assumed")}
                    </Badge>
                  )}
                </td>
                <td>{multiple(row.price_to_earnings)}</td>
                <td>{multiple(row.price_to_book)}</td>
                <td>{row.dividend_yield_pct === null ? "—" : `${row.dividend_yield_pct.toFixed(1)}%`}</td>
                <td>
                  {row.fair_value === null ? (
                    <span className={styles.sub}>
                      {row.bear_case !== null && row.bull_case !== null
                        ? `${money(row.bear_case)} – ${money(row.bull_case)}`
                        : t("holdingsValuation.withheld")}
                    </span>
                  ) : (
                    <>
                      {money(row.fair_value)}
                      <span className={styles.sub}>
                        {money(row.bear_case)} – {money(row.bull_case)}
                      </span>
                    </>
                  )}
                </td>
                <td>
                  {row.fair_value !== null && percent(row.margin_of_safety_pct)}
                  {row.fair_value !== null && row.position_vs_model_range && (
                    <Badge variant={POSITION_VARIANT[row.position_vs_model_range]}>
                      {t(`holdingsValuation.position.${row.position_vs_model_range}`)}
                    </Badge>
                  )}
                  {/* A withheld row has no margin to report. Saying where the
                      price sits inside the model range is the honest thing
                      that column can still say, worded so it cannot be read as
                      a margin of safety. */}
                  {row.fair_value === null && row.price_position_vs_model_range && (
                    <Badge variant={POSITION_VARIANT[row.price_position_vs_model_range]}>
                      {t(`holdingsValuation.pricePosition.${row.price_position_vs_model_range}`)}
                    </Badge>
                  )}
                </td>
                <td>
                  <Badge variant={QUALITY_VARIANT[row.quality]}>
                    {t(`holdingsValuation.quality.${row.quality}`)}
                  </Badge>
                  {row.quality_reasons.length > 0 && (
                    <span className={styles.reasons}>{row.quality_reasons.join(" · ")}</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className={styles.note}>{t("holdingsValuation.note")}</p>
    </Card>
  );
}
