import type { StageSchema } from "../api/types";
import { stageStatusMeta } from "../statusMeta";
import { EvidenceBadge } from "./EvidenceBadge";
import { StatusBadge } from "./StatusBadge";
import styles from "./RoadmapStage.module.css";

// Collapsed by default (native <details>/<summary> -- free keyboard access
// and screen-reader semantics), per the plan's roadmap-visualization spec:
// status icon + title collapsed, full attempt/evidence/acceptance detail on
// expand.
export function RoadmapStage({ stage }: { stage: StageSchema }) {
  const meta = stageStatusMeta(stage.status);

  return (
    <details className={styles.stage}>
      <summary className={styles.summary}>
        <StatusBadge label={meta.label} tone={meta.tone} icon={meta.icon} />
        <span className={styles.title}>{stage.title}</span>
        <span className={styles.meta}>
          {stage.attempts.length} attempt{stage.attempts.length === 1 ? "" : "s"}
        </span>
        {stage.completion_summary ? <span className={styles.summaryText}>{stage.completion_summary}</span> : null}
      </summary>

      <div className={styles.detail}>
        <section>
          <h4 className={styles.sectionHeading}>Acceptance criteria</h4>
          {stage.acceptance_criteria.length === 0 ? (
            <p className={styles.muted}>No acceptance criteria recorded yet.</p>
          ) : (
            <ul className={styles.criteriaList}>
              {stage.acceptance_criteria.map((criterion, index) => (
                <li key={index} className={styles.criterion}>
                  <EvidenceBadge status={criterion.verification_status} />
                  <span>{criterion.criterion}</span>
                  {criterion.summary ? <span className={styles.muted}> — {criterion.summary}</span> : null}
                </li>
              ))}
            </ul>
          )}
          <p className={styles.counts}>
            {stage.acceptance_verified} verified · {stage.acceptance_partial} partial · {stage.acceptance_unverified} unverified
          </p>
        </section>

        <section>
          <h4 className={styles.sectionHeading}>Latest activity</h4>
          <dl className={styles.factList}>
            <dt>Latest manager decision</dt>
            <dd>{stage.latest_manager_decision_kind || "Not recorded"}</dd>
            <dt>Evidence progress</dt>
            <dd>{stage.evidence_progress.replace(/_/g, " ") || "Not recorded"}</dd>
          </dl>
        </section>

        <section>
          <h4 className={styles.sectionHeading}>Attempts</h4>
          {stage.attempts.length === 0 ? (
            <p className={styles.muted}>No attempts recorded yet.</p>
          ) : (
            <ul className={styles.attemptList}>
              {stage.attempts.map((attempt) => (
                <li key={attempt.orchestration_id} className={styles.attempt}>
                  <span className={styles.mono}>#{attempt.attempt_number}</span>
                  <span>{attempt.ended_status || "in progress"}</span>
                  {attempt.outcome_note ? <span className={styles.muted}>{attempt.outcome_note}</span> : null}
                </li>
              ))}
            </ul>
          )}
        </section>

        <section>
          <h4 className={styles.sectionHeading}>Tests executed</h4>
          {stage.tests_executed.length === 0 ? (
            <p className={styles.muted}>Not recorded.</p>
          ) : (
            <ul className={styles.plainList}>
              {stage.tests_executed.map((test) => (
                <li key={test} className={styles.mono}>
                  {test}
                </li>
              ))}
            </ul>
          )}
        </section>

        {!stage.rollback_complete ? (
          <section>
            <h4 className={styles.sectionHeading}>Rollback</h4>
            <p className={styles.muted}>{stage.rollback_failure_reason || "Rollback incomplete."}</p>
          </section>
        ) : null}
      </div>
    </details>
  );
}
