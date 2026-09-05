// Mirrors `orch.api.schemas` field-for-field. Nothing here is invented --
// every field/name matches the Pydantic model of the same name exactly, so
// the backend stays the single source of truth for what a status/shape
// means. See `orch/api/schemas.py`.

export interface RoadmapRunSummary {
  roadmap_run_id: string;
  roadmap_name: string;
  status: string;
  current_stage_id: string;
  current_stage_title: string;
  stages_complete: number;
  stages_total: number;
  blockers: string[];
  updated_at: string;
}

export interface ProjectSummary {
  project_id: string;
  name: string;
  root: string;
  init_status: string;
  last_used_at: string | null;
  roadmap: RoadmapRunSummary | null;
  blockers: string[];
  can_start_roadmap: boolean;
}

export interface ProjectDetail {
  project_id: string;
  name: string;
  root: string;
  init_status: string;
  purpose: string;
  project_type: string;
  languages: string[];
  frameworks: string[];
  source_directories: string[];
  test_directories: string[];
  entry_points: string[];
  test_commands: string[];
  build_commands: string[];
  run_commands: string[];
  roadmaps: RoadmapRunSummary[];
  can_start_roadmap: boolean;
}

export interface AttemptSchema {
  orchestration_id: string;
  attempt_number: number;
  started_at: string;
  ended_at: string;
  ended_status: string;
  outcome_note: string;
  iterations_used: number;
}

export interface AcceptanceCriterionSchema {
  criterion: string;
  verification_status: string;
  summary: string;
}

export interface QuestionCounts {
  routine_resolved: number;
  capability_related: number;
  human_required_pending: number;
}

export interface StageSchema {
  stage_id: string;
  title: string;
  status: string;
  attempts: AttemptSchema[];
  completion_summary: string;
  started_at: string;
  completed_at: string;
  latest_manager_decision_kind: string;
  evidence_progress: string;
  question_counts: QuestionCounts;
  acceptance_verified: number;
  acceptance_partial: number;
  acceptance_unverified: number;
  acceptance_criteria: AcceptanceCriterionSchema[];
  files_changed: string[];
  tests_executed: string[];
  rollback_complete: boolean;
  rollback_failure_reason: string;
}

export interface ActivityEntry {
  stage_id: string;
  event_type: string;
  at: string;
  summary: string;
  detail: Record<string, string>;
}

export interface PendingApproval {
  run_id: string;
  approval_id: string;
  action_type: string;
  targets: string[];
  command_summary: string;
  reason: string;
}

export interface RoadmapRunDetail {
  roadmap_run_id: string;
  roadmap_name: string;
  project_name: string;
  original_goal: string;
  status: string;
  current_stage_id: string;
  max_stage_iterations: number;
  max_total_iterations: number;
  total_iterations_used: number;
  is_resumable: boolean;
  blockers: string[];
  stages: StageSchema[];
  activity: ActivityEntry[];
  human_questions: string[];
  pending_approval: PendingApproval | null;
  error_message: string;
  updated_at: string;
}

export interface AnswerRequest {
  answers: string[];
}

export interface AnswerResponse {
  recorded: boolean;
  message: string;
}

export interface ResumeRequest {
  confirm_auto_reload_off: boolean;
  max_total_iterations?: number | null;
}

export interface ApprovalActionRequest {
  note?: string | null;
}

export interface RefusalSchema {
  code: string;
  message: string;
}

export interface ApprovalActionResponse {
  decided: boolean;
  already_decided: boolean;
  refusals: RefusalSchema[];
  run_status: string | null;
  rolled_back_paths: string[];
  manual_attention_paths: string[];
}

export interface StartRoadmapRequest {
  confirm_auto_reload_off: boolean;
  max_stage_iterations?: number | null;
  max_total_iterations?: number | null;
}

export interface GlobalActivityEntry {
  event_id: string;
  project_id: string;
  project_name: string;
  roadmap_run_id: string;
  stage_id: string;
  event_type: string;
  at: string;
  summary: string;
  detail: Record<string, string>;
  severity: "info" | "attention" | "needs_attention" | "success" | string;
}

export interface ProviderStatus {
  provider_key: string;
  display_name: string;
  role: string;
  status: string;
  authenticated: boolean | null;
  subscription_type: string | null;
  detail_message: string;
  shared_account_with: string | null;
  subscription_only: boolean;
  paid_fallback_allowed: boolean;
}

export interface SettingsStatus {
  host: string;
  port: number;
  is_loopback: boolean;
  subscription_only: boolean;
  allow_paid_fallback: boolean;
  on_usage_limit: string;
  outside_project_access: string;
}

export interface HealthResponse {
  status: string;
  version: string;
}

// The one error envelope shape every failure response in this API uses --
// see `orch/api/errors.py`. FastAPI's own built-in validation errors (a
// malformed request body) use a different, native shape; `ApiError` in
// `client.ts` normalizes both into one thing the UI actually renders.
export interface ErrorEnvelope {
  error: {
    code: string;
    message: string;
    details: unknown;
  };
}
