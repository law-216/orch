import styles from "./States.module.css";

export function EmptyState({ title, detail }: { title: string; detail?: string }) {
  return (
    <div className={styles.wrapper}>
      <p className={styles.title}>{title}</p>
      {detail ? <p className={styles.detail}>{detail}</p> : null}
    </div>
  );
}
