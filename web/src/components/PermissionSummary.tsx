import type { PermissionPolicySummarySchema } from "../api/types";
import styles from "./PermissionSummary.module.css";

// The same small, curated subset of `orch.permissions.ActionType` values
// `orch.project_profile._REVIEW_PERMISSION_ROWS`/`render_profile_review`
// shows on the CLI's final review screen -- a fast, readable sanity check,
// not a dump of every internal enum. This is always a read-only DISPLAY:
// `permissions` reflects Orch's global default policy and is never
// editable through the GUI (see `orch.project_init_session_service`'s
// `EDITABLE_PROFILE_FIELDS`, which never includes it).
const CURATED_ROWS: { label: string; actionType: string }[] = [
  { label: "File edits", actionType: "edit_file" },
  { label: "Commands", actionType: "run_command" },
  { label: "Package installs", actionType: "install_dependency" },
  { label: "Local commits", actionType: "git_commit" },
  { label: "Git push", actionType: "git_push" },
  { label: "Deployment", actionType: "deploy" },
  { label: "Paid AI usage", actionType: "paid_api_usage" },
];

export function PermissionSummary({ permissions }: { permissions: PermissionPolicySummarySchema }) {
  const automatic = new Set(permissions.automatic);

  return (
    <dl className={styles.list}>
      {CURATED_ROWS.map((row) => (
        <div key={row.actionType} className={styles.row}>
          <dt>{row.label}</dt>
          <dd className={automatic.has(row.actionType) ? styles.automatic : styles.approval}>
            {automatic.has(row.actionType) ? "Automatic" : "Approval required"}
          </dd>
        </div>
      ))}
      <div className={styles.row}>
        <dt>Outside project</dt>
        <dd className={styles.approval}>Approval required</dd>
      </div>
    </dl>
  );
}
