import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "./client";
import type {
  GlobalActivityEntry,
  InitSession,
  ProjectDetail,
  ProjectSummary,
  ProviderConnectionStatus,
  RoadmapRunDetail,
  SettingsStatus,
  UpdateStatus,
} from "./types";

const DEFAULT_POLL_INTERVAL_MS = 3000;
const POLL_INTERVAL_STORAGE_KEY = "orch.dashboard.pollIntervalMs";

// The dashboard's own polling cadence -- a UI-only preference (see
// `orch.dashboard_settings`'s docstring: core Orch policy is never
// silently persisted from the frontend, but THIS is purely how often the
// browser re-fetches already-public data, not a safety setting). Read
// once per hook call, not reactively -- changing it in Settings takes
// effect on next navigation/poll cycle, not a live-router-wide broadcast.
export function getPollIntervalMs(): number {
  if (typeof window === "undefined") return DEFAULT_POLL_INTERVAL_MS;
  const raw = window.localStorage.getItem(POLL_INTERVAL_STORAGE_KEY);
  const parsed = raw ? Number(raw) : NaN;
  return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_POLL_INTERVAL_MS;
}

export function setPollIntervalMs(ms: number): void {
  window.localStorage.setItem(POLL_INTERVAL_STORAGE_KEY, String(ms));
}

export interface PollingResult<T> {
  data: T | null;
  error: ApiError | null;
  loading: boolean;
  refetch: () => void;
}

// A small, dependency-free polling hook: refetches `fetcher` on a fixed
// interval, ignores results from a stale/superseded fetch (relevant when
// `fetcher` identity changes -- e.g. navigating to a different project),
// and never leaves a request in flight after unmount. Deliberately not a
// full data-fetching library (react-query/SWR): the API surface here is a
// handful of simple polled GETs, per the plan's "polling is fine for v1,
// design so SSE/WebSocket can be added later" guidance -- swapping this
// hook's internals for a subscription later would not change any caller.
export function usePolling<T>(fetcher: () => Promise<T>, intervalMs: number = DEFAULT_POLL_INTERVAL_MS): PollingResult<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);
  const generation = useRef(0);

  // `run` intentionally depends on `fetcher` itself (not a ref indirection)
  // so that when a CALLER's fetcher identity changes -- e.g. `useRoadmap`'s
  // `roadmapRunId` going from `null` (no run yet) to a real ID once the
  // parent project finishes loading -- the effect below re-runs and
  // refetches IMMEDIATELY, rather than silently reading the new fetcher
  // only on the NEXT interval tick (up to `intervalMs` late). That staleness
  // window was a real bug: a page that legitimately has fresh data to show
  // right away would otherwise sit on `null`/loading for up to one full
  // polling interval for no visible reason.
  const run = useCallback(() => {
    const thisGeneration = ++generation.current;
    fetcher()
      .then((result) => {
        if (thisGeneration !== generation.current) return;
        setData(result);
        setError(null);
        setLoading(false);
      })
      .catch((err) => {
        if (thisGeneration !== generation.current) return;
        setError(err instanceof ApiError ? err : new ApiError(0, "UnknownError", String(err)));
        setLoading(false);
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fetcher]);

  useEffect(() => {
    setLoading(true);
    run();
    const id = window.setInterval(run, intervalMs);
    return () => {
      generation.current += 1; // invalidate any in-flight fetch from this effect
      window.clearInterval(id);
    };
  }, [run, intervalMs]);

  return { data, error, loading, refetch: run };
}

export function useProjects(): PollingResult<ProjectSummary[]> {
  // `useCallback` with an empty dep array keeps this fetcher's identity
  // stable across re-renders -- WITHOUT it, a fresh arrow function literal
  // every render would (given `usePolling` now correctly refetches whenever
  // its fetcher identity changes, see that hook's docstring) cause a
  // refetch on every single render instead of once per poll interval.
  return usePolling(
    useCallback(() => api.listProjects(), []),
    getPollIntervalMs()
  );
}

export function useProject(projectId: string): PollingResult<ProjectDetail> {
  return usePolling(useCallback(() => api.getProject(projectId), [projectId]), getPollIntervalMs());
}

// `roadmapRunId` may be `null` (a project with no roadmap run yet) -- in
// that case this never calls the API at all (resolves to `null` locally)
// rather than requesting a bogus empty-string roadmap id, so callers can
// use this hook unconditionally (React hooks can't be called conditionally)
// even before a roadmap run is known to exist.
export function useRoadmap(projectId: string, roadmapRunId: string | null): PollingResult<RoadmapRunDetail | null> {
  return usePolling(
    useCallback(
      () => (roadmapRunId ? api.getRoadmap(projectId, roadmapRunId) : Promise.resolve(null)),
      [projectId, roadmapRunId]
    ),
    getPollIntervalMs()
  );
}

// A shorter, fixed poll interval -- while an init session is `analyzing`/
// `reconciling` a background AI call is in flight (see
// `orch.project_init_session_service`), and the wizard should notice
// completion sooner than the dashboard's general 3s default. `sessionId`
// may be `null` before a session exists yet, exactly like `useRoadmap`'s
// identical `roadmapRunId | null` pattern.
const INIT_SESSION_POLL_INTERVAL_MS = 1500;

export function useInitSession(sessionId: string | null): PollingResult<InitSession | null> {
  return usePolling(
    useCallback(() => (sessionId ? api.getInitSession(sessionId) : Promise.resolve(null)), [sessionId]),
    INIT_SESSION_POLL_INTERVAL_MS
  );
}

export interface ActivityFilters {
  projectId?: string;
  eventType?: string;
  limit?: number;
}

export function useActivity(filters: ActivityFilters): PollingResult<GlobalActivityEntry[]> {
  return usePolling(
    useCallback(
      () => api.listActivity(filters),
      // eslint-disable-next-line react-hooks/exhaustive-deps
      [filters.projectId, filters.eventType, filters.limit]
    ),
    getPollIntervalMs()
  );
}

export function useProviders(): PollingResult<ProviderConnectionStatus[]> {
  return usePolling(
    useCallback(() => api.getProviders(), []),
    getPollIntervalMs()
  );
}

export function useSettingsStatus(): PollingResult<SettingsStatus> {
  return usePolling(
    useCallback(() => api.getSettingsStatus(), []),
    getPollIntervalMs()
  );
}

// A generous, infrequent poll -- this is only the local dashboard server's
// own liveness, not project data; it will always succeed as long as the
// page itself loaded, so there is no need to re-check every few seconds.
const HEALTH_POLL_INTERVAL_MS = 15000;

export function useHealth() {
  return usePolling(
    useCallback(() => api.health(), []),
    HEALTH_POLL_INTERVAL_MS
  );
}

// Phase 4B M8 -- polls the CHEAP, local-only `/updates/status` (durable
// state already on disk -- no network call to any update feed), so this
// is safe at the normal dashboard cadence. This is deliberately NOT what
// triggers an actual feed check: `POST /updates/check` (a real HTTPS
// request to an external host) only ever happens from an explicit
// `UpdatesPage` action, never from a recurring poll -- see this
// milestone's "do not hammer the release feed" requirement.
export function useUpdateStatus(): PollingResult<UpdateStatus> {
  return usePolling(
    useCallback(() => api.getUpdateStatus(), []),
    getPollIntervalMs()
  );
}
