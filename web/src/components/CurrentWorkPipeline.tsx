import styles from "./CurrentWorkPipeline.module.css";

export type PipelinePhase = "manager" | "worker" | "execution" | "tests" | "review";

const PHASES: { id: PipelinePhase; label: string }[] = [
  { id: "manager", label: "Manager" },
  { id: "worker", label: "Worker" },
  { id: "execution", label: "Execution" },
  { id: "tests", label: "Tests" },
  { id: "review", label: "Review" },
];

// A compact, honest pipeline strip -- highlights `currentPhase` ONLY when
// the caller passed one derived from real, structured backend data (see
// `deriveCurrentPhase` in `ProjectDetailPage.tsx`); `null` renders every
// phase as plain/inactive rather than guessing. Never infers a phase from
// arbitrary free-text.
export function CurrentWorkPipeline({ currentPhase }: { currentPhase: PipelinePhase | null }) {
  return (
    <ol className={styles.pipeline} aria-label="Current orchestration phase">
      {PHASES.map((phase, index) => (
        <li key={phase.id} className={`${styles.phase} ${currentPhase === phase.id ? styles.active : ""}`}>
          <span className={styles.dot} aria-hidden="true" />
          <span>{phase.label}</span>
          {index < PHASES.length - 1 ? <span className={styles.connector} aria-hidden="true" /> : null}
        </li>
      ))}
    </ol>
  );
}
