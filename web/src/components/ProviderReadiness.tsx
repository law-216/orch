import { useEffect } from "react";
import { useProviders } from "../api/hooks";
import type { ProviderConnectionStatus } from "../api/types";
import { ErrorState } from "./ErrorState";
import { LoadingState } from "./LoadingState";
import styles from "./ProviderReadiness.module.css";

// A connection whose ONLY role is Fallback Worker never blocks launch, and
// neither does a connection with no active role at all (a declared future
// connection, or one simply not assigned yet) -- only a connection playing
// Manager or Primary Worker must be ready. See
// `orch.provider_status.describe_provider_status`, the single, already
// read-only (no model call) source of truth this reuses as-is -- this
// component never issues its own provider check.
const ACTIVE_ROLES = new Set(["manager", "primary_worker"]);

const ROLE_LABEL: Record<string, string> = {
  manager: "Manager",
  primary_worker: "Primary Worker",
  fallback_worker: "Fallback Worker",
};

function isRequired(connection: ProviderConnectionStatus): boolean {
  return connection.roles.some((role) => ACTIVE_ROLES.has(role));
}

interface Props {
  onReadinessChange?: (ready: boolean) => void;
}

export function ProviderReadiness({ onReadinessChange }: Props) {
  const { data, error, loading, refetch } = useProviders();

  // Gates on `execution_ready` -- the deterministic LOCAL launch
  // prerequisite -- NOT `status === "available"` (see
  // `orch.provider_status`'s module docstring). For LOCAL_SUBSCRIPTION_CLI
  // connections the two are identical; for an API_KEY connection
  // `execution_ready` can be true while `status` stays null (no safe,
  // non-billed remote check exists), and the project must still be
  // allowed to launch in that case.
  const ready = data ? data.every((c) => !isRequired(c) || c.execution_ready) : false;

  useEffect(() => {
    if (data) onReadinessChange?.(ready);
  }, [data, ready, onReadinessChange]);

  if (loading && !data) return <LoadingState label="Checking provider status…" />;
  if (error) return <ErrorState code={error.code} message={error.message} onRetry={refetch} />;
  if (!data) return null;

  return (
    <div className={styles.wrapper}>
      <ul className={styles.list}>
        {data.map((connection) => {
          const required = isRequired(connection);
          const isReady = connection.execution_ready;
          // "Ready to attempt" -- never bare "Ready" -- when execution is
          // locally possible but operational status was never verified
          // (see `ProviderCard.tsx`'s identical distinction).
          const readyLabel = connection.status === "available" ? "Ready" : "Ready to attempt";
          const roleText = connection.roles.length
            ? connection.roles.map((role) => ROLE_LABEL[role] ?? role).join(", ")
            : "Unassigned";
          return (
            <li key={connection.connection_id} className={styles.row}>
              <span>
                {connection.display_name} <span className={styles.role}>({roleText})</span>
              </span>
              <span className={isReady ? styles.ready : required ? styles.blocked : styles.optional}>
                {isReady ? readyLabel : required ? "Not ready" : "Unavailable (optional)"}
              </span>
            </li>
          );
        })}
      </ul>
      {!ready ? (
        <p role="alert" className={styles.error}>
          Provider not ready — Start is disabled until every required provider is ready.
        </p>
      ) : (
        <p className={styles.success}>
          {data.every((c) => c.subscription_only)
            ? "Subscription-only. "
            : ""}
          {data.some((c) => c.paid_fallback_allowed) ? "Paid fallback is enabled for at least one provider." : "Paid fallback disabled."}
        </p>
      )}
    </div>
  );
}
