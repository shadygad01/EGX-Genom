import { useTranslation } from "react-i18next";
import { useArtifact } from "../../hooks/useArtifact";
import { withheldNotice } from "../../lib/publishStatus";
import styles from "./ProvenanceBanner.module.css";

/** Stage 4 refused to publish this bundle as current: the page is live so the
 * gap is visible, and this is what makes it visible. It names both dates --
 * the session the bundle was built from and the last completed session -- so a
 * reader can see the size of the gap without opening Actions. Absent entirely
 * when the publish went through, or when the bundle predates the gate. */
export function PublishStatusBanner() {
  const { t } = useTranslation("common");
  const status = useArtifact((p) => p.getPublishStatus());

  if (status.loading) return null;
  const notice = withheldNotice(status.data);
  if (notice === null) return null;

  return (
    <div className={styles.banner} role="alert">
      <span className={styles.icon} aria-hidden="true">⚠</span>
      <div>
        <strong className={styles.title}>{t("publishBanner.title")}</strong>
        <span className={styles.detail}>
          {" "}
          {t("publishBanner.detail", {
            bundle: notice.bundleSession,
            session: notice.lastCompletedSession,
          })}
        </span>
      </div>
    </div>
  );
}
