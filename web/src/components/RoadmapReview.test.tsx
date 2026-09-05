import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { RoadmapDefinitionSchema } from "../api/types";
import { RoadmapReview } from "./RoadmapReview";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const DEFINITION: RoadmapDefinitionSchema = {
  schema_version: 1,
  name: "My Roadmap",
  goal: "Ship the thing.",
  stages: [
    { id: "foundation", title: "Foundation", objective: "Set up.", acceptance_criteria: [], constraints: [], notes: "" },
    { id: "core", title: "Core Model", objective: "Build it.", acceptance_criteria: [], constraints: [], notes: "" },
  ],
};

const PERMISSIONS = { automatic: ["edit_file"], human_approval_required: ["git_push"], notes: [] };

describe("RoadmapReview", () => {
  it("shows the project goal and every stage title", async () => {
    vi.stubGlobal("fetch", vi.fn(() => jsonResponse([])));

    render(<RoadmapReview definition={DEFINITION} permissions={PERMISSIONS} onReadinessChange={vi.fn()} />);

    expect(screen.getByText("My Roadmap")).toBeInTheDocument();
    expect(screen.getByText("Ship the thing.")).toBeInTheDocument();
    expect(screen.getByText("Stages (2)")).toBeInTheDocument();
    expect(screen.getByText("Foundation")).toBeInTheDocument();
    expect(screen.getByText("Core Model")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/Checking provider status/)).not.toBeInTheDocument());
  });

  it("renders the permission summary", async () => {
    vi.stubGlobal("fetch", vi.fn(() => jsonResponse([])));

    render(<RoadmapReview definition={DEFINITION} permissions={PERMISSIONS} onReadinessChange={vi.fn()} />);

    expect(await screen.findByText("File edits")).toBeInTheDocument();
  });

  it("propagates provider readiness from ProviderReadiness", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          {
            provider_key: "openai_manager",
            display_name: "OpenAI",
            role: "Manager",
            status: "auth_required",
            authenticated: false,
            subscription_type: null,
            detail_message: "",
            shared_account_with: null,
            subscription_only: true,
            paid_fallback_allowed: false,
          },
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<RoadmapReview definition={DEFINITION} permissions={PERMISSIONS} onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(false));
  });
});
