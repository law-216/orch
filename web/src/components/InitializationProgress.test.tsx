import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { InitSession } from "../api/types";
import { InitializationProgress } from "./InitializationProgress";

function session(overrides: Partial<InitSession> = {}): InitSession {
  return {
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
    ...overrides,
  };
}

describe("InitializationProgress", () => {
  it("shows a named step, not a percentage, for each transient stage", () => {
    render(<InitializationProgress session={session({ stage: "analyzing" })} onRetry={vi.fn()} />);
    expect(screen.getByText("Analyzing project…")).toBeInTheDocument();
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
  });

  it("shows a spinner (no retry affordance) while not retryable", () => {
    render(<InitializationProgress session={session({ stage: "reconciling", retryable: false })} onRetry={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  });

  it("shows a retry affordance when the session reports retryable", async () => {
    const onRetry = vi.fn();
    render(<InitializationProgress session={session({ stage: "analyzing", retryable: true })} onRetry={onRetry} />);

    const button = screen.getByRole("button", { name: "Retry" });
    await userEvent.click(button);

    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});
