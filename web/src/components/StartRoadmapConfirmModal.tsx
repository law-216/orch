import { AutoReloadConfirmModal } from "./AutoReloadConfirmModal";

interface Props {
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
}

// See `AutoReloadConfirmModal`'s own docstring -- this is Start's specific
// copy over that shared implementation.
export function StartRoadmapConfirmModal({ onConfirm, onCancel, submitting, submitError }: Props) {
  return (
    <AutoReloadConfirmModal
      headingId="start-roadmap-modal-heading"
      heading="Start roadmap"
      body="This will begin AI orchestration for this project, which may make real calls to your configured AI
        provider(s) and can incur cost. Before continuing, confirm that automatic reload / auto-top-up is turned
        OFF on the relevant account."
      confirmLabel="Start"
      pendingLabel="Starting…"
      onConfirm={onConfirm}
      onCancel={onCancel}
      submitting={submitting}
      submitError={submitError}
    />
  );
}
