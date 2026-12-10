import { useTranslation } from "react-i18next";
import styles from "./AdjustmentNote.module.css";

/** States, next to a return figure, that the return is computed from raw closes.
 *
 * Every return in the platform routes through `data.adjustments`, which needs a
 * split ratio or a dividend amount. No live feed publishes either, so adjusted
 * close equals raw close everywhere and a split or a dividend reads as a price
 * move. Saying only "unadjusted" would describe the mechanism and hide the
 * consequence, so the wording states what the reader is actually looking at.
 */
export function AdjustmentNote({ className }: { className?: string }) {
  const { t } = useTranslation("common");
  return <p className={[styles.note, className].filter(Boolean).join(" ")}>{t("disclosures.pricesNotAdjusted")}</p>;
}
