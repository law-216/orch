import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { UpdateStatus } from "../api/types";
import { UpdatesPage } from "./UpdatesPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const IDLE_STATUS: UpdateStatus = {
  current_version: "0.1.0",
  status: "idle",
  channel: "stable",
  target_version: null,
  release_notes_url: null,
  failure_reason: null,
  updated_at: "2026-09-08T00:00:00+00:00",
  instance_id: "instance-secret-abc",
};

const READY_STATUS: UpdateStatus = {
  ...IDLE_STATUS,
  status: "ready_to_install",
  target_version: "0.2.0",
};

describe("UpdatesPage", () => {
  it("shows the current version and channel once loaded", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(IDLE_STATUS))));
    render(<UpdatesPage />);

    await waitFor(() => expect(screen.getByText("0.1.0")).toBeInTheDocument());
    // "stable" appears both as the fact value AND as the (disabled) active
    // channel button label -- both are correct, so assert there are two.
    expect(screen.getAllByText("stable")).toHaveLength(2);
    expect(screen.getByText("Up to date")).toBeInTheDocument();
  });

  it("checking for an update with none available shows an up-to-date message", async () => {
    const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
      if (String(url).includes("/updates/check")) {
        return Promise.resolve(
          jsonResponse({ available: false, current_version: "0.1.0", channel: "stable", available_version: null, release_notes_url: null, error: null })
        );
      }
      return Promise.resolve(jsonResponse(IDLE_STATUS));
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByText("0.1.0")).toBeInTheDocument());

    await userEvent.click(screen.getByRole("button", { name: "Check for updates" }));

    await waitFor(() => expect(screen.getByText("You're on the latest version for this channel.")).toBeInTheDocument());
  });

  it("checking for an update that IS available shows a Download button, never auto-downloads", async () => {
    const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
      if (String(url).includes("/updates/check")) {
        return Promise.resolve(
          jsonResponse({
            available: true, current_version: "0.1.0", channel: "stable", available_version: "0.2.0",
            release_notes_url: "https://example.test/notes", error: null,
          })
        );
      }
      return Promise.resolve(jsonResponse(IDLE_STATUS));
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByText("0.1.0")).toBeInTheDocument());

    await userEvent.click(screen.getByRole("button", { name: "Check for updates" }));

    await waitFor(() => expect(screen.getByRole("button", { name: "Download 0.2.0" })).toBeInTheDocument());
    // Never downloaded automatically -- only a GET (status) and the one
    // POST /updates/check have happened, no POST /updates/download.
    const downloadCalls = fetchMock.mock.calls.filter((call) => String(call[0]).includes("/updates/download"));
    expect(downloadCalls).toHaveLength(0);
  });

  it("clicking Download sends confirm: true", async () => {
    const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
      if (String(url).includes("/updates/check")) {
        return Promise.resolve(
          jsonResponse({ available: true, current_version: "0.1.0", channel: "stable", available_version: "0.2.0", release_notes_url: null, error: null })
        );
      }
      if (String(url).includes("/updates/download")) {
        return Promise.resolve(jsonResponse(READY_STATUS));
      }
      return Promise.resolve(jsonResponse(IDLE_STATUS));
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByText("0.1.0")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Check for updates" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Download 0.2.0" })).toBeInTheDocument());

    await userEvent.click(screen.getByRole("button", { name: "Download 0.2.0" }));

    await waitFor(() => {
      const downloadCall = fetchMock.mock.calls.find((call) => String(call[0]).includes("/updates/download"));
      expect(downloadCall).toBeTruthy();
      expect(JSON.parse(String(downloadCall![1]!.body))).toEqual({ confirm: true });
    });
  });

  it("READY_TO_INSTALL shows an Install button that opens a checkbox-gated confirmation, never installs without it", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(READY_STATUS))));
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Install 0.2.0" })).toBeInTheDocument());

    await userEvent.click(screen.getByRole("button", { name: "Install 0.2.0" }));

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    const confirmButton = screen.getByRole("button", { name: "Install and restart" });
    expect(confirmButton).toBeDisabled(); // checkbox not yet ticked
  });

  it("installing sends confirm: true AND the instance id header from the loaded status", async () => {
    const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
      if (String(url).includes("/updates/install")) {
        return Promise.resolve(jsonResponse({ status: "installing" }));
      }
      return Promise.resolve(jsonResponse(READY_STATUS));
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Install 0.2.0" })).toBeInTheDocument());

    await userEvent.click(screen.getByRole("button", { name: "Install 0.2.0" }));
    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Install and restart" }));

    await waitFor(() => {
      const installCall = fetchMock.mock.calls.find((call) => String(call[0]).includes("/updates/install"));
      expect(installCall).toBeTruthy();
      expect(JSON.parse(String(installCall![1]!.body))).toEqual({ confirm: true });
      const headers = installCall![1]!.headers as Record<string, string>;
      expect(headers["X-Orch-Instance-Id"]).toBe("instance-secret-abc");
    });
  });

  it("a verification failure from the backend is shown verbatim, not as a stack trace", async () => {
    const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
      if (String(url).includes("/updates/install")) {
        return Promise.resolve(
          jsonResponse({ error: { code: "UpdateNotReadyToInstall", message: "Update could not be verified and was not installed.", details: null } }, 409)
        );
      }
      return Promise.resolve(jsonResponse(READY_STATUS));
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Install 0.2.0" })).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Install 0.2.0" }));
    await userEvent.click(screen.getByRole("checkbox"));
    await userEvent.click(screen.getByRole("button", { name: "Install and restart" }));

    // Shown inside the still-open modal's own error slot AND the page's
    // action-error banner -- both render the same verbatim, secret-free
    // message (never a stack trace).
    await waitFor(() =>
      expect(screen.getAllByText("Update could not be verified and was not installed.").length).toBeGreaterThanOrEqual(1)
    );
  });

  it("changing channel requires confirmation and sends the chosen channel", async () => {
    const fetchMock = vi.fn((url: string, _init?: RequestInit) => {
      if (String(url).includes("/updates/channel")) {
        return Promise.resolve(jsonResponse({ ...IDLE_STATUS, channel: "beta" }));
      }
      return Promise.resolve(jsonResponse(IDLE_STATUS));
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByText("0.1.0")).toBeInTheDocument());

    await userEvent.click(screen.getByRole("button", { name: "beta" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Switch channel" }));

    await waitFor(() => {
      const channelCall = fetchMock.mock.calls.find((call) => String(call[0]).includes("/updates/channel"));
      expect(channelCall).toBeTruthy();
      expect(JSON.parse(String(channelCall![1]!.body))).toEqual({ channel: "beta", confirm: true });
    });
  });

  it("the currently active channel button is disabled and never itself opens a confirmation", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(IDLE_STATUS))));
    render(<UpdatesPage />);
    await waitFor(() => expect(screen.getByText("0.1.0")).toBeInTheDocument());

    expect(screen.getByRole("button", { name: "stable" })).toBeDisabled();
  });
});
