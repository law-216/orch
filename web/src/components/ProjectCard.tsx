import { Link } from "react-router-dom";
import type { ProjectSummary } from "../api/types";
import { blockerLabel, roadmapStatusMeta } from "../statusMeta";
import { ProgressBar } from "./ProgressBar";
import { StatusBadge } from "./StatusBadge";
import styles from "./ProjectCard.module.css";

function abbreviateRoot(root: string): string {
  const parts = root.split(/[\\/]/).filter(Boolean);
  if (parts.length <= 2) return root;
  return `…\\${parts.slice(-2).join("\\")}`;
}

function relativeTime(iso: string | null): string {
  if (!iso) return "Unavailable";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "Unavailable";
  const diffMs = Date.now() - then;
  const minutes = Math.round(diffMs / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  return `${days}d ago`;
}

export function ProjectCard({ project }: { project: ProjectSummary }) {
  const meta = project.roadmap ? roadmapStatusMeta(project.roadmap.status) : null;

  return (
    <Link to={`/projects/${project.project_id}`} className={styles.card}>
      <div className={styles.header}>
        <span className={styles.name}>{project.name}</span>
        {meta ? <StatusBadge label={meta.label} tone={meta.tone} icon={meta.icon} /> : <StatusBadge label="No roadmap" tone="unknown" />}
      </div>
      <p className={styles.root}>{abbreviateRoot(project.root)}</p>

      {project.roadmap ? (
        <>
          <ProgressBar complete={project.roadmap.stages_complete} total={project.roadmap.stages_total} />
          <p className={styles.stage}>{project.roadmap.current_stage_title}</p>
        </>
      ) : (
        <p className={styles.stage}>No roadmap run yet</p>
      )}

      {project.blockers.length > 0 ? (
        <p className={styles.blocker}>⚠ {project.blockers.map(blockerLabel).join(", ")}</p>
      ) : null}

      <p className={styles.activity}>Last active {relativeTime(project.last_used_at)}</p>
    </Link>
  );
}
