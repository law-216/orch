import { useState } from "react";
import { useParams } from "react-router-dom";
import { api, ApiError } from "../api/client";
import { useProject, useRoadmap } from "../api/hooks";
import type { PollingResult } from "../api/hooks";
import type { ActivityEntry, ProjectDetail, RoadmapRunDetail, RoadmapRunSummary } from "../api/types";
import { ActionRequiredPanel } from "../components/ActionRequiredPanel";
import { ApprovalPanel } from "../components/ApprovalPanel";
import { BlockerPanel } from "../components/BlockerPanel";
import { CurrentWorkPipeline } from "../components/CurrentWorkPipeline";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import { PageHeader } from "../components/PageHeader";
import { ProgressBar } from "../components/ProgressBar";
import { ResumeConfirmModal } from "../components/ResumeConfirmModal";
import { RoadmapStage } from "../components/RoadmapStage";
import { StartRoadmapConfirmModal } from "../components/StartRoadmapConfirmModal";
import { StatusBadge } from "../components/StatusBadge";
import { abbreviateRoot } from "../lib/format";
import { deriveCurrentPhase } from "../lib/pipelinePhase";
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
  const [resumeOpen, setResumeOpen] = useState(false);
  const [resumeSubmitting, setResumeSubmitting] = useState(false);
  const [resumeError, setResumeError] = useState<string | null>(null);
  const [startOpen, setStartOpen] = useState(false);
  const [startSubmitting, setStartSubmitting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);

  const project = useProject(projectId ?? "");
  const latestRoadmapSummary: RoadmapRunSummary | null =
    project.data && project.data.roadmaps.length > 0 ? project.data.roadmaps[project.data.roadmaps.length - 1] : null;
  // Fetched ONCE here and passed down to every tab that needs it, instead
  // of each tab independently polling the same resource (previously up to
  // 3 concurrent 3s polls of the same roadmap run).
  const roadmap = useRoadmap(projectId ?? "", latestRoadmapSummary?.roadmap_run_id ?? null);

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
  const view = roadmap.data;

  async function confirmResume() {
    if (!latestRoadmapSummary) return;
    setResumeSubmitting(true);
    setResumeError(null);
    try {
      await api.resumeRoadmap(projectId!, latestRoadmapSummary.roadmap_run_id, { confirm_auto_reload_off: true });
      setResumeOpen(false);
      roadmap.refetch();
    } catch (err) {
      setResumeError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setResumeSubmitting(false);
    }
  }

  async function confirmStart() {
    setStartSubmitting(true);
    setStartError(null);
    try {
      await api.startRoadmap(projectId!, { confirm_auto_reload_off: true });
      setStartOpen(false);
      project.refetch();
      roadmap.refetch();
    } catch (err) {
      setStartError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setStartSubmitting(false);
    }
  }

  return (
    <>
      <PageHeader
        title={detail.name}
        subtitle={`${detail.purpose || "No purpose recorded"} · ${abbreviateRoot(detail.root)}`}
        actions={
          <>
            {detail.can_start_roadmap ? (
              <button type="button" className={styles.primaryButton} onClick={() => setStartOpen(true)}>
                Start Roadmap
              </button>
            ) : null}
            {view?.is_resumable ? (
              <button type="button" className={styles.primaryButton} onClick={() => setResumeOpen(true)}>
                Resume
              </button>
            ) : null}
          </>
        }
      />

      {view ? (
        <div className={styles.headerStatus}>
          <StatusBadge {...roadmapStatusMeta(view.status)} />
          <ProgressBar
            complete={view.stages.filter((s) => s.status === "complete").length}
            total={view.stages.length}
          />
          <span className={styles.headerStage}>{view.stages.find((s) => s.stage_id === view.current_stage_id)?.title}</span>
        </div>
      ) : null}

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
        <OverviewTab detail={detail} roadmap={roadmap} hasRoadmapRun={latestRoadmapSummary !== null} />
      ) : null}
      {tab === "roadmap" ? (
        latestRoadmapSummary ? (
          <RoadmapTab projectId={projectId} roadmapRunId={latestRoadmapSummary.roadmap_run_id} roadmap={roadmap} />
        ) : (
          <EmptyState title="No roadmap run yet" detail="Start a roadmap run from the CLI to see it here." />
        )
      ) : null}
      {tab === "activity" ? (
        latestRoadmapSummary ? (
          <ActivityTab roadmap={roadmap} />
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

      {resumeOpen && latestRoadmapSummary ? (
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

      {startOpen ? (
        <StartRoadmapConfirmModal
          onConfirm={confirmStart}
          onCancel={() => {
            setStartOpen(false);
            setStartError(null);
          }}
          submitting={startSubmitting}
          submitError={startError}
        />
      ) : null}
    </>
  );
}

function OverviewTab({
  detail,
  roadmap,
  hasRoadmapRun,
}: {
  detail: ProjectDetail;
  roadmap: PollingResult<RoadmapRunDetail | null>;
  hasRoadmapRun: boolean;
}) {
  if (!hasRoadmapRun) {
    return (
      <div className={styles.overview}>
        <ProfileSection detail={detail} />
        <EmptyState title="No roadmap run yet" />
      </div>
    );
  }
  if (roadmap.error) {
    return <ErrorState code={roadmap.error.code} message={roadmap.error.message} onRetry={roadmap.refetch} />;
  }
  if (roadmap.loading && !roadmap.data) {
    return <LoadingState label="Loading overview…" />;
  }
  if (!roadmap.data) return null;

  const view = roadmap.data;
  const currentStage = view.stages.find((s) => s.stage_id === view.current_stage_id) ?? null;
  const managerDecision = latestEventSummary(view.activity, ["manager_decision_received", "manager_evaluation_received"]);
  const workerTask = latestEventSummary(view.activity, ["worker_task_created"]);
  const testsSummary =
    currentStage && currentStage.tests_executed.length > 0 ? currentStage.tests_executed.join(", ") : null;
  const verifiedCount = view.stages.reduce((sum, s) => sum + s.acceptance_verified, 0);
  const acceptanceTotal = view.stages.reduce(
    (sum, s) => sum + s.acceptance_verified + s.acceptance_partial + s.acceptance_unverified,
    0
  );
  const currentPhase = deriveCurrentPhase(view.activity);
  const recentActivity = [...view.activity].reverse().slice(0, 8);

  return (
    <div className={styles.overview}>
      <ProfileSection detail={detail} />

      <BlockerPanel blockers={view.blockers} errorMessage={view.error_message} />

      <section>
        <h2 className={styles.sectionHeading}>Current work</h2>
        <CurrentWorkPipeline currentPhase={currentPhase} />
        <dl className={styles.factList}>
          <dt>Manager</dt>
          <dd>OpenAI / ChatGPT — {managerDecision ?? "No decision recorded yet"}</dd>
          <dt>Worker</dt>
          <dd>Claude — {workerTask ?? "No task recorded yet"}</dd>
        </dl>
      </section>

      <section>
        <h2 className={styles.sectionHeading}>Verification</h2>
        <dl className={styles.factList}>
          <dt>Acceptance criteria</dt>
          <dd>
            {verifiedCount} / {acceptanceTotal} verified
          </dd>
          <dt>Latest tests</dt>
          <dd>{testsSummary ?? "Not recorded"}</dd>
          <dt>Rollback</dt>
          <dd>{currentStage && !currentStage.rollback_complete ? currentStage.rollback_failure_reason || "Incomplete" : "Not needed"}</dd>
        </dl>
      </section>

      <section>
        <h2 className={styles.sectionHeading}>Recent activity</h2>
        {recentActivity.length === 0 ? (
          <p className={styles.muted}>No activity recorded yet.</p>
        ) : (
          <ul className={styles.compactTimeline}>
            {recentActivity.map((entry, index) => (
              <li key={index} className={styles.compactTimelineEntry}>
                <span>{entry.summary}</span>
                <span className={styles.muted}>{entry.at}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function ProfileSection({ detail }: { detail: ProjectDetail }) {
  return (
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
  );
}

function RoadmapTab({
  projectId,
  roadmapRunId,
  roadmap,
}: {
  projectId: string;
  roadmapRunId: string;
  roadmap: PollingResult<RoadmapRunDetail | null>;
}) {
  const [answerSubmitting, setAnswerSubmitting] = useState(false);
  const [answerError, setAnswerError] = useState<string | null>(null);
  const [answerRecorded, setAnswerRecorded] = useState(false);
  const [approvalSubmitting, setApprovalSubmitting] = useState(false);
  const [approvalError, setApprovalError] = useState<string | null>(null);

  if (roadmap.loading && !roadmap.data) return <LoadingState label="Loading roadmap…" />;
  if (roadmap.error) return <ErrorState code={roadmap.error.code} message={roadmap.error.message} onRetry={roadmap.refetch} />;
  if (!roadmap.data) return null;

  const view: RoadmapRunDetail = roadmap.data;
  const currentStage = view.stages.find((s) => s.stage_id === view.current_stage_id);
  const verifiedCount = view.stages.reduce((sum, s) => sum + s.acceptance_verified, 0);
  const completeCount = view.stages.filter((s) => s.status === "complete").length;

  async function submitAnswers(answers: string[]) {
    setAnswerSubmitting(true);
    setAnswerError(null);
    try {
      await api.answerRoadmap(projectId, roadmapRunId, { answers });
      setAnswerRecorded(true);
      roadmap.refetch();
    } catch (err) {
      setAnswerError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setAnswerSubmitting(false);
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
      <div className={styles.roadmapProgressHeader}>
        <span className={styles.roadmapProgressCount}>
          {completeCount} / {view.stages.length} stages complete
        </span>
        <ProgressBar complete={completeCount} total={view.stages.length} />
        <span className={styles.muted}>{verifiedCount} criteria verified</span>
      </div>

      <BlockerPanel blockers={view.blockers} errorMessage={view.error_message} />

      {view.human_questions.length > 0 ? (
        <ActionRequiredPanel
          stageTitle={currentStage?.title ?? view.current_stage_id}
          questions={view.human_questions}
          onSubmit={submitAnswers}
          submitting={answerSubmitting}
          submitError={answerError}
        />
      ) : answerRecorded ? (
        <div className={styles.answerRecorded} role="status">
          <span>Answer recorded.</span>
          {view.is_resumable ? (
            <button type="button" className={styles.linkButton} onClick={() => roadmap.refetch()}>
              Refresh to resume
            </button>
          ) : null}
        </div>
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

      {view.status === "project_complete" ? (
        <div className={styles.projectComplete} role="status">
          Project Complete
        </div>
      ) : null}

      <div className={styles.stageList}>
        {view.stages.map((stage) => (
          <RoadmapStage key={stage.stage_id} stage={stage} />
        ))}
      </div>
    </div>
  );
}

function ActivityTab({ roadmap }: { roadmap: PollingResult<RoadmapRunDetail | null> }) {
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
