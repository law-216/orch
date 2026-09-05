import type { ProviderStatus } from "../api/types";
import styles from "./ProviderCard.module.css";

const STATUS_LABEL: Record<string, { label: string; tone: string }> = {
  available: { label: "Available", tone: styles.toneAvailable },
  unavailable: { label: "Unavailable", tone: styles.toneUnavailable },
  auth_required: { label: "Authentication required", tone: styles.toneWaiting },
  billing_uncertain: { label: "Billing uncertain", tone: styles.toneWaiting },
  usage_limited: { label: "Usage limited", tone: styles.toneWaiting },
  unknown: { label: "Unknown", tone: styles.toneUnavailable },
};

const DISPLAY_NAME_BY_KEY: Record<string, string> = {
  openai_manager: "openai_manager",
  claude: "claude",
  codex: "codex",
};

export function ProviderCard({ provider }: { provider: ProviderStatus }) {
  const status = STATUS_LABEL[provider.status] ?? STATUS_LABEL.unknown;

  return (
    <div className={styles.card}>
      <div className={styles.header}>
        <div>
          <p className={styles.name}>{provider.display_name}</p>
          <p className={styles.role}>{provider.role}</p>
        </div>
        <span className={`${styles.status} ${status.tone}`}>{status.label}</span>
      </div>

      <dl className={styles.factList}>
        <dt>Authentication</dt>
        <dd>{provider.authenticated === null ? "Unknown" : provider.authenticated ? "Authenticated" : "Not authenticated"}</dd>
        <dt>Subscription</dt>
        <dd>{provider.subscription_type ?? "Not reliably known"}</dd>
        <dt>Usage</dt>
        <dd>Usage metrics unavailable</dd>
        <dt>Subscription-only mode</dt>
        <dd>{provider.subscription_only ? "Enabled" : "Disabled"}</dd>
        <dt>Paid fallback</dt>
        <dd>{provider.paid_fallback_allowed ? "Allowed" : "Disabled"}</dd>
      </dl>

      {provider.detail_message ? <p className={styles.message}>{provider.detail_message}</p> : null}

      {provider.shared_account_with ? (
        <p className={styles.sharedNote}>
          Same account as{" "}
          <span className="mono">{DISPLAY_NAME_BY_KEY[provider.shared_account_with] ?? provider.shared_account_with}</span>
        </p>
      ) : null}
    </div>
  );
}
