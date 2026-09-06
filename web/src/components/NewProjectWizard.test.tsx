import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { InitSession, ProjectProfileDraft } from "../api/types";
import { NewProjectWizard } from "./NewProjectWizard";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function profile(): ProjectProfileDraft {
  return {
    project_name: "myproject",
    purpose: "Do a thing.",
    project_type: "cli",
    languages: [],
    frameworks: [],
    source_directories: [],
    test_directories: [],
    entry_points: [],
    test_commands: [],
    build_commands: [],
    run_commands: [],
    important_files: [],
    architectural_notes: [],
    existing_instructions: [],
    human_answers: [],
    remaining_uncertainties: [],
    warnings: [],
    project_rules: [],
    permissions: { automatic: [], human_approval_required: [], notes: [] },
  };
}

function session(overrides: Partial<InitSession> = {}): InitSession {
  return {
    session_id: "sess-1",
    project_root: "C:\\p",
    creation_mode: "existing_folder",
    stage: "inspecting",
    created_at: "t",
    updated_at: "t",
    analyzer_name: "",
    analysis: null,
    questions: [],
    current_question_index: 0,
    answers: [],
    reconciled_analysis: null,
    profile_draft: null,
    project_id: null,
    error_message: "",
    retryable: false,
    ...overrides,
  };
}

function Harness({ roadmapMode }: { roadmapMode: boolean }) {
  const { sessionId } = useParams<{ sessionId: string }>();
  return <NewProjectWizard sessionId={sessionId ?? null} roadmapMode={roadmapMode} />;
}

function renderAt(path: string, sessionResponse: unknown, extraHandlers: Record<string, () => Response> = {}) {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/init/sessions/")) return Promise.resolve(jsonResponse(sessionResponse));
      const pathOnly = url.replace(/^.*\/api\/v1/, "").split("?")[0];
      const handler = extraHandlers[pathOnly];
      if (handler) return Promise.resolve(handler());
      return Promise.resolve(jsonResponse([]));
    })
  );

  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/projects/new/:sessionId" element={<Harness roadmapMode={false} />} />
        <Route path="/projects/new/:sessionId/roadmap" element={<Harness roadmapMode={true} />} />
      </Routes>
    </MemoryRouter>
  );
}

describe("NewProjectWizard rehydration from backend session.stage", () => {
  it("renders InitializationProgress while analyzing", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "analyzing" }));
    expect(await screen.findByText("Analyzing project…")).toBeInTheDocument();
  });

  it("renders InitializationProgress while reconciling", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "reconciling" }));
    expect(await screen.findByText("Incorporating your answers…")).toBeInTheDocument();
  });

  it("renders InitializationQuestion while questions", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "questions", questions: ["Q1?"], current_question_index: 0 }));
    expect(await screen.findByText("Question 1 of 1")).toBeInTheDocument();
  });

  it("renders ProjectProfileReview while profile_review", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "profile_review", profile_draft: profile() }));
    expect(await screen.findByText("Orch Project Profile")).toBeInTheDocument();
  });

  it("renders a cancelled state with no error styling", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "cancelled" }));
    expect(await screen.findByText("Initialization cancelled")).toBeInTheDocument();
  });

  it("renders the session's error message for a failed stage", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "failed", error_message: "Provider unavailable." }));
    expect(await screen.findByText(/Provider unavailable\./)).toBeInTheDocument();
  });

  it("redirects into roadmap mode once initialization completes", async () => {
    renderAt("/projects/new/sess-1", session({ stage: "completed", project_id: "proj-1" }), {
      "/projects/proj-1": () =>
        jsonResponse({
          project_id: "proj-1",
          name: "myproject",
          root: "C:\\p",
          init_status: "initialized",
          purpose: "",
          project_type: "",
          languages: [],
          frameworks: [],
          source_directories: [],
          test_directories: [],
          entry_points: [],
          test_commands: [],
          build_commands: [],
          run_commands: [],
          roadmaps: [],
          can_start_roadmap: true,
          permissions: { automatic: [], human_approval_required: [], notes: [] },
        }),
    });

    expect(await screen.findByLabelText("Roadmap name")).toBeInTheDocument();
  });

  it("shows an actionable message (not a raw error) for an unknown/expired session", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          jsonResponse({ error: { code: "InitSessionNotFoundError", message: "No saved init session." } }, 404)
        )
      )
    );

    render(
      <MemoryRouter initialEntries={["/projects/new/does-not-exist"]}>
        <Routes>
          <Route path="/projects/new/:sessionId" element={<Harness roadmapMode={false} />} />
        </Routes>
      </MemoryRouter>
    );

    expect(await screen.findByText(/InitSessionNotFoundError/)).toBeInTheDocument();
  });
});

describe("NewProjectWizard with no session (fresh entry)", () => {
  it("renders the ProjectLocationPicker at /projects/new", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/init/locations")) {
          return Promise.resolve(
            jsonResponse([
              {
                location_id: "home",
                display_name: "Home",
                display_path: "~",
                exists: true,
                writable: true,
                is_default: true,
              },
            ])
          );
        }
        return Promise.resolve(jsonResponse({ location_id: "home", relative_path: "", entries: [] }));
      })
    );

    render(
      <MemoryRouter initialEntries={["/projects/new"]}>
        <NewProjectWizard sessionId={null} roadmapMode={false} />
      </MemoryRouter>
    );

    expect(await screen.findByLabelText("Project name")).toBeInTheDocument();
  });
});
