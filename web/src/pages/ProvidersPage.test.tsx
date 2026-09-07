import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProviderConnectionStatus } from "../api/types";
import { ProvidersPage } from "./ProvidersPage";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const CONNECTIONS: ProviderConnectionStatus[] = [
  {
    connection_id: "claude-code-cli",
    vendor: "anthropic",
    connection_type: "local_subscription_cli",
    display_name: "Claude Code",
    roles: ["primary_worker"],
    runtime_supported: true,
    implementation_status: "supported",
    status: "auth_required",
    billing_model: "included_plan",
    authenticated: false,
    subscription_type: null,
    detail_message: "Claude Code is not logged in.",
    subscription_only: true,
    paid_fallback_allowed: false,
    credential_configured: null,
    billing_authorized: null,
    execution_ready: false,
  },
  {
    connection_id: "codex-cli",
    vendor: "openai",
    connection_type: "local_subscription_cli",
    display_name: "ChatGPT / Codex",
    roles: ["manager", "fallback_worker"],
    runtime_supported: true,
    implementation_status: "supported",
    status: "available",
    billing_model: "included_plan",
    authenticated: true,
    subscription_type: "plus",
    detail_message: "Codex account and rate-limit state look healthy.",
    subscription_only: true,
    paid_fallback_allowed: false,
    credential_configured: null,
    billing_authorized: null,
    execution_ready: true,
  },
];

const WITH_UNSUPPORTED: ProviderConnectionStatus[] = [
  ...CONNECTIONS,
  {
    connection_id: "openai-api",
    vendor: "openai",
    connection_type: "api_key",
    display_name: "OpenAI (API)",
    roles: [],
    runtime_supported: false,
    implementation_status: "not_implemented",
    status: null,
    billing_model: "provider_metered",
    authenticated: null,
    subscription_type: null,
    detail_message: "'api_key' connections for openai have no runtime implementation in this Orch version yet.",
    subscription_only: true,
    paid_fallback_allowed: false,
    credential_configured: null,
    billing_authorized: null,
    execution_ready: false,
  },
];

// Phase 4A M5 -- a fully-authorized, credential-configured, but
// remote-unverified Anthropic API connection.
const ANTHROPIC_API_READY: ProviderConnectionStatus = {
  connection_id: "anthropic-api-work",
  vendor: "anthropic",
  connection_type: "api_key",
  display_name: "Anthropic API",
  roles: ["primary_worker"],
  runtime_supported: true,
  implementation_status: "supported",
  status: null,
  billing_model: "provider_metered",
  authenticated: null,
  subscription_type: null,
  detail_message: "Credential configured and paid API usage authorized; remote validity has not been checked.",
  subscription_only: false,
  paid_fallback_allowed: false,
  credential_configured: true,
  billing_authorized: true,
  execution_ready: true,
};

describe("ProvidersPage", () => {
  // Q. Anthropic connection renders Claude Code / Included plan usage / Primary Worker.
  it("renders the Anthropic connection with its product name, billing, and role", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(CONNECTIONS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Claude Code")).toBeInTheDocument());
    expect(screen.getByText("Anthropic")).toBeInTheDocument();
    expect(screen.getByText("Primary Worker")).toBeInTheDocument();
    expect(screen.getAllByText("Included plan usage").length).toBeGreaterThan(0);
  });

  // R. OpenAI connection renders Manager + Fallback Worker, Included plan usage.
  it("renders the OpenAI connection with both Manager and Fallback Worker role badges", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(CONNECTIONS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("ChatGPT / Codex")).toBeInTheDocument());
    expect(screen.getByText("Manager")).toBeInTheDocument();
    expect(screen.getByText("Fallback Worker")).toBeInTheDocument();
  });

  // S. codex-cli renders as ONE connection card, not duplicate accounts.
  it("renders codex-cli as a single card, never a duplicate manager/fallback account", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(CONNECTIONS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getAllByText("ChatGPT / Codex").length).toBe(1));
    expect(screen.queryByText(/Same account as/)).not.toBeInTheDocument();
  });

  // T. auth required renders distinctly.
  it("shows auth-required status for Claude when not logged in", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(CONNECTIONS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Authentication required")).toBeInTheDocument());
  });

  // U. usage limited renders distinctly.
  it("shows usage-limit status distinctly", async () => {
    const usageLimited = CONNECTIONS.map((c) =>
      c.connection_id === "codex-cli" ? { ...c, status: "usage_limited" } : c
    );
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(usageLimited))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Usage limit reached")).toBeInTheDocument());
  });

  // V. billing uncertain renders distinctly.
  it("shows billing-uncertain status distinctly", async () => {
    const billingUncertain = CONNECTIONS.map((c) =>
      c.connection_id === "codex-cli" ? { ...c, status: "billing_uncertain" } : c
    );
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(billingUncertain))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Billing uncertain")).toBeInTheDocument());
  });

  // W. unsupported future connection renders truthfully.
  it("renders a declared-but-unsupported connection with a distinct implementation-state message", async () => {
    // Rendered alone (not alongside the two supported connections) so the
    // "no Authentication section" assertion below is unambiguous.
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse([WITH_UNSUPPORTED[2]]))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Not yet implemented")).toBeInTheDocument());
    expect(screen.getByText("Not supported by this Orch version yet.")).toBeInTheDocument();
    expect(screen.getByText("Not assigned to a role")).toBeInTheDocument();
    // Never rendered as an authentication section for an unsupported connection.
    expect(screen.queryByText("Authentication")).not.toBeInTheDocument();
  });

  // X. Non-local connection types never receive "Included plan usage".
  it("never shows Included plan usage for a non-local-subscription connection", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(WITH_UNSUPPORTED))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Provider usage charges apply")).toBeInTheDocument());
  });

  it("never invents usage numbers", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(CONNECTIONS))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Claude Code")).toBeInTheDocument());
    expect(screen.queryByText(/%\s*used/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\$\d/)).not.toBeInTheDocument();
  });

  // Y. provider cards never render raw credential material.
  it("never renders anything that looks like a credential", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse(WITH_UNSUPPORTED))));
    const { container } = render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Claude Code")).toBeInTheDocument());
    // Note: "api_key" itself is a legitimate CONNECTION TYPE name (not a
    // secret value) and is expected to appear in this card's own text --
    // only patterns that would indicate an actual credential VALUE are
    // checked here.
    const text = container.textContent?.toLowerCase() ?? "";
    for (const pattern of ["sk-", "password", "secret"]) {
      expect(text).not.toContain(pattern);
    }
  });

  // Z. Providers GUI represents Anthropic API billing/readiness truthfully.
  it("renders a fully-authorized Anthropic API connection truthfully, never as bare Ready/Available", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse([ANTHROPIC_API_READY]))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Anthropic API")).toBeInTheDocument());
    expect(screen.getByText("Provider usage charges apply")).toBeInTheDocument();
    expect(screen.getByText("Not checked")).toBeInTheDocument();
    expect(screen.getByText("Configured")).toBeInTheDocument();
    expect(screen.getByText("Authorized")).toBeInTheDocument();
    expect(screen.getByText("Not verified")).toBeInTheDocument();
  });

  // 12. Provider card never converts execution_ready=true into operational
  // "available"/bare "Ready".
  it("never renders bare Ready/Available for an execution-ready but unverified Anthropic API connection", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse([ANTHROPIC_API_READY]))));
    render(<ProvidersPage />);

    await waitFor(() => expect(screen.getByText("Anthropic API")).toBeInTheDocument());
    expect(screen.queryByText("Ready", { exact: true })).not.toBeInTheDocument();
    expect(screen.queryByText("Available", { exact: true })).not.toBeInTheDocument();
    expect(screen.getByText("Ready to attempt")).toBeInTheDocument();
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
