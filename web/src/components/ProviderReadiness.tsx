import { useEffect } from "react";
import { useProviders } from "../api/hooks";
import { ErrorState } from "./ErrorState";
import { LoadingState } from "./LoadingState";
import styles from "./ProviderReadiness.module.css";

// A fallback provider being unavailable never blocks launch -- only a
// required (Manager / Primary Worker) provider not being ready does. See
// `orch.provider_status.describe_provider_status`, the single, already
// read-only (no model call) source of truth this reuses as-is -- this
// component never issues its own provider check.
const FALLBACK_ROLE = "Fallback Worker";

interface Props {
  onReadinessChange?: (ready: boolean) => void;
}

export function ProviderReadiness({ onReadinessChange }: Props) {
  const { data, error, loading, refetch } = useProviders();

  const ready = data ? data.every((p) => p.role === FALLBACK_ROLE || p.status === "available") : false;

  useEffect(() => {
    if (data) onReadinessChange?.(ready);
  }, [data, ready, onReadinessChange]);

  if (loading && !data) return <LoadingState label="Checking provider status…" />;
  if (error) return <ErrorState code={error.code} message={error.message} onRetry={refetch} />;
  if (!data) return null;

  return (
    <div className={styles.wrapper}>
      <ul className={styles.list}>
        {data.map((provider) => {
          const required = provider.role !== FALLBACK_ROLE;
          const isReady = provider.status === "available";
          return (
            <li key={provider.provider_key} className={styles.row}>
              <span>
                {provider.display_name} <span className={styles.role}>({provider.role})</span>
              </span>
              <span className={isReady ? styles.ready : required ? styles.blocked : styles.optional}>
                {isReady ? "Ready" : required ? "Not ready" : "Unavailable (optional)"}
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
          {data.every((p) => p.subscription_only)
            ? "Subscription-only. "
            : ""}
          {data.some((p) => p.paid_fallback_allowed) ? "Paid fallback is enabled for at least one provider." : "Paid fallback disabled."}
        </p>
      )}
    </div>
  );
}
