import type { ProviderConnectionStatus } from "../api/types";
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

export function ProviderCard({ connection }: { connection: ProviderConnectionStatus }) {
  const status = connection.runtime_supported
    ? STATUS_LABEL[connection.status ?? "unknown"] ?? STATUS_LABEL.unknown
    : NOT_IMPLEMENTED_STATUS;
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

      {connection.runtime_supported ? (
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
      ) : (
        <div className={styles.section}>
          <p className={styles.sectionLabel}>Implementation</p>
          <p className={styles.sectionValue}>Not supported by this Orch version yet.</p>
        </div>
      )}

      {connection.detail_message ? <p className={styles.message}>{connection.detail_message}</p> : null}
    </div>
  );
}
