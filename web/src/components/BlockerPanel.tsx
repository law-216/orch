import { blockerLabel } from "../statusMeta";
import styles from "./BlockerPanel.module.css";

// Renders each STRUCTURED blocker type Orch's backend reports (see
// `orch.roadmap_state.RoadmapStatus.blocker`/`classify_stage_failure_blocker`:
// human / approval / provider / capability / convergence / rollback /
// execution / verification / manager_cannot_proceed) as its own distinct
// entry -- never inferred from free-text, only from this finite,
// backend-owned vocabulary. `errorMessage`, when given, is the manager's
// own bounded reason (`RoadmapRunDetail.error_message`) -- rendered
// verbatim as supporting detail under the structured label, never used to
// pick the label itself.
export function BlockerPanel({ blockers, errorMessage }: { blockers: string[]; errorMessage?: string }) {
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
      {errorMessage ? <p className={styles.detail}>{errorMessage}</p> : null}
    </div>
  );
}
