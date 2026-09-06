import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "../api/client";
import type { InitSession } from "../api/types";
import styles from "./InitializationQuestion.module.css";

interface Props {
  session: InitSession;
  onSubmitted: () => void;
  onCancelled: () => void;
}

// One init question at a time -- matches `orch.interactive_init.run_question_flow`'s
// CLI semantics exactly (number/exact-text/answer, Continue/Skip/Cancel),
// never all questions at once.
export function InitializationQuestion({ session, onSubmitted, onCancelled }: Props) {
  const [answer, setAnswer] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);

  const index = session.current_question_index;
  const total = session.questions.length;
  const question = session.questions[index] ?? "";

  // A stale answer from the previous question must never linger once the
  // backend has advanced to the next one.
  useEffect(() => {
    setAnswer("");
  }, [session.session_id, index]);

  // The wizard keeps this SAME component instance mounted across question
  // transitions (see NewProjectWizard: no `key`, same "questions" case), so
  // `submitting` must always be reset once a submit resolves -- otherwise a
  // successful Question N submit leaves the textarea/buttons for Question
  // N+1 permanently disabled. Guarded by `mounted` because a submit can also
  // advance the session past the "questions" stage entirely (e.g. straight
  // to profile_review), unmounting this component before the reset runs.
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  async function submit(skipped: boolean) {
    setSubmitting(true);
    setError(null);
    try {
      await api.answerInitQuestion(session.session_id, { answer: skipped ? null : answer, skipped });
      onSubmitted();
      if (mounted.current) setSubmitting(false);
    } catch (err) {
      if (mounted.current) {
        setError(err instanceof ApiError ? err.message : String(err));
        setSubmitting(false);
      }
    }
  }

  async function cancel() {
    setSubmitting(true);
    setError(null);
    try {
      await api.cancelInitSession(session.session_id);
      onCancelled();
      if (mounted.current) setSubmitting(false);
    } catch (err) {
      if (mounted.current) {
        setError(err instanceof ApiError ? err.message : String(err));
        setSubmitting(false);
      }
    }
  }

  return (
    <div className={styles.panel} role="region" aria-labelledby="init-question-heading">
      <p id="init-question-heading" className={styles.heading}>
        Question {index + 1} of {total}
      </p>
      <p className={styles.questionText}>{question}</p>
      <textarea
        className={styles.textarea}
        value={answer}
        onChange={(event) => setAnswer(event.target.value)}
        rows={3}
        aria-label="Your answer"
        disabled={submitting}
      />
      {error ? (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      ) : null}
      <div className={styles.actions}>
        <button
          type="button"
          className={styles.primaryButton}
          onClick={() => void submit(false)}
          disabled={submitting || answer.trim().length === 0}
        >
          Continue
        </button>
        <button type="button" className={styles.secondaryButton} onClick={() => void submit(true)} disabled={submitting}>
          Skip / Unknown
        </button>
        <button type="button" className={styles.cancelButton} onClick={() => void cancel()} disabled={submitting}>
          Cancel Initialization
        </button>
      </div>
    </div>
  );
}
