import { useState } from "react";
import { ApiError, api } from "../api/client";
import styles from "./CredentialForm.module.css";

interface Props {
  connectionId: string;
  onSuccess: () => void;
  onCancel: () => void;
}

// Phase 4A M6 -- the ONLY place an Anthropic API key is ever entered.
// `type="password"` + `autoComplete="new-password"` (never a value that
// could trigger browser autofill of an UNRELATED saved credential);
// never pre-filled from any prop/state; component state is cleared
// immediately on EITHER success or failure (never retained "for retry
// convenience" -- retrying means typing it again). Nothing here writes to
// localStorage/sessionStorage, and the raw value never leaves this
// component except as the one `api.setProviderCredential` request body.
export function CredentialForm({ connectionId, onSuccess, onCancel }: Props) {
  const [apiKey, setApiKey] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    const submittedKey = apiKey;
    setApiKey("");
    try {
      await api.setProviderCredential(connectionId, submittedKey);
      onSuccess();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Credential could not be stored.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form className={styles.form} onSubmit={handleSubmit}>
      <label className={styles.label}>
        API key
        <input
          type="password"
          autoComplete="new-password"
          className={styles.input}
          value={apiKey}
          onChange={(event) => setApiKey(event.target.value)}
          disabled={submitting}
          required
        />
      </label>
      {error ? (
        <p className={styles.error} role="alert">
          {error}
        </p>
      ) : null}
      <div className={styles.actions}>
        <button type="button" className={styles.cancelButton} onClick={onCancel} disabled={submitting}>
          Cancel
        </button>
        <button type="submit" className={styles.submitButton} disabled={submitting || !apiKey}>
          {submitting ? "Saving…" : "Save credential"}
        </button>
      </div>
    </form>
  );
}
