import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RoadmapBuilder } from "./RoadmapBuilder";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("RoadmapBuilder", () => {
  it("starts with one stage and supports Add Stage", async () => {
    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);

    expect(screen.getAllByText(/^Stage \d+$/)).toHaveLength(1);
    await userEvent.click(screen.getByRole("button", { name: "+ Add Stage" }));
    expect(screen.getAllByText(/^Stage \d+$/)).toHaveLength(2);
  });

  it("removes a stage", async () => {
    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "+ Add Stage" }));

    await userEvent.click(screen.getAllByRole("button", { name: /Remove stage 1/ })[0]);

    expect(screen.getAllByText(/^Stage \d+$/)).toHaveLength(1);
  });

  it("reorders stages with move up/down", async () => {
    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "+ Add Stage" }));

    const titleInputs = screen.getAllByLabelText("Title");
    await userEvent.type(titleInputs[0], "First");
    await userEvent.type(titleInputs[1], "Second");

    await userEvent.click(screen.getByRole("button", { name: /Move stage 2 up/ }));

    const reordered = screen.getAllByLabelText("Title") as HTMLInputElement[];
    expect(reordered[0].value).toBe("Second");
    expect(reordered[1].value).toBe("First");
  });

  it("auto-suggests a kebab-case stage id from the title, editable afterward", async () => {
    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);

    await userEvent.type(screen.getByLabelText("Title"), "Core Task Model");
    expect((screen.getByLabelText("Stage ID") as HTMLInputElement).value).toBe("core-task-model");

    await userEvent.clear(screen.getByLabelText("Stage ID"));
    await userEvent.type(screen.getByLabelText("Stage ID"), "custom-id");
    // Further title edits must not clobber a manually-set id.
    await userEvent.type(screen.getByLabelText("Title"), "!");
    expect((screen.getByLabelText("Stage ID") as HTMLInputElement).value).toBe("custom-id");
  });

  it("edits acceptance criteria as one item per line", async () => {
    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);

    const textarea = screen.getByLabelText("Acceptance criteria (one per line)") as HTMLTextAreaElement;
    await userEvent.type(textarea, "First criterion{enter}Second criterion");

    expect(textarea.value).toBe("First criterion\nSecond criterion");
  });

  it("shows structured validation errors from the backend, not a raw dump", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse({
          ok: false,
          definition: null,
          errors: [{ path: "goal", message: "'goal' must be a non-empty string.", code: "required" }],
        })
      )
    );

    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Validate" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("goal: 'goal' must be a non-empty string.");
  });

  it("saves successfully and reports the definition upward", async () => {
    const savedDefinition = {
      schema_version: 1,
      name: "My Roadmap",
      goal: "Ship it.",
      stages: [{ id: "foundation", title: "Foundation", objective: "Set up.", acceptance_criteria: [], constraints: [], notes: "" }],
    };
    vi.stubGlobal("fetch", vi.fn(() => jsonResponse({ ok: true, definition: savedDefinition, errors: [] })));
    const onSaved = vi.fn();

    render(<RoadmapBuilder projectId="proj-1" onSaved={onSaved} />);
    await userEvent.click(screen.getByRole("button", { name: "Save Roadmap" }));

    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(savedDefinition));
  });

  it("switches to YAML mode and sends raw text on Validate", async () => {
    const validateCall = vi.fn((_input?: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({ ok: true, definition: null, errors: [] })
    );
    vi.stubGlobal("fetch", validateCall);

    render(<RoadmapBuilder projectId="proj-1" onSaved={vi.fn()} />);
    await userEvent.click(screen.getByRole("radio", { name: "YAML" }));
    await userEvent.click(screen.getByRole("button", { name: "Validate" }));

    await waitFor(() => expect(validateCall).toHaveBeenCalledTimes(1));
    const [, init] = validateCall.mock.calls[0];
    const body = JSON.parse(init!.body as string);
    expect(typeof body.roadmap_yaml).toBe("string");
    expect(body.roadmap_yaml).toContain("schema_version: 1");
  });
});
