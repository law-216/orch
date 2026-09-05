import { useState } from "react";
import { ApiError, api } from "../api/client";
import type { RoadmapDefinitionSchema, RoadmapStageSchema, RoadmapValidation } from "../api/types";
import { RoadmapStageEditor } from "./RoadmapStageEditor";
import { RoadmapYamlPreview } from "./RoadmapYamlPreview";
import styles from "./RoadmapBuilder.module.css";

type Mode = "guided" | "yaml";

function emptyStage(): RoadmapStageSchema {
  return { id: "", title: "", objective: "", acceptance_criteria: [], constraints: [], notes: "" };
}

function yamlScalar(value: string): string {
  return JSON.stringify(value);
}

// Deterministic, guided-state -> YAML text rendering for the read-only
// preview. Never parsed back -- the guided builder's own state is always
// canonical (see `RoadmapYamlPreview`'s docstring).
export function toYamlPreview(name: string, goal: string, stages: RoadmapStageSchema[]): string {
  const lines: string[] = ["schema_version: 1", `name: ${yamlScalar(name)}`, `goal: ${yamlScalar(goal)}`, "stages:"];
  for (const stage of stages) {
    lines.push(`  - id: ${yamlScalar(stage.id)}`);
    lines.push(`    title: ${yamlScalar(stage.title)}`);
    lines.push(`    objective: ${yamlScalar(stage.objective)}`);
    if (stage.acceptance_criteria.length > 0) {
      lines.push("    acceptance_criteria:");
      for (const item of stage.acceptance_criteria) lines.push(`      - ${yamlScalar(item)}`);
    }
    if (stage.constraints.length > 0) {
      lines.push("    constraints:");
      for (const item of stage.constraints) lines.push(`      - ${yamlScalar(item)}`);
    }
    if (stage.notes) lines.push(`    notes: ${yamlScalar(stage.notes)}`);
  }
  return lines.join("\n");
}

interface Props {
  projectId: string;
  onSaved: (definition: RoadmapDefinitionSchema) => void;
}

export function RoadmapBuilder({ projectId, onSaved }: Props) {
  const [mode, setMode] = useState<Mode>("guided");
  const [name, setName] = useState("");
  const [goal, setGoal] = useState("");
  const [stages, setStages] = useState<RoadmapStageSchema[]>([emptyStage()]);
  const [yamlText, setYamlText] = useState("");
  const [validation, setValidation] = useState<RoadmapValidation | null>(null);
  const [validating, setValidating] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function updateStage(index: number, stage: RoadmapStageSchema) {
    setValidation(null);
    setStages((prev) => prev.map((existing, i) => (i === index ? stage : existing)));
  }
  function removeStage(index: number) {
    setValidation(null);
    setStages((prev) => prev.filter((_, i) => i !== index));
  }
  function moveStage(index: number, direction: -1 | 1) {
    setValidation(null);
    setStages((prev) => {
      const target = index + direction;
      if (target < 0 || target >= prev.length) return prev;
      const next = [...prev];
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  }
  function addStage() {
    setValidation(null);
    setStages((prev) => [...prev, emptyStage()]);
  }

  function switchToYamlMode() {
    setYamlText(toYamlPreview(name, goal, stages));
    setValidation(null);
    setMode("yaml");
  }

  function requestBody(): { roadmap?: Record<string, unknown>; roadmap_yaml?: string } {
    if (mode === "yaml") {
      return { roadmap_yaml: yamlText };
    }
    // Trim/drop-blank-lines cleanup happens ONLY here, once, right before
    // submission -- never inside the stage editor's own onChange (which
    // must stay lossless while the human is still typing; see
    // `RoadmapStageEditor`'s `splitLinesRaw` docstring).
    const cleanList = (items: string[]) => items.map((item) => item.trim()).filter((item) => item.length > 0);
    return {
      roadmap: {
        schema_version: 1,
        name,
        goal,
        stages: stages.map((s) => ({
          id: s.id,
          title: s.title,
          objective: s.objective,
          acceptance_criteria: cleanList(s.acceptance_criteria),
          constraints: cleanList(s.constraints),
          notes: s.notes,
        })),
      },
    };
  }

  async function handleValidate() {
    setValidating(true);
    setError(null);
    try {
      const result = await api.validateRoadmap(projectId, requestBody());
      setValidation(result);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setValidating(false);
    }
  }

  async function handleSave() {
    setSaving(true);
    setError(null);
    try {
      const result = await api.saveRoadmap(projectId, requestBody());
      setValidation(result);
      if (result.ok && result.definition) {
        onSaved(result.definition);
      }
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  const errorsByPath = new Map((validation?.errors ?? []).map((e) => [e.path, e.message]));
  const saveDisabled = saving || (validation !== null && !validation.ok);

  return (
    <div className={styles.builder}>
      <div className={styles.modeToggle} role="radiogroup" aria-label="Roadmap authoring mode">
        <button
          type="button"
          role="radio"
          aria-checked={mode === "guided"}
          className={mode === "guided" ? styles.modeActive : styles.mode}
          onClick={() => setMode("guided")}
        >
          Guided
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={mode === "yaml"}
          className={mode === "yaml" ? styles.modeActive : styles.mode}
          onClick={switchToYamlMode}
        >
          YAML
        </button>
      </div>

      {mode === "guided" ? (
        <>
          <label className={styles.fieldLabel}>
            Roadmap name
            <input className={styles.input} value={name} onChange={(event) => setName(event.target.value)} />
          </label>
          {errorsByPath.get("name") ? <p className={styles.fieldError}>{errorsByPath.get("name")}</p> : null}

          <label className={styles.fieldLabel}>
            Overall goal
            <textarea className={styles.textarea} rows={2} value={goal} onChange={(event) => setGoal(event.target.value)} />
          </label>
          {errorsByPath.get("goal") ? <p className={styles.fieldError}>{errorsByPath.get("goal")}</p> : null}

          <h3 className={styles.subheading}>Stages</h3>
          {stages.map((stage, index) => (
            <RoadmapStageEditor
              key={index}
              stage={stage}
              index={index}
              total={stages.length}
              onChange={(s) => updateStage(index, s)}
              onRemove={() => removeStage(index)}
              onMoveUp={() => moveStage(index, -1)}
              onMoveDown={() => moveStage(index, 1)}
              fieldErrors={{
                id: errorsByPath.get(`stages[${index}].id`),
                title: errorsByPath.get(`stages[${index}].title`),
                objective: errorsByPath.get(`stages[${index}].objective`),
              }}
            />
          ))}
          <button type="button" className={styles.secondaryButton} onClick={addStage}>
            + Add Stage
          </button>

          <details className={styles.yamlDetails}>
            <summary>View YAML</summary>
            <RoadmapYamlPreview text={toYamlPreview(name, goal, stages)} readOnly />
          </details>
        </>
      ) : (
        <RoadmapYamlPreview text={yamlText} readOnly={false} onChange={setYamlText} />
      )}

      <div className={styles.actions}>
        <button type="button" className={styles.secondaryButton} onClick={() => void handleValidate()} disabled={validating}>
          {validating ? "Validating…" : "Validate"}
        </button>
        <button type="button" className={styles.primaryButton} disabled={saveDisabled} onClick={() => void handleSave()}>
          {saving ? "Saving…" : "Save Roadmap"}
        </button>
      </div>

      {validation && !validation.ok ? (
        <ul className={styles.errorList} role="alert">
          {validation.errors.map((fieldError, index) => (
            <li key={index}>
              {fieldError.path ? `${fieldError.path}: ` : ""}
              {fieldError.message}
            </li>
          ))}
        </ul>
      ) : null}
      {validation?.ok ? (
        <p className={styles.success} role="status">
          Roadmap is valid.
        </p>
      ) : null}
      {error ? (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      ) : null}
    </div>
  );
}
