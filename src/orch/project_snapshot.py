"""Read-only project inspection and snapshot construction for Orch.

This module builds a compact, provider-agnostic "project snapshot" from an
arbitrary existing project on disk: a bounded file tree, selected file
contents (docs, AI instruction files, build/config files), detected Git
metadata, and a record of what was excluded and why.

This module never modifies the target project. It only reads: directory
listings, file metadata, file contents (subject to strict size/secret/binary
filtering), and read-only Git plumbing commands. See `build_project_snapshot`
for the public entry point.

Known limitations (documented rather than solved here):
  - There is no OS-level sandbox. Path-boundary checks are best-effort,
    implemented by resolving paths and refusing to follow symlinks or
    Windows junctions rather than by kernel-enforced isolation.
  - Secret/binary detection is filename- and content-heuristic based. It is
    intentionally conservative (prefers over-excluding) but cannot
    guarantee detection of every secret or binary format.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import os
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from orch.permissions import is_path_within_root

# ---------------------------------------------------------------------------
# Detection tables
# ---------------------------------------------------------------------------

AI_INSTRUCTION_FILENAMES = frozenset(
    {"claude.md", "agents.md", ".cursorrules", ".windsurfrules", "gemini.md"}
)

BUILD_CONFIG_FILENAMES = frozenset(
    {
        # Python
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
        "setup.py",
        "setup.cfg",
        "pipfile",
        "poetry.lock",
        # JavaScript / TypeScript
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "tsconfig.json",
        # General
        "makefile",
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
        ".editorconfig",
    }
)

SOURCE_DIR_NAMES = frozenset({"src", "app", "lib", "backend", "frontend"})
MONOREPO_SOURCE_CONTAINER_NAMES = frozenset({"apps", "packages"})
TEST_DIR_NAMES = frozenset({"tests", "test", "spec", "specs"})

EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        # Orch's own project metadata/runtime-state directory (see
        # `orch.project_finalize`) -- never part of "the project" any more
        # than `.git` is. Without this exclusion, a fresh snapshot built
        # by `orch plan` against an already-initialized project would
        # include `.orch/project.yaml`/`context.md`/`rules.md` and, worse,
        # `.orch/state/` (which `orch plan` itself writes to -- see
        # `orch.state.save_plan`) in both the AI prompt's project tree and
        # any snapshot-derived fingerprint, causing Orch to spuriously
        # invalidate its own just-saved plan or leak its own bookkeeping
        # paths into a provider prompt. Orch-managed project configuration
        # (`project.yaml`/`context.md`/`rules.md`) is represented instead
        # through the already-loaded, human-reviewed `ProjectProfile` --
        # see `orch.snapshot_fingerprint`'s profile digest and
        # `orch.providers.prompt.build_planning_prompt`'s PROJECT METADATA
        # / PROJECT RULES blocks -- never through ordinary untrusted
        # project-tree scanning.
        ".orch",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "htmlcov",
        "coverage",
        ".tox",
        ".eggs",
        ".idea",
        ".vscode",
        ".next",
        ".nuxt",
    }
)
EXCLUDED_DIR_GLOB_PATTERNS = ("*.egg-info",)

JUNK_FILE_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini", ".coverage"})
JUNK_FILE_GLOB_PATTERNS = (".coverage.*",)

# Filenames/patterns that are never read, on the assumption they may hold
# secrets or authentication material. Conservative by design: a false
# positive here just means "excluded and reported", not "silently missing".
SECRET_EXACT_NAMES = frozenset(
    {".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".npmrc", ".netrc", ".pgpass"}
)
SECRET_GLOB_PATTERNS = (
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "secret.*",
    "secrets.*",
    "*credentials*",
    "*.ppk",
)

BINARY_EXTENSIONS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tiff", ".tif", ".heic", ".svg",
        ".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv",
        ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac",
        ".exe", ".dll", ".so", ".dylib", ".bin", ".msi", ".app",
        ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".jar", ".war", ".whl",
        ".db", ".sqlite", ".sqlite3", ".mdb",
        ".pyc", ".pyo", ".class", ".o", ".obj", ".a", ".lib",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".pdf", ".docx", ".xlsx", ".pptx",
    }
)


def is_secret_like(filename: str) -> bool:
    """Return True if `filename` looks like it may hold secrets/credentials."""
    lower = filename.lower()
    if lower in SECRET_EXACT_NAMES:
        return True
    return any(fnmatch.fnmatch(lower, pattern) for pattern in SECRET_GLOB_PATTERNS)


def is_excluded_dir(dirname: str) -> bool:
    """Return True if a directory with this name should never be descended into."""
    lower = dirname.lower()
    if lower in EXCLUDED_DIR_NAMES:
        return True
    return any(fnmatch.fnmatch(lower, pattern) for pattern in EXCLUDED_DIR_GLOB_PATTERNS)


def is_junk_file(filename: str) -> bool:
    """Return True for OS/tooling metadata files that are never useful content."""
    lower = filename.lower()
    if lower in JUNK_FILE_NAMES:
        return True
    return any(fnmatch.fnmatch(lower, pattern) for pattern in JUNK_FILE_GLOB_PATTERNS)


def is_binary_extension(filename: str) -> bool:
    """Return True if the file extension is a known binary/media/archive format."""
    return Path(filename).suffix.lower() in BINARY_EXTENSIONS


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


class FileCategory(str, Enum):
    DOCUMENTATION = "documentation"
    AI_INSTRUCTIONS = "ai_instructions"
    BUILD_CONFIG = "build_config"
    SOURCE = "source"
    TEST = "test"


@dataclass(frozen=True)
class SnapshotLimits:
    """Configurable size/count limits applied while building a snapshot."""

    max_file_size_bytes: int = 200_000
    max_total_content_bytes: int = 2_000_000
    max_content_files: int = 200
    max_tree_entries: int = 2000
    max_tree_depth: int = 12
    max_dir_listing_per_dir: int = 300


DEFAULT_LIMITS = SnapshotLimits()


@dataclass(frozen=True)
class TreeNode:
    name: str
    path: str
    is_dir: bool
    size_bytes: int | None = None
    children: tuple["TreeNode", ...] = ()


@dataclass(frozen=True)
class CapturedFile:
    path: str
    size_bytes: int
    content: str
    category: FileCategory


@dataclass(frozen=True)
class SkippedFile:
    path: str
    size_bytes: int
    reason: str


@dataclass(frozen=True)
class ExclusionRecord:
    path: str
    reason: str


@dataclass(frozen=True)
class GitInfo:
    is_git_repo: bool
    branch: str | None = None
    is_dirty: bool | None = None
    remotes: tuple[str, ...] = ()
    last_commit_hash: str | None = None
    last_commit_author: str | None = None
    last_commit_date: str | None = None
    last_commit_summary: str | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectSnapshot:
    project_root: str
    project_name: str
    tree: TreeNode
    tree_truncated: bool
    git_info: GitInfo
    documentation_files: tuple[str, ...]
    ai_instruction_files: tuple[str, ...]
    build_config_files: tuple[str, ...]
    source_directories: tuple[str, ...]
    test_directories: tuple[str, ...]
    captured_files: tuple[CapturedFile, ...]
    skipped_files: tuple[SkippedFile, ...]
    excluded: tuple[ExclusionRecord, ...]
    warnings: tuple[str, ...]
    limits: SnapshotLimits
    total_captured_bytes: int
    content_truncated: bool

    def to_dict(self) -> dict[str, object]:
        """Convert to a plain, JSON-friendly structure of dicts/lists/strings."""
        return _to_plain(self)


def _to_plain(obj: object) -> object:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _to_plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    return obj


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


class _ScanState:
    def __init__(self, limits: SnapshotLimits, root: Path) -> None:
        self.limits = limits
        self.root = root
        self.entries_count = 0
        self.tree_truncated = False
        self.dirs: list[str] = []
        self.files: list[tuple[str, Path, int]] = []
        self.excluded: list[ExclusionRecord] = []
        self.warnings: list[str] = []


def _is_link_like(entry: "os.DirEntry[str]") -> bool:
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(entry.path):
                return True
        except OSError:
            return True
    return False


def _scan_dir(abs_dir: Path, rel_dir: str, depth: int, state: _ScanState) -> TreeNode:
    node_name = state.root.name if rel_dir == "." else abs_dir.name

    try:
        with os.scandir(abs_dir) as it:
            raw_entries = sorted(it, key=lambda e: e.name.lower())
    except OSError as exc:
        state.warnings.append(f"Could not list directory '{rel_dir}': {exc}")
        return TreeNode(name=node_name, path=rel_dir, is_dir=True, children=())

    if len(raw_entries) > state.limits.max_dir_listing_per_dir:
        state.tree_truncated = True
        state.warnings.append(
            f"Directory '{rel_dir}' has {len(raw_entries)} entries; only the first "
            f"{state.limits.max_dir_listing_per_dir} (alphabetically) were listed."
        )
        raw_entries = raw_entries[: state.limits.max_dir_listing_per_dir]

    children: list[TreeNode] = []
    for entry in raw_entries:
        if state.entries_count >= state.limits.max_tree_entries:
            state.tree_truncated = True
            break

        entry_rel = entry.name if rel_dir == "." else f"{rel_dir}/{entry.name}"
        entry_path = Path(entry.path)

        if _is_link_like(entry):
            state.excluded.append(
                ExclusionRecord(entry_rel, "symlink or junction not followed (safety boundary)")
            )
            continue

        if not is_path_within_root(state.root, entry_path):
            state.excluded.append(ExclusionRecord(entry_rel, "resolves outside project root"))
            continue

        try:
            entry_is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            state.warnings.append(f"Could not inspect '{entry_rel}': {exc}")
            continue

        if entry_is_dir:
            if is_excluded_dir(entry.name):
                state.excluded.append(
                    ExclusionRecord(entry_rel, "excluded directory (generated/dependency/vcs metadata)")
                )
                continue

            state.entries_count += 1
            state.dirs.append(entry_rel)

            if depth + 1 >= state.limits.max_tree_depth:
                state.tree_truncated = True
                state.warnings.append(
                    f"Max tree depth ({state.limits.max_tree_depth}) reached at '{entry_rel}'; "
                    "not descending further."
                )
                children.append(TreeNode(entry.name, entry_rel, True, children=()))
                continue

            children.append(_scan_dir(entry_path, entry_rel, depth + 1, state))
        else:
            if is_secret_like(entry.name):
                state.excluded.append(
                    ExclusionRecord(entry_rel, "excluded potential secret (filename pattern)")
                )
                continue
            if is_junk_file(entry.name):
                state.excluded.append(
                    ExclusionRecord(entry_rel, "excluded (OS/tooling metadata file)")
                )
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError as exc:
                state.warnings.append(f"Could not stat file '{entry_rel}': {exc}")
                continue

            state.entries_count += 1
            state.files.append((entry_rel, entry_path, size))
            children.append(TreeNode(entry.name, entry_rel, False, size_bytes=size))

    return TreeNode(name=node_name, path=rel_dir, is_dir=True, children=tuple(children))


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

_FileTuple = tuple[str, Path, int]


def _is_docs_index(parts: list[str]) -> bool:
    if len(parts) != 2:
        return False
    parent, fname = parts
    if parent.lower() not in {"docs", "doc"}:
        return False
    stem = Path(fname).stem.lower()
    suffix = Path(fname).suffix.lower()
    return stem == "index" and suffix in {".md", ".rst", ".txt"}


def _is_ci_config_path(relpath: str) -> bool:
    lower = relpath.lower()
    if lower.startswith(".github/workflows/") and lower.endswith((".yml", ".yaml")):
        return True
    if lower in {".gitlab-ci.yml", ".travis.yml", "azure-pipelines.yml", ".circleci/config.yml"}:
        return True
    return False


def _classify_files(
    files: list[_FileTuple],
) -> tuple[list[_FileTuple], list[_FileTuple], list[_FileTuple]]:
    """Split discovered files into (documentation, ai_instructions, build_config)."""
    doc: list[_FileTuple] = []
    ai: list[_FileTuple] = []
    build: list[_FileTuple] = []

    for item in files:
        relpath = item[0]
        parts = relpath.split("/")
        basename_lower = parts[-1].lower()
        depth = len(parts)

        if depth == 1 and basename_lower.startswith("readme"):
            doc.append(item)
        elif _is_docs_index(parts):
            doc.append(item)
        elif depth == 1 and basename_lower in AI_INSTRUCTION_FILENAMES:
            ai.append(item)
        elif depth == 1 and basename_lower in BUILD_CONFIG_FILENAMES:
            build.append(item)
        elif _is_ci_config_path(relpath):
            build.append(item)

    return doc, ai, build


def _classify_dirs(dirs: list[str]) -> tuple[list[str], list[str]]:
    """Split discovered directories into (source_directories, test_directories).

    Only considers conventionally-named directories up to two path segments
    deep (e.g. "src", "backend/src") to keep detection generic without
    trying to understand every framework's layout.
    """
    source: list[str] = []
    test: list[str] = []
    for d in dirs:
        parts = d.split("/")
        if len(parts) > 2:
            continue
        basename_lower = parts[-1].lower()
        if basename_lower in SOURCE_DIR_NAMES:
            source.append(d)
        elif basename_lower in TEST_DIR_NAMES:
            test.append(d)
        elif len(parts) == 2 and parts[0].lower() in MONOREPO_SOURCE_CONTAINER_NAMES:
            source.append(d)
    return source, test


def _is_under_dir(relpath: str, dir_rel: str) -> bool:
    return relpath == dir_rel or relpath.startswith(f"{dir_rel}/")


def _select_dir_files(
    dir_paths: list[str],
    files: list[_FileTuple],
) -> list[_FileTuple]:
    """Select every discovered file that lives under any of `dir_paths`.

    Selection is generic and extension-agnostic: it relies on directory
    identification (already language/framework agnostic) rather than a
    per-language filename whitelist. Binary/secret/junk filtering already
    happened during the scan; further filtering (binary-by-content,
    size, budget) happens uniformly in `_capture_content`. Results are
    ordered shallowest-first, then alphabetically, so files closer to a
    source/test directory's root -- typically the most representative,
    e.g. likely entry points -- are preferred when a large project's
    candidates exceed the capture budget.
    """
    if not dir_paths:
        return []
    selected = [
        item for item in files if any(_is_under_dir(item[0], d) for d in dir_paths)
    ]
    selected.sort(key=lambda item: (item[0].count("/"), item[0]))
    return selected


# ---------------------------------------------------------------------------
# Content capture
# ---------------------------------------------------------------------------


def _capture_content(
    candidates: list[tuple[str, Path, int, FileCategory]],
    limits: SnapshotLimits,
) -> tuple[list[CapturedFile], list[SkippedFile], int, bool]:
    captured: list[CapturedFile] = []
    skipped: list[SkippedFile] = []
    total = 0
    truncated = False

    for relpath, abspath, size, category in candidates:
        if len(captured) >= limits.max_content_files:
            truncated = True
            skipped.append(SkippedFile(relpath, size, "max number of captured files reached"))
            continue

        if is_binary_extension(relpath):
            skipped.append(SkippedFile(relpath, size, "binary/media/archive format (by extension)"))
            continue

        if size > limits.max_file_size_bytes:
            skipped.append(
                SkippedFile(
                    relpath, size, f"exceeds max individual file size ({limits.max_file_size_bytes} bytes)"
                )
            )
            continue

        if total + size > limits.max_total_content_bytes:
            truncated = True
            skipped.append(SkippedFile(relpath, size, "total captured content budget exhausted"))
            continue

        try:
            raw = abspath.read_bytes()
        except OSError as exc:
            skipped.append(SkippedFile(relpath, size, f"unreadable: {exc}"))
            continue

        if b"\x00" in raw:
            skipped.append(SkippedFile(relpath, size, "binary content detected"))
            continue

        text = raw.decode("utf-8", errors="replace")
        captured.append(CapturedFile(relpath, size, text, category))
        total += size

    return captured, skipped, total, truncated


def _build_candidates(
    doc_files: list[_FileTuple],
    ai_files: list[_FileTuple],
    build_files: list[_FileTuple],
    source_files: list[_FileTuple],
    test_files: list[_FileTuple],
) -> list[tuple[str, Path, int, FileCategory]]:
    """Assemble content-capture candidates in priority order.

    Order matters: `_capture_content` walks candidates in this order and
    stops admitting new files once a budget (count or total bytes) is
    exhausted, so higher-signal categories are listed first. Within
    source/test files, `_select_dir_files` has already ordered
    shallowest-first so representative/entry-point-like files are
    preferred over deeply-nested ones when a large project doesn't fit.
    """
    candidates: list[tuple[str, Path, int, FileCategory]] = []
    for relpath, abspath, size in doc_files:
        candidates.append((relpath, abspath, size, FileCategory.DOCUMENTATION))
    for relpath, abspath, size in ai_files:
        candidates.append((relpath, abspath, size, FileCategory.AI_INSTRUCTIONS))
    for relpath, abspath, size in build_files:
        candidates.append((relpath, abspath, size, FileCategory.BUILD_CONFIG))
    for relpath, abspath, size in source_files:
        candidates.append((relpath, abspath, size, FileCategory.SOURCE))
    for relpath, abspath, size in test_files:
        candidates.append((relpath, abspath, size, FileCategory.TEST))
    return candidates


# ---------------------------------------------------------------------------
# Git metadata (read-only)
# ---------------------------------------------------------------------------


def _run_git(args: list[str], cwd: Path, warnings: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        warnings.append(f"git command failed ({' '.join(args)}): {exc}")
        return None


def _collect_git_info(root: Path) -> GitInfo:
    if not (root / ".git").exists():
        return GitInfo(is_git_repo=False)

    warnings: list[str] = []

    check = _run_git(["rev-parse", "--is-inside-work-tree"], root, warnings)
    if check is None:
        return GitInfo(is_git_repo=False, warnings=tuple(warnings))
    if check.returncode != 0 or check.stdout.strip() != "true":
        return GitInfo(is_git_repo=False)

    branch: str | None = None
    branch_res = _run_git(["branch", "--show-current"], root, warnings)
    if branch_res is not None and branch_res.returncode == 0:
        branch = branch_res.stdout.strip() or None

    is_dirty: bool | None = None
    status_res = _run_git(["status", "--porcelain"], root, warnings)
    if status_res is not None and status_res.returncode == 0:
        is_dirty = bool(status_res.stdout.strip())

    remotes: tuple[str, ...] = ()
    remote_res = _run_git(["remote"], root, warnings)
    if remote_res is not None and remote_res.returncode == 0:
        remotes = tuple(sorted(line.strip() for line in remote_res.stdout.splitlines() if line.strip()))

    last_commit_hash = last_commit_author = last_commit_date = last_commit_summary = None
    log_res = _run_git(
        ["log", "-1", "--date=iso-strict", "--format=%H%x1f%an%x1f%ad%x1f%s"], root, warnings
    )
    if log_res is not None and log_res.returncode == 0 and log_res.stdout.strip():
        parts = log_res.stdout.strip("\n").split("\x1f")
        if len(parts) == 4:
            last_commit_hash, last_commit_author, last_commit_date, last_commit_summary = parts
    elif log_res is not None and log_res.returncode == 0:
        warnings.append("Git repository has no commits yet.")

    return GitInfo(
        is_git_repo=True,
        branch=branch,
        is_dirty=is_dirty,
        remotes=remotes,
        last_commit_hash=last_commit_hash,
        last_commit_author=last_commit_author,
        last_commit_date=last_commit_date,
        last_commit_summary=last_commit_summary,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_project_snapshot(
    project_root: Path | str,
    *,
    limits: SnapshotLimits | None = None,
) -> ProjectSnapshot:
    """Build a read-only snapshot of an existing project on disk.

    This never modifies `project_root` in any way: it only lists
    directories, stats files, reads a bounded set of text files, and runs
    read-only Git plumbing commands (if the project is a Git repository).
    """
    root = Path(project_root).resolve()
    if not root.exists():
        raise FileNotFoundError(f"Project root does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Project root is not a directory: {root}")

    limits = limits or DEFAULT_LIMITS
    state = _ScanState(limits, root)
    tree = _scan_dir(root, ".", 0, state)

    doc_files, ai_files, build_files = _classify_files(state.files)
    source_dirs, test_dirs = _classify_dirs(state.dirs)

    test_files = _select_dir_files(test_dirs, state.files)
    test_file_paths = {relpath for relpath, _, _ in test_files}
    source_files = [
        item for item in _select_dir_files(source_dirs, state.files) if item[0] not in test_file_paths
    ]

    candidates = _build_candidates(doc_files, ai_files, build_files, source_files, test_files)
    captured_files, skipped_files, total_bytes, content_truncated = _capture_content(candidates, limits)

    git_info = _collect_git_info(root)

    warnings = list(state.warnings)
    if state.tree_truncated:
        warnings.append("Project tree listing was truncated due to size limits.")
    if content_truncated:
        warnings.append("Captured file content was truncated due to size/count limits.")

    return ProjectSnapshot(
        project_root=str(root),
        project_name=root.name,
        tree=tree,
        tree_truncated=state.tree_truncated,
        git_info=git_info,
        documentation_files=tuple(p for p, _, _ in doc_files),
        ai_instruction_files=tuple(p for p, _, _ in ai_files),
        build_config_files=tuple(p for p, _, _ in build_files),
        source_directories=tuple(source_dirs),
        test_directories=tuple(test_dirs),
        captured_files=tuple(captured_files),
        skipped_files=tuple(skipped_files),
        excluded=tuple(state.excluded),
        warnings=tuple(warnings),
        limits=limits,
        total_captured_bytes=total_bytes,
        content_truncated=content_truncated,
    )
