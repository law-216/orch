import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SettingsStatus } from "../api/types";
import { SettingsPage } from "./SettingsPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const SETTINGS: SettingsStatus = {
  host: "127.0.0.1",
  port: 8765,
  is_loopback: true,
  subscription_only: true,
  allow_paid_fallback: false,
  on_usage_limit: "wait_and_resume",
  outside_project_access: "human_approval_required",
};

describe("SettingsPage", () => {
  it("renders real safety and server state from the backend", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(SETTINGS))));
    render(<SettingsPage />);

    await waitFor(() => expect(screen.getByText("127.0.0.1")).toBeInTheDocument());
    expect(screen.getByText("8765")).toBeInTheDocument();
    expect(screen.getByText("Yes")).toBeInTheDocument();
    expect(screen.getAllByText("Disabled").length).toBeGreaterThan(0);
    expect(screen.getByText("wait and resume")).toBeInTheDocument();
    expect(screen.getByText("human approval required")).toBeInTheDocument();
  });

  it("flags a non-loopback host", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse({ ...SETTINGS, is_loopback: false }))));
    render(<SettingsPage />);

    await waitFor(() => expect(screen.getByText(/No — bound to a non-loopback address/)).toBeInTheDocument());
  });

  it("persists the polling interval preference to localStorage only", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(SETTINGS))));
    render(<SettingsPage />);

    await userEvent.selectOptions(screen.getByLabelText("Polling interval"), "10000");

    expect(window.localStorage.getItem("orch.dashboard.pollIntervalMs")).toBe("10000");
  });

  it("renders an ErrorState on API failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonResponse({ error: { code: "SettingsUnavailable", message: "boom" } }, 500)))
    );
    render(<SettingsPage />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("SettingsUnavailable");
  });
});
