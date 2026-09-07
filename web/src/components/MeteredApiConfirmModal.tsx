import { AutoReloadConfirmModal } from "./AutoReloadConfirmModal";

interface Props {
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
}

// See `AutoReloadConfirmModal`'s own docstring -- this is Phase 4A M6's
// "enable provider-metered API usage" confirmation over that shared
// implementation. Every fact this milestone requires the human to see
// before consenting is stated explicitly; nothing here is inferred, and
// enabling never itself starts a provider call, changes
// `allow_paid_fallback`, or assigns any connection to a role.
export function MeteredApiConfirmModal({ onConfirm, onCancel, submitting, submitError }: Props) {
  return (
    <AutoReloadConfirmModal
      headingId="metered-api-modal-heading"
      heading="Enable provider-metered API usage"
      body="API requests made through an explicitly configured API-key connection may incur charges billed
        directly by the AI provider (e.g. Anthropic). These charges are separate from any Orch subscription
        and separate from included Claude Pro/Max usage. Enabling this does NOT turn on automatic paid
        fallback -- Orch will only use a provider-metered connection you explicitly assign as Primary Worker."
      confirmLabel="Enable"
      pendingLabel="Enabling…"
      checkboxLabel="I understand provider-metered API charges may apply and this does not enable automatic paid fallback."
      onConfirm={onConfirm}
      onCancel={onCancel}
      submitting={submitting}
      submitError={submitError}
    />
  );
}
