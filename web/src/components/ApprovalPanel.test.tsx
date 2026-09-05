import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { PendingApproval } from "../api/types";
import { ApprovalPanel } from "./ApprovalPanel";

const APPROVAL: PendingApproval = {
  run_id: "run-1",
  approval_id: "approval-1",
  action_type: "edit_file",
  targets: ["src/app.py"],
  command_summary: "",
  reason: "Editing outside the automatic policy.",
};

describe("ApprovalPanel", () => {
  it("renders run/approval linkage and action details", () => {
    render(
      <ApprovalPanel approval={APPROVAL} onApprove={vi.fn()} onReject={vi.fn()} submitting={false} />
    );

    expect(screen.getByText("Waiting for approval")).toBeInTheDocument();
    expect(screen.getByText("run-1")).toBeInTheDocument();
    expect(screen.getByText("approval-1")).toBeInTheDocument();
    expect(screen.getByText("edit file")).toBeInTheDocument();
    expect(screen.getByText("src/app.py")).toBeInTheDocument();
    expect(screen.getByText("Editing outside the automatic policy.")).toBeInTheDocument();
  });

  it("calls onApprove when Approve is clicked", async () => {
    const onApprove = vi.fn().mockResolvedValue(undefined);
    render(<ApprovalPanel approval={APPROVAL} onApprove={onApprove} onReject={vi.fn()} submitting={false} />);

    await userEvent.click(screen.getByRole("button", { name: "Approve" }));

    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it("calls onReject when Reject is clicked", async () => {
    const onReject = vi.fn().mockResolvedValue(undefined);
    render(<ApprovalPanel approval={APPROVAL} onApprove={vi.fn()} onReject={onReject} submitting={false} />);

    await userEvent.click(screen.getByRole("button", { name: "Reject" }));

    expect(onReject).toHaveBeenCalledTimes(1);
  });

  it("disables both buttons and shows a pending label for the clicked action while submitting", async () => {
    const onApprove = vi.fn().mockResolvedValue(undefined);
    const { rerender } = render(
      <ApprovalPanel approval={APPROVAL} onApprove={onApprove} onReject={vi.fn()} submitting={false} />
    );

    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    rerender(<ApprovalPanel approval={APPROVAL} onApprove={onApprove} onReject={vi.fn()} submitting />);

    await waitFor(() => expect(screen.getByRole("button", { name: "Approving…" })).toBeDisabled());
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
  });

  it("renders an API failure message as an alert", () => {
    render(
      <ApprovalPanel
        approval={APPROVAL}
        onApprove={vi.fn()}
        onReject={vi.fn()}
        submitting={false}
        submitError="Could not reach the Orch API."
      />
    );

    expect(screen.getByRole("alert")).toHaveTextContent("Could not reach the Orch API.");
  });
});
