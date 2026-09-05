import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { InitSession, ProjectProfileDraft } from "../api/types";
import { ProjectProfileReview } from "./ProjectProfileReview";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function profile(overrides: Partial<ProjectProfileDraft> = {}): ProjectProfileDraft {
  return {
    project_name: "myproject",
    purpose: "Do a thing.",
    project_type: "cli",
    languages: ["Python"],
    frameworks: [],
    source_directories: [],
    test_directories: [],
    entry_points: [],
    test_commands: ["pytest"],
    build_commands: [],
    run_commands: ["python main.py"],
    important_files: [],
    architectural_notes: [],
    existing_instructions: [],
    human_answers: [],
    remaining_uncertainties: [],
    warnings: [],
    project_rules: [],
    permissions: { automatic: ["edit_file", "run_command"], human_approval_required: ["git_push", "deploy"], notes: [] },
    ...overrides,
  };
}

function session(overrides: Partial<InitSession> = {}): InitSession {
  return {
    session_id: "sess-1",
    project_root: "C:\\p",
    creation_mode: "existing_folder",
    stage: "profile_review",
    created_at: "t",
    updated_at: "t",
    analyzer_name: "scripted",
    analysis: null,
    questions: [],
    current_question_index: 0,
    answers: [],
    reconciled_analysis: null,
    profile_draft: profile(),
    project_id: null,
    error_message: "",
    retryable: false,
    ...overrides,
  };
}

describe("ProjectProfileReview", () => {
  it("displays profile fields read-only, with no input elements, before Edit is clicked", () => {
    render(<ProjectProfileReview session={session()} onFinalized={vi.fn()} onCancelled={vi.fn()} />);

    expect(screen.getByText("myproject")).toBeInTheDocument();
    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
  });

  it("shows only the 8 editable fields as inputs once Edit is clicked", async () => {
    render(<ProjectProfileReview session={session()} onFinalized={vi.fn()} onCancelled={vi.fn()} />);

    await userEvent.click(screen.getByRole("button", { name: "Edit" }));

    // project_name, purpose, project_type, test/build/run commands,
    // remaining_uncertainties, project_rules == 8 fields.
    expect(screen.queryAllByRole("textbox")).toHaveLength(8);
  });

  it("renders permissions as read-only text, never as inputs", () => {
    render(<ProjectProfileReview session={session()} onFinalized={vi.fn()} onCancelled={vi.fn()} />);

    expect(screen.getAllByText("Automatic").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Approval required").length).toBeGreaterThan(0);
  });

  it("Approve calls finalize and reports success upward", async () => {
    const finalizeCall = vi.fn((_input?: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse(session({ stage: "completed", project_id: "proj-1" }))
    );
    vi.stubGlobal("fetch", finalizeCall);
    const onFinalized = vi.fn();

    render(<ProjectProfileReview session={session()} onFinalized={onFinalized} onCancelled={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Create Project Profile" }));

    await waitFor(() => expect(onFinalized).toHaveBeenCalledTimes(1));
    expect(finalizeCall.mock.calls[0][0]).toContain("/finalize");
  });

  it("Cancel calls cancel and reports upward", async () => {
    const cancelCall = vi.fn(() => jsonResponse(session({ stage: "cancelled" })));
    vi.stubGlobal("fetch", cancelCall);
    const onCancelled = vi.fn();

    render(<ProjectProfileReview session={session()} onFinalized={vi.fn()} onCancelled={onCancelled} />);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(onCancelled).toHaveBeenCalledTimes(1));
  });
});
