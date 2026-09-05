import { useState } from "react";
import styles from "./ResumeConfirmModal.module.css";

interface Props {
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
}

// Mirrors `orch roadmap resume --confirm-auto-reload-off`'s own semantics
// EXACTLY: the checkbox always starts UNCHECKED, is local component state
// only (never persisted to storage/context/the backend across renders),
// and must be re-ticked every single time this modal opens. See
// `orch.api.schemas.ResumeRequest.confirm_auto_reload_off`'s own docstring
// for why this can never be remembered or defaulted true.
export function ResumeConfirmModal({ onConfirm, onCancel, submitting, submitError }: Props) {
  const [confirmed, setConfirmed] = useState(false);

  return (
    <div className={styles.overlay} role="presentation" onClick={onCancel}>
      <div
        className={styles.dialog}
        role="dialog"
        aria-modal="true"
        aria-labelledby="resume-modal-heading"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 id="resume-modal-heading" className={styles.heading}>
          Resume roadmap
        </h2>
        <p className={styles.body}>
          Resuming may make real calls to your configured AI provider(s), which can incur cost. Before continuing,
          confirm that automatic reload / auto-top-up is turned OFF on the relevant account.
        </p>
        <label className={styles.checkboxRow}>
          <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
          I confirm automatic reload / auto-top-up is OFF.
        </label>
        {submitError ? (
          <p className={styles.error} role="alert">
            {submitError}
          </p>
        ) : null}
        <div className={styles.actions}>
          <button type="button" className={styles.cancelButton} onClick={onCancel} disabled={submitting}>
            Cancel
          </button>
          <button
            type="button"
            className={styles.confirmButton}
            disabled={!confirmed || submitting}
            onClick={() => void onConfirm()}
          >
            {submitting ? "Resuming…" : "Resume"}
          </button>
        </div>
      </div>
    </div>
  );
}
