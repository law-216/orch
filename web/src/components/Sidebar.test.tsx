import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectSummary } from "../api/types";
import { Sidebar } from "./Sidebar";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const CLEAN_PROJECT: ProjectSummary = {
  project_id: "proj-1",
  name: "TaskFlow",
  root: "C:\\Projects\\taskflow",
  init_status: "initialized",
  last_used_at: null,
  roadmap: null,
  blockers: [],
  can_start_roadmap: false,
  status: "no_roadmap",
};

const BLOCKED_PROJECT: ProjectSummary = { ...CLEAN_PROJECT, project_id: "proj-2", blockers: ["human"] };

function renderSidebar() {
  return render(
    <MemoryRouter>
      <Sidebar />
    </MemoryRouter>
  );
}

describe("Sidebar", () => {
  it("renders workspace and system sections", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/health")) return Promise.resolve(jsonResponse({ status: "ok", version: "0.0.0" }));
        return Promise.resolve(jsonResponse([]));
      })
    );
    renderSidebar();

    await waitFor(() => expect(screen.getByText("Running")).toBeInTheDocument());
    expect(screen.getByText("Workspace")).toBeInTheDocument();
    expect(screen.getByText("System")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Projects/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Activity" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Providers" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Settings" })).toBeInTheDocument();
  });

  it("shows an attention badge on Projects only when a project has a blocker", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/health")) return Promise.resolve(jsonResponse({ status: "ok", version: "0.0.0" }));
        return Promise.resolve(jsonResponse([CLEAN_PROJECT, BLOCKED_PROJECT]));
      })
    );
    renderSidebar();

    await waitFor(() => expect(screen.getByText("1")).toBeInTheDocument());
  });

  it("shows Running when the health check succeeds and Unreachable when it fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/health")) return Promise.resolve(jsonResponse({ error: { code: "Down", message: "down" } }, 500));
        return Promise.resolve(jsonResponse([]));
      })
    );
    renderSidebar();

    await waitFor(() => expect(screen.getByText("Unreachable")).toBeInTheDocument());
  });
});
