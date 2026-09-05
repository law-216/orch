import type { PermissionPolicySummarySchema, RoadmapDefinitionSchema } from "../api/types";
import { PermissionSummary } from "./PermissionSummary";
import { ProviderReadiness } from "./ProviderReadiness";
import styles from "./RoadmapReview.module.css";

interface Props {
  definition: RoadmapDefinitionSchema;
  permissions: PermissionPolicySummarySchema | null;
  onReadinessChange: (ready: boolean) => void;
}

// The pre-start human review screen (spec: project/goal/stage list,
// billing safety, providers, permission summary) -- everything here is
// read-only display of data already saved/computed elsewhere; the actual
// "Start Project" action and its required confirmation live in
// `LaunchConfirmModal`, triggered by the wizard shell once
// `onReadinessChange` reports every required provider is ready.
export function RoadmapReview({ definition, permissions, onReadinessChange }: Props) {
  return (
    <div className={styles.review}>
      <h2 className={styles.heading}>{definition.name}</h2>
      <p className={styles.goal}>{definition.goal}</p>

      <h3 className={styles.subheading}>Stages ({definition.stages.length})</h3>
      <ol className={styles.stageList}>
        {definition.stages.map((stage) => (
          <li key={stage.id}>{stage.title}</li>
        ))}
      </ol>

      <h3 className={styles.subheading}>Providers</h3>
      <ProviderReadiness onReadinessChange={onReadinessChange} />

      {permissions ? (
        <>
          <h3 className={styles.subheading}>Permissions</h3>
          <PermissionSummary permissions={permissions} />
        </>
      ) : null}
    </div>
  );
}
