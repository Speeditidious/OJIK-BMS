import { useTranslation } from "react-i18next";

/** Minimal first-sync hint on how to open the BMZ data directory in-game. */
export function BmzFirstSyncNote() {
  const { t } = useTranslation();
  return <p className="source-note">{t("client.source.bmz.firstSyncNote")}</p>;
}
