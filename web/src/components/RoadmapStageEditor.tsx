import { useState } from "react";
import type { RoadmapStageSchema } from "../api/types";
import styles from "./RoadmapStageEditor.module.css";

interface Props {
  stage: RoadmapStageSchema;
  index: number;
  total: number;
  onChange: (stage: RoadmapStageSchema) => void;
  onRemove: () => void;
  onMoveUp: () => void;
  onMoveDown: () => void;
  fieldErrors?: { id?: string; title?: string; objective?: string };
}

export function slugify(text: string): string {
  const slug = text
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
  return slug || "stage";
}

// Deliberately lossless (no trim/filter) -- this feeds a CONTROLLED
// textarea's value via `array.join("\n")`, so trimming here would strip a
// trailing space the instant it's typed (every keystroke re-renders from
// this array), silently eating spaces/blank lines while the human is still
// typing. Final cleanup (trim + drop blank lines) happens once, in
// `RoadmapBuilder.requestBody`, right before a Validate/Save call.
function splitLinesRaw(text: string): string[] {
  return text.split("\n");
}

// One roadmap stage: id/title/objective/acceptance_criteria/constraints/notes
// plus add/remove/move-up/move-down list controls (spec explicitly accepts
// simple controls over drag-and-drop). The stage_id is auto-suggested from
// the title via `slugify` until the human edits it directly, at which
// point it is never auto-overwritten again -- the backend's own
// `validate_roadmap_definition` remains authoritative on whether the
// result is actually valid.
export function RoadmapStageEditor({ stage, index, total, onChange, onRemove, onMoveUp, onMoveDown, fieldErrors }: Props) {
  const [idManuallyEdited, setIdManuallyEdited] = useState(stage.id.length > 0 && stage.id !== slugify(stage.title));

  function handleTitleChange(title: string) {
    const next: RoadmapStageSchema = { ...stage, title };
    if (!idManuallyEdited) {
      next.id = slugify(title);
    }
    onChange(next);
  }

  function handleIdChange(id: string) {
    setIdManuallyEdited(true);
    onChange({ ...stage, id });
  }

  return (
    <div className={styles.stage}>
      <div className={styles.stageHeader}>
        <span className={styles.stageNumber}>Stage {index + 1}</span>
        <div className={styles.stageControls}>
          <button type="button" onClick={onMoveUp} disabled={index === 0} aria-label={`Move stage ${index + 1} up`}>
            ↑
          </button>
          <button
            type="button"
            onClick={onMoveDown}
            disabled={index === total - 1}
            aria-label={`Move stage ${index + 1} down`}
          >
            ↓
          </button>
          <button type="button" onClick={onRemove} aria-label={`Remove stage ${index + 1}`}>
            Remove
          </button>
        </div>
      </div>

      <label className={styles.fieldLabel}>
        Title
        <input className={styles.input} value={stage.title} onChange={(event) => handleTitleChange(event.target.value)} />
      </label>
      {fieldErrors?.title ? <p className={styles.fieldError}>{fieldErrors.title}</p> : null}

      <label className={styles.fieldLabel}>
        Stage ID
        <input className={styles.input} value={stage.id} onChange={(event) => handleIdChange(event.target.value)} />
      </label>
      {fieldErrors?.id ? <p className={styles.fieldError}>{fieldErrors.id}</p> : null}

      <label className={styles.fieldLabel}>
        Objective
        <textarea
          className={styles.textarea}
          rows={2}
          value={stage.objective}
          onChange={(event) => onChange({ ...stage, objective: event.target.value })}
        />
      </label>
      {fieldErrors?.objective ? <p className={styles.fieldError}>{fieldErrors.objective}</p> : null}

      <label className={styles.fieldLabel}>
        Acceptance criteria (one per line)
        <textarea
          className={styles.textarea}
          rows={2}
          value={stage.acceptance_criteria.join("\n")}
          onChange={(event) => onChange({ ...stage, acceptance_criteria: splitLinesRaw(event.target.value) })}
        />
      </label>

      <label className={styles.fieldLabel}>
        Constraints (one per line)
        <textarea
          className={styles.textarea}
          rows={2}
          value={stage.constraints.join("\n")}
          onChange={(event) => onChange({ ...stage, constraints: splitLinesRaw(event.target.value) })}
        />
      </label>

      <label className={styles.fieldLabel}>
        Notes
        <textarea
          className={styles.textarea}
          rows={2}
          value={stage.notes}
          onChange={(event) => onChange({ ...stage, notes: event.target.value })}
        />
      </label>
    </div>
  );
}
