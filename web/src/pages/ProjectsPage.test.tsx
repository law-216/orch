import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectSummary } from "../api/types";
import { ProjectsPage } from "./ProjectsPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

// Fixture shaped EXACTLY like `orch.api.schemas.ProjectSummary` -- see
// `orch/api/schemas.py` -- so this test exercises the real response
// contract, not an invented shape.
const COMPLETED_PROJECT: ProjectSummary = {
  project_id: "proj-taskflow",
  name: "TaskFlow",
  root: "C:\\Users\\lawma\\Projects\\orch-roadmap-test-20260903-211618",
  init_status: "initialized",
  last_used_at: "2026-09-03T21:30:00+00:00",
  roadmap: {
    roadmap_run_id: "435074e6600947dead824c4bff894c32",
    roadmap_name: "TaskFlow Roadmap",
    status: "project_complete",
    current_stage_id: "final_verification",
    current_stage_title: "Final Verification",
    stages_complete: 9,
    stages_total: 9,
    blockers: [],
    updated_at: "2026-09-03T21:30:00+00:00",
  },
  blockers: [],
};

describe("ProjectsPage", () => {
  it("renders a project_complete project card with its progress and status", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([COMPLETED_PROJECT])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("TaskFlow")).toBeInTheDocument());
    expect(screen.getByText("Project complete")).toBeInTheDocument();
    expect(screen.getByText("9/9 stages")).toBeInTheDocument();
    expect(screen.getByText("Final Verification")).toBeInTheDocument();
  });

  it("renders an empty state when the registry has zero projects", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("No projects registered yet")).toBeInTheDocument());
  });

  it("renders an ErrorState (not a raw dump) when the API returns an error envelope", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({ error: { code: "RegistryUnavailable", message: "Could not read the project registry." } }, 500)
      )
    );

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("RegistryUnavailable");
    expect(alert.textContent).toContain("Could not read the project registry.");
  });
});
