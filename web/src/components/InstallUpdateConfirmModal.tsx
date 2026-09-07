import { AutoReloadConfirmModal } from "./AutoReloadConfirmModal";

interface Props {
  targetVersion: string;
  onConfirm: () => Promise<void>;
  onCancel: () => void;
  submitting: boolean;
  submitError?: string | null;
}

// See `AutoReloadConfirmModal`'s own docstring -- installing an update
// carries a real consequence (Orch restarts, its own files are replaced)
// so this reuses the checkbox-gated pattern rather than the plain
// `ConfirmModal`, exactly like `MeteredApiConfirmModal`'s wrapper style.
export function InstallUpdateConfirmModal({ targetVersion, onConfirm, onCancel, submitting, submitError }: Props) {
  return (
    <AutoReloadConfirmModal
      headingId="install-update-modal-heading"
      heading={`Install update ${targetVersion}`}
      body="Orch will close, install the update, and reopen automatically. This staged update has already been
        verified against Orch's signed release manifest. No project execution will be interrupted -- Orch
        already refuses to install while any project is actively running."
      confirmLabel="Install and restart"
      pendingLabel="Installing…"
      checkboxLabel="I understand Orch will restart to apply this update."
      onConfirm={onConfirm}
      onCancel={onCancel}
      submitting={submitting}
      submitError={submitError}
    />
  );
}
