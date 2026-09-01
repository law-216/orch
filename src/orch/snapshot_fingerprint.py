"""Deterministic, coverage-aware content fingerprint for a `ProjectSnapshot`.

This is the foundation a future `orch start` needs to refuse acting on a
plan built against a project that has since changed: it lets Orch save a
fingerprint of the snapshot+profile a plan was built from (see
`orch.state.PersistedPlan`), later build a fresh snapshot, and compare.

Nothing here executes a comparison-triggered action -- this milestone only
provides `compute_snapshot_fingerprint` and `compare_snapshot_fingerprints`.
`orch start` (not implemented yet) is expected to call these before acting
on a saved plan.

FAIL-CLOSED COVERAGE MODEL (read before touching this file): a single
opaque digest is not an honest answer to "has this project changed" if the
scan that produced it did not actually look at everything relevant.
`orch.project_snapshot.build_project_snapshot` is itself bounded (tree
entry/depth/per-directory limits -- see `SnapshotLimits`): once
`ProjectSnapshot.tree_truncated` is True, an entire subtree beyond the
truncation boundary never becomes a `TreeNode` at all, so a change to a
file in that subtree cannot possibly be reflected in any digest computed
purely from the tree -- not even if every node that DOES exist is fully
content-hashed. Two fingerprints computed on either side of such a change
can therefore be bit-for-bit identical despite the project having
genuinely changed. `SnapshotFingerprint.coverage_complete` makes this
explicit and machine-checkable rather than leaving it as an undocumented
sharp edge: it is False whenever the underlying scan was truncated, any
file could not be safely read, or any file exceeded the local hashing
size bound (see `MAX_FINGERPRINT_FILE_BYTES`). `compare_snapshot_fingerprints`
NEVER reports a confident `MATCH` when either side has incomplete
coverage -- including comparing an incomplete fingerprint to an identical
copy of itself -- it reports `UNKNOWN` instead, so a future execution
engine can fail closed rather than trust a digest that never had a chance
to see the change.

CONTENT COVERAGE, independent of the AI prompt budget: `ProjectSnapshot`
only captures a bounded subset of file CONTENT for the AI prompt (see
`orch.project_snapshot.SnapshotLimits` -- per-file size, total-byte, and
file-count budgets). A file the AI never saw the content of can still be
directly relevant to whether a saved plan is stale, and `TreeNode` (every
discovered, non-excluded file, captured or not) only records a byte
*size*, not a content hash -- relying on size/captured-content alone would
miss a same-size content edit to an uncaptured file entirely. This module
independently reads and hashes eligible files' actual bytes directly from
disk -- one extra local, size-bounded pass over the already-scanned tree,
entirely separate from, and never widening, the AI prompt's content
budget (`MAX_FINGERPRINT_FILE_BYTES` is intentionally much larger than
`SnapshotLimits.max_file_size_bytes`, but still finite: a file exceeding
it is never fully read -- see `_hash_file_bytes` -- it instead marks
coverage incomplete, exactly like an unreadable file, rather than
attempting an unbounded multi-gigabyte read).

EXCLUDED, deliberately, exactly like the snapshot itself: files already
excluded from `ProjectSnapshot.tree` -- secret-looking filenames,
symlinks/junctions, junk/OS metadata, generated/dependency/VCS
directories (including Orch's own `.orch/` -- see
`orch.project_snapshot.EXCLUDED_DIR_NAMES`), anything resolving outside
the project root. A change to one of those is not required to invalidate
a plan and does not affect `coverage_complete`; more importantly, this
module never even opens a file that was excluded for looking like a
secret, so no secret content is ever read, hashed, or persisted here.

ORCH-MANAGED PROJECT CONFIGURATION (`.orch/project.yaml`/`context.md`/
`rules.md`): now that `.orch/` is excluded from the project tree entirely
(it is Orch's own bookkeeping, not project source -- see
`orch.project_snapshot.EXCLUDED_DIR_NAMES`), a change to it cannot be
detected via tree/content hashing at all. Since such a change (e.g. a
human hand-editing `project_rules` in `project.yaml`) can genuinely affect
whether a plan is still appropriate, this module separately hashes the
already-loaded, human-reviewed `ProjectProfile` (see
`orch.project_loader`) via `_compute_profile_digest` -- deliberately NOT
by re-reading `.orch/` as untrusted project-tree content, which would
blur the trust boundary between validated Orch metadata and third-party
project files. `SnapshotFingerprint.profile_digest` is this digest,
tracked and compared independently of `tree_digest`.

`.orch/state/` and `.orch/logs/` (Orch's own ephemeral runtime state --
including the very plan file `orch plan` is about to write via
`orch.state.save_plan`) are covered by the same `.orch/` tree exclusion:
they can never participate in `tree_digest`, so saving a plan can never
invalidate itself.

The fingerprint is deliberately independent of `ProjectSnapshot.project_root`
(the initiating machine's absolute local path), `project_name`, and
`git_info` (branch/dirty/remote state can change without any file content
changing, and vice versa) -- none of those are relevant to "did the
project's actual content change," and including any of them would make the
same project produce a different fingerprint on a different machine or
clone.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from orch.permissions import is_path_within_root
from orch.project_profile import ProjectProfile
from orch.project_snapshot import ProjectSnapshot, TreeNode

# Independent of, and much larger than, the AI prompt's content budget
# (`orch.project_snapshot.SnapshotLimits.max_file_size_bytes`, 200_000
# bytes) -- fingerprinting never widens what is sent to a provider (see
# module docstring). This bound exists purely to keep the LOCAL, no-AI
# hash pass practical and bounded: a project asset larger than this (e.g.
# a multi-gigabyte binary/archive) is never fully read for hashing.
MAX_FINGERPRINT_FILE_BYTES = 5_000_000

_READ_CHUNK_BYTES = 1_048_576  # stream in 1 MiB chunks; bounds memory regardless of the size cap above

# Sentinel content-hash values -- never real SHA-256 hex digests (64 lowercase
# hex chars), so neither can ever collide with one. Both cause
# `coverage_complete` to be False for the fingerprint that contains them.
_UNREADABLE_SENTINEL = "unreadable-at-fingerprint-time"
_OVERSIZED_SENTINEL = "content-not-hashed-oversized"


class FingerprintComparison(str, Enum):
    """The result of comparing two `SnapshotFingerprint`s.

    `UNKNOWN` is a distinct outcome from both `MATCH` and `CHANGED` -- it
    is never collapsed into `MATCH`. A future `orch start` must treat
    `UNKNOWN` as "cannot confirm the project is unchanged," i.e. handle it
    the same way it would handle `CHANGED` for any safety-relevant
    decision, never the same way it would handle `MATCH`.
    """

    MATCH = "match"
    CHANGED = "changed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SnapshotFingerprint:
    """A deterministic, coverage-aware fingerprint of a project's planning-relevant state.

    `tree_digest` covers project file content (see module docstring).
    `profile_digest` covers Orch's own already-loaded, human-reviewed
    project configuration (`ProjectProfile`) -- tracked separately because
    it is validated Orch metadata, not untrusted project-tree content.
    `coverage_complete` is False whenever the scan behind `tree_digest`
    could not confirm it examined everything relevant (truncated tree, an
    unreadable file, or an oversized file skipped for hashing) --
    `limitations` explains why, in plain language, for logging/display.
    """

    tree_digest: str
    profile_digest: str
    coverage_complete: bool
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "tree_digest": self.tree_digest,
            "profile_digest": self.profile_digest,
            "coverage_complete": self.coverage_complete,
            "limitations": list(self.limitations),
        }

    @staticmethod
    def from_dict(data: object) -> "SnapshotFingerprint":
        """Strictly parse a saved `SnapshotFingerprint`.

        Every field is type-checked, never coerced: `coverage_complete`
        must already be a real `bool` (not merely truthy -- `bool("false")`
        is `True` in Python, which would otherwise let a corrupted
        `"coverage_complete": "false"` silently parse as complete
        coverage, undermining `compare_snapshot_fingerprints`'s fail-closed
        `UNKNOWN` guarantee), and `tree_digest`/`profile_digest` must
        already be real `str` instances (not merely `str()`-able -- e.g. a
        `null` digest must never silently become the 4-character string
        `"None"`). An unrecognized key also fails closed, exactly like
        every other saved-state schema in this codebase.
        """
        if not isinstance(data, dict):
            raise ValueError(f"Malformed snapshot fingerprint: {data!r}")
        allowed = {"tree_digest", "profile_digest", "coverage_complete", "limitations"}
        unexpected = sorted(set(data.keys()) - allowed)
        if unexpected:
            raise ValueError(f"Unexpected field(s) in snapshot fingerprint: {', '.join(unexpected)}.")

        tree_digest = data.get("tree_digest")
        if not isinstance(tree_digest, str) or not tree_digest:
            raise ValueError("Snapshot fingerprint 'tree_digest' must be a non-empty string.")
        profile_digest = data.get("profile_digest")
        if not isinstance(profile_digest, str) or not profile_digest:
            raise ValueError("Snapshot fingerprint 'profile_digest' must be a non-empty string.")
        coverage_complete = data.get("coverage_complete")
        if not isinstance(coverage_complete, bool):
            raise ValueError("Snapshot fingerprint 'coverage_complete' must be a boolean.")
        limitations = data.get("limitations", [])
        if not isinstance(limitations, list) or not all(isinstance(item, str) for item in limitations):
            raise ValueError("Snapshot fingerprint 'limitations' must be a list of strings.")

        return SnapshotFingerprint(
            tree_digest=tree_digest,
            profile_digest=profile_digest,
            coverage_complete=coverage_complete,
            limitations=tuple(limitations),
        )


@dataclass
class _CoverageTracker:
    """Accumulates coverage gaps discovered while walking a tree for hashing."""

    unreadable_paths: list[str] = field(default_factory=list)
    oversized_paths: list[str] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        return not self.unreadable_paths and not self.oversized_paths


def _hash_file_bytes(project_root: Path, relpath: str, size_bytes: int | None, tracker: _CoverageTracker) -> str:
    """Read `<project_root>/<relpath>` and return its SHA-256 hex digest.

    Returns `_OVERSIZED_SENTINEL` (recording the gap on `tracker`) without
    ever opening the file if `size_bytes` exceeds `MAX_FINGERPRINT_FILE_BYTES`
    -- this is what keeps this pass bounded regardless of project content.
    Re-validates the symlink/outside-project-root safety boundary at read
    time (not just trusting the earlier scan) before ever opening the
    file, streaming its content in fixed-size chunks rather than loading
    it into memory all at once. Returns `_UNREADABLE_SENTINEL` (recording
    the gap on `tracker`) rather than raising if the path is unsafe,
    missing, or unreadable -- fingerprinting must never crash `orch plan`
    over a race condition, and a sentinel still keeps the fingerprint
    correctly marked incomplete.
    """
    if size_bytes is not None and size_bytes > MAX_FINGERPRINT_FILE_BYTES:
        tracker.oversized_paths.append(relpath)
        return _OVERSIZED_SENTINEL

    abs_path = project_root / relpath
    try:
        if abs_path.is_symlink() or not is_path_within_root(project_root, abs_path):
            tracker.unreadable_paths.append(relpath)
            return _UNREADABLE_SENTINEL
        hasher = hashlib.sha256()
        with abs_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(_READ_CHUNK_BYTES), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        tracker.unreadable_paths.append(relpath)
        return _UNREADABLE_SENTINEL


def _fingerprint_tree(node: TreeNode, project_root: Path, tracker: _CoverageTracker) -> dict[str, object]:
    if node.is_dir:
        return {
            "path": node.path,
            "is_dir": True,
            "children": [
                _fingerprint_tree(c, project_root, tracker) for c in sorted(node.children, key=lambda c: c.path)
            ],
        }
    return {
        "path": node.path,
        "is_dir": False,
        "size_bytes": node.size_bytes,
        "content_sha256": _hash_file_bytes(project_root, node.path, node.size_bytes, tracker),
    }


def _compute_profile_digest(profile: ProjectProfile) -> str:
    """Hash the already-loaded, human-reviewed `ProjectProfile` -- see module
    docstring "ORCH-MANAGED PROJECT CONFIGURATION". `profile.to_dict()`
    already excludes `project_root` and any secret/raw-environment data by
    construction (see `ProjectProfile.to_dict`'s docstring), so nothing
    machine-local or sensitive enters this digest.

    Deliberately excludes the `"initialization"` sub-object
    (`InitializationMetadata`: `created_at`, `analyzer_name`,
    `analysis_confidence`, `profile_schema_version`) -- that is provenance
    about HOW/WHEN this profile was produced, not a project fact a stale
    plan should care about. In particular, `created_at` is a fresh
    timestamp stamped every time `build_project_profile` runs; including
    it would make two profiles with byte-for-byte identical project facts
    (e.g. the same `.orch/project.yaml` loaded twice, or the same profile
    rebuilt by a future `orch reinit` that changed nothing) hash
    differently for no substantive reason. Every field that actually
    describes the project (purpose, languages, commands, `project_rules`,
    etc.) is still included.
    """
    payload = profile.to_dict()
    payload.pop("initialization", None)
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_snapshot_fingerprint(snapshot: ProjectSnapshot, profile: ProjectProfile) -> SnapshotFingerprint:
    """Return a coverage-aware fingerprint of `snapshot`'s content and `profile`.

    Two fingerprints built from the same project content and profile --
    even on different machines, different absolute paths, or different
    clones -- produce the same digests. See module docstring for exactly
    what is and is not covered, and why `coverage_complete` exists.
    """
    project_root = Path(snapshot.project_root)
    tracker = _CoverageTracker()
    tree_payload = _fingerprint_tree(snapshot.tree, project_root, tracker)

    limitations: list[str] = []
    if snapshot.tree_truncated:
        limitations.append(
            "Project tree listing was truncated due to size limits; some files may never have been "
            "enumerated for staleness detection."
        )
    if tracker.unreadable_paths:
        limitations.append(
            f"{len(tracker.unreadable_paths)} file(s) could not be safely read for content "
            "verification."
        )
    if tracker.oversized_paths:
        limitations.append(
            f"{len(tracker.oversized_paths)} file(s) exceeded the local fingerprint size bound "
            f"({MAX_FINGERPRINT_FILE_BYTES} bytes) and were not content-hashed."
        )

    tree_text = json.dumps(
        {"tree": tree_payload, "tree_truncated": snapshot.tree_truncated},
        sort_keys=True,
        separators=(",", ":"),
    )
    tree_digest = hashlib.sha256(tree_text.encode("utf-8")).hexdigest()

    return SnapshotFingerprint(
        tree_digest=tree_digest,
        profile_digest=_compute_profile_digest(profile),
        coverage_complete=not snapshot.tree_truncated and tracker.is_complete,
        limitations=tuple(limitations),
    )


def compare_snapshot_fingerprints(
    baseline: SnapshotFingerprint, current: SnapshotFingerprint
) -> FingerprintComparison:
    """Compare two fingerprints with fail-closed semantics.

    Returns `UNKNOWN` -- never a confident `MATCH` -- whenever either
    fingerprint's coverage is incomplete, even if their digests happen to
    be identical (including comparing an incomplete fingerprint to an
    identical copy of itself): incomplete coverage is not evidence the
    project is unchanged. Only when BOTH fingerprints have complete
    coverage does an equal digest pair count as `MATCH`.
    """
    if not baseline.coverage_complete or not current.coverage_complete:
        return FingerprintComparison.UNKNOWN
    if baseline.tree_digest != current.tree_digest or baseline.profile_digest != current.profile_digest:
        return FingerprintComparison.CHANGED
    return FingerprintComparison.MATCH
