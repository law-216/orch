import { useState } from "react";
import styles from "./ActionRequiredPanel.module.css";

interface Props {
  stageTitle: string;
  questions: string[];
  onSubmit: (answers: string[]) => Promise<void>;
  submitting: boolean;
  submitError?: string | null;
}

// A single human-required question panel: exact question text from the
// backend, one answer per question, and a Submit that calls the thin
// `answer` API endpoint -- never manipulates roadmap state directly. See
// `orch.roadmap_orchestrator.submit_roadmap_human_answers`'s own
// docstring: answering alone does NOT resume the roadmap; a separate
// Resume action (with its own auto-reload-off confirmation) is required
// afterward.
export function ActionRequiredPanel({ stageTitle, questions, onSubmit, submitting, submitError }: Props) {
  const [answers, setAnswers] = useState<string[]>(() => questions.map(() => ""));

  const allAnswered = answers.every((a) => a.trim().length > 0);

  return (
    <div className={styles.panel} role="region" aria-labelledby="action-required-heading">
      <p id="action-required-heading" className={styles.heading}>
        Action required — {stageTitle}
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (allAnswered && !submitting) void onSubmit(answers);
        }}
      >
        {questions.map((question, index) => (
          <div key={index} className={styles.question}>
            <label htmlFor={`answer-${index}`} className={styles.questionText}>
              {question}
            </label>
            <textarea
              id={`answer-${index}`}
              className={styles.textarea}
              value={answers[index]}
              onChange={(event) => {
                const next = [...answers];
                next[index] = event.target.value;
                setAnswers(next);
              }}
              rows={2}
            />
          </div>
        ))}
        {submitError ? (
          <p className={styles.error} role="alert">
            {submitError}
          </p>
        ) : null}
        <button type="submit" className={styles.submitButton} disabled={!allAnswered || submitting}>
          {submitting ? "Submitting…" : "Submit"}
        </button>
      </form>
    </div>
  );
}
