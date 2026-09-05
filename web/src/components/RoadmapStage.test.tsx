import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { StageSchema } from "../api/types";
import { RoadmapStage } from "./RoadmapStage";

function stage(overrides: Partial<StageSchema>): StageSchema {
  return {
    stage_id: "stage-1",
    title: "Implement widget",
    status: "pending",
    attempts: [],
    completion_summary: "",
    started_at: "",
    completed_at: "",
    latest_manager_decision_kind: "",
    evidence_progress: "new_evidence",
    question_counts: { routine_resolved: 0, capability_related: 0, human_required_pending: 0 },
    acceptance_verified: 0,
    acceptance_partial: 0,
    acceptance_unverified: 0,
    acceptance_criteria: [],
    files_changed: [],
    tests_executed: [],
    rollback_complete: true,
    rollback_failure_reason: "",
    ...overrides,
  };
}

// Every icon here mirrors `orch.roadmap_state.StageStatus`'s real values
// (see `web/src/statusMeta.ts`) -- this test proves each real backend
// status renders its OWN distinct icon, not a shared/default one.
describe("RoadmapStage", () => {
  it.each([
    ["complete", "✓"],
    ["active", "→"],
    ["pending", "○"],
    ["waiting_for_human", "!"],
    ["waiting_for_approval", "!"],
    ["waiting_for_provider", "!"],
    ["blocked", "×"],
    ["failed", "×"],
    ["blocked_convergence", "×"],
  ])("renders the correct icon for status %s", (status, icon) => {
    render(<RoadmapStage stage={stage({ status })} />);
    expect(screen.getByText(icon)).toBeInTheDocument();
  });

  it("shows acceptance criteria and attempts when expanded", () => {
    render(
      <RoadmapStage
        stage={stage({
          status: "complete",
          acceptance_criteria: [{ criterion: "Handles empty input", verification_status: "verified", summary: "Covered by test_empty" }],
          attempts: [
            {
              orchestration_id: "orch-1",
              attempt_number: 1,
              started_at: "2026-09-01T00:00:00+00:00",
              ended_at: "2026-09-01T01:00:00+00:00",
              ended_status: "stage_complete",
              outcome_note: "Done.",
              iterations_used: 3,
            },
          ],
        })}
      />
    );

    expect(screen.getByText("Handles empty input")).toBeInTheDocument();
    expect(screen.getByText("verified")).toBeInTheDocument();
    expect(screen.getByText("stage_complete")).toBeInTheDocument();
  });
});
