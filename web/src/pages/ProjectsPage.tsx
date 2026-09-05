import { useProjects } from "../api/hooks";
import { PageHeader } from "../components/PageHeader";
import { ProjectCard } from "../components/ProjectCard";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import styles from "./ProjectsPage.module.css";

export function ProjectsPage() {
  const { data, error, loading, refetch } = useProjects();

  return (
    <>
      <PageHeader title="Projects" subtitle={data ? `${data.length} registered` : undefined} />
      {loading && !data ? <LoadingState label="Loading projects…" /> : null}
      {error ? <ErrorState code={error.code} message={error.message} onRetry={refetch} /> : null}
      {!error && data && data.length === 0 ? (
        <EmptyState title="No projects registered yet" detail="Run 'orch init' in a project directory to get started." />
      ) : null}
      {!error && data && data.length > 0 ? (
        <div className={styles.grid}>
          {data.map((project) => (
            <ProjectCard key={project.project_id} project={project} />
          ))}
        </div>
      ) : null}
    </>
  );
}
