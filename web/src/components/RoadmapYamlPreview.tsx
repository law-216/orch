import styles from "./RoadmapYamlPreview.module.css";

interface ReadOnlyProps {
  text: string;
  readOnly: true;
}

interface EditableProps {
  text: string;
  readOnly: false;
  onChange: (text: string) => void;
}

type Props = ReadOnlyProps | EditableProps;

// Guided mode: a deterministic, READ-ONLY rendering of the guided
// builder's current state (see `RoadmapBuilder`'s `toYamlPreview`) -- never
// parsed back, never a two-way sync (see this milestone's "do not create
// brittle two-way synchronization"). Advanced mode: a plain `<textarea>`
// (no Monaco) the human edits directly; `RoadmapBuilder` sends its raw
// text to the backend's `roadmap_yaml` field, where `orch.roadmap_model`'s
// existing schema rules are the only source of truth for what's valid.
export function RoadmapYamlPreview(props: Props) {
  if (props.readOnly) {
    return (
      <pre className={styles.preview} aria-label="Roadmap YAML preview">
        {props.text}
      </pre>
    );
  }
  return (
    <textarea
      className={styles.editor}
      value={props.text}
      onChange={(event) => props.onChange(event.target.value)}
      spellCheck={false}
      aria-label="Roadmap YAML"
      rows={16}
    />
  );
}
