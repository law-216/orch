import { useState } from "react";
import { getPollIntervalMs, setPollIntervalMs, useSettingsStatus } from "../api/hooks";
import { ErrorState } from "../components/ErrorState";
import { LoadingState } from "../components/LoadingState";
import { PageHeader } from "../components/PageHeader";
import styles from "./SettingsPage.module.css";

const POLL_OPTIONS = [
  { value: 2000, label: "2 sec" },
  { value: 5000, label: "5 sec" },
  { value: 10000, label: "10 sec" },
];

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className={styles.section}>
      <h2 className={styles.sectionHeading}>{title}</h2>
      <dl className={styles.factList}>{children}</dl>
    </section>
  );
}

export function SettingsPage() {
  const { data, error, loading, refetch } = useSettingsStatus();
  const [pollInterval, setPollInterval] = useState(() => getPollIntervalMs());

  return (
    <>
      <PageHeader title="Settings" subtitle="Local dashboard preferences and real Orch safety configuration." />

      <Section title="Appearance">
        <dt>Theme</dt>
        <dd>Dark</dd>
      </Section>

      <Section title="Dashboard">
        <dt>Polling interval</dt>
        <dd>
          <select
            className={styles.select}
            value={pollInterval}
            onChange={(e) => {
              const ms = Number(e.target.value);
              setPollInterval(ms);
              setPollIntervalMs(ms);
            }}
            aria-label="Polling interval"
          >
            {POLL_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
          <span className={styles.hint}> — applies on next page load; stored locally in this browser only.</span>
        </dd>
      </Section>

      {loading && !data ? <LoadingState label="Loading settings…" /> : null}
      {error ? <ErrorState code={error.code} message={error.message} onRetry={refetch} /> : null}

      {data ? (
        <>
          <Section title="Local server">
            <dt>Host</dt>
            <dd className="mono">{data.host}</dd>
            <dt>Port</dt>
            <dd className="mono">{data.port}</dd>
            <dt>Loopback-only</dt>
            <dd>{data.is_loopback ? "Yes" : "No — bound to a non-loopback address"}</dd>
          </Section>

          <Section title="Safety">
            <dt>Subscription-only mode</dt>
            <dd>{data.subscription_only ? "Enabled" : "Disabled"}</dd>
            <dt>Paid fallback</dt>
            <dd>{data.allow_paid_fallback ? "Allowed" : "Disabled"}</dd>
            <dt>On usage limit</dt>
            <dd>{data.on_usage_limit.replace(/_/g, " ")}</dd>
            <dt>Auto-reload confirmation</dt>
            <dd>Required per resume/start — session-scoped, never persisted</dd>
            <dt>Outside-project access</dt>
            <dd>{data.outside_project_access.replace(/_/g, " ")}</dd>
          </Section>
        </>
      ) : null}
    </>
  );
}
