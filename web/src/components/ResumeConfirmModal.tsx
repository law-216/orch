import { AutoReloadConfirmModal } from "./AutoReloadConfirmModal";

interface Props {
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
}

// See `AutoReloadConfirmModal`'s own docstring -- this is Resume's specific
// copy over that shared implementation.
export function ResumeConfirmModal({ onConfirm, onCancel, submitting, submitError }: Props) {
  return (
    <AutoReloadConfirmModal
      headingId="resume-modal-heading"
      heading="Resume roadmap"
      body="Resuming may make real calls to your configured AI provider(s), which can incur cost. Before continuing,
        confirm that automatic reload / auto-top-up is turned OFF on the relevant account."
      confirmLabel="Resume"
      pendingLabel="Resuming…"
      onConfirm={onConfirm}
      onCancel={onCancel}
      submitting={submitting}
      submitError={submitError}
    />
  );
}
