import type { ActivityEntry } from "../api/types";
import type { PipelinePhase } from "../components/CurrentWorkPipeline";

// A fixed, explicit mapping from REAL backend event-type strings (see
// `orch.orchestration_session.OrchestrationEventType` and
// `orch.roadmap_state`'s roadmap-lifecycle events) to a pipeline phase.
// Never a guess from free text -- an event type not in this table simply
// isn't consulted; we keep scanning backward through history for the most
// recent one that IS recognized ("last known phase"), and return `null`
// only if nothing in the whole activity log is recognized yet.
const EVENT_TYPE_PHASE: Record<string, PipelinePhase> = {
  manager_requested: "manager",
  manager_provider_failed: "manager",
  manager_decision_received: "manager",
  manager_evaluation_received: "manager",
  delegated: "worker",
  worker_task_created: "worker",
  worker_requested: "worker",
  worker_result_received: "worker",
  worker_provider_failed: "worker",
  worker_completed: "worker",
  run_started: "execution",
  run_waiting_for_approval: "execution",
  run_approved: "execution",
  run_rejected: "execution",
  run_succeeded: "tests",
  run_failed: "tests",
  stage_complete: "review",
  needs_human_input: "review",
  human_input_received: "review",
  cannot_proceed: "review",
};

export function deriveCurrentPhase(activity: ActivityEntry[]): PipelinePhase | null {
  for (let i = activity.length - 1; i >= 0; i--) {
    const phase = EVENT_TYPE_PHASE[activity[i].event_type];
    if (phase) return phase;
  }
  return null;
}
