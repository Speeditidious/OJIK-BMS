import { useTranslation } from "react-i18next";

import { shortUuid } from "../../lib/bmz-profile";
import { Button } from "../primitives/Button";
import { Dialog } from "../primitives/Dialog";

export interface BmzProfileChangeDialogProps {
  open: boolean;
  oldUuid: string;
  newUuid: string;
  onCancel: () => void;
  onConfirm: () => void;
}

/** Asks the user to confirm syncing a BMZ profile different from the last synced one. */
export function BmzProfileChangeDialog({ open, oldUuid, newUuid, onCancel, onConfirm }: BmzProfileChangeDialogProps) {
  const { t } = useTranslation();
  return (
    <Dialog
      open={open}
      title={t("client.sync.bmzProfile.title")}
      onClose={onCancel}
      closeOnBackdrop={false}
      initialFocusSelector='[data-initial-focus="cancel"]'
      footer={
        <>
          <Button variant="ghost" onClick={onCancel} data-initial-focus="cancel">
            {t("client.sync.bmzProfile.cancel")}
          </Button>
          <Button variant="primary" onClick={onConfirm}>
            {t("client.sync.bmzProfile.confirm")}
          </Button>
        </>
      }
    >
      <p>{t("client.sync.bmzProfile.body")}</p>
      <dl className="bmz-uuid-compare">
        <dt>{t("client.sync.bmzProfile.oldLabel")}</dt>
        <dd className="is-old" title={oldUuid}>{shortUuid(oldUuid)}</dd>
        <dt>{t("client.sync.bmzProfile.newLabel")}</dt>
        <dd title={newUuid}>{shortUuid(newUuid)}</dd>
      </dl>
      <ul className="bmz-profile-notes">
        <li>{t("client.sync.bmzProfile.noteKept")}</li>
        <li>{t("client.sync.bmzProfile.noteStats")}</li>
        <li>{t("client.sync.bmzProfile.noteWrongPath")}</li>
      </ul>
    </Dialog>
  );
}
