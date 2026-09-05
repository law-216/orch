import styles from "./WizardSteps.module.css";

export const WIZARD_STEPS = [
  { key: "project", label: "Project" },
  { key: "analyze", label: "Analyze" },
  { key: "questions", label: "Questions" },
  { key: "profile", label: "Profile" },
  { key: "roadmap", label: "Roadmap" },
  { key: "review", label: "Review" },
  { key: "launch", label: "Launch" },
] as const;

export type WizardStepKey = (typeof WIZARD_STEPS)[number]["key"];

// Purely presentational -- the wizard shell (see `NewProjectWizard`) always
// derives `currentStep` from backend session state, never from client-only
// navigation, so this component never owns any step-transition logic
// itself.
export function WizardSteps({ currentStep }: { currentStep: WizardStepKey }) {
  const currentIndex = WIZARD_STEPS.findIndex((s) => s.key === currentStep);

  return (
    <ol className={styles.steps} aria-label="Project creation steps">
      {WIZARD_STEPS.map((step, index) => {
        const isActive = index === currentIndex;
        const isDone = index < currentIndex;
        return (
          <li
            key={step.key}
            className={`${styles.step} ${isActive ? styles.stepActive : ""} ${isDone ? styles.stepDone : ""}`}
            aria-current={isActive ? "step" : undefined}
          >
            <span className={styles.stepNumber}>{index + 1}</span>
            <span className={styles.stepLabel}>{step.label}</span>
          </li>
        );
      })}
    </ol>
  );
}
