import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { LaunchConfirmModal } from "./LaunchConfirmModal";

describe("LaunchConfirmModal", () => {
  it("requires the confirmation checkbox before Start is enabled, and never pre-checks it", () => {
    render(<LaunchConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} />);

    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  });

  it("calls onConfirm only after the checkbox is ticked", async () => {
    const onConfirm = vi.fn().mockResolvedValue(undefined);
    render(<LaunchConfirmModal onConfirm={onConfirm} onCancel={vi.fn()} submitting={false} />);

    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Start" }));

    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("explains that credit reload/top-up must be off", () => {
    render(<LaunchConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} />);
    expect(screen.getByText(/automatic credit reload\/top-up is OFF/i)).toBeInTheDocument();
  });

  it("renders a submit error as an alert", () => {
    render(<LaunchConfirmModal onConfirm={vi.fn()} onCancel={vi.fn()} submitting={false} submitError="Start failed." />);
    expect(screen.getByRole("alert")).toHaveTextContent("Start failed.");
  });
});
