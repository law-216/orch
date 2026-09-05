import type { InitSession } from "../api/types";
import styles from "./InitializationProgress.module.css";

const STEP_LABELS: Record<string, string> = {
  inspecting: "Preparing project…",
  analyzing: "Analyzing project…",
  reconciling: "Incorporating your answers…",
};

interface Props {
  session: InitSession;
  onRetry: () => void;
}

// Named steps only -- NEVER a fake percentage (see this milestone's
// "do not fake granular progress"). `session.retryable` means the
// background AI call this stage was waiting on is no longer tracked as
// active (e.g. the dashboard process restarted) -- analysis/reconciliation
// are read-only and side-effect-free, so simply retrying is always safe.
export function InitializationProgress({ session, onRetry }: Props) {
  const label = STEP_LABELS[session.stage] ?? "Working…";

  return (
    <div className={styles.wrapper} role="status" aria-live="polite">
      <p className={styles.label}>{label}</p>
      {session.retryable ? (
        <div className={styles.retryRow}>
          <p className={styles.hint}>This step was interrupted. It's safe to try again.</p>
          <button type="button" className={styles.retryButton} onClick={onRetry}>
            Retry
          </button>
        </div>
      ) : (
        <div className={styles.spinner} aria-hidden="true" />
      )}
    </div>
  );
}
