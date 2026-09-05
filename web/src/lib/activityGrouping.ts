import type { GlobalActivityEntry } from "../api/types";

export type ActivityCategory = "all" | "attention" | "stages" | "tests" | "ai" | "execution";

// A UI-only grouping convenience over the backend's real `event_type`
// vocabulary -- purely client-side substring matching on data ALREADY
// fetched (never a second backend query, never a new taxonomy the backend
// has to know about). `severity` (attention/needs_attention) already comes
// straight from `orch.activity`'s own classifier for the "Errors /
// attention" bucket; the rest are best-effort event-type substring groups.
export function matchesCategory(entry: GlobalActivityEntry, category: ActivityCategory): boolean {
  switch (category) {
    case "all":
      return true;
    case "attention":
      return entry.severity === "attention" || entry.severity === "needs_attention";
    case "stages":
      return entry.event_type === "roadmap_lifecycle" || entry.event_type.includes("stage");
    case "tests":
      return entry.event_type.includes("run_succeeded") || entry.event_type.includes("run_failed") || entry.event_type.includes("test");
    case "ai":
      return entry.event_type.includes("manager") || entry.event_type.includes("worker") || entry.event_type === "delegated";
    case "execution":
      return entry.event_type.startsWith("run_") || entry.event_type.includes("iteration") || entry.event_type.includes("orchestration");
    default:
      return true;
  }
}

export type DateGroup = "Today" | "Yesterday" | "Older";

function startOfDay(d: Date): number {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

export function dateGroupFor(iso: string, now: Date = new Date()): DateGroup {
  const then = new Date(iso);
  if (Number.isNaN(then.getTime())) return "Older";
  const diffDays = Math.round((startOfDay(now) - startOfDay(then)) / 86_400_000);
  if (diffDays <= 0) return "Today";
  if (diffDays === 1) return "Yesterday";
  return "Older";
}

export function groupByDate(entries: GlobalActivityEntry[], now: Date = new Date()): [DateGroup, GlobalActivityEntry[]][] {
  const groups: Record<DateGroup, GlobalActivityEntry[]> = { Today: [], Yesterday: [], Older: [] };
  for (const entry of entries) {
    groups[dateGroupFor(entry.at, now)].push(entry);
  }
  return (["Today", "Yesterday", "Older"] as DateGroup[])
    .map((key): [DateGroup, GlobalActivityEntry[]] => [key, groups[key]])
    .filter(([, items]) => items.length > 0);
}
