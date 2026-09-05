import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProviderStatus } from "../api/types";
import { ProvidersPage } from "./ProvidersPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const PROVIDERS: ProviderStatus[] = [
  {
    provider_key: "openai_manager",
    display_name: "OpenAI / ChatGPT",
    role: "Manager",
    status: "available",
    authenticated: true,
    subscription_type: "plus",
    detail_message: "Codex account and rate-limit state look healthy.",
    shared_account_with: "codex",
    subscription_only: true,
    paid_fallback_allowed: false,
  },
  {
    provider_key: "claude",
    display_name: "Claude",
    role: "Primary Worker",
    status: "auth_required",
    authenticated: false,
    subscription_type: null,
    detail_message: "Claude Code is not logged in.",
    shared_account_with: null,
    subscription_only: true,
    paid_fallback_allowed: false,
  },
  {
    provider_key: "codex",
    display_name: "Codex",
    role: "Fallback Worker",
    status: "available",
    authenticated: true,
    subscription_type: "plus",
    detail_message: "Codex account and rate-limit state look healthy.",
    shared_account_with: "openai_manager",
    subscription_only: true,
    paid_fallback_allowed: false,
  },
];

describe("ProvidersPage", () => {
  it("renders the real provider status schema for all three roles", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(PROVIDERS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("OpenAI / ChatGPT")).toBeInTheDocument());
    expect(screen.getByText("Manager")).toBeInTheDocument();
    expect(screen.getByText("Claude")).toBeInTheDocument();
    expect(screen.getByText("Primary Worker")).toBeInTheDocument();
    expect(screen.getByText("Codex")).toBeInTheDocument();
    expect(screen.getByText("Fallback Worker")).toBeInTheDocument();
  });

  it("never invents usage numbers -- always shows the fixed unavailable string", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(PROVIDERS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getAllByText("Usage metrics unavailable").length).toBe(3));
    // No stray numeric-looking usage figure anywhere on the page.
    expect(screen.queryByText(/%\s*used/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\$\d/)).not.toBeInTheDocument();
  });

  it("shows the shared-account note between the Manager and Fallback Worker roles", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(PROVIDERS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getAllByText(/Same account as/).length).toBe(2));
  });

  it("shows auth-required status for Claude when not logged in", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(PROVIDERS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Authentication required")).toBeInTheDocument());
  });

  it("renders an ErrorState on API failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonResponse({ error: { code: "ProviderCheckFailed", message: "boom" } }, 500)))
    );
    render(<ProvidersPage />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("ProviderCheckFailed");
  });
});
