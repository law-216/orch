import type {
  AnswerRequest,
  AnswerResponse,
  ApprovalActionRequest,
  ApprovalActionResponse,
  ErrorEnvelope,
  GlobalActivityEntry,
  HealthResponse,
  ProjectDetail,
  ProjectSummary,
  ProviderStatus,
  ResumeRequest,
  RoadmapRunDetail,
  RoadmapRunSummary,
  SettingsStatus,
  StartRoadmapRequest,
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

  getProviders: () => request<ProviderStatus[]>("/providers"),

  getSettingsStatus: () => request<SettingsStatus>("/settings/status"),
};
