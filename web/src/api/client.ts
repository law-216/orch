import type {
  AnswerRequest,
  AnswerResponse,
  ApprovalActionRequest,
  ApprovalActionResponse,
  BillingMeteredApiRequest,
  BillingMeteredApiStatus,
  BrowseResult,
  BrowseLocation,
  CredentialRemoveRequest,
  CredentialStatus,
  ErrorEnvelope,
  GlobalActivityEntry,
  HealthResponse,
  InitAnswerRequest,
  InitProfileEditRequest,
  InitSession,
  NewDirectoryRequest,
  NewDirectoryResponse,
  PrimaryWorkerAssignmentRequest,
  ProjectDetail,
  ProjectSummary,
  ProviderConnectionCreateRequest,
  ProviderConnectionCreated,
  ProviderConnectionStatus,
  ResumeRequest,
  RoadmapDraftStatus,
  RoadmapRunDetail,
  RoadmapRunSummary,
  RoadmapSaveRequest,
  RoadmapValidation,
  SettingsStatus,
  StartInitSessionRequest,
  StartRoadmapRequest,
  UpdateChannelChangeRequest,
  UpdateCheckResponse,
  UpdateDownloadRequest,
  UpdateInstallRequest,
  UpdateInstallResponse,
  UpdateStatus,
} from "./types";

const API_BASE = "/api/v1";

// Thrown for every non-2xx response. Always carries a `code` and `message`
// fit to render directly -- never a raw stack trace or response body dump.
// See `orch/api/errors.py`'s envelope; `parseErrorBody` below also copes
// with FastAPI's own built-in `{"detail": ...}` validation-error shape,
// since that one bypasses our custom envelope entirely.
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

async function parseErrorBody(status: number, response: Response): Promise<ApiError> {
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    return new ApiError(status, "UnreadableResponse", `Request failed with status ${status}.`);
  }

  if (body && typeof body === "object" && "error" in body) {
    const envelope = body as ErrorEnvelope;
    return new ApiError(status, envelope.error.code, envelope.error.message);
  }

  if (body && typeof body === "object" && "detail" in (body as Record<string, unknown>)) {
    const detail = (body as { detail: unknown }).detail;
    const message = typeof detail === "string" ? detail : JSON.stringify(detail);
    return new ApiError(status, "ValidationError", message);
  }

  return new ApiError(status, "UnknownError", `Request failed with status ${status}.`);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...init?.headers },
    });
  } catch {
    throw new ApiError(0, "NetworkError", "Could not reach the Orch API. Is 'orch ui' running?");
  }

  if (!response.ok) {
    throw await parseErrorBody(response.status, response);
  }
  return (await response.json()) as T;
}

export const api = {
  health: () => request<HealthResponse>("/health"),

  listProjects: () => request<ProjectSummary[]>("/projects"),
  getProject: (projectId: string) => request<ProjectDetail>(`/projects/${encodeURIComponent(projectId)}`),

  listRoadmaps: (projectId: string) =>
    request<RoadmapRunSummary[]>(`/projects/${encodeURIComponent(projectId)}/roadmaps`),
  getRoadmap: (projectId: string, roadmapRunId: string) =>
    request<RoadmapRunDetail>(
      `/projects/${encodeURIComponent(projectId)}/roadmaps/${encodeURIComponent(roadmapRunId)}`
    ),
  answerRoadmap: (projectId: string, roadmapRunId: string, body: AnswerRequest) =>
    request<AnswerResponse>(
      `/projects/${encodeURIComponent(projectId)}/roadmaps/${encodeURIComponent(roadmapRunId)}/answer`,
      { method: "POST", body: JSON.stringify(body) }
    ),
  resumeRoadmap: (projectId: string, roadmapRunId: string, body: ResumeRequest) =>
    request<RoadmapRunDetail>(
      `/projects/${encodeURIComponent(projectId)}/roadmaps/${encodeURIComponent(roadmapRunId)}/resume`,
      { method: "POST", body: JSON.stringify(body) }
    ),
  startRoadmap: (projectId: string, body: StartRoadmapRequest) =>
    request<RoadmapRunDetail>(`/projects/${encodeURIComponent(projectId)}/roadmaps/start`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  approveRun: (projectId: string, runId: string, body: ApprovalActionRequest) =>
    request<ApprovalActionResponse>(
      `/projects/${encodeURIComponent(projectId)}/runs/${encodeURIComponent(runId)}/approve`,
      { method: "POST", body: JSON.stringify(body) }
    ),
  rejectRun: (projectId: string, runId: string, body: ApprovalActionRequest) =>
    request<ApprovalActionResponse>(
      `/projects/${encodeURIComponent(projectId)}/runs/${encodeURIComponent(runId)}/reject`,
      { method: "POST", body: JSON.stringify(body) }
    ),

  listActivity: (params?: { projectId?: string; eventType?: string; limit?: number }) => {
    const query = new URLSearchParams();
    if (params?.projectId) query.set("project_id", params.projectId);
    if (params?.eventType) query.set("event_type", params.eventType);
    if (params?.limit) query.set("limit", String(params.limit));
    const qs = query.toString();
    return request<GlobalActivityEntry[]>(`/activity${qs ? `?${qs}` : ""}`);
  },

  getProviders: () => request<ProviderConnectionStatus[]>("/providers"),

  // -- Phase 4A M6: provider connection/credential/role/billing mutation --
  createProviderConnection: (body: ProviderConnectionCreateRequest) =>
    request<ProviderConnectionCreated>("/providers/connections", { method: "POST", body: JSON.stringify(body) }),
  setProviderCredential: (connectionId: string, apiKey: string) =>
    request<CredentialStatus>(`/providers/connections/${encodeURIComponent(connectionId)}/credential`, {
      method: "PUT",
      body: JSON.stringify({ api_key: apiKey }),
    }),
  removeProviderCredential: (connectionId: string, body: CredentialRemoveRequest) =>
    request<CredentialStatus>(`/providers/connections/${encodeURIComponent(connectionId)}/credential`, {
      method: "DELETE",
      body: JSON.stringify(body),
    }),
  assignPrimaryWorker: (body: PrimaryWorkerAssignmentRequest) =>
    request<ProviderConnectionCreated>("/providers/roles/primary-worker", { method: "PUT", body: JSON.stringify(body) }),
  setProviderMeteredApi: (body: BillingMeteredApiRequest) =>
    request<BillingMeteredApiStatus>("/billing/provider-metered-api", { method: "PUT", body: JSON.stringify(body) }),

  getSettingsStatus: () => request<SettingsStatus>("/settings/status"),

  // -- Project creation (see orch.api.routes.project_creation) --------------
  listBrowseLocations: () => request<BrowseLocation[]>("/init/locations"),
  browse: (locationId: string, relativePath = "") => {
    const query = new URLSearchParams({ location_id: locationId });
    if (relativePath) query.set("relative_path", relativePath);
    return request<BrowseResult>(`/init/browse?${query.toString()}`);
  },
  createProjectDirectory: (body: NewDirectoryRequest) =>
    request<NewDirectoryResponse>("/init/new-directory", { method: "POST", body: JSON.stringify(body) }),

  startInitSession: (body: StartInitSessionRequest) =>
    request<InitSession>("/init/sessions", { method: "POST", body: JSON.stringify(body) }),
  getInitSession: (sessionId: string) => request<InitSession>(`/init/sessions/${encodeURIComponent(sessionId)}`),
  beginAnalysis: (sessionId: string) =>
    request<InitSession>(`/init/sessions/${encodeURIComponent(sessionId)}/analyze`, { method: "POST" }),
  answerInitQuestion: (sessionId: string, body: InitAnswerRequest) =>
    request<InitSession>(`/init/sessions/${encodeURIComponent(sessionId)}/answer`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateProfileDraft: (sessionId: string, body: InitProfileEditRequest) =>
    request<InitSession>(`/init/sessions/${encodeURIComponent(sessionId)}/profile`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  finalizeInitSession: (sessionId: string) =>
    request<InitSession>(`/init/sessions/${encodeURIComponent(sessionId)}/finalize`, { method: "POST" }),
  cancelInitSession: (sessionId: string) =>
    request<InitSession>(`/init/sessions/${encodeURIComponent(sessionId)}/cancel`, { method: "POST" }),

  // -- Roadmap authoring (see orch.api.routes.roadmap_authoring) ------------
  getRoadmapDraftStatus: (projectId: string) =>
    request<RoadmapDraftStatus>(`/projects/${encodeURIComponent(projectId)}/roadmap/draft`),
  validateRoadmap: (projectId: string, body: RoadmapSaveRequest) =>
    request<RoadmapValidation>(`/projects/${encodeURIComponent(projectId)}/roadmap/validate`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  saveRoadmap: (projectId: string, body: RoadmapSaveRequest) =>
    request<RoadmapValidation>(`/projects/${encodeURIComponent(projectId)}/roadmap/save`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // -- Phase 4B M8: secure updater (see orch.api.routes.updates) ------------
  getUpdateStatus: () => request<UpdateStatus>("/updates/status"),
  checkForUpdate: () => request<UpdateCheckResponse>("/updates/check", { method: "POST" }),
  changeUpdateChannel: (body: UpdateChannelChangeRequest) =>
    request<UpdateStatus>("/updates/channel", { method: "PUT", body: JSON.stringify(body) }),
  downloadUpdate: (body: UpdateDownloadRequest) =>
    request<UpdateStatus>("/updates/download", { method: "POST", body: JSON.stringify(body) }),
  // `instanceId` -- read from a prior `getUpdateStatus()` response's
  // `instance_id` field -- is sent as a header, never a request-body field,
  // so it is never accidentally logged alongside ordinary request bodies.
  // See `orch.api.deps.require_same_instance`.
  installUpdate: (body: UpdateInstallRequest, instanceId: string) =>
    request<UpdateInstallResponse>("/updates/install", {
      method: "POST",
      body: JSON.stringify(body),
      headers: { "X-Orch-Instance-Id": instanceId },
    }),
};
