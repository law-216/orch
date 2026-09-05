import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { GlobalActivityEntry, ProjectSummary } from "../api/types";
import { ActivityPage } from "./ActivityPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const PROJECTS: ProjectSummary[] = [
  {
    project_id: "proj-1",
    name: "TaskFlow",
    root: "C:\\Projects\\taskflow",
    init_status: "initialized",
    last_used_at: null,
    roadmap: null,
    blockers: [],
    can_start_roadmap: false,
    status: "no_roadmap",
  },
];

const NOW = new Date();
const TODAY_ISO = NOW.toISOString();
const OLD_ISO = new Date(NOW.getTime() - 5 * 86_400_000).toISOString();

const ENTRIES: GlobalActivityEntry[] = [
  {
    event_id: "1",
    project_id: "proj-1",
    project_name: "TaskFlow",
    roadmap_run_id: "run-1",
    stage_id: "verification",
    event_type: "stage_complete",
    at: TODAY_ISO,
    summary: "Stage complete.",
    detail: {},
    severity: "success",
  },
  {
    event_id: "2",
    project_id: "proj-1",
    project_name: "TaskFlow",
    roadmap_run_id: "run-1",
    stage_id: "verification",
    event_type: "worker_result_received",
    at: OLD_ISO,
    summary: "Worker returned a result.",
    detail: {},
    severity: "info",
  },
];

function stubFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/activity")) return Promise.resolve(jsonResponse(ENTRIES));
      if (url.includes("/projects")) return Promise.resolve(jsonResponse(PROJECTS));
      return Promise.resolve(jsonResponse([]));
    })
  );
}

function renderPage() {
  return render(
    <MemoryRouter>
      <ActivityPage />
    </MemoryRouter>
  );
}

describe("ActivityPage", () => {
  it("renders normalized events grouped by date", async () => {
    stubFetch();
    renderPage();

    await waitFor(() => expect(screen.getByText("Stage complete.")).toBeInTheDocument());
    expect(screen.getByText("Today")).toBeInTheDocument();
    expect(screen.getByText("Older")).toBeInTheDocument();
    expect(screen.getByText("Worker returned a result.")).toBeInTheDocument();
  });

  it("filters by category chip", async () => {
    stubFetch();
    renderPage();

    await waitFor(() => expect(screen.getByText("Stage complete.")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "AI / manager-worker" }));

    expect(screen.queryByText("Stage complete.")).not.toBeInTheDocument();
    expect(screen.getByText("Worker returned a result.")).toBeInTheDocument();
  });

  it("renders an empty state when there is no activity", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse([]))));
    renderPage();

    await waitFor(() => expect(screen.getByText("No activity yet")).toBeInTheDocument());
  });

  it("renders an ErrorState on API failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(jsonResponse({ error: { code: "ActivityUnavailable", message: "Could not load activity." } }, 500))
      )
    );
    renderPage();

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("ActivityUnavailable");
  });
});
