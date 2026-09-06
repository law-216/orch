import { useProviders } from "../api/hooks";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import { PageHeader } from "../components/PageHeader";
import { ProviderCard } from "../components/ProviderCard";
import styles from "./ProvidersPage.module.css";

export function ProvidersPage() {
  const { data, error, loading, refetch } = useProviders();

  return (
    <>
      <PageHeader title="Providers" subtitle="Read-only account/auth status -- no model calls are made to produce this page." />
      {loading && !data ? <LoadingState label="Checking provider status…" /> : null}
      {error ? <ErrorState code={error.code} message={error.message} onRetry={refetch} /> : null}
      {!error && data ? (
        <div className={styles.grid}>
          {data.map((connection) => (
            <ProviderCard key={connection.connection_id} connection={connection} />
          ))}
        </div>
      ) : null}
    </>
  );
}
