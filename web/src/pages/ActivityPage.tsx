import { useMemo, useState } from "react";
import { useActivity, useProjects } from "../api/hooks";
import { ActivityFeed } from "../components/ActivityFeed";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import { PageHeader } from "../components/PageHeader";
import type { ActivityCategory } from "../lib/activityGrouping";
import { matchesCategory } from "../lib/activityGrouping";
import styles from "./ActivityPage.module.css";

const CATEGORIES: { key: ActivityCategory; label: string }[] = [
  { key: "all", label: "All" },
  { key: "attention", label: "Errors / attention" },
  { key: "stages", label: "Stages" },
  { key: "tests", label: "Tests" },
  { key: "ai", label: "AI / manager-worker" },
  { key: "execution", label: "Execution" },
];

const ACTIVITY_LIMIT = 100;

export function ActivityPage() {
  const [projectId, setProjectId] = useState<string>("");
  const [category, setCategory] = useState<ActivityCategory>("all");

  const projects = useProjects();
  const activity = useActivity({ projectId: projectId || undefined, limit: ACTIVITY_LIMIT });

  const filtered = useMemo(() => {
    if (!activity.data) return [];
    return activity.data.filter((entry) => matchesCategory(entry, category));
  }, [activity.data, category]);

  return (
    <>
      <PageHeader
        title="Activity"
        subtitle={activity.data ? `${activity.data.length} recent event${activity.data.length === 1 ? "" : "s"}` : undefined}
      />

      <div className={styles.toolbar}>
        <select
          className={styles.projectSelect}
          value={projectId}
          onChange={(e) => setProjectId(e.target.value)}
          aria-label="Filter by project"
        >
          <option value="">All Projects</option>
          {(projects.data ?? []).map((p) => (
            <option key={p.project_id} value={p.project_id}>
              {p.name}
            </option>
          ))}
        </select>
        <div className={styles.filters} role="group" aria-label="Filter activity">
          {CATEGORIES.map((c) => (
            <button
              key={c.key}
              type="button"
              className={`${styles.chip} ${category === c.key ? styles.chipActive : ""}`}
              aria-pressed={category === c.key}
              onClick={() => setCategory(c.key)}
            >
              {c.label}
            </button>
          ))}
        </div>
      </div>

      {activity.loading && !activity.data ? <LoadingState label="Loading activity…" /> : null}
      {activity.error ? <ErrorState code={activity.error.code} message={activity.error.message} onRetry={activity.refetch} /> : null}
      {!activity.error && activity.data && activity.data.length === 0 ? (
        <EmptyState title="No activity yet" detail="Orchestration events across your projects will appear here." />
      ) : null}
      {!activity.error && activity.data && activity.data.length > 0 ? (
        filtered.length > 0 ? (
          <ActivityFeed entries={filtered} showProject={projectId === ""} />
        ) : (
          <EmptyState title="No matching events" detail="Try a different filter." />
        )
      ) : null}
    </>
  );
}
