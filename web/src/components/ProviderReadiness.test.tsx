import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProviderStatus } from "../api/types";
import { ProviderReadiness } from "./ProviderReadiness";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function provider(overrides: Partial<ProviderStatus> = {}): ProviderStatus {
  return {
    provider_key: "openai_manager",
    display_name: "OpenAI / ChatGPT",
    role: "Manager",
    status: "available",
    authenticated: true,
    subscription_type: "subscription",
    detail_message: "",
    shared_account_with: null,
    subscription_only: true,
    paid_fallback_allowed: false,
    ...overrides,
  };
}

describe("ProviderReadiness", () => {
  it("reports ready when every required provider is available", async () => {
    vi.stubGlobal("fetch", vi.fn(() => jsonResponse([provider(), provider({ provider_key: "claude", role: "Primary Worker" })])));
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(true));
  });

  it("blocks launch when a required provider is not ready", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          provider({ status: "auth_required" }),
          provider({ provider_key: "claude", role: "Primary Worker" }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(false));
    expect(await screen.findByRole("alert")).toHaveTextContent("Provider not ready");
  });

  it("an unavailable fallback provider never blocks readiness", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        jsonResponse([
          provider(),
          provider({ provider_key: "claude", role: "Primary Worker" }),
          provider({ provider_key: "codex", role: "Fallback Worker", status: "unavailable" }),
        ])
      )
    );
    const onReadinessChange = vi.fn();

    render(<ProviderReadiness onReadinessChange={onReadinessChange} />);

    await waitFor(() => expect(onReadinessChange).toHaveBeenCalledWith(true));
  });

  it("never issues a call beyond the existing /providers endpoint", async () => {
    const fetchMock = vi.fn((_input?: RequestInfo | URL) => jsonResponse([provider()]));
    vi.stubGlobal("fetch", fetchMock);

    render(<ProviderReadiness onReadinessChange={vi.fn()} />);

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    for (const call of fetchMock.mock.calls) {
      expect(String(call[0])).toContain("/providers");
    }
  });
});
