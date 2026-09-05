import styles from "./EvidenceBadge.module.css";

// Renders one of `orch`'s deterministic acceptance-criterion verification
// statuses -- see `orch.stage_decision.AcceptanceVerificationStatus`. Only
// the three real backend values are ever styled distinctly; anything else
// renders as plain text rather than guessing a color.
const TONE: Record<string, string> = {
  verified: styles.verified,
  partially_verified: styles.partial,
  unverified: styles.unverified,
};

export function EvidenceBadge({ status }: { status: string }) {
  const tone = TONE[status] ?? styles.unverified;
  return <span className={`${styles.badge} ${tone}`}>{status.replace(/_/g, " ")}</span>;
}
