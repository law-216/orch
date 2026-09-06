import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, api } from "../api/client";
import type { BrowseEntry, BrowseLocation } from "../api/types";
import styles from "./ProjectLocationPicker.module.css";

type Mode = "new_empty_project" | "existing_folder";

const NAME_PATTERN = /^[^/\\]+$/;
const MAX_NAME_LENGTH = 100;

function isValidName(name: string): boolean {
  const trimmed = name.trim();
  return trimmed.length > 0 && trimmed.length <= MAX_NAME_LENGTH && NAME_PATTERN.test(trimmed) && trimmed !== "." && trimmed !== "..";
}

interface Props {
  onSessionCreated: (sessionId: string) => void;
}

// Step 1 of the wizard ("Project"): either point at an existing,
// already-on-disk folder, or have Orch create a brand-new empty one. Both
// modes browse via the safe, backend-assisted directory browser (see
// `orch.filesystem_browse_service`) -- this component never holds or
// invents an absolute filesystem path itself, only an opaque
// `location_id` + location-relative `relative_path` pair the backend
// resolves server-side.
type LocationsState = "loading" | "loaded" | "error";

export function ProjectLocationPicker({ onSessionCreated }: Props) {
  const [mode, setMode] = useState<Mode>("new_empty_project");
  const [locations, setLocations] = useState<BrowseLocation[]>([]);
  const [locationsState, setLocationsState] = useState<LocationsState>("loading");
  const [locationsError, setLocationsError] = useState<string | null>(null);
  const [locationId, setLocationId] = useState("");
  const [relativePath, setRelativePath] = useState("");
  const [entries, setEntries] = useState<BrowseEntry[]>([]);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [alreadyInitialized, setAlreadyInitialized] = useState(false);

  function loadLocations() {
    let cancelled = false;
    setLocationsState("loading");
    setLocationsError(null);
    api
      .listBrowseLocations()
      .then((locs) => {
        if (cancelled) return;
        if (locs.length === 0) {
          setLocationsState("error");
          setLocationsError("No project locations are available.");
          return;
        }
        setLocations(locs);
        const defaultLocation = locs.find((l) => l.is_default) ?? locs[0];
        setLocationId(defaultLocation.location_id);
        setRelativePath("");
        setLocationsState("loaded");
      })
      .catch((err) => {
        if (cancelled) return;
        setLocationsState("error");
        setLocationsError(err instanceof ApiError ? err.message : String(err));
      });
    return () => {
      cancelled = true;
    };
  }

  useEffect(() => loadLocations(), []);

  useEffect(() => {
    if (!locationId) return;
    let cancelled = false;
    api
      .browse(locationId, relativePath)
      .then((result) => {
        if (!cancelled) setEntries(result.entries);
      })
      .catch(() => {
        if (!cancelled) setEntries([]);
      });
    return () => {
      cancelled = true;
    };
  }, [locationId, relativePath]);

  function goInto(entryRelativePath: string) {
    setRelativePath(entryRelativePath);
  }

  function goUp() {
    const parts = relativePath.split("/").filter(Boolean);
    parts.pop();
    setRelativePath(parts.join("/"));
  }

  const currentLocation = locations.find((l) => l.location_id === locationId);
  const currentLocationLabel = currentLocation?.display_name ?? "";
  const currentLocationDisplayPath = currentLocation?.display_path ?? "";
  const trimmedName = name.trim();
  const nameValid = isValidName(name);
  const previewParts = [
    currentLocationDisplayPath,
    relativePath,
    mode === "new_empty_project" ? trimmedName : undefined,
  ].filter((part): part is string => Boolean(part));
  const previewPath = previewParts.join("/");

  async function handleUseExistingFolder() {
    setSubmitting(true);
    setError(null);
    setAlreadyInitialized(false);
    try {
      const session = await api.startInitSession({
        creation_mode: "existing_folder",
        location_id: locationId,
        relative_path: relativePath,
      });
      onSessionCreated(session.session_id);
    } catch (err) {
      if (err instanceof ApiError && err.code === "ProjectAlreadyInitializedError") {
        setAlreadyInitialized(true);
      } else {
        setError(err instanceof ApiError ? err.message : String(err));
      }
    } finally {
      setSubmitting(false);
    }
  }

  async function handleCreateProject() {
    setSubmitting(true);
    setError(null);
    try {
      const directory = await api.createProjectDirectory({
        parent_location_id: locationId,
        parent_relative_path: relativePath,
        name: trimmedName,
        description: description.trim() || null,
      });
      const session = await api.startInitSession({
        creation_mode: "new_empty_project",
        location_id: directory.location_id,
        relative_path: directory.relative_path,
      });
      onSessionCreated(session.session_id);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }

  if (locationsState === "loading") {
    return (
      <div className={styles.picker}>
        <p className={styles.muted} role="status">
          Loading locations…
        </p>
      </div>
    );
  }

  if (locationsState === "error") {
    return (
      <div className={styles.picker}>
        <p role="alert" className={styles.error}>
          {locationsError ?? "Could not load project locations."}
        </p>
        <button type="button" className={styles.primaryButton} onClick={loadLocations}>
          Retry
        </button>
      </div>
    );
  }

  return (
    <div className={styles.picker}>
      <div className={styles.modeToggle} role="radiogroup" aria-label="Project creation mode">
        <button
          type="button"
          role="radio"
          aria-checked={mode === "new_empty_project"}
          className={mode === "new_empty_project" ? styles.modeActive : styles.mode}
          onClick={() => setMode("new_empty_project")}
        >
          New Empty Project
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={mode === "existing_folder"}
          className={mode === "existing_folder" ? styles.modeActive : styles.mode}
          onClick={() => setMode("existing_folder")}
        >
          Existing Folder
        </button>
      </div>

      <div className={styles.browser}>
        <label htmlFor="location-select" className={styles.label}>
          Location
        </label>
        <select
          id="location-select"
          className={styles.select}
          value={locationId}
          onChange={(event) => {
            setLocationId(event.target.value);
            setRelativePath("");
          }}
        >
          {locations.map((loc) => (
            <option key={loc.location_id} value={loc.location_id}>
              {loc.display_name}
            </option>
          ))}
        </select>
        <div className={styles.pathRow}>
          <span className={styles.currentPath}>
            {currentLocationDisplayPath || currentLocationLabel}
            {relativePath ? `/${relativePath}` : ""}
          </span>
          {relativePath ? (
            <button type="button" className={styles.linkButton} onClick={goUp}>
              Up
            </button>
          ) : null}
        </div>
        <ul className={styles.entryList} aria-label="Folders">
          {entries.map((entry) => (
            <li key={entry.relative_path}>
              <button type="button" className={styles.entryButton} onClick={() => goInto(entry.relative_path)}>
                {entry.name}
              </button>
            </li>
          ))}
          {entries.length === 0 ? <li className={styles.muted}>No subfolders here.</li> : null}
        </ul>
      </div>

      {mode === "existing_folder" ? (
        <div className={styles.formSection}>
          <p className={styles.preview}>Folder: {previewPath || "(select a folder)"}</p>
          {alreadyInitialized ? (
            <p role="alert" className={styles.error}>
              This project is already initialized with Orch. <Link to="/projects">Open Projects</Link>
            </p>
          ) : null}
          {error ? (
            <p role="alert" className={styles.error}>
              {error}
            </p>
          ) : null}
          <button type="button" className={styles.primaryButton} disabled={submitting} onClick={handleUseExistingFolder}>
            {submitting ? "Checking…" : "Use This Folder"}
          </button>
        </div>
      ) : (
        <div className={styles.formSection}>
          <label htmlFor="project-name" className={styles.label}>
            Project name
          </label>
          <input
            id="project-name"
            className={styles.input}
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
          {name.length > 0 && !nameValid ? <p className={styles.hint}>Enter a valid folder name.</p> : null}
          <label htmlFor="project-description" className={styles.label}>
            Short description (optional)
          </label>
          <textarea
            id="project-description"
            className={styles.textarea}
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            rows={2}
          />
          <p className={styles.preview}>Folder: {previewPath || "(enter a name)"}</p>
          {error ? (
            <p role="alert" className={styles.error}>
              {error}
            </p>
          ) : null}
          <button
            type="button"
            className={styles.primaryButton}
            disabled={submitting || !nameValid}
            onClick={handleCreateProject}
          >
            {submitting ? "Creating…" : "Create Project"}
          </button>
        </div>
      )}
    </div>
  );
}
