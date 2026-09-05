import { useState } from "react";
import { useParams } from "react-router-dom";
import { api, ApiError } from "../api/client";
import { useProject, useRoadmap } from "../api/hooks";
import type { ActivityEntry, ProjectDetail, RoadmapRunDetail } from "../api/types";
import { ActionRequiredPanel } from "../components/ActionRequiredPanel";
import { ApprovalPanel } from "../components/ApprovalPanel";
import { BlockerPanel } from "../components/BlockerPanel";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import { PageHeader } from "../components/PageHeader";
import { ProgressBar } from "../components/ProgressBar";
import { ResumeConfirmModal } from "../components/ResumeConfirmModal";
import { RoadmapStage } from "../components/RoadmapStage";
import { StatusBadge } from "../components/StatusBadge";
import { roadmapStatusMeta } from "../statusMeta";
import styles from "./ProjectDetailPage.module.css";

type Tab = "overview" | "roadmap" | "activity" | "providers" | "settings";

const TABS: { id: Tab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "roadmap", label: "Roadmap" },
  { id: "activity", label: "Activity" },
  { id: "providers", label: "Providers" },
  { id: "settings", label: "Settings" },
];

function latestEventSummary(activity: ActivityEntry[], eventTypes: string[]): string | null {
  for (let i = activity.length - 1; i >= 0; i--) {
    if (eventTypes.includes(activity[i].event_type)) return activity[i].summary;
  }
  return null;
}

export function ProjectDetailPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const [tab, setTab] = useState<Tab>("overview");

  const project = useProject(projectId ?? "");

  if (!projectId) {
    return <ErrorState code="MissingProjectId" message="No project id was given in the URL." />;
  }
  if (project.loading && !project.data) {
    return <LoadingState label="Loading project…" />;
  }
  if (project.error) {
    return <ErrorState code={project.error.code} message={project.error.message} onRetry={project.refetch} />;
  }
  if (!project.data) {
    return null;
  }

  const detail = project.data;
  const latestRoadmapSummary = detail.roadmaps.length > 0 ? detail.roadmaps[detail.roadmaps.length - 1] : null;

  return (
    <>
      <PageHeader title={detail.name} subtitle={detail.root} />
      <div role="tablist" aria-label="Project sections" className={styles.tabs}>
        {TABS.map((t) => (
          <button
            key={t.id}
            role="tab"
            aria-selected={tab === t.id}
            className={`${styles.tab} ${tab === t.id ? styles.tabActive : ""}`}
            onClick={() => setTab(t.id)}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === "overview" ? (
        <OverviewTab
          detail={detail}
          projectId={projectId}
          roadmapRunId={latestRoadmapSummary?.roadmap_run_id ?? null}
        />
      ) : null}
      {tab === "roadmap" ? (
        latestRoadmapSummary ? (
          <RoadmapTab projectId={projectId} roadmapRunId={latestRoadmapSummary.roadmap_run_id} />
        ) : (
          <EmptyState title="No roadmap run yet" detail="Start a roadmap run from the CLI to see it here." />
        )
      ) : null}
      {tab === "activity" ? (
        latestRoadmapSummary ? (
          <ActivityTab projectId={projectId} roadmapRunId={latestRoadmapSummary.roadmap_run_id} />
        ) : (
          <EmptyState title="No activity yet" />
        )
      ) : null}
      {tab === "providers" ? (
        <EmptyState title="Not yet available" detail="Provider identity/state is planned for a future milestone." />
      ) : null}
      {tab === "settings" ? (
        <EmptyState title="Not yet available" detail="Project settings are planned for a future milestone." />
      ) : null}
    </>
  );
}

function OverviewTab({
  detail,
  projectId,
  roadmapRunId,
}: {
  detail: ProjectDetail;
  projectId: string;
  roadmapRunId: string | null;
}) {
  const roadmap = useRoadmap(projectId, roadmapRunId);

  const currentStage = roadmap.data
    ? roadmap.data.stages.find((s) => s.stage_id === roadmap.data!.current_stage_id) ?? null
    : null;
  const managerDecision = roadmap.data
    ? latestEventSummary(roadmap.data.activity, ["manager_decision_received", "manager_evaluation_received"])
    : null;
  const workerTask = roadmap.data ? latestEventSummary(roadmap.data.activity, ["worker_task_created"]) : null;
  const workerResult = roadmap.data ? latestEventSummary(roadmap.data.activity, ["worker_result_received"]) : null;
  const testResult = currentStage && currentStage.tests_executed.length > 0 ? currentStage.tests_executed.join(", ") : null;
  const meta = roadmap.data ? roadmapStatusMeta(roadmap.data.status) : null;

  return (
    <div className={styles.overview}>
      <section>
        <h2 className={styles.sectionHeading}>Profile</h2>
        <dl className={styles.factList}>
          <dt>Purpose</dt>
          <dd>{detail.purpose || "Not recorded"}</dd>
          <dt>Type</dt>
          <dd>{detail.project_type || "Not recorded"}</dd>
          <dt>Languages</dt>
          <dd>{detail.languages.length > 0 ? detail.languages.join(", ") : "Not recorded"}</dd>
          <dt>Frameworks</dt>
          <dd>{detail.frameworks.length > 0 ? detail.frameworks.join(", ") : "Not recorded"}</dd>
        </dl>
      </section>

      {roadmapRunId === null ? (
        <EmptyState title="No roadmap run yet" />
      ) : roadmap.error ? (
        <ErrorState code={roadmap.error.code} message={roadmap.error.message} onRetry={roadmap.refetch} />
      ) : roadmap.loading && !roadmap.data ? (
        <LoadingState label="Loading roadmap…" />
      ) : roadmap.data && meta ? (
        <>
          <BlockerPanel blockers={roadmap.data.blockers} />
          <section>
            <h2 className={styles.sectionHeading}>Current status</h2>
            <dl className={styles.factList}>
              <dt>Roadmap status</dt>
              <dd>
                <StatusBadge label={meta.label} tone={meta.tone} icon={meta.icon} />
              </dd>
              <dt>Current stage</dt>
              <dd>{currentStage?.title ?? "Not recorded"}</dd>
              <dt>Progress</dt>
              <dd>
                <ProgressBar
                  complete={roadmap.data.stages.filter((s) => s.status === "complete").length}
                  total={roadmap.data.stages.length}
                />
              </dd>
              <dt>Latest manager decision</dt>
              <dd>{managerDecision ?? "Not recorded"}</dd>
              <dt>Latest worker task</dt>
              <dd>{workerTask ?? "Not recorded"}</dd>
              <dt>Latest worker result</dt>
              <dd>{workerResult ?? "Not recorded"}</dd>
              <dt>Latest test result</dt>
              <dd>{testResult ?? "Not recorded"}</dd>
            </dl>
            {roadmap.data.human_questions.length > 0 ? (
              <p className={styles.pendingAction}>
                Pending human action: {roadmap.data.human_questions.length} question(s) — see the Roadmap tab.
              </p>
            ) : null}
          </section>
        </>
      ) : null}
    </div>
  );
}

function RoadmapTab({ projectId, roadmapRunId }: { projectId: string; roadmapRunId: string }) {
  const roadmap = useRoadmap(projectId, roadmapRunId);
  const [answerSubmitting, setAnswerSubmitting] = useState(false);
  const [answerError, setAnswerError] = useState<string | null>(null);
  const [resumeOpen, setResumeOpen] = useState(false);
  const [resumeSubmitting, setResumeSubmitting] = useState(false);
  const [resumeError, setResumeError] = useState<string | null>(null);
  const [approvalSubmitting, setApprovalSubmitting] = useState(false);
  const [approvalError, setApprovalError] = useState<string | null>(null);

  if (roadmap.loading && !roadmap.data) return <LoadingState label="Loading roadmap…" />;
  if (roadmap.error) return <ErrorState code={roadmap.error.code} message={roadmap.error.message} onRetry={roadmap.refetch} />;
  if (!roadmap.data) return null;

  const view: RoadmapRunDetail = roadmap.data;
  const currentStage = view.stages.find((s) => s.stage_id === view.current_stage_id);

  async function submitAnswers(answers: string[]) {
    setAnswerSubmitting(true);
    setAnswerError(null);
    try {
      await api.answerRoadmap(projectId, roadmapRunId, { answers });
      roadmap.refetch();
    } catch (err) {
      setAnswerError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setAnswerSubmitting(false);
    }
  }

  async function confirmResume() {
    setResumeSubmitting(true);
    setResumeError(null);
    try {
      await api.resumeRoadmap(projectId, roadmapRunId, { confirm_auto_reload_off: true });
      setResumeOpen(false);
      roadmap.refetch();
    } catch (err) {
      setResumeError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setResumeSubmitting(false);
    }
  }

  async function decideApproval(action: "approve" | "reject") {
    if (!view.pending_approval) return;
    setApprovalSubmitting(true);
    setApprovalError(null);
    try {
      const fn = action === "approve" ? api.approveRun : api.rejectRun;
      await fn(projectId, view.pending_approval.run_id, {});
      roadmap.refetch();
    } catch (err) {
      setApprovalError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setApprovalSubmitting(false);
    }
  }

  return (
    <div>
      <BlockerPanel blockers={view.blockers} />

      {view.human_questions.length > 0 ? (
        <ActionRequiredPanel
          stageTitle={currentStage?.title ?? view.current_stage_id}
          questions={view.human_questions}
          onSubmit={submitAnswers}
          submitting={answerSubmitting}
          submitError={answerError}
        />
      ) : null}

      {view.pending_approval ? (
        <ApprovalPanel
          approval={view.pending_approval}
          onApprove={() => decideApproval("approve")}
          onReject={() => decideApproval("reject")}
          submitting={approvalSubmitting}
          submitError={approvalError}
        />
      ) : null}

      <div className={styles.roadmapActions}>
        <StatusBadge {...roadmapStatusMeta(view.status)} />
        <ProgressBar complete={view.stages.filter((s) => s.status === "complete").length} total={view.stages.length} />
        {view.is_resumable ? (
          <button type="button" className={styles.resumeButton} onClick={() => setResumeOpen(true)}>
            Resume
          </button>
        ) : null}
      </div>

      <div className={styles.stageList}>
        {view.stages.map((stage) => (
          <RoadmapStage key={stage.stage_id} stage={stage} />
        ))}
      </div>

      {resumeOpen ? (
        <ResumeConfirmModal
          onConfirm={confirmResume}
          onCancel={() => {
            setResumeOpen(false);
            setResumeError(null);
          }}
          submitting={resumeSubmitting}
          submitError={resumeError}
        />
      ) : null}
    </div>
  );
}

const EVENT_ICON: Record<string, string> = {
  manager_decision_received: "🧭",
  manager_evaluation_received: "🧭",
  worker_task_created: "🛠",
  worker_result_received: "🛠",
  run_succeeded: "✓",
  run_failed: "×",
  run_waiting_for_approval: "!",
};

function ActivityTab({ projectId, roadmapRunId }: { projectId: string; roadmapRunId: string }) {
  const roadmap = useRoadmap(projectId, roadmapRunId);

  if (roadmap.loading && !roadmap.data) return <LoadingState label="Loading activity…" />;
  if (roadmap.error) return <ErrorState code={roadmap.error.code} message={roadmap.error.message} onRetry={roadmap.refetch} />;
  if (!roadmap.data) return null;

  if (roadmap.data.activity.length === 0) {
    return <EmptyState title="No activity recorded yet" />;
  }

  return (
    <ul className={styles.timeline}>
      {[...roadmap.data.activity].reverse().map((entry, index) => (
        <li key={index} className={styles.timelineEntry}>
          <span className={styles.timelineIcon} aria-hidden="true">
            {EVENT_ICON[entry.event_type] ?? "•"}
          </span>
          <div>
            <p className={styles.timelineSummary}>{entry.summary}</p>
            <p className={styles.timelineMeta}>
              <span className="mono">{entry.stage_id}</span> · {entry.event_type.replace(/_/g, " ")} · {entry.at}
            </p>
          </div>
        </li>
      ))}
    </ul>
  );
}
