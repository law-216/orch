import { useState } from "react";
import { ApiError, api } from "../api/client";
import { useProviders } from "../api/hooks";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import { MeteredApiConfirmModal } from "../components/MeteredApiConfirmModal";
import { PageHeader } from "../components/PageHeader";
import { ProviderCard } from "../components/ProviderCard";
import styles from "./ProvidersPage.module.css";

export function ProvidersPage() {
  const { data, error, loading, refetch } = useProviders();

  const [addingConnection, setAddingConnection] = useState(false);
  const [newConnectionName, setNewConnectionName] = useState("");
  const [addSubmitting, setAddSubmitting] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);

  const [meteredApiModalOpen, setMeteredApiModalOpen] = useState(false);
  const [billingSubmitting, setBillingSubmitting] = useState(false);
  const [billingError, setBillingError] = useState<string | null>(null);

  // Global, mirrored identically onto every connection (see
  // `orch.provider_status`) -- reading it off the first entry (when any
  // exist) is sufficient; it is never per-connection state.
  const meteredApiEnabled = data ? data.length > 0 && data.every((c) => c.subscription_only === false) : false;

  async function handleAddConnection(event: React.FormEvent) {
    event.preventDefault();
    setAddSubmitting(true);
    setAddError(null);
    try {
      await api.createProviderConnection({ name: newConnectionName });
      setNewConnectionName("");
      setAddingConnection(false);
      refetch();
    } catch (err) {
      setAddError(err instanceof ApiError ? err.message : "Connection could not be created.");
    } finally {
      setAddSubmitting(false);
    }
  }

  async function handleEnableMeteredApi() {
    setBillingSubmitting(true);
    setBillingError(null);
    try {
      await api.setProviderMeteredApi({ enabled: true, confirm: true });
      setMeteredApiModalOpen(false);
      refetch();
    } catch (err) {
      setBillingError(err instanceof ApiError ? err.message : "Provider-metered API usage could not be enabled.");
    } finally {
      setBillingSubmitting(false);
    }
  }

  async function handleDisableMeteredApi() {
    setBillingSubmitting(true);
    setBillingError(null);
    try {
      await api.setProviderMeteredApi({ enabled: false, confirm: false });
      refetch();
    } catch (err) {
      setBillingError(err instanceof ApiError ? err.message : "Provider-metered API usage could not be disabled.");
    } finally {
      setBillingSubmitting(false);
    }
  }

  return (
    <>
      <PageHeader title="Providers" subtitle="Read-only account/auth status -- no model calls are made to produce this page." />
      {loading && !data ? <LoadingState label="Checking provider status…" /> : null}
      {error ? <ErrorState code={error.code} message={error.message} onRetry={refetch} /> : null}
      {!error && data ? (
        <>
          <section className={styles.controls}>
            <div className={styles.meteredApiControl}>
              <p className={styles.meteredApiLabel}>Provider-metered API usage</p>
              <p className={styles.meteredApiStatus}>{meteredApiEnabled ? "Enabled" : "Disabled"}</p>
              {billingError ? (
                <p className={styles.controlsError} role="alert">
                  {billingError}
                </p>
              ) : null}
              {meteredApiEnabled ? (
                <button type="button" className={styles.controlButton} onClick={() => void handleDisableMeteredApi()} disabled={billingSubmitting}>
                  {billingSubmitting ? "Disabling…" : "Disable provider-metered API usage"}
                </button>
              ) : (
                <button type="button" className={styles.controlButton} onClick={() => setMeteredApiModalOpen(true)} disabled={billingSubmitting}>
                  Enable provider-metered API usage
                </button>
              )}
            </div>

            <div className={styles.addConnectionControl}>
              {addingConnection ? (
                <form className={styles.addConnectionForm} onSubmit={handleAddConnection}>
                  <label className={styles.addConnectionLabel}>
                    Connection name
                    <input
                      type="text"
                      value={newConnectionName}
                      onChange={(event) => setNewConnectionName(event.target.value)}
                      placeholder="e.g. Work Anthropic"
                      disabled={addSubmitting}
                      required
                    />
                  </label>
                  {addError ? (
                    <p className={styles.controlsError} role="alert">
                      {addError}
                    </p>
                  ) : null}
                  <div className={styles.addConnectionActions}>
                    <button
                      type="button"
                      className={styles.cancelButton}
                      onClick={() => {
                        setAddingConnection(false);
                        setAddError(null);
                        setNewConnectionName("");
                      }}
                      disabled={addSubmitting}
                    >
                      Cancel
                    </button>
                    <button type="submit" className={styles.controlButton} disabled={addSubmitting || !newConnectionName.trim()}>
                      {addSubmitting ? "Adding…" : "Add connection"}
                    </button>
                  </div>
                </form>
              ) : (
                <button type="button" className={styles.controlButton} onClick={() => setAddingConnection(true)}>
                  Add Anthropic API connection
                </button>
              )}
            </div>
          </section>

          <div className={styles.grid}>
            {data.map((connection) => (
              <ProviderCard key={connection.connection_id} connection={connection} onChanged={refetch} />
            ))}
          </div>
        </>
      ) : null}

      {meteredApiModalOpen ? (
        <MeteredApiConfirmModal
          onConfirm={handleEnableMeteredApi}
          onCancel={() => setMeteredApiModalOpen(false)}
          submitting={billingSubmitting}
          submitError={billingError}
        />
      ) : null}
    </>
  );
}
