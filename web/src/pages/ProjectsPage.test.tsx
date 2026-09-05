import { render, screen, waitFor, within } from "@testing-library/react";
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
  can_start_roadmap: false,
  status: "complete",
};

const RUNNING_PROJECT: ProjectSummary = {
  project_id: "proj-running",
  name: "InFlight",
  root: "C:\\Users\\lawma\\Projects\\in-flight",
  init_status: "initialized",
  last_used_at: "2026-09-05T10:00:00+00:00",
  roadmap: {
    roadmap_run_id: "run-2",
    roadmap_name: "InFlight Roadmap",
    status: "running",
    current_stage_id: "build",
    current_stage_title: "Build",
    stages_complete: 2,
    stages_total: 5,
    blockers: [],
    updated_at: "2026-09-05T10:00:00+00:00",
  },
  blockers: [],
  can_start_roadmap: false,
  status: "running",
};

const BLOCKED_PROJECT: ProjectSummary = {
  project_id: "proj-blocked",
  name: "Stuck",
  root: "C:\\Users\\lawma\\Projects\\stuck",
  init_status: "initialized",
  last_used_at: "2026-09-05T09:00:00+00:00",
  roadmap: {
    roadmap_run_id: "run-3",
    roadmap_name: "Stuck Roadmap",
    status: "awaiting_human_input",
    current_stage_id: "build",
    current_stage_title: "Build",
    stages_complete: 1,
    stages_total: 5,
    blockers: ["human"],
    updated_at: "2026-09-05T09:00:00+00:00",
  },
  blockers: ["human"],
  can_start_roadmap: false,
  status: "needs_attention",
};

const NO_ROADMAP_PROJECT: ProjectSummary = {
  project_id: "proj-none",
  name: "Fresh",
  root: "C:\\Users\\lawma\\Projects\\fresh",
  init_status: "initialized",
  last_used_at: null,
  roadmap: null,
  blockers: [],
  can_start_roadmap: true,
  status: "no_roadmap",
};

describe("ProjectsPage", () => {
  it("renders distinct rows for complete, running, and needs-attention projects", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse([COMPLETED_PROJECT, RUNNING_PROJECT, BLOCKED_PROJECT]))
    );

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("TaskFlow")).toBeInTheDocument());
    const table = screen.getByRole("table");
    expect(within(table).getByText("Running")).toBeInTheDocument();
    expect(within(table).getByText("Awaiting human input")).toBeInTheDocument();
    expect(within(table).getByText("Waiting on a human answer")).toBeInTheDocument();
  });

  it("renders a dash for a project with no roadmap", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([NO_ROADMAP_PROJECT])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("Fresh")).toBeInTheDocument());
    expect(within(screen.getByRole("table")).getByText("No roadmap")).toBeInTheDocument();
  });

  it("filters projects by search text", async () => {
    const { default: userEvent } = await import("@testing-library/user-event");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([COMPLETED_PROJECT, RUNNING_PROJECT])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("TaskFlow")).toBeInTheDocument());
    await userEvent.type(screen.getByLabelText("Search projects"), "InFlight");

    expect(screen.queryByText("TaskFlow")).not.toBeInTheDocument();
    expect(screen.getByText("InFlight")).toBeInTheDocument();
  });

  it("filters projects by the Needs attention chip", async () => {
    const { default: userEvent } = await import("@testing-library/user-event");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([COMPLETED_PROJECT, BLOCKED_PROJECT])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("TaskFlow")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Needs attention" }));

    expect(screen.queryByText("TaskFlow")).not.toBeInTheDocument();
    expect(screen.getByText("Stuck")).toBeInTheDocument();
  });

  it("renders a project_complete project card with its progress and status", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([COMPLETED_PROJECT])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("TaskFlow")).toBeInTheDocument());
    expect(screen.getByText("Project complete")).toBeInTheDocument();
    expect(screen.getByText("9 / 9")).toBeInTheDocument();
    expect(screen.getByText("Final Verification")).toBeInTheDocument();
  });

  it("renders an empty state when the registry has zero projects", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse([])));

    render(
      <MemoryRouter>
        <ProjectsPage />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("Welcome to Orch")).toBeInTheDocument());
    expect(screen.getAllByRole("link", { name: "+ New Project" }).length).toBeGreaterThan(0);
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
