import { NavLink } from "react-router-dom";
import styles from "./Sidebar.module.css";

// "Projects" is the only fully-implemented destination this milestone.
// The others are TASTEFUL PLACEHOLDERS (see `PlaceholderPage`) -- present
// in navigation because the product has a real shape, but never faking
// data behind them.
const NAV_ITEMS = [
  { to: "/projects", label: "Projects" },
  { to: "/activity", label: "Activity" },
  { to: "/providers", label: "Providers" },
  { to: "/settings", label: "Settings" },
];

export function Sidebar() {
  return (
    <nav className={styles.sidebar} aria-label="Primary">
      <div className={styles.brand}>Orch</div>
      <ul className={styles.list}>
        {NAV_ITEMS.map((item) => (
          <li key={item.to}>
            <NavLink to={item.to} className={({ isActive }) => `${styles.link} ${isActive ? styles.active : ""}`}>
              {item.label}
            </NavLink>
          </li>
        ))}
      </ul>
    </nav>
  );
}
