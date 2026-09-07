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
  status: string;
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
  permissions: PermissionPolicySummarySchema | null;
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

// CONNECTION-oriented (Phase 4A M3): a connection appears exactly once
// regardless of how many roles it plays -- e.g. `codex-cli` carries
// `roles: ["manager", "fallback_worker"]` on a SINGLE entry. Implementation
// state (`runtime_supported`/`implementation_status`) is a separate
// dimension from operational status (`status`): `status` is `null` exactly
// when `runtime_supported` is `false` -- Orch never fabricates an
// authentication/readiness result for a connection type it never actually
// attempted to reach.
export interface ProviderConnectionStatus {
  connection_id: string;
  vendor: string;
  connection_type: string;
  display_name: string;
  roles: string[];
  runtime_supported: boolean;
  implementation_status: string;
  status: string | null;
  billing_model: string;
  authenticated: boolean | null;
  subscription_type: string | null;
  detail_message: string;
  subscription_only: boolean;
  paid_fallback_allowed: boolean;
  // Phase 4A M5 -- LOCAL configuration state, kept separate from `status`
  // (the operational probe outcome). `null` for connection types (like
  // LOCAL_SUBSCRIPTION_CLI) that don't use a CredentialStore.
  credential_configured: boolean | null;
  billing_authorized: boolean | null;
  // Deterministic LOCAL launch-readiness signal -- NOT the same question
  // as `status === "available"`. For LOCAL_SUBSCRIPTION_CLI the two
  // coincide; for an API_KEY connection this can be true while `status`
  // stays null (no safe, non-billed remote check exists). This is what
  // launch/doctor readiness gates on -- never `status` directly.
  execution_ready: boolean;
}

// Phase 4A M6 -- provider connection/credential/role/billing mutation
// request/response shapes. Mirrors `orch.api.schemas` field-for-field,
// same as every other type in this file.

export interface ProviderConnectionCreateRequest {
  name: string;
}

export interface ProviderConnectionCreated {
  connection_id: string;
}

export interface CredentialStatus {
  configured: boolean;
}

export interface CredentialRemoveRequest {
  confirm: boolean;
}

export interface PrimaryWorkerAssignmentRequest {
  connection_id: string;
  confirm: boolean;
}

export interface BillingMeteredApiRequest {
  enabled: boolean;
  confirm: boolean;
}

export interface BillingMeteredApiStatus {
  subscription_only: boolean;
  provider_metered_api_enabled: boolean;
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

// ---------------------------------------------------------------------------
// Filesystem browsing (see `orch.filesystem_browse_service`). Never an
// absolute path -- only an opaque `location_id` plus a location-relative
// `relative_path`.
// ---------------------------------------------------------------------------

export interface BrowseLocation {
  location_id: string;
  display_name: string;
  display_path: string;
  exists: boolean;
  writable: boolean;
  is_default: boolean;
}

export interface BrowseEntry {
  name: string;
  relative_path: string;
}

export interface BrowseResult {
  location_id: string;
  relative_path: string;
  entries: BrowseEntry[];
}

// ---------------------------------------------------------------------------
// New Empty Project directory creation (see `orch.project_directory_service`).
// ---------------------------------------------------------------------------

export interface NewDirectoryRequest {
  parent_location_id: string;
  parent_relative_path?: string;
  name: string;
  description?: string | null;
}

export interface NewDirectoryResponse {
  outcome: "created" | "already_exists_empty" | string;
  location_id: string;
  relative_path: string;
  readme_written: boolean;
}

// ---------------------------------------------------------------------------
// GUI project-initialization session (see `orch.project_init_session`,
// `orch.project_init_session_service`).
// ---------------------------------------------------------------------------

export type InitSessionStage =
  | "inspecting"
  | "analyzing"
  | "questions"
  | "reconciling"
  | "profile_review"
  | "finalizing"
  | "completed"
  | "cancelled"
  | "failed";

export type CreationMode = "existing_folder" | "new_empty_project";

export interface HumanAnswerSchema {
  question: string;
  answer: string | null;
  skipped: boolean;
  answered_at: string;
}

export interface ProjectAnalysisSchema {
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
  important_files: string[];
  architectural_notes: string[];
  existing_instructions: string[];
  uncertainties: string[];
  questions: string[];
  confidence: string;
  warnings: string[];
}

export interface PermissionPolicySummarySchema {
  automatic: string[];
  human_approval_required: string[];
  notes: string[];
}

export interface ProjectProfileDraft {
  project_name: string;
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
  important_files: string[];
  architectural_notes: string[];
  existing_instructions: string[];
  human_answers: HumanAnswerSchema[];
  remaining_uncertainties: string[];
  warnings: string[];
  project_rules: string[];
  permissions: PermissionPolicySummarySchema;
}

export interface InitSession {
  session_id: string;
  project_root: string;
  creation_mode: CreationMode | string;
  stage: InitSessionStage;
  created_at: string;
  updated_at: string;
  analyzer_name: string;
  analysis: ProjectAnalysisSchema | null;
  questions: string[];
  current_question_index: number;
  answers: HumanAnswerSchema[];
  reconciled_analysis: ProjectAnalysisSchema | null;
  profile_draft: ProjectProfileDraft | null;
  project_id: string | null;
  error_message: string;
  retryable: boolean;
}

export interface StartInitSessionRequest {
  creation_mode: CreationMode | string;
  location_id: string;
  relative_path?: string;
}

export interface InitAnswerRequest {
  answer?: string | null;
  skipped?: boolean;
}

export interface InitProfileEditRequest {
  project_name?: string;
  purpose?: string;
  project_type?: string;
  test_commands?: string[];
  build_commands?: string[];
  run_commands?: string[];
  remaining_uncertainties?: string[];
  project_rules?: string[];
}

// ---------------------------------------------------------------------------
// GUI roadmap authoring (see `orch.roadmap_model`, `orch.roadmap_write_service`).
// ---------------------------------------------------------------------------

export interface RoadmapStageSchema {
  id: string;
  title: string;
  objective: string;
  acceptance_criteria: string[];
  constraints: string[];
  notes: string;
}

export interface RoadmapDefinitionSchema {
  schema_version: number;
  name: string;
  goal: string;
  stages: RoadmapStageSchema[];
}

export interface RoadmapFieldError {
  path: string;
  message: string;
  code: string;
}

export interface RoadmapValidation {
  ok: boolean;
  definition: RoadmapDefinitionSchema | null;
  errors: RoadmapFieldError[];
}

export interface RoadmapDraftStatus {
  exists: boolean;
  definition: RoadmapDefinitionSchema | null;
  can_save: boolean;
}

export interface RoadmapSaveRequest {
  roadmap?: Record<string, unknown>;
  roadmap_yaml?: string;
}

// Phase 4B M8 -- secure updater (see `orch/api/routes/updates.py`,
// `orch/api/schemas.py`'s "secure updater" section).

export interface UpdateStatus {
  current_version: string;
  status: string;
  channel: string | null;
  target_version: string | null;
  release_notes_url: string | null;
  failure_reason: string | null;
  updated_at: string;
  instance_id: string | null;
}

export interface UpdateCheckResponse {
  available: boolean;
  current_version: string;
  channel: string;
  available_version: string | null;
  release_notes_url: string | null;
  error: string | null;
}

export interface UpdateChannelChangeRequest {
  channel: string;
  confirm: boolean;
}

export interface UpdateDownloadRequest {
  confirm: boolean;
}

export interface UpdateInstallRequest {
  confirm: boolean;
}

export interface UpdateInstallResponse {
  status: string;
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
