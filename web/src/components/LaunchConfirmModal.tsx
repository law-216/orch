import { AutoReloadConfirmModal } from "./AutoReloadConfirmModal";

interface Props {
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
}

// The wizard's final "Start Project" step. Same shared safeguard as
// `StartRoadmapConfirmModal` (this literally calls the same
// `startRoadmap` endpoint once initialization + roadmap authoring are
// done) -- see `AutoReloadConfirmModal`'s own docstring for why the
// checkbox is always local, unchecked-by-default state.
export function LaunchConfirmModal({ onConfirm, onCancel, submitting, submitError }: Props) {
  return (
    <AutoReloadConfirmModal
      headingId="launch-project-modal-heading"
      heading="Start Orch project?"
      body="This will begin AI orchestration using your connected subscriptions. Orch will not automatically spend paid
        provider credits. Confirm that automatic credit reload/top-up is OFF."
      confirmLabel="Start"
      pendingLabel="Starting…"
      onConfirm={onConfirm}
      onCancel={onCancel}
      submitting={submitting}
      submitError={submitError}
    />
  );
}
