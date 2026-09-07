import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProviderConnectionStatus } from "../api/types";
import { ProviderReadiness } from "./ProviderReadiness";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function connection(overrides: Partial<ProviderConnectionStatus> = {}): ProviderConnectionStatus {
  const status = overrides.status !== undefined ? overrides.status : "available";
  return {
    connection_id: "codex-cli",
    vendor: "openai",
    connection_type: "local_subscription_cli",
    display_name: "ChatGPT / Codex",
    roles: ["manager"],
    runtime_supported: true,
    implementation_status: "supported",
    status,
    billing_model: "included_plan",
    authenticated: true,
    subscription_type: "plus",
    detail_message: "",
    subscription_only: true,
    paid_fallback_allowed: false,
    credential_configured: null,
    billing_authorized: null,
    // Defaults to the same formula the backend uses for
    // LOCAL_SUBSCRIPTION_CLI connections unless a test overrides it
    // explicitly (e.g. an execution_ready=true/status=null API_KEY fixture).
    execution_ready: status === "available",
    ...overrides,
  };
}

describe("ProviderReadiness", () => {
  it("reports ready when every active-role connection is available", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([connection(), connection({ connection_id: "claude-code-cli", roles: ["primary_worker"] })])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(true));
  });

  it("blocks launch when a manager/primary-worker connection is not ready", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          connection({ status: "auth_required" }),
          connection({ connection_id: "claude-code-cli", roles: ["primary_worker"] }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(false));
    expect(await screen.findByRole("alert")).toHaveTextContent("Provider not ready");
  });

  it("an unavailable fallback-only connection never blocks readiness", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          connection(),
          connection({ connection_id: "claude-code-cli", roles: ["primary_worker"] }),
          connection({
            connection_id: "some-other-fallback",
            display_name: "Other Fallback",
            roles: ["fallback_worker"],
            status: "unavailable",
            authenticated: null,
          }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(true));
  });

  it("a connection carrying BOTH manager and fallback_worker still gates on its manager role", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          connection({ roles: ["manager", "fallback_worker"], status: "auth_required" }),
          connection({ connection_id: "claude-code-cli", roles: ["primary_worker"] }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(false));
  });

  it("an unassigned declared connection never blocks readiness", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          connection(),
          connection({ connection_id: "claude-code-cli", roles: ["primary_worker"] }),
          connection({
            connection_id: "openai-api",
            connection_type: "api_key",
            display_name: "OpenAI (API)",
            roles: [],
            runtime_supported: false,
            implementation_status: "not_implemented",
            status: null,
            billing_model: "provider_metered",
            authenticated: null,
            subscription_type: null,
            execution_ready: false,
          }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(true));
  });

  // 9. Allows an active Anthropic API primary worker when execution_ready
  // is true even though status is null (Phase 4A M5).
  it("allows launch when an active Anthropic API connection is execution_ready despite status=null", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          connection({
            connection_id: "anthropic-api-work", vendor: "anthropic", connection_type: "api_key",
            display_name: "Anthropic API", roles: ["primary_worker"], status: null,
            billing_model: "provider_metered", authenticated: null, subscription_type: null,
            credential_configured: true, billing_authorized: true, execution_ready: true,
          }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(true));
    expect(await screen.findByText("Ready to attempt")).toBeInTheDocument();
  });

  // 10. Blocks launch when execution_ready is false.
  it("blocks launch when an active Anthropic API connection is not execution_ready", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          connection({
            connection_id: "anthropic-api-work", vendor: "anthropic", connection_type: "api_key",
            display_name: "Anthropic API", roles: ["primary_worker"], status: null,
            billing_model: "provider_metered", authenticated: null, subscription_type: null,
            credential_configured: false, billing_authorized: true, execution_ready: false,
          }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(false));
  });

  it("never issues a call beyond the existing /providers endpoint", async () => {
    const fetchMock = vi.fn((_input?: RequestInfo | URL) => jsonResponse([connection()]));
    vi.stubGlobal("fetch", fetchMock);

    render(<ProviderReadiness onReadinessChange={vi.fn()} />);

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    for (const call of fetchMock.mock.calls) {
      expect(String(call[0])).toContain("/providers");
    }
  });
});
