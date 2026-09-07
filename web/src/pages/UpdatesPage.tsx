import { useState } from "react";
import { ApiError, api } from "../api/client";
import { useUpdateStatus } from "../api/hooks";
import { ConfirmModal } from "../components/ConfirmModal";
import { ErrorState } from "../components/ErrorState";
import { InstallUpdateConfirmModal } from "../components/InstallUpdateConfirmModal";
import { LoadingState } from "../components/LoadingState";
import { PageHeader } from "../components/PageHeader";
import styles from "./UpdatesPage.module.css";

const CHANNELS = ["stable", "beta", "dev"] as const;

const STATUS_LABELS: Record<string, string> = {
  idle: "Up to date",
  checking: "Checking for updates…",
  update_available: "Update available",
  downloading: "Downloading update…",
  verifying: "Verifying update…",
  ready_to_install: "Ready to install",
  installing: "Installing… Orch will restart shortly",
  restart_pending: "Installed -- restart pending",
  failed: "Update check failed",
};

export function UpdatesPage() {
  const { data, error, loading, refetch } = useUpdateStatus();

  const [checkResult, setCheckResult] = useState<{ available: boolean; version: string | null; notesUrl: string | null } | null>(null);
  const [actionSubmitting, setActionSubmitting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [channelModalTarget, setChannelModalTarget] = useState<string | null>(null);
  const [installModalOpen, setInstallModalOpen] = useState(false);

  async function handleCheck() {
    setActionSubmitting(true);
    setActionError(null);
    try {
      const result = await api.checkForUpdate();
      setCheckResult({ available: result.available, version: result.available_version, notesUrl: result.release_notes_url });
      refetch();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Could not check for updates.");
    } finally {
      setActionSubmitting(false);
    }
  }

  async function handleDownload() {
    setActionSubmitting(true);
    setActionError(null);
    try {
      await api.downloadUpdate({ confirm: true });
      refetch();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Could not download the update.");
    } finally {
      setActionSubmitting(false);
    }
  }

  async function handleChangeChannel() {
    if (!channelModalTarget) return;
    setActionSubmitting(true);
    setActionError(null);
    try {
      await api.changeUpdateChannel({ channel: channelModalTarget, confirm: true });
      setChannelModalTarget(null);
      setCheckResult(null);
      refetch();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Could not change the update channel.");
    } finally {
      setActionSubmitting(false);
    }
  }

  async function handleInstall() {
    if (!data?.instance_id) {
      setActionError("This instance's control id is unavailable -- try reloading the page.");
      return;
    }
    setActionSubmitting(true);
    setActionError(null);
    try {
      await api.installUpdate({ confirm: true }, data.instance_id);
      setInstallModalOpen(false);
      refetch();
    } catch (err) {
      setActionError(err instanceof ApiError ? err.message : "Update could not be verified and was not installed.");
    } finally {
      setActionSubmitting(false);
    }
  }

  const statusLabel = data ? STATUS_LABELS[data.status] ?? data.status : "";

  return (
    <>
      <PageHeader
        title="Updates"
        subtitle="Orch checks a signed release feed only when you ask -- nothing is downloaded or installed automatically."
      />
      {loading && !data ? <LoadingState label="Loading update status…" /> : null}
      {error ? <ErrorState code={error.code} message={error.message} onRetry={refetch} /> : null}
      {!error && data ? (
        <section className={styles.panel}>
          <dl className={styles.factList}>
            <div className={styles.fact}>
              <dt>Current version</dt>
              <dd>{data.current_version}</dd>
            </div>
            <div className={styles.fact}>
              <dt>Channel</dt>
              <dd>{data.channel ?? "stable"}</dd>
            </div>
            <div className={styles.fact}>
              <dt>Status</dt>
              <dd>{statusLabel}</dd>
            </div>
            {data.target_version ? (
              <div className={styles.fact}>
                <dt>Target version</dt>
                <dd>{data.target_version}</dd>
              </div>
            ) : null}
          </dl>

          {data.failure_reason ? (
            <p className={styles.failure} role="alert">
              {data.failure_reason}
            </p>
          ) : null}

          {actionError ? (
            <p className={styles.failure} role="alert">
              {actionError}
            </p>
          ) : null}

          <div className={styles.actions}>
            <button type="button" className={styles.actionButton} onClick={() => void handleCheck()} disabled={actionSubmitting}>
              {actionSubmitting ? "Checking…" : "Check for updates"}
            </button>

            {checkResult?.available && data.status !== "ready_to_install" ? (
              <button type="button" className={styles.actionButton} onClick={() => void handleDownload()} disabled={actionSubmitting}>
                {actionSubmitting ? "Downloading…" : `Download ${checkResult.version}`}
              </button>
            ) : null}

            {data.status === "ready_to_install" && data.target_version ? (
              <button type="button" className={styles.primaryButton} onClick={() => setInstallModalOpen(true)} disabled={actionSubmitting}>
                Install {data.target_version}
              </button>
            ) : null}
          </div>

          {checkResult && !checkResult.available ? <p className={styles.upToDate}>You're on the latest version for this channel.</p> : null}
          {checkResult?.notesUrl ? (
            <p className={styles.releaseNotes}>
              <a href={checkResult.notesUrl} target="_blank" rel="noopener noreferrer">
                Release notes
              </a>
            </p>
          ) : null}

          <div className={styles.channelSection}>
            <p className={styles.channelLabel}>Release channel</p>
            <div className={styles.channelButtons}>
              {CHANNELS.map((channel) => (
                <button
                  key={channel}
                  type="button"
                  className={channel === (data.channel ?? "stable") ? styles.channelButtonActive : styles.channelButton}
                  onClick={() => setChannelModalTarget(channel)}
                  disabled={actionSubmitting || channel === (data.channel ?? "stable")}
                >
                  {channel}
                </button>
              ))}
            </div>
          </div>
        </section>
      ) : null}

      {channelModalTarget ? (
        <ConfirmModal
          headingId="update-channel-modal-heading"
          heading={`Switch to the ${channelModalTarget} channel`}
          body="Changing channels only affects which future updates are offered -- it never installs an older
            version just because the channel changed."
          confirmLabel="Switch channel"
          pendingLabel="Switching…"
          onConfirm={handleChangeChannel}
          onCancel={() => setChannelModalTarget(null)}
          submitting={actionSubmitting}
          submitError={actionError}
        />
      ) : null}

      {installModalOpen && data?.target_version ? (
        <InstallUpdateConfirmModal
          targetVersion={data.target_version}
          onConfirm={handleInstall}
          onCancel={() => setInstallModalOpen(false)}
          submitting={actionSubmitting}
          submitError={actionError}
        />
      ) : null}
    </>
  );
}
