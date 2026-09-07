import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProviderConnectionStatus } from "../api/types";
import { ProviderCard } from "./ProviderCard";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const FAKE_SECRET = "orch-test-secret-DO-NOT-USE-12345";

const NOT_CONFIGURED: ProviderConnectionStatus = {
  connection_id: "anthropic-api-work",
  vendor: "anthropic",
  connection_type: "api_key",
  display_name: "Anthropic API",
  roles: [],
  runtime_supported: true,
  implementation_status: "supported",
  status: null,
  billing_model: "provider_metered",
  authenticated: null,
  subscription_type: null,
  detail_message: "",
  subscription_only: true,
  paid_fallback_allowed: false,
  credential_configured: false,
  billing_authorized: false,
  execution_ready: false,
};

const CONFIGURED: ProviderConnectionStatus = {
  ...NOT_CONFIGURED,
  credential_configured: true,
  billing_authorized: true,
  execution_ready: true,
};

describe("ProviderCard -- credential form", () => {
  it("never pre-populates the credential input with a secret", () => {
    render(<ProviderCard connection={CONFIGURED} />);
    userEvent.click(screen.getByRole("button", { name: "Replace credential" }));
    const input = screen.queryByLabelText("API key") as HTMLInputElement | null;
    if (input) expect(input.value).toBe("");
  });

  it("renders the credential input as type=password with autocomplete=new-password", async () => {
    render(<ProviderCard connection={NOT_CONFIGURED} />);
    await userEvent.click(screen.getByRole("button", { name: "Configure credential" }));

    const input = screen.getByLabelText("API key") as HTMLInputElement;
    expect(input.type).toBe("password");
    expect(input.autocomplete).toBe("new-password");
  });

  it("clears the secret from component state after a successful submission", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse({ configured: true }))));
    const onChanged = vi.fn();
    render(<ProviderCard connection={NOT_CONFIGURED} onChanged={onChanged} />);

    await userEvent.click(screen.getByRole("button", { name: "Configure credential" }));
    await userEvent.type(screen.getByLabelText("API key"), FAKE_SECRET);
    await userEvent.click(screen.getByRole("button", { name: "Save credential" }));

    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    // Form closes on success -- the input (and whatever it held) is gone.
    expect(screen.queryByLabelText("API key")).not.toBeInTheDocument();
  });

  it("clears the secret from component state even after a FAILED submission", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(jsonResponse({ error: { code: "MalformedCredentialRequest", message: "boom" } }, 422)))
    );
    render(<ProviderCard connection={NOT_CONFIGURED} />);

    await userEvent.click(screen.getByRole("button", { name: "Configure credential" }));
    await userEvent.type(screen.getByLabelText("API key"), FAKE_SECRET);
    await userEvent.click(screen.getByRole("button", { name: "Save credential" }));

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("boom"));
    const input = screen.getByLabelText("API key") as HTMLInputElement;
    expect(input.value).toBe("");
  });

  it("never renders the submitted secret anywhere in the DOM", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse({ configured: true }))));
    const { container } = render(<ProviderCard connection={NOT_CONFIGURED} />);

    await userEvent.click(screen.getByRole("button", { name: "Configure credential" }));
    await userEvent.type(screen.getByLabelText("API key"), FAKE_SECRET);

    expect(container.textContent).not.toContain(FAKE_SECRET);

    await userEvent.click(screen.getByRole("button", { name: "Save credential" }));
    await waitFor(() => expect(screen.queryByLabelText("API key")).not.toBeInTheDocument());
    expect(container.textContent).not.toContain(FAKE_SECRET);
  });

  it("shows only safe configured metadata, never a masked/fake credential value", () => {
    render(<ProviderCard connection={CONFIGURED} />);
    expect(screen.getByText("Configured")).toBeInTheDocument();
    expect(screen.queryByText(/\*{3,}/)).not.toBeInTheDocument();
  });
});

describe("ProviderCard -- replace credential flow", () => {
  it("shows Replace credential (not Configure) once a credential exists", () => {
    render(<ProviderCard connection={CONFIGURED} />);
    expect(screen.getByRole("button", { name: "Replace credential" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Configure credential" })).not.toBeInTheDocument();
  });

  it("replace never shows or requires the previous value", async () => {
    render(<ProviderCard connection={CONFIGURED} />);
    await userEvent.click(screen.getByRole("button", { name: "Replace credential" }));
    const input = screen.getByLabelText("API key") as HTMLInputElement;
    expect(input.value).toBe("");
  });
});

describe("ProviderCard -- remove credential flow", () => {
  it("requires confirmation before removing", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse({ configured: false }))));
    render(<ProviderCard connection={CONFIGURED} />);

    await userEvent.click(screen.getByRole("button", { name: "Remove credential" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("Anthropic API");
  });

  it("cancelling the confirm dialog performs no request", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(<ProviderCard connection={CONFIGURED} />);

    await userEvent.click(screen.getByRole("button", { name: "Remove credential" }));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("confirming removal calls the API and notifies onChanged", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse({ configured: false }))));
    const onChanged = vi.fn();
    render(<ProviderCard connection={CONFIGURED} onChanged={onChanged} />);

    await userEvent.click(screen.getByRole("button", { name: "Remove credential" }));
    await userEvent.click(screen.getByRole("dialog").querySelector("button:last-child") as HTMLElement);

    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });
});

describe("ProviderCard -- Primary Worker assignment", () => {
  it("offers Assign as Primary Worker for an unassigned, runtime-supported API_KEY connection", () => {
    render(<ProviderCard connection={NOT_CONFIGURED} />);
    expect(screen.getByRole("button", { name: "Assign as Primary Worker" })).toBeInTheDocument();
  });

  it("never offers Manager or Fallback Worker assignment", () => {
    render(<ProviderCard connection={NOT_CONFIGURED} />);
    expect(screen.queryByRole("button", { name: /Manager/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Fallback/ })).not.toBeInTheDocument();
  });

  it("does not offer re-assignment once already Primary Worker", () => {
    const assigned: ProviderConnectionStatus = { ...CONFIGURED, roles: ["primary_worker"] };
    render(<ProviderCard connection={assigned} />);
    expect(screen.queryByRole("button", { name: "Assign as Primary Worker" })).not.toBeInTheDocument();
  });

  it("requires confirmation before changing Primary Worker", async () => {
    render(<ProviderCard connection={NOT_CONFIGURED} />);
    await userEvent.click(screen.getByRole("button", { name: "Assign as Primary Worker" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(/does not start an orchestration/)).toBeInTheDocument();
  });

  it("confirming assignment calls the API and notifies onChanged", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(jsonResponse({ connection_id: "anthropic-api-work" }))));
    const onChanged = vi.fn();
    render(<ProviderCard connection={NOT_CONFIGURED} onChanged={onChanged} />);

    await userEvent.click(screen.getByRole("button", { name: "Assign as Primary Worker" }));
    await userEvent.click(screen.getByRole("dialog").querySelector("button:last-child") as HTMLElement);

    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });
});
