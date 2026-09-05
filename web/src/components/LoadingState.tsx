import styles from "./States.module.css";

export function LoadingState({ label = "Loading…" }: { label?: string }) {
  return (
    <div className={styles.wrapper} role="status" aria-live="polite">
      <p className={styles.detail}>{label}</p>
    </div>
  );
}
