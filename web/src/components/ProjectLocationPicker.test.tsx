import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProjectLocationPicker } from "./ProjectLocationPicker";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

type Handler = (init?: RequestInit) => Response;

function mockFetch(handlers: Record<string, Handler>) {
  return vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const path = url.replace(/^.*\/api\/v1/, "").split("?")[0];
    const handler = handlers[path];
    if (!handler) {
      return Promise.resolve(jsonResponse({ error: { code: "NoMockHandler", message: `No mock for ${path}` } }, 500));
    }
    return Promise.resolve(handler(init));
  });
}

const HOME_LOCATION = {
  location_id: "home",
  display_name: "Home",
  display_path: "~",
  exists: true,
  writable: true,
  is_default: true,
};

const PROJECTS_LOCATION = {
  location_id: "projects",
  display_name: "Projects",
  display_path: "~/Projects",
  exists: true,
  writable: true,
  is_default: false,
};

const BASE_HANDLERS: Record<string, Handler> = {
  "/init/locations": () => jsonResponse([HOME_LOCATION]),
  "/init/browse": () => jsonResponse({ location_id: "home", relative_path: "", entries: [] }),
};

function renderPicker(handlers: Record<string, Handler>, onSessionCreated = vi.fn()) {
  vi.stubGlobal("fetch", mockFetch({ ...BASE_HANDLERS, ...handlers }));
  render(
    <MemoryRouter>
      <ProjectLocationPicker onSessionCreated={onSessionCreated} />
    </MemoryRouter>
  );
  return { onSessionCreated };
}

describe("ProjectLocationPicker", () => {
  it("defaults to New Empty Project and can toggle to Existing Folder", async () => {
    renderPicker({});

    expect(await screen.findByLabelText("Project name")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("radio", { name: "Existing Folder" }));
    expect(screen.getByRole("button", { name: "Use This Folder" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Project name")).not.toBeInTheDocument();
  });

  it("disables Create Project until a valid name is entered", async () => {
    renderPicker({});

    const createButton = await screen.findByRole("button", { name: "Create Project" });
    expect(createButton).toBeDisabled();

    await userEvent.type(screen.getByLabelText("Project name"), "my-app");
    expect(createButton).toBeEnabled();
  });

  it("shows a live path preview as the name is typed, including the logical location", async () => {
    renderPicker({});

    await userEvent.type(await screen.findByLabelText("Project name"), "my-app");

    expect(screen.getByText(/Folder: ~\/my-app/)).toBeInTheDocument();
  });

  it("never creates a directory while typing -- only on explicit Create Project click", async () => {
    const newDirectory = vi.fn(() =>
      jsonResponse({ outcome: "created", location_id: "home", relative_path: "my-app", readme_written: false })
    );
    const startSession = vi.fn(() => jsonResponse({ session_id: "sess-1", stage: "inspecting" }));
    const { onSessionCreated } = renderPicker({ "/init/new-directory": newDirectory, "/init/sessions": startSession });

    await userEvent.type(await screen.findByLabelText("Project name"), "my-app");
    expect(newDirectory).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Create Project" }));

    await waitFor(() => expect(onSessionCreated).toHaveBeenCalledWith("sess-1"));
    expect(newDirectory).toHaveBeenCalledTimes(1);
    expect(startSession).toHaveBeenCalledTimes(1);
  });

  it("uses an existing folder and creates a session on confirmation", async () => {
    const startSession = vi.fn(() => jsonResponse({ session_id: "sess-2", stage: "inspecting" }));
    const { onSessionCreated } = renderPicker({ "/init/sessions": startSession });

    await userEvent.click(await screen.findByRole("radio", { name: "Existing Folder" }));
    await userEvent.click(screen.getByRole("button", { name: "Use This Folder" }));

    await waitFor(() => expect(onSessionCreated).toHaveBeenCalledWith("sess-2"));
  });

  it("shows an already-initialized message instead of a raw error", async () => {
    renderPicker({
      "/init/sessions": () =>
        jsonResponse(
          { error: { code: "ProjectAlreadyInitializedError", message: "already has .orch/" } },
          409
        ),
    });

    await userEvent.click(await screen.findByRole("radio", { name: "Existing Folder" }));
    await userEvent.click(screen.getByRole("button", { name: "Use This Folder" }));

    expect(await screen.findByText(/already initialized with Orch/i)).toBeInTheDocument();
  });

  it("populates the location dropdown from the backend", async () => {
    renderPicker({ "/init/locations": () => jsonResponse([HOME_LOCATION, PROJECTS_LOCATION]) });

    await screen.findByLabelText("Project name");

    expect(screen.getByRole("option", { name: "Home" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Projects" })).toBeInTheDocument();
  });

  it("auto-selects the backend-marked default location", async () => {
    renderPicker({
      "/init/locations": () =>
        jsonResponse([{ ...HOME_LOCATION, is_default: false }, { ...PROJECTS_LOCATION, is_default: true }]),
    });

    await screen.findByLabelText("Project name");

    expect(screen.getByLabelText("Location")).toHaveValue("projects");
    expect(screen.getByText(/Folder: ~\/Projects/)).toBeInTheDocument();
  });

  it("treats an empty location set as an error, not a blank dropdown", async () => {
    renderPicker({ "/init/locations": () => jsonResponse([]) });

    expect(await screen.findByRole("alert")).toHaveTextContent(/no project locations/i);
    expect(screen.queryByLabelText("Location")).not.toBeInTheDocument();
  });

  it("shows an error when the locations API call fails", async () => {
    renderPicker({
      "/init/locations": () => jsonResponse({ error: { code: "ServerError", message: "boom" } }, 500),
    });

    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    expect(screen.queryByLabelText("Location")).not.toBeInTheDocument();
  });

  it("updates the preview when the location changes", async () => {
    renderPicker({ "/init/locations": () => jsonResponse([HOME_LOCATION, PROJECTS_LOCATION]) });

    await userEvent.type(await screen.findByLabelText("Project name"), "my-app");
    expect(screen.getByText(/Folder: ~\/my-app/)).toBeInTheDocument();

    await userEvent.selectOptions(screen.getByLabelText("Location"), "projects");

    expect(screen.getByText(/Folder: ~\/Projects\/my-app/)).toBeInTheDocument();
  });
});
