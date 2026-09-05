// Small, dependency-free formatting helpers shared across pages/components
// -- no date library needed for the handful of relative-time/path-shortening
// jobs the dashboard actually does.

export function abbreviateRoot(root: string): string {
  const parts = root.split(/[\\/]/).filter(Boolean);
  if (parts.length <= 2) return root;
  return `…\\${parts.slice(-2).join("\\")}`;
}

export function relativeTime(iso: string | null): string {
  if (!iso) return "Unavailable";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "Unavailable";
  const diffMs = Date.now() - then;
  const minutes = Math.round(diffMs / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  return `${days}d ago`;
}
