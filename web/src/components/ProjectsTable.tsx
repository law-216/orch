import { Link } from "react-router-dom";
import type { ProjectSummary } from "../api/types";
import { abbreviateRoot, relativeTime } from "../lib/format";
import { blockerLabel, roadmapStatusMeta } from "../statusMeta";
import { StatusBadge } from "./StatusBadge";
import styles from "./ProjectsTable.module.css";

export function ProjectsTable({ projects }: { projects: ProjectSummary[] }) {
  return (
    <table className={styles.table}>
      <thead>
        <tr>
          <th scope="col">Project</th>
          <th scope="col">Status</th>
          <th scope="col">Roadmap</th>
          <th scope="col">Current Stage</th>
          <th scope="col">Blocker</th>
          <th scope="col">Last Activity</th>
        </tr>
      </thead>
      <tbody>
        {projects.map((project) => {
          const meta = project.roadmap ? roadmapStatusMeta(project.roadmap.status) : null;
          return (
            <tr key={project.project_id} className={styles.row}>
              <td>
                <Link to={`/projects/${project.project_id}`} className={styles.projectLink}>
                  <span className={styles.name}>{project.name}</span>
                  <span className={styles.root}>{abbreviateRoot(project.root)}</span>
                </Link>
              </td>
              <td>
                {meta ? (
                  <StatusBadge label={meta.label} tone={meta.tone} icon={meta.icon} />
                ) : (
                  <StatusBadge label="No roadmap" tone="unknown" />
                )}
              </td>
              <td className="mono">
                {project.roadmap ? `${project.roadmap.stages_complete} / ${project.roadmap.stages_total}` : "—"}
              </td>
              <td>{project.roadmap ? project.roadmap.current_stage_title : "—"}</td>
              <td>
                {project.blockers.length > 0 ? (
                  <span className={styles.blocker}>{project.blockers.map(blockerLabel).join(", ")}</span>
                ) : (
                  <span className={styles.muted}>—</span>
                )}
              </td>
              <td className={styles.muted}>{relativeTime(project.last_used_at)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
