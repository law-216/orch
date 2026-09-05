import { useState } from "react";
import type { PendingApproval } from "../api/types";
import styles from "./ApprovalPanel.module.css";

interface Props {
  approval: PendingApproval;
  onApprove: () => Promise<void>;
  onReject: () => Promise<void>;
  submitting: boolean;
  submitError?: string | null;
}

// Thin UI over `orch.executor.approve_run`/`reject_run` (via the API's
// `runs/{run_id}/approve|reject` endpoints) -- never auto-approves, never
// decides anything itself. See `orch.api.routes.runs`'s own docstrings:
// approve does NOT execute, it only records the decision.
export function ApprovalPanel({ approval, onApprove, onReject, submitting, submitError }: Props) {
  const [pendingAction, setPendingAction] = useState<"approve" | "reject" | null>(null);

  return (
    <div className={styles.panel} role="region" aria-label="Waiting for approval">
      <p className={styles.heading}>Waiting for approval</p>
      <dl className={styles.factList}>
        <dt>Run ID</dt>
        <dd className="mono">{approval.run_id}</dd>
        <dt>Approval ID</dt>
        <dd className="mono">{approval.approval_id}</dd>
      </dl>
      {submitError ? (
        <p className={styles.error} role="alert">
          {submitError}
        </p>
      ) : null}
      <div className={styles.actions}>
        <button
          type="button"
          className={styles.approveButton}
          disabled={submitting}
          onClick={() => {
            setPendingAction("approve");
            void onApprove();
          }}
        >
          {submitting && pendingAction === "approve" ? "Approving…" : "Approve"}
        </button>
        <button
          type="button"
          className={styles.rejectButton}
          disabled={submitting}
          onClick={() => {
            setPendingAction("reject");
            void onReject();
          }}
        >
          {submitting && pendingAction === "reject" ? "Rejecting…" : "Reject"}
        </button>
      </div>
    </div>
  );
}
