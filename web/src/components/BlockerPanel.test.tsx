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
    ["verification", "Could not complete verification"],
    ["manager_cannot_proceed", "Manager could not proceed"],
  ])("renders a distinct label for blocker type %s", (blocker, label) => {
    render(<BlockerPanel blockers={[blocker]} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it("renders every blocker distinctly when several are present at once", () => {
    render(<BlockerPanel blockers={["human", "provider"]} />);
    expect(screen.getByText("Waiting on a human answer")).toBeInTheDocument();
    expect(screen.getByText("Provider issue")).toBeInTheDocument();
  });

  // A `cannot_proceed`/verification blocker must render its OWN distinct
  // label -- never fall back to (or be confused with) "Provider issue",
  // which is the exact live-incident mislabel this milestone fixes.
  it("renders the verification blocker distinctly from a provider issue", () => {
    render(<BlockerPanel blockers={["verification"]} />);
    expect(screen.getByText("Could not complete verification")).toBeInTheDocument();
    expect(screen.queryByText("Provider issue")).not.toBeInTheDocument();
  });

  it("renders a generic manager cannot_proceed distinctly from a provider issue", () => {
    render(<BlockerPanel blockers={["manager_cannot_proceed"]} />);
    expect(screen.getByText("Manager could not proceed")).toBeInTheDocument();
    expect(screen.queryByText("Provider issue")).not.toBeInTheDocument();
  });

  // The manager's bounded reason (`RoadmapRunDetail.error_message`) renders
  // as supporting detail, never used to pick the label itself.
  it("renders the manager's bounded reason as supporting detail when given", () => {
    render(
      <BlockerPanel
        blockers={["verification"]}
        errorMessage="The acceptance criterion requiring the complete pytest suite to pass still lacks observed evidence."
      />
    );
    expect(
      screen.getByText(
        "The acceptance criterion requiring the complete pytest suite to pass still lacks observed evidence."
      )
    ).toBeInTheDocument();
  });

  it("renders no detail paragraph when errorMessage is not given", () => {
    const { container } = render(<BlockerPanel blockers={["provider"]} />);
    expect(container.querySelectorAll("p").length).toBe(1); // only the "Blocked" heading
  });
});
