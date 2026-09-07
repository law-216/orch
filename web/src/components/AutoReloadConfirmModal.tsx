import { useState } from "react";
import styles from "./AutoReloadConfirmModal.module.css";

interface Props {
  headingId: string;
  heading: string;
  body: string;
  confirmLabel: string;
  pendingLabel: string;
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
  // Defaults to the original auto-reload-specific wording so both existing
  // callers (`ResumeConfirmModal`/`StartRoadmapConfirmModal`) are
  // unaffected; a caller confirming a DIFFERENT real-money action (e.g.
  // Phase 4A M6's "enable provider-metered API usage") supplies its own.
  checkboxLabel?: string;
}

// Shared shape behind BOTH `ResumeConfirmModal` and `StartRoadmapConfirmModal`
// -- resuming and starting a roadmap carry the identical real-provider-call
// safety concern, so they share this one implementation rather than two
// copies of the same checkbox/confirm logic. The checkbox always starts
// UNCHECKED, is local component state only (never persisted across renders,
// storage, or context), and must be re-ticked every time this modal opens --
// see `orch.api.schemas.ResumeRequest.confirm_auto_reload_off`'s docstring
// for why this can never be remembered or defaulted true.
export function AutoReloadConfirmModal({
  headingId,
  heading,
  body,
  confirmLabel,
  pendingLabel,
  onConfirm,
  onCancel,
  submitting,
  submitError,
  checkboxLabel = "I confirm automatic reload / auto-top-up is OFF.",
}: Props) {
  const [confirmed, setConfirmed] = useState(false);

  return (
    <div className={styles.overlay} role="presentation" onClick={onCancel}>
      <div
        className={styles.dialog}
        role="dialog"
        aria-modal="true"
        aria-labelledby={headingId}
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => {
          if (event.key === "Escape") onCancel();
        }}
      >
        <h2 id={headingId} className={styles.heading}>
          {heading}
        </h2>
        <p className={styles.body}>{body}</p>
        <label className={styles.checkboxRow}>
          <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
          {checkboxLabel}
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
            {submitting ? pendingLabel : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
