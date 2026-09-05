import type { Tone } from "../statusMeta";
import styles from "./StatusBadge.module.css";

export function StatusBadge({ label, tone, icon }: { label: string; tone: Tone; icon?: string }) {
  return (
    <span className={`${styles.badge} ${styles[tone]}`}>
      {icon ? <span aria-hidden="true">{icon}</span> : null}
      <span>{label}</span>
    </span>
  );
}
