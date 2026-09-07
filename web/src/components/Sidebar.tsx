import { NavLink } from "react-router-dom";
import { useHealth, useProjects } from "../api/hooks";
import { ActivityIcon, ProjectsIcon, ProvidersIcon, SettingsIcon, UpdatesIcon } from "./icons";
import styles from "./Sidebar.module.css";

interface NavItem {
  to: string;
  label: string;
  icon: (props: { className?: string }) => JSX.Element;
}

const WORKSPACE_ITEMS: NavItem[] = [
  { to: "/projects", label: "Projects", icon: ProjectsIcon },
  { to: "/activity", label: "Activity", icon: ActivityIcon },
];

const SYSTEM_ITEMS: NavItem[] = [
  { to: "/providers", label: "Providers", icon: ProvidersIcon },
  { to: "/updates", label: "Updates", icon: UpdatesIcon },
  { to: "/settings", label: "Settings", icon: SettingsIcon },
];

function useAttentionCount(): number {
  const { data } = useProjects();
  if (!data) return 0;
  return data.filter((p) => p.blockers.length > 0).length;
}

function NavSection({ heading, items, badgeCount }: { heading: string; items: NavItem[]; badgeCount?: (to: string) => number }) {
  return (
    <div className={styles.section}>
      <div className={styles.sectionLabel}>{heading}</div>
      <ul className={styles.list}>
        {items.map((item) => {
          const count = badgeCount?.(item.to) ?? 0;
          return (
            <li key={item.to}>
              <NavLink to={item.to} className={({ isActive }) => `${styles.link} ${isActive ? styles.active : ""}`}>
                <item.icon className={styles.icon} />
                <span className={styles.label}>{item.label}</span>
                {count > 0 ? <span className={styles.badge}>{count}</span> : null}
              </NavLink>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function Sidebar() {
  const attentionCount = useAttentionCount();
  const { data: health } = useHealth();

  return (
    <nav className={styles.sidebar} aria-label="Primary">
      <div className={styles.brand}>Orch</div>
      <NavSection
        heading="Workspace"
        items={WORKSPACE_ITEMS}
        badgeCount={(to) => (to === "/projects" ? attentionCount : 0)}
      />
      <NavSection heading="System" items={SYSTEM_ITEMS} />
      <div className={styles.footer}>
        <span className={styles.footerLabel}>Local</span>
        <span className={styles.footerStatus}>
          <span className={health ? styles.dotOnline : styles.dotOffline} aria-hidden="true" />
          {health ? "Running" : "Unreachable"}
        </span>
      </div>
    </nav>
  );
}
