import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import type { ProjectSummary } from "../api/types";
import { useProjects } from "../api/hooks";
import { PageHeader } from "../components/PageHeader";
import { ProjectsTable } from "../components/ProjectsTable";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import styles from "./ProjectsPage.module.css";

type Filter = "all" | "running" | "attention" | "complete" | "no_roadmap";

const FILTERS: { key: Filter; label: string }[] = [
  { key: "all", label: "All" },
  { key: "running", label: "Running" },
  { key: "attention", label: "Needs attention" },
  { key: "complete", label: "Complete" },
  { key: "no_roadmap", label: "No roadmap" },
];

function matchesFilter(project: ProjectSummary, filter: Filter): boolean {
  switch (filter) {
    case "all":
      return true;
    case "running":
      return project.roadmap?.status === "running";
    case "attention":
      return project.blockers.length > 0;
    case "complete":
      return project.roadmap?.status === "project_complete";
    case "no_roadmap":
      return project.roadmap === null;
    default:
      return true;
  }
}

export function ProjectsPage() {
  const { data, error, loading, refetch } = useProjects();
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<Filter>("all");

  const filtered = useMemo(() => {
    if (!data) return [];
    const query = search.trim().toLowerCase();
    return data.filter((p) => {
      if (!matchesFilter(p, filter)) return false;
      if (!query) return true;
      return p.name.toLowerCase().includes(query) || p.root.toLowerCase().includes(query);
    });
  }, [data, search, filter]);

  return (
    <>
      <PageHeader
        title="Projects"
        subtitle={data ? `${data.length} registered` : undefined}
        actions={
          <Link to="/projects/new" className={styles.newProjectButton}>
            + New Project
          </Link>
        }
      />
      {loading && !data ? <LoadingState label="Loading projects…" /> : null}
      {error ? <ErrorState code={error.code} message={error.message} onRetry={refetch} /> : null}
      {!error && data && data.length === 0 ? (
        <EmptyState
          title="Welcome to Orch"
          detail="Create your first project to get started."
          action={
            <Link to="/projects/new" className={styles.newProjectButton}>
              + New Project
            </Link>
          }
        />
      ) : null}
      {!error && data && data.length > 0 ? (
        <>
          <div className={styles.toolbar}>
            <input
              type="search"
              className={styles.search}
              placeholder="Search by name or path…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              aria-label="Search projects"
            />
            <div className={styles.filters} role="group" aria-label="Filter projects">
              {FILTERS.map((f) => (
                <button
                  key={f.key}
                  type="button"
                  className={`${styles.chip} ${filter === f.key ? styles.chipActive : ""}`}
                  aria-pressed={filter === f.key}
                  onClick={() => setFilter(f.key)}
                >
                  {f.label}
                </button>
              ))}
            </div>
          </div>
          {filtered.length > 0 ? (
            <ProjectsTable projects={filtered} />
          ) : (
            <EmptyState title="No matching projects" detail="Try a different search term or filter." />
          )}
        </>
      ) : null}
    </>
  );
}
