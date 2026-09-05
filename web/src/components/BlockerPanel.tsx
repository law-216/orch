import { blockerLabel } from "../statusMeta";
import styles from "./BlockerPanel.module.css";

// Renders each STRUCTURED blocker type Orch's backend reports (see
// `orch.roadmap_state.RoadmapStatus.blocker`: human / approval / provider /
// capability / convergence / rollback / execution) as its own distinct
// entry -- never inferred from free-text, only from this finite,
// backend-owned vocabulary.
export function BlockerPanel({ blockers }: { blockers: string[] }) {
  if (blockers.length === 0) return null;
  return (
    <div className={styles.panel} role="alert">
      <p className={styles.heading}>Blocked</p>
      <ul className={styles.list}>
        {blockers.map((blocker) => (
          <li key={blocker} className={styles.item}>
            <span className={`${styles.dot} ${styles[blocker] ?? ""}`} aria-hidden="true" />
            {blockerLabel(blocker)}
          </li>
        ))}
      </ul>
    </div>
  );
}
