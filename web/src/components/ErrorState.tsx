import styles from "./States.module.css";

// Renders exactly `code`/`message` from an `ApiError` (see
// `api/client.ts`) -- never a raw stack trace or response body. The
// backend's own error envelope (`orch/api/errors.py`) guarantees `message`
// is always human-readable text, never a leaked traceback/secret/env var.
export function ErrorState({
  code,
  message,
  onRetry,
}: {
  code: string;
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div className={`${styles.wrapper} ${styles.error}`} role="alert">
      <p className={styles.title}>Something went wrong</p>
      <p className={styles.detail}>
        <span className="mono">{code}</span>: {message}
      </p>
      {onRetry ? (
        <button type="button" className={styles.retryButton} onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
  );
}
