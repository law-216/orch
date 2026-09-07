import { useState } from "react";
import { ApiError, api } from "../api/client";
import type { ProviderConnectionStatus } from "../api/types";
import { ConfirmModal } from "./ConfirmModal";
import { CredentialForm } from "./CredentialForm";
import styles from "./ProviderCard.module.css";

// Operational status labels -- ONLY meaningful when `runtime_supported` is
// true (an actual probe ran). Never applied to a declared-but-unsupported
// connection -- see the `NOT_IMPLEMENTED` case below.
const STATUS_LABEL: Record<string, { label: string; tone: string }> = {
  available: { label: "Ready", tone: styles.toneAvailable },
  unavailable: { label: "Unavailable", tone: styles.toneUnavailable },
  auth_required: { label: "Authentication required", tone: styles.toneWaiting },
  billing_uncertain: { label: "Billing uncertain", tone: styles.toneWaiting },
  usage_limited: { label: "Usage limit reached", tone: styles.toneWaiting },
  unknown: { label: "Unknown", tone: styles.toneUnavailable },
};

// A distinct, non-operational label -- never conflated with an
// authentication/readiness failure. Rendered whenever `runtime_supported`
// is false, regardless of whatever (always-null) `status` value arrives.
const NOT_IMPLEMENTED_STATUS = { label: "Not yet implemented", tone: styles.toneUnavailable };

// Badge for a connection with LOCAL-ONLY state (`credential_configured`
// is not null -- e.g. an API_KEY connection): NEVER "Ready"/"Available"
// (see Phase 4A M5's "Do not invent Ready from possession of a credential
// alone"). "Ready to attempt" is used specifically -- distinct wording
// from a verified operational "Ready" -- when every LOCAL prerequisite is
// satisfied but remote validity was never checked.
function apiKeyStatusBadge(connection: ProviderConnectionStatus): { label: string; tone: string } {
  if (!connection.credential_configured) {
    return { label: "Not configured", tone: styles.toneUnavailable };
  }
  if (!connection.billing_authorized) {
    return { label: "Usage disabled", tone: styles.toneWaiting };
  }
  return { label: "Ready to attempt", tone: styles.toneWaiting };
}

const VENDOR_LABEL: Record<string, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
};

const CONNECTION_TYPE_LABEL: Record<string, string> = {
  local_subscription_cli: "Local subscription CLI",
  api_key: "API key",
  business: "Business",
  enterprise: "Enterprise",
};

const ROLE_LABEL: Record<string, string> = {
  manager: "Manager",
  primary_worker: "Primary Worker",
  fallback_worker: "Fallback Worker",
};

// Billing wording is driven ENTIRELY by `billing_model`, sent by the
// backend and derived there from `connection_type` alone -- never inferred
// here from `vendor`/`display_name`, so a future non-local connection for
// an already-familiar vendor (e.g. an Anthropic API key) can never be
// mistaken for included subscription usage.
const BILLING_LABEL: Record<string, string> = {
  included_plan: "Included plan usage",
  provider_metered: "Provider usage charges apply",
};

type ActionMode = "idle" | "credential-form" | "remove-confirm" | "role-confirm";

interface Props {
  connection: ProviderConnectionStatus;
  // Called after any successful mutation (credential set/removed, role
  // assigned) so the parent's `useProviders` poll refetches immediately
  // instead of waiting for its next interval tick. Optional -- tests that
  // render a card in isolation, without a live API, may omit it.
  onChanged?: () => void;
}

export function ProviderCard({ connection, onChanged }: Props) {
  const [mode, setMode] = useState<ActionMode>("idle");
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const hasLocalOnlyState = connection.credential_configured !== null && connection.credential_configured !== undefined;
  const isAssignedPrimaryWorker = connection.roles.includes("primary_worker");
  const canOfferPrimaryWorker = hasLocalOnlyState && connection.runtime_supported && !isAssignedPrimaryWorker;

  function handleChanged() {
    setMode("idle");
    setActionError(null);
    onChanged?.();
  }

  async function handleRemoveCredential() {
    setSubmitting(true);
    setActionError(null);
    try {
      await api.removeProviderCredential(connection.connection_id, { confirm: true });
      handleChanged();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Credential could not be removed.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleAssignPrimaryWorker() {
    setSubmitting(true);
    setActionError(null);
    try {
      await api.assignPrimaryWorker({ connection_id: connection.connection_id, confirm: true });
      handleChanged();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Primary Worker could not be changed.");
    } finally {
      setSubmitting(false);
    }
  }
  const status = !connection.runtime_supported
    ? NOT_IMPLEMENTED_STATUS
    : hasLocalOnlyState
      ? apiKeyStatusBadge(connection)
      : (STATUS_LABEL[connection.status ?? "unknown"] ?? STATUS_LABEL.unknown);
  const vendorLabel = VENDOR_LABEL[connection.vendor] ?? connection.vendor;
  const connectionTypeLabel = CONNECTION_TYPE_LABEL[connection.connection_type] ?? connection.connection_type;
  const billingLabel = BILLING_LABEL[connection.billing_model] ?? connection.billing_model;

  return (
    <div className={styles.card}>
      <div className={styles.header}>
        <div>
          <p className={styles.vendor}>{vendorLabel}</p>
          <p className={styles.name}>{connection.display_name}</p>
          <p className={styles.connectionType}>{connectionTypeLabel}</p>
        </div>
        <span className={`${styles.status} ${status.tone}`}>{status.label}</span>
      </div>

      <div className={styles.section}>
        <p className={styles.sectionLabel}>Billing</p>
        <p className={styles.sectionValue}>{billingLabel}</p>
      </div>

      <div className={styles.section}>
        <p className={styles.sectionLabel}>Roles</p>
        {connection.roles.length > 0 ? (
          <div className={styles.roleBadges}>
            {connection.roles.map((role) => (
              <span key={role} className={styles.roleBadge}>
                {ROLE_LABEL[role] ?? role}
              </span>
            ))}
          </div>
        ) : (
          <p className={styles.sectionValue}>Not assigned to a role</p>
        )}
      </div>

      {!connection.runtime_supported ? (
        <div className={styles.section}>
          <p className={styles.sectionLabel}>Implementation</p>
          <p className={styles.sectionValue}>Not supported by this Orch version yet.</p>
        </div>
      ) : hasLocalOnlyState ? (
        // API_KEY-style connection: LOCAL configuration state only -- see
        // module comment above. Never claims an operational result;
        // "Operational status" is always "Not checked" here because
        // no safe, non-billed remote check exists for this connection type.
        <div className={styles.section}>
          <p className={styles.sectionLabel}>Authentication</p>
          <dl className={styles.apiKeyStatusList}>
            <dt>Operational status</dt>
            <dd>Not checked</dd>
            <dt>Credential</dt>
            <dd>{connection.credential_configured ? "Configured" : "Not configured"}</dd>
            <dt>Billing</dt>
            <dd>{connection.billing_authorized ? "Authorized" : "Not authorized"}</dd>
            <dt>Remote validity</dt>
            <dd>Not verified</dd>
          </dl>

          {mode === "credential-form" ? (
            <CredentialForm connectionId={connection.connection_id} onSuccess={handleChanged} onCancel={() => setMode("idle")} />
          ) : (
            <div className={styles.cardActions}>
              <button type="button" className={styles.actionButton} onClick={() => setMode("credential-form")}>
                {connection.credential_configured ? "Replace credential" : "Configure credential"}
              </button>
              {connection.credential_configured ? (
                <button type="button" className={styles.actionButton} onClick={() => setMode("remove-confirm")}>
                  Remove credential
                </button>
              ) : null}
              {canOfferPrimaryWorker ? (
                <button type="button" className={styles.actionButton} onClick={() => setMode("role-confirm")}>
                  Assign as Primary Worker
                </button>
              ) : null}
            </div>
          )}
          {mode === "idle" && actionError ? (
            <p className={styles.message} role="alert">
              {actionError}
            </p>
          ) : null}
        </div>
      ) : (
        <div className={styles.section}>
          <p className={styles.sectionLabel}>Authentication</p>
          <p className={styles.sectionValue}>
            {connection.status === "available"
              ? `Connected through ${connection.display_name}`
              : connection.authenticated === false
                ? "Not authenticated"
                : "Unknown"}
          </p>
        </div>
      )}

      {connection.detail_message ? <p className={styles.message}>{connection.detail_message}</p> : null}

      {mode === "remove-confirm" ? (
        <ConfirmModal
          headingId={`remove-credential-${connection.connection_id}`}
          heading="Remove credential"
          body={`This clears the stored credential for "${connection.display_name}" only -- it does not remove the connection itself, and does not change any other connection's credential or billing setting.`}
          confirmLabel="Remove credential"
          pendingLabel="Removing…"
          destructive
          onConfirm={handleRemoveCredential}
          onCancel={() => setMode("idle")}
          submitting={submitting}
          submitError={actionError}
        />
      ) : null}

      {mode === "role-confirm" ? (
        <ConfirmModal
          headingId={`assign-primary-worker-${connection.connection_id}`}
          heading="Change Primary Worker"
          body={`Orch will use "${connection.display_name}" as the Primary Worker for future runs. This does not start an orchestration now, and does not change Manager or Fallback Worker assignments.`}
          confirmLabel="Assign as Primary Worker"
          pendingLabel="Assigning…"
          onConfirm={handleAssignPrimaryWorker}
          onCancel={() => setMode("idle")}
          submitting={submitting}
          submitError={actionError}
        />
      ) : null}
    </div>
  );
}
