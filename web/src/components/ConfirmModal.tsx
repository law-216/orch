import styles from "./ConfirmModal.module.css";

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
  destructive?: boolean;
}

// A plain Cancel/Confirm dialog -- no checkbox -- for a consequential but
// SINGLE, immediate action (removing a credential, changing the Primary
// Worker). Distinct from `AutoReloadConfirmModal`, which is for a
// persistent safety re-affirmation ("is auto-reload off"), not a one-shot
// confirmation of the action itself.
export function ConfirmModal({
  headingId,
  heading,
  body,
  confirmLabel,
  pendingLabel,
  onConfirm,
  onCancel,
  submitting,
  submitError,
  destructive,
}: Props) {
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
            className={destructive ? styles.destructiveButton : styles.confirmButton}
            disabled={submitting}
            onClick={() => void onConfirm()}
          >
            {submitting ? pendingLabel : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
