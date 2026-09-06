import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { InitSession } from "../api/types";
import { InitializationQuestion } from "./InitializationQuestion";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function session(overrides: Partial<InitSession> = {}): InitSession {
  return {
    session_id: "sess-1",
    project_root: "C:\\p",
    creation_mode: "existing_folder",
    stage: "questions",
    created_at: "t",
    updated_at: "t",
    analyzer_name: "scripted",
    analysis: null,
    questions: ["What entry point should this use?", "Any other notes?"],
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

describe("InitializationQuestion", () => {
  it("shows exactly one question at a time, with its position", () => {
    render(<InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={vi.fn()} />);

    expect(screen.getByText("Question 1 of 2")).toBeInTheDocument();
    expect(screen.getByText("What entry point should this use?")).toBeInTheDocument();
    expect(screen.queryByText("Any other notes?")).not.toBeInTheDocument();
  });

  it("Continue is disabled until an answer is entered", async () => {
    render(<InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={vi.fn()} />);

    const continueButton = screen.getByRole("button", { name: "Continue" });
    expect(continueButton).toBeDisabled();

    await userEvent.type(screen.getByLabelText("Your answer"), "main.py");
    expect(continueButton).toBeEnabled();
  });

  it("submits a non-skipped answer on Continue", async () => {
    const answerCall = vi.fn((_input?: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse(session({ current_question_index: 1 }))
    );
    vi.stubGlobal("fetch", answerCall);
    const onSubmitted = vi.fn();

    render(<InitializationQuestion session={session()} onSubmitted={onSubmitted} onCancelled={vi.fn()} />);
    await userEvent.type(screen.getByLabelText("Your answer"), "main.py");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));

    await waitFor(() => expect(onSubmitted).toHaveBeenCalledTimes(1));
    const [, init] = answerCall.mock.calls[0];
    expect(JSON.parse(init!.body as string)).toEqual({ answer: "main.py", skipped: false });
  });

  it("Skip / Unknown submits a skipped answer even with no text entered", async () => {
    const answerCall = vi.fn((_input?: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse(session({ current_question_index: 1 }))
    );
    vi.stubGlobal("fetch", answerCall);
    const onSubmitted = vi.fn();

    render(<InitializationQuestion session={session()} onSubmitted={onSubmitted} onCancelled={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Skip / Unknown" }));

    await waitFor(() => expect(onSubmitted).toHaveBeenCalledTimes(1));
    const [, init] = answerCall.mock.calls[0];
    expect(JSON.parse(init!.body as string)).toEqual({ answer: null, skipped: true });
  });

  it("Cancel Initialization calls the cancel endpoint", async () => {
    const cancelCall = vi.fn((_input?: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse(session({ stage: "cancelled" }))
    );
    vi.stubGlobal("fetch", cancelCall);
    const onCancelled = vi.fn();

    render(<InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={onCancelled} />);
    await userEvent.click(screen.getByRole("button", { name: "Cancel Initialization" }));

    await waitFor(() => expect(onCancelled).toHaveBeenCalledTimes(1));
    expect(cancelCall.mock.calls[0][0]).toContain("/cancel");
  });

  it("accepts pasted text", async () => {
    render(<InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={vi.fn()} />);
    const textarea = screen.getByLabelText("Your answer");

    await userEvent.click(textarea);
    await userEvent.paste("pasted answer");

    expect(textarea).toHaveValue("pasted answer");
  });

  it("does not wipe draft text when re-rendered with an unrelated new session object (e.g. from polling)", async () => {
    const { rerender } = render(
      <InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={vi.fn()} />
    );
    const textarea = screen.getByLabelText("Your answer");
    await userEvent.type(textarea, "partial draft");

    // A poll tick returns a brand-new session object for the same question --
    // this must not be mistaken for the backend advancing to a new question.
    rerender(<InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={vi.fn()} />);

    expect(screen.getByLabelText("Your answer")).toHaveValue("partial draft");
  });

  it("clears the draft when the backend advances to a new question", async () => {
    const { rerender } = render(
      <InitializationQuestion session={session()} onSubmitted={vi.fn()} onCancelled={vi.fn()} />
    );
    await userEvent.type(screen.getByLabelText("Your answer"), "answer for question one");

    rerender(
      <InitializationQuestion
        session={session({ current_question_index: 1 })}
        onSubmitted={vi.fn()}
        onCancelled={vi.fn()}
      />
    );

    expect(screen.getByLabelText("Your answer")).toHaveValue("");
    expect(screen.getByText("Question 2 of 2")).toBeInTheDocument();
  });

  it("re-enables the textarea for the next question after a successful submit, and lets Continue submit the new value (regression: submitting flag must not stick across question transitions)", async () => {
    const answerCall = vi.fn((_input?: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse(session({ current_question_index: 1 }))
    );
    vi.stubGlobal("fetch", answerCall);
    const onSubmitted = vi.fn();

    // Question 1: type an answer and submit successfully.
    const { rerender } = render(
      <InitializationQuestion session={session()} onSubmitted={onSubmitted} onCancelled={vi.fn()} />
    );
    await userEvent.type(screen.getByLabelText("Your answer"), "main.py");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(onSubmitted).toHaveBeenCalledTimes(1));

    // The wizard re-renders the SAME component instance with Question 2's
    // session data (no remount) -- exactly as NewProjectWizard does.
    rerender(
      <InitializationQuestion
        session={session({ current_question_index: 1 })}
        onSubmitted={onSubmitted}
        onCancelled={vi.fn()}
      />
    );

    const textarea = screen.getByLabelText("Your answer");
    expect(textarea).toBeEnabled();
    expect(textarea).toHaveValue("");

    await userEvent.type(textarea, "second answer");
    expect(textarea).toHaveValue("second answer");

    const continueButton = screen.getByRole("button", { name: "Continue" });
    expect(continueButton).toBeEnabled();
    await userEvent.click(continueButton);

    await waitFor(() => expect(onSubmitted).toHaveBeenCalledTimes(2));
    const [, init] = answerCall.mock.calls[1];
    expect(JSON.parse(init!.body as string)).toEqual({ answer: "second answer", skipped: false });
  });
});
