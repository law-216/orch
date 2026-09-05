import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { BlockerPanel } from "./BlockerPanel";

// Every blocker type here matches a real value of
// `orch.roadmap_state.RoadmapStatus.blocker` -- see `web/src/statusMeta.ts`.
// Each renders its own distinct label, never inferred from free text.
describe("BlockerPanel", () => {
  it("renders nothing when there are no blockers", () => {
    const { container } = render(<BlockerPanel blockers={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it.each([
    ["human", "Waiting on a human answer"],
    ["approval", "Waiting on approval"],
    ["provider", "Provider issue"],
    ["capability", "Capability gap"],
    ["convergence", "No progress detected"],
    ["rollback", "Rollback needed"],
    ["execution", "Execution failure"],
  ])("renders a distinct label for blocker type %s", (blocker, label) => {
    render(<BlockerPanel blockers={[blocker]} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it("renders every blocker distinctly when several are present at once", () => {
    render(<BlockerPanel blockers={["human", "provider"]} />);
    expect(screen.getByText("Waiting on a human answer")).toBeInTheDocument();
    expect(screen.getByText("Provider issue")).toBeInTheDocument();
  });
});
