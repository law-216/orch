import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ResumeConfirmModal } from "./ResumeConfirmModal";
import { StartRoadmapConfirmModal } from "./StartRoadmapConfirmModal";

describe("ResumeConfirmModal", () => {
  it("requires the confirmation checkbox before Resume is enabled", async () => {
    render(<ResumeConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} />);

    const resumeButton = screen.getByRole("button", { name: "Resume" });
    expect(resumeButton).toBeDisabled();

    await userEvent.click(screen.getByRole("checkbox"));
    expect(resumeButton).toBeEnabled();
  });

  it("never pre-checks the confirmation on open", () => {
    render(<ResumeConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} />);
    expect(screen.getByRole("checkbox")).not.toBeChecked();
  });

  it("calls onConfirm only after the checkbox is ticked", async () => {
    const onConfirm = vi.fn().mockResolvedValue(undefined);
    render(<ResumeConfirmModal onConfirm={onConfirm} onCancel={vi.fn()} submitting={false} />);

    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Resume" }));

    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("calls onCancel when the backdrop is clicked", async () => {
    const onCancel = vi.fn();
    render(<ResumeConfirmModal onConfirm={vi.fn()} onCancel={onCancel} submitting={false} />);

    await userEvent.click(screen.getByRole("presentation"));

    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("renders a submit error as an alert", () => {
    render(
      <ResumeConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} submitError="Resume failed." />
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Resume failed.");
  });
});

describe("StartRoadmapConfirmModal", () => {
  it("requires the confirmation checkbox before Start is enabled", async () => {
    render(<StartRoadmapConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} />);

    const startButton = screen.getByRole("button", { name: "Start" });
    expect(startButton).toBeDisabled();

    await userEvent.click(screen.getByRole("checkbox"));
    expect(startButton).toBeEnabled();
  });

  it("explains that AI orchestration is about to begin", () => {
    render(<StartRoadmapConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} />);
    expect(screen.getByText(/begin AI orchestration/i)).toBeInTheDocument();
  });
});
