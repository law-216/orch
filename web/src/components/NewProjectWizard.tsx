import { useEffect, useRef, useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { ApiError, api } from "../api/client";
import { useInitSession } from "../api/hooks";
import type { RoadmapDefinitionSchema } from "../api/types";
import { EmptyState } from "./EmptyState";
import { ErrorState } from "./ErrorState";
import { InitializationProgress } from "./InitializationProgress";
import { InitializationQuestion } from "./InitializationQuestion";
import { LaunchConfirmModal } from "./LaunchConfirmModal";
import { LoadingState } from "./LoadingState";
import { ProjectLocationPicker } from "./ProjectLocationPicker";
import { ProjectProfileReview } from "./ProjectProfileReview";
import { RoadmapBuilder } from "./RoadmapBuilder";
import { RoadmapReview } from "./RoadmapReview";
import { WizardSteps } from "./WizardSteps";
import type { WizardStepKey } from "./WizardSteps";
import { useProject } from "../api/hooks";

interface Props {
  sessionId: string | null;
  roadmapMode: boolean;
}

const STAGE_TO_STEP: Record<string, WizardStepKey> = {
  inspecting: "analyze",
  analyzing: "analyze",
  reconciling: "analyze",
  questions: "questions",
  profile_review: "profile",
};

// The wizard shell: owns NO business logic of its own beyond dispatching
// on backend state (see this milestone's "backend authoritative for
// completion status" requirement). On mount with a `sessionId`, it always
// re-fetches the session and renders whatever stage the backend reports --
// refresh-safe by construction. `roadmapMode` covers steps 5-7
// (Roadmap/Review/Launch), which use `project_id` once initialization has
// `completed`, not the init session itself.
export function NewProjectWizard({ sessionId, roadmapMode }: Props) {
  const navigate = useNavigate();
  const sessionPolling = useInitSession(sessionId);
  const session = sessionPolling.data;
  const analysisStarted = useRef(false);

  useEffect(() => {
    if (session && session.stage === "inspecting" && !analysisStarted.current) {
      analysisStarted.current = true;
      void api.beginAnalysis(session.session_id).catch(() => {
        analysisStarted.current = false;
      });
    }
  }, [session]);

  if (!sessionId) {
    return (
      <>
        <WizardSteps currentStep="project" />
        <ProjectLocationPicker onSessionCreated={(newSessionId) => navigate(`/projects/new/${newSessionId}`)} />
      </>
    );
  }

  if (sessionPolling.loading && !session) return <LoadingState label="Loading session…" />;
  if (sessionPolling.error) {
    return (
      <ErrorState code={sessionPolling.error.code} message={sessionPolling.error.message} onRetry={sessionPolling.refetch} />
    );
  }
  if (!session) return null;

  if (roadmapMode) {
    if (session.stage !== "completed" || !session.project_id) {
      return (
        <ErrorState
          code="SessionNotReady"
          message="Finish project initialization before authoring a roadmap."
        />
      );
    }
    return (
      <RoadmapAuthoringFlow
        projectId={session.project_id}
        onLaunched={(projectId) => navigate(`/projects/${projectId}`)}
      />
    );
  }

  switch (session.stage) {
    case "inspecting":
    case "analyzing":
    case "reconciling":
      return (
        <>
          <WizardSteps currentStep={STAGE_TO_STEP[session.stage]} />
          <InitializationProgress session={session} onRetry={() => void api.beginAnalysis(session.session_id).then(() => sessionPolling.refetch())} />
        </>
      );
    case "questions":
      return (
        <>
          <WizardSteps currentStep="questions" />
          <InitializationQuestion
            session={session}
            onSubmitted={() => sessionPolling.refetch()}
            onCancelled={() => navigate("/projects/new")}
          />
        </>
      );
    case "profile_review":
      return (
        <>
          <WizardSteps currentStep="profile" />
          <ProjectProfileReview
            session={session}
            onFinalized={() => sessionPolling.refetch()}
            onCancelled={() => navigate("/projects/new")}
          />
        </>
      );
    case "completed":
      return <Navigate to={`/projects/new/${session.session_id}/roadmap`} replace />;
    case "cancelled":
      return <EmptyState title="Initialization cancelled" detail="No changes were made." />;
    case "failed":
      return (
        <ErrorState
          code="InitializationFailed"
          message={session.error_message || "Initialization failed."}
          onRetry={() => sessionPolling.refetch()}
        />
      );
    default:
      return null;
  }
}

function RoadmapAuthoringFlow({ projectId, onLaunched }: { projectId: string; onLaunched: (projectId: string) => void }) {
  const [savedDefinition, setSavedDefinition] = useState<RoadmapDefinitionSchema | null>(null);
  const [phase, setPhase] = useState<"builder" | "review">("builder");
  const [providerReady, setProviderReady] = useState(false);
  const [launchOpen, setLaunchOpen] = useState(false);
  const [launching, setLaunching] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const project = useProject(projectId);

  async function confirmLaunch() {
    setLaunching(true);
    setLaunchError(null);
    try {
      await api.startRoadmap(projectId, { confirm_auto_reload_off: true });
      setLaunchOpen(false);
      onLaunched(projectId);
    } catch (err) {
      setLaunchError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setLaunching(false);
    }
  }

  if (phase === "builder" || !savedDefinition) {
    return (
      <>
        <WizardSteps currentStep="roadmap" />
        <RoadmapBuilder
          projectId={projectId}
          onSaved={(definition) => {
            setSavedDefinition(definition);
            setPhase("review");
          }}
        />
      </>
    );
  }

  return (
    <>
      <WizardSteps currentStep="review" />
      <RoadmapReview
        definition={savedDefinition}
        permissions={project.data?.permissions ?? null}
        onReadinessChange={setProviderReady}
      />
      <button type="button" disabled={!providerReady} onClick={() => setLaunchOpen(true)}>
        Start Project
      </button>
      {launchOpen ? (
        <LaunchConfirmModal
          onConfirm={confirmLaunch}
          onCancel={() => {
            setLaunchOpen(false);
            setLaunchError(null);
          }}
          submitting={launching}
          submitError={launchError}
        />
      ) : null}
    </>
  );
}
