// Presentation-only mappings from Orch's own backend status/blocker
// vocabularies (see `orch.roadmap_state.RoadmapStatus`/`StageStatus` and
// `RoadmapStatus.blocker`) to a label/tone/icon. Every key here matches a
// real backend enum value -- this file never invents a new status, only
// decides how an EXISTING one is displayed. An unrecognized value (a
// future backend addition this file hasn't been updated for yet) always
// falls back to `unknown`/the raw string itself, never a blank or a guess.

export type Tone = "complete" | "active" | "waiting" | "blocked" | "unknown";

export interface StatusMeta {
  label: string;
  tone: Tone;
  icon: string;
}

const ROADMAP_STATUS: Record<string, StatusMeta> = {
  running: { label: "Running", tone: "active", icon: "→" },
  awaiting_human_input: { label: "Awaiting human input", tone: "waiting", icon: "!" },
  waiting_for_approval: { label: "Waiting for approval", tone: "waiting", icon: "!" },
  waiting_for_provider: { label: "Waiting for provider", tone: "waiting", icon: "!" },
  stage_blocked: { label: "Stage blocked", tone: "blocked", icon: "×" },
  stage_failed: { label: "Stage failed", tone: "blocked", icon: "×" },
  total_iteration_limit_reached: { label: "Iteration limit reached", tone: "waiting", icon: "!" },
  project_complete: { label: "Project complete", tone: "complete", icon: "✓" },
  stage_blocked_convergence: { label: "Blocked (no progress)", tone: "blocked", icon: "×" },
};

const STAGE_STATUS: Record<string, StatusMeta> = {
  pending: { label: "Pending", tone: "unknown", icon: "○" },
  active: { label: "Active", tone: "active", icon: "→" },
  complete: { label: "Complete", tone: "complete", icon: "✓" },
  waiting_for_human: { label: "Waiting for human", tone: "waiting", icon: "!" },
  waiting_for_approval: { label: "Waiting for approval", tone: "waiting", icon: "!" },
  waiting_for_provider: { label: "Waiting for provider", tone: "waiting", icon: "!" },
  incomplete_iteration_limit: { label: "Iteration limit reached", tone: "waiting", icon: "!" },
  blocked: { label: "Blocked", tone: "blocked", icon: "×" },
  failed: { label: "Failed", tone: "blocked", icon: "×" },
  blocked_convergence: { label: "Blocked (no progress)", tone: "blocked", icon: "×" },
};

const BLOCKER_LABEL: Record<string, string> = {
  human: "Waiting on a human answer",
  approval: "Waiting on approval",
  provider: "Provider issue",
  capability: "Capability gap",
  convergence: "No progress detected",
  rollback: "Rollback needed",
  execution: "Execution failure",
  // A stage-manager `cannot_proceed` verdict where Orch itself found
  // structured evidence of an unmet required verification command (see
  // `orch.roadmap_state.classify_stage_failure_blocker`) -- deliberately
  // distinct from "provider": this is never a provider outage.
  verification: "Could not complete verification",
  // A generic manager `cannot_proceed` (or an invalid/duplicate manager
  // decision) with no more specific structured cause -- also never
  // "provider". See that same backend function's docstring.
  manager_cannot_proceed: "Manager could not proceed",
};

function lookup(table: Record<string, StatusMeta>, value: string): StatusMeta {
  return table[value] ?? { label: value, tone: "unknown", icon: "?" };
}

export function roadmapStatusMeta(status: string): StatusMeta {
  return lookup(ROADMAP_STATUS, status);
}

export function stageStatusMeta(status: string): StatusMeta {
  return lookup(STAGE_STATUS, status);
}

export function blockerLabel(blocker: string): string {
  return BLOCKER_LABEL[blocker] ?? blocker;
}
