import type { GlobalActivityEntry } from "../api/types";
import { groupByDate } from "../lib/activityGrouping";
import styles from "./ActivityFeed.module.css";

const SEVERITY_DOT: Record<string, string> = {
  attention: styles.dotAttention,
  needs_attention: styles.dotNeedsAttention,
  success: styles.dotSuccess,
  info: styles.dotInfo,
};

export function ActivityFeed({ entries, showProject }: { entries: GlobalActivityEntry[]; showProject: boolean }) {
  const grouped = groupByDate(entries);

  return (
    <div className={styles.feed}>
      {grouped.map(([group, items]) => (
        <section key={group} className={styles.group}>
          <h2 className={styles.groupHeading}>{group}</h2>
          <ul className={styles.list}>
            {items.map((entry) => (
              <li key={entry.event_id} className={styles.row}>
                <span className={`${styles.dot} ${SEVERITY_DOT[entry.severity] ?? styles.dotInfo}`} aria-hidden="true" />
                <div className={styles.body}>
                  <p className={styles.summary}>{entry.summary}</p>
                  <p className={styles.meta}>
                    {showProject ? <span>{entry.project_name} · </span> : null}
                    {entry.stage_id ? <span className="mono">{entry.stage_id} · </span> : null}
                    <span>{entry.event_type.replace(/_/g, " ")}</span> · <span>{entry.at}</span>
                  </p>
                </div>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
