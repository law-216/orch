import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectDetail, RoadmapRunDetail } from "../api/types";
import { ProjectDetailPage } from "./ProjectDetailPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const BASE_DETAIL: ProjectDetail = {
  project_id: "proj-1",
  name: "TaskFlow",
  root: "C:\\Users\\lawma\\Projects\\orch-roadmap-test-20260903-211618",
  init_status: "initialized",
  purpose: "Build TaskFlow.",
  project_type: "web-app",
  languages: ["python"],
  frameworks: [],
  source_directories: [],
  test_directories: [],
  entry_points: [],
  test_commands: [],
  build_commands: [],
  run_commands: [],
  roadmaps: [
    {
      roadmap_run_id: "run-1",
      roadmap_name: "TaskFlow Roadmap",
      status: "project_complete",
      current_stage_id: "final_verification",
      current_stage_title: "Final Verification",
      stages_complete: 9,
      stages_total: 9,
      blockers: [],
      updated_at: "2026-09-03T21:30:00+00:00",
    },
  ],
  can_start_roadmap: false,
  permissions: { automatic: [], human_approval_required: [], notes: [] },
};

const BASE_ROADMAP: RoadmapRunDetail = {
  roadmap_run_id: "run-1",
  roadmap_name: "TaskFlow Roadmap",
  project_name: "TaskFlow",
  original_goal: "Build TaskFlow.",
  status: "project_complete",
  current_stage_id: "final_verification",
  max_stage_iterations: 5,
  max_total_iterations: 20,
  total_iterations_used: 5,
  is_resumable: false,
  blockers: [],
  stages: [
    {
      stage_id: "final_verification",
      title: "Final Verification",
      status: "complete",
      attempts: [],
      completion_summary: "All checks pass.",
      started_at: "2026-09-03T21:00:00+00:00",
      completed_at: "2026-09-03T21:30:00+00:00",
      latest_manager_decision_kind: "stage_complete",
      evidence_progress: "new_evidence",
      question_counts: { routine_resolved: 0, capability_related: 0, human_required_pending: 0 },
      acceptance_verified: 3,
      acceptance_partial: 0,
      acceptance_unverified: 0,
      acceptance_criteria: [],
      files_changed: [],
      tests_executed: ["pytest -q"],
      rollback_complete: true,
      rollback_failure_reason: "",
    },
  ],
  activity: [
    { stage_id: "final_verification", event_type: "run_succeeded", at: "2026-09-03T21:29:00+00:00", summary: "Tests passed.", detail: {} },
    { stage_id: "final_verification", event_type: "stage_complete", at: "2026-09-03T21:30:00+00:00", summary: "Stage complete.", detail: {} },
  ],
  human_questions: [],
  pending_approval: null,
  error_message: "",
  updated_at: "2026-09-03T21:30:00+00:00",
};

function stubFetch(detail: ProjectDetail, roadmap: RoadmapRunDetail | null) {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/roadmaps/") && !url.endsWith("/roadmaps")) {
        return Promise.resolve(roadmap ? jsonResponse(roadmap) : jsonResponse({ error: { code: "NotFound", message: "no run" } }, 404));
      }
      return Promise.resolve(jsonResponse(detail));
    })
  );
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/projects/proj-1"]}>
      <Routes>
        <Route path="/projects/:projectId" element={<ProjectDetailPage />} />
      </Routes>
    </MemoryRouter>
  );
}

describe("ProjectDetailPage", () => {
  it("renders the project_complete state with progress and no Start/Resume actions", async () => {
    stubFetch(BASE_DETAIL, BASE_ROADMAP);
    renderPage();

    await waitFor(() => expect(screen.getByText("Project complete")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "Resume" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start Roadmap" })).not.toBeInTheDocument();
  });

  it("renders Overview with current work and verification sections", async () => {
    stubFetch(BASE_DETAIL, BASE_ROADMAP);
    renderPage();

    await waitFor(() => expect(screen.getByText("Current work")).toBeInTheDocument());
    expect(screen.getByText(/OpenAI \/ ChatGPT/)).toBeInTheDocument();
    expect(screen.getByText(/Claude/)).toBeInTheDocument();
    expect(screen.getByText("Verification")).toBeInTheDocument();
    expect(screen.getByText("3 / 3 verified")).toBeInTheDocument();
  });

  it("renders the roadmap progress header on the Roadmap tab", async () => {
    stubFetch(BASE_DETAIL, BASE_ROADMAP);
    renderPage();

    await waitFor(() => expect(screen.getByText("Project complete")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("tab", { name: "Roadmap" }));

    expect(screen.getByText("1 / 1 stages complete")).toBeInTheDocument();
    expect(screen.getByText("3 criteria verified")).toBeInTheDocument();
  });

  it("shows Start Roadmap when the project has no run yet, and requires confirmation", async () => {
    const noRunDetail: ProjectDetail = { ...BASE_DETAIL, roadmaps: [], can_start_roadmap: true };
    stubFetch(noRunDetail, null);
    renderPage();

    await userEvent.click(await screen.findByRole("button", { name: "Start Roadmap" }));

    const startButton = screen.getByRole("button", { name: "Start" });
    expect(startButton).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox"));
    expect(startButton).toBeEnabled();
  });

  it("shows an active/running roadmap with progress less than complete", async () => {
    const runningRoadmap: RoadmapRunDetail = {
      ...BASE_ROADMAP,
      status: "running",
      is_resumable: false,
      stages: [{ ...BASE_ROADMAP.stages[0], status: "active" }],
    };
    const runningDetail: ProjectDetail = {
      ...BASE_DETAIL,
      roadmaps: [{ ...BASE_DETAIL.roadmaps[0], status: "running", stages_complete: 0 }],
    };
    stubFetch(runningDetail, runningRoadmap);
    renderPage();

    await waitFor(() => expect(screen.getByText("Running")).toBeInTheDocument());
  });

  it("shows a needs-attention state with a blocker and human question, and Resume after answering", async () => {
    const blockedRoadmap: RoadmapRunDetail = {
      ...BASE_ROADMAP,
      status: "awaiting_human_input",
      is_resumable: true,
      blockers: ["human"],
      human_questions: ["Should this use snake_case?"],
    };
    const blockedDetail: ProjectDetail = {
      ...BASE_DETAIL,
      roadmaps: [{ ...BASE_DETAIL.roadmaps[0], status: "awaiting_human_input", blockers: ["human"] }],
    };
    stubFetch(blockedDetail, blockedRoadmap);
    renderPage();

    await waitFor(() => expect(screen.getByText("Awaiting human input")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("tab", { name: "Roadmap" }));

    expect(screen.getByText("Waiting on a human answer")).toBeInTheDocument();
    expect(screen.getByText(/Action required/)).toBeInTheDocument();

    // After answering, the backend clears `human_questions` (recorded) but
    // does NOT advance the roadmap on its own -- mirrors
    // `test_answer_records_without_advancing_the_roadmap` on the backend.
    const answeredRoadmap: RoadmapRunDetail = { ...blockedRoadmap, human_questions: [] };
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/answer")) return Promise.resolve(jsonResponse({ recorded: true, message: "ok" }));
        if (url.includes("/roadmaps/") && !url.endsWith("/roadmaps")) return Promise.resolve(jsonResponse(answeredRoadmap));
        return Promise.resolve(jsonResponse(blockedDetail));
      })
    );

    const textarea = screen.getByLabelText("Should this use snake_case?");
    await userEvent.type(textarea, "Yes, snake_case.");
    await userEvent.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() => expect(screen.getByText("Answer recorded.")).toBeInTheDocument());
  });

  it("renders a verification blocker distinctly from a provider issue, with the manager's reason", async () => {
    // Backend regression: a `cannot_proceed` stage with a genuine
    // verification-evidence gap must render "Could not complete
    // verification" -- never the pre-fix "Provider issue" mislabel -- and
    // the manager's own bounded reason must be visible alongside it.
    const reason =
      "The acceptance criterion requiring the complete pytest suite to pass still lacks observed evidence.";
    const failedRoadmap: RoadmapRunDetail = {
      ...BASE_ROADMAP,
      status: "stage_failed",
      is_resumable: false,
      blockers: ["verification"],
      error_message: reason,
      stages: [{ ...BASE_ROADMAP.stages[0], status: "failed" }],
    };
    const failedDetail: ProjectDetail = {
      ...BASE_DETAIL,
      roadmaps: [{ ...BASE_DETAIL.roadmaps[0], status: "stage_failed", blockers: ["verification"] }],
    };
    stubFetch(failedDetail, failedRoadmap);
    renderPage();

    await waitFor(() => expect(screen.getByText("Stage failed")).toBeInTheDocument());

    expect(screen.getByText("Could not complete verification")).toBeInTheDocument();
    expect(screen.queryByText("Provider issue")).not.toBeInTheDocument();
    expect(screen.getByText(reason)).toBeInTheDocument();
  });

  it("renders an ErrorState when the project fetch fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ error: { code: "ProjectNotFound", message: "No such project." } }, 404))
    );
    renderPage();

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("ProjectNotFound");
  });
});
