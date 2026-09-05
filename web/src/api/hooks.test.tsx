import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useProjects, usePolling } from "./hooks";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

// A deliberately long interval -- if a fetcher-identity change had to wait
// for the next tick (the bug this proves is fixed), these tests would time
// out or need a multi-minute `waitFor`, instead of resolving almost
// immediately.
const LONG_INTERVAL_MS = 60_000;

describe("usePolling", () => {
  it("fetches once immediately on mount", async () => {
    const fetcher = vi.fn().mockResolvedValue("first");
    const { result } = renderHook(() => usePolling(fetcher, LONG_INTERVAL_MS));

    await waitFor(() => expect(result.current.data).toBe("first"));
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("refetches IMMEDIATELY when the fetcher identity changes, without waiting for the next interval tick", async () => {
    const fetcherA = vi.fn().mockResolvedValue("A");
    const fetcherB = vi.fn().mockResolvedValue("B");

    const { result, rerender } = renderHook(({ fetcher }) => usePolling(fetcher, LONG_INTERVAL_MS), {
      initialProps: { fetcher: fetcherA },
    });

    await waitFor(() => expect(result.current.data).toBe("A"));

    rerender({ fetcher: fetcherB });

    // Must resolve well before `LONG_INTERVAL_MS` elapses -- proves this
    // does not wait for the next scheduled interval tick.
    await waitFor(() => expect(result.current.data).toBe("B"));
    expect(fetcherB).toHaveBeenCalledTimes(1);
  });

  it("mirrors the real useRoadmap scenario: a null->real fetcher transition refetches immediately", async () => {
    const nullFetcher = () => Promise.resolve(null);
    const realFetcher = vi.fn().mockResolvedValue({ roadmap_run_id: "run-1" });

    const { result, rerender } = renderHook(
      ({ roadmapRunId }: { roadmapRunId: string | null }) =>
        usePolling(
          roadmapRunId ? realFetcher : nullFetcher,
          LONG_INTERVAL_MS
        ),
      { initialProps: { roadmapRunId: null as string | null } }
    );

    await waitFor(() => expect(result.current.data).toBeNull());

    rerender({ roadmapRunId: "run-1" });

    await waitFor(() => expect(result.current.data).toEqual({ roadmap_run_id: "run-1" }));
    expect(realFetcher).toHaveBeenCalledTimes(1);
  });

  it("discards a stale in-flight response from a superseded fetcher", async () => {
    let resolveSlow: (value: string) => void = () => {};
    const slowFetcher = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          resolveSlow = resolve;
        })
    );
    const fastFetcher = vi.fn().mockResolvedValue("fast");

    const { result, rerender } = renderHook(({ fetcher }) => usePolling(fetcher, LONG_INTERVAL_MS), {
      initialProps: { fetcher: slowFetcher },
    });

    rerender({ fetcher: fastFetcher });
    await waitFor(() => expect(result.current.data).toBe("fast"));

    // The slow, superseded fetch resolves AFTER the fast one already won --
    // its result must be discarded, not overwrite "fast".
    act(() => {
      resolveSlow("stale");
    });

    expect(result.current.data).toBe("fast");
  });

  it("does not refetch on a re-render with the SAME fetcher identity (no duplicate requests)", async () => {
    const fetcher = vi.fn().mockResolvedValue("stable");
    const { result, rerender } = renderHook(() => usePolling(fetcher, LONG_INTERVAL_MS));

    await waitFor(() => expect(result.current.data).toBe("stable"));
    rerender();
    rerender();

    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("useProjects (a zero-arg production hook) does not refetch on unrelated re-renders", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([]));
    vi.stubGlobal("fetch", fetchMock);

    // `useProjects` itself constructs a NEW options object internally on
    // every call -- this proves its OWN `useCallback` keeps that from
    // destabilizing the fetcher identity across re-renders (the exact bug
    // this hook needed fixing for once `usePolling` started reacting to
    // fetcher-identity changes).
    const { result, rerender } = renderHook(() => useProjects());

    await waitFor(() => expect(result.current.data).toEqual([]));
    rerender();
    rerender();
    rerender();

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
