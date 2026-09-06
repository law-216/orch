import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NewProjectPage } from "./NewProjectPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("NewProjectPage", () => {
  it("starts a fresh wizard (Project step) when no session id is in the route", async () => {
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
        <Routes>
          <Route path="/projects/new" element={<NewProjectPage />} />
        </Routes>
      </MemoryRouter>
    );

    expect(screen.getByText("New Project")).toBeInTheDocument();
    expect(await screen.findByLabelText("Project name")).toBeInTheDocument();
  });

  it("renders the wizard for an existing session id from the route", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          jsonResponse({
            session_id: "sess-1",
            project_root: "C:\\p",
            creation_mode: "existing_folder",
            stage: "analyzing",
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
          })
        )
      )
    );

    render(
      <MemoryRouter initialEntries={["/projects/new/sess-1"]}>
        <Routes>
          <Route path="/projects/new/:sessionId" element={<NewProjectPage />} />
        </Routes>
      </MemoryRouter>
    );

    expect(await screen.findByText("Analyzing project…")).toBeInTheDocument();
  });
});
