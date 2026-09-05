import { useEffect, useState } from "react";
import { ApiError, api } from "../api/client";
import type { InitProfileEditRequest, InitSession, ProjectProfileDraft } from "../api/types";
import { PermissionSummary } from "./PermissionSummary";
import styles from "./ProjectProfileReview.module.css";

interface Props {
  session: InitSession;
  onFinalized: () => void;
  onCancelled: () => void;
}

interface EditForm {
  project_name: string;
  purpose: string;
  project_type: string;
  test_commands: string;
  build_commands: string;
  run_commands: string;
  remaining_uncertainties: string;
  project_rules: string;
}

function profileToForm(profile: ProjectProfileDraft | null): EditForm {
  return {
    project_name: profile?.project_name ?? "",
    purpose: profile?.purpose ?? "",
    project_type: profile?.project_type ?? "",
    test_commands: (profile?.test_commands ?? []).join("\n"),
    build_commands: (profile?.build_commands ?? []).join("\n"),
    run_commands: (profile?.run_commands ?? []).join("\n"),
    remaining_uncertainties: (profile?.remaining_uncertainties ?? []).join("\n"),
    project_rules: (profile?.project_rules ?? []).join("\n"),
  };
}

function splitLines(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

// Recreates the CLI's "Orch Project Profile" final review screen (see
// `orch.project_profile.render_profile_review`) as a GUI step. Only the 8
// fields `orch.interactive_init.run_edit_menu` already lets a human edit
// (see `orch.project_init_session_service.EDITABLE_PROFILE_FIELDS`) ever
// render as inputs; `permissions` and everything else are always
// read-only display. Approving calls the real finalization service --
// nothing here writes `.orch/` itself.
export function ProjectProfileReview({ session, onFinalized, onCancelled }: Props) {
  const profile = session.profile_draft;
  const [editing, setEditing] = useState(false);
  const [form, setForm] = useState<EditForm>(() => profileToForm(profile));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setForm(profileToForm(profile));
  }, [profile]);

  if (!profile) return null;

  async function handleSaveEdits() {
    setSubmitting(true);
    setError(null);
    const edits: InitProfileEditRequest = {
      project_name: form.project_name,
      purpose: form.purpose,
      project_type: form.project_type,
      test_commands: splitLines(form.test_commands),
      build_commands: splitLines(form.build_commands),
      run_commands: splitLines(form.run_commands),
      remaining_uncertainties: splitLines(form.remaining_uncertainties),
      project_rules: splitLines(form.project_rules),
    };
    try {
      await api.updateProfileDraft(session.session_id, edits);
      setEditing(false);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleApprove() {
    setSubmitting(true);
    setError(null);
    try {
      await api.finalizeInitSession(session.session_id);
      onFinalized();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
      setSubmitting(false);
    }
  }

  async function handleCancel() {
    setSubmitting(true);
    setError(null);
    try {
      await api.cancelInitSession(session.session_id);
      onCancelled();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
      setSubmitting(false);
    }
  }

  if (editing) {
    return (
      <div className={styles.review}>
        <h2 className={styles.heading}>Edit Project Profile</h2>
        <label className={styles.fieldLabel}>
          Project name
          <input
            className={styles.input}
            value={form.project_name}
            onChange={(event) => setForm({ ...form, project_name: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Purpose
          <textarea
            className={styles.textarea}
            rows={2}
            value={form.purpose}
            onChange={(event) => setForm({ ...form, purpose: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Project type
          <input
            className={styles.input}
            value={form.project_type}
            onChange={(event) => setForm({ ...form, project_type: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Test commands (one per line)
          <textarea
            className={styles.textarea}
            rows={2}
            value={form.test_commands}
            onChange={(event) => setForm({ ...form, test_commands: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Build commands (one per line)
          <textarea
            className={styles.textarea}
            rows={2}
            value={form.build_commands}
            onChange={(event) => setForm({ ...form, build_commands: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Run commands (one per line)
          <textarea
            className={styles.textarea}
            rows={2}
            value={form.run_commands}
            onChange={(event) => setForm({ ...form, run_commands: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Remaining uncertainties (one per line)
          <textarea
            className={styles.textarea}
            rows={2}
            value={form.remaining_uncertainties}
            onChange={(event) => setForm({ ...form, remaining_uncertainties: event.target.value })}
          />
        </label>
        <label className={styles.fieldLabel}>
          Project-specific rules (one per line)
          <textarea
            className={styles.textarea}
            rows={2}
            value={form.project_rules}
            onChange={(event) => setForm({ ...form, project_rules: event.target.value })}
          />
        </label>
        {error ? (
          <p role="alert" className={styles.error}>
            {error}
          </p>
        ) : null}
        <div className={styles.actions}>
          <button type="button" className={styles.primaryButton} onClick={() => void handleSaveEdits()} disabled={submitting}>
            Save
          </button>
          <button
            type="button"
            className={styles.secondaryButton}
            onClick={() => {
              setForm(profileToForm(profile));
              setEditing(false);
            }}
            disabled={submitting}
          >
            Cancel Edit
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className={styles.review}>
      <h2 className={styles.heading}>Orch Project Profile</h2>
      <dl className={styles.factList}>
        <dt>Name</dt>
        <dd>{profile.project_name}</dd>
        <dt>Purpose</dt>
        <dd>{profile.purpose}</dd>
        <dt>Project Type</dt>
        <dd>{profile.project_type}</dd>
        <dt>Languages</dt>
        <dd>{profile.languages.join(", ") || "(none detected)"}</dd>
        <dt>Frameworks</dt>
        <dd>{profile.frameworks.join(", ") || "(none detected)"}</dd>
      </dl>

      <h3 className={styles.subheading}>Commands</h3>
      <dl className={styles.factList}>
        <dt>Test</dt>
        <dd>{profile.test_commands.join(", ") || "(none proposed)"}</dd>
        <dt>Build</dt>
        <dd>{profile.build_commands.join(", ") || "(none proposed)"}</dd>
        <dt>Run</dt>
        <dd>{profile.run_commands.join(", ") || "(none proposed)"}</dd>
      </dl>

      <h3 className={styles.subheading}>Permissions</h3>
      <PermissionSummary permissions={profile.permissions} />

      <h3 className={styles.subheading}>Remaining uncertainties</h3>
      {profile.remaining_uncertainties.length > 0 ? (
        <ul className={styles.list}>
          {profile.remaining_uncertainties.map((item, index) => (
            <li key={index}>{item}</li>
          ))}
        </ul>
      ) : (
        <p className={styles.muted}>(none)</p>
      )}

      {error ? (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      ) : null}

      <div className={styles.actions}>
        <button type="button" className={styles.primaryButton} onClick={() => void handleApprove()} disabled={submitting}>
          Create Project Profile
        </button>
        <button type="button" className={styles.secondaryButton} onClick={() => setEditing(true)} disabled={submitting}>
          Edit
        </button>
        <button type="button" className={styles.cancelButton} onClick={() => void handleCancel()} disabled={submitting}>
          Cancel
        </button>
      </div>
    </div>
  );
}
