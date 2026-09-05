import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "./client";
import type { ProjectDetail, ProjectSummary, RoadmapRunDetail } from "./types";

const DEFAULT_POLL_INTERVAL_MS = 3000;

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

  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  const run = useCallback(() => {
    const thisGeneration = ++generation.current;
    fetcherRef.current()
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
  }, []);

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
  return usePolling(() => api.listProjects());
}

export function useProject(projectId: string): PollingResult<ProjectDetail> {
  return usePolling(useCallback(() => api.getProject(projectId), [projectId]));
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
    )
  );
}
