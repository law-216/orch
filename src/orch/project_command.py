"""Conservative, fail-closed validation for the `run_project_command`
executor action -- see this milestone's "SAFE RUN_PROJECT_COMMAND ACTION".

This is NOT a shell-command safety filter (there is no shell involved --
`orch.command_execution.execute_command_spec` already only ever launches
`argv` directly, `shell=False`). This module answers a narrower question:
does this `CommandSpec` describe launching the CURRENT trusted Python
interpreter against a MODULE OR SCRIPT that actually lives inside this
project, from a cwd inside the project? Anything else -- a different
executable, a module that resolves to the standard library or an installed
package instead of the project's own source tree, a script outside the
project, a symlinked script, a cwd escape -- fails validation.

Called from two places, both required (defense in depth, mirroring
`orch.command_execution`'s own "re-validate immediately before every use"
posture):
  1. `orch.plan_permissions.classify_plan_step` -- BEFORE permission
     classification, so an invalid proposal never reaches `AUTOMATIC`.
  2. `orch.executor._execute_command_step` -- immediately before the
     command actually launches (the TOCTOU re-check every mutating/
     command-bearing step already gets for its fingerprint/cwd).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from orch.command_spec import CommandSpec
from orch.permissions import is_path_within_root

# Executables that must NEVER be accepted here, regardless of what
# arguments follow -- these belong to their own governed action categories
# (git, package installation, deployment, cloud/credential tooling, network
# access, shell escapes) and `run_project_command` must never become a
# bypass for any of them. Matched by basename only (case-insensitive,
# extension-stripped) -- see `_basename`.
_DISALLOWED_EXECUTABLE_BASENAMES: frozenset[str] = frozenset(
    {
        "cmd", "powershell", "pwsh", "sh", "bash", "zsh", "dash", "ksh", "fish",
        "git", "pip", "pip3", "pipx", "npm", "npx", "yarn", "pnpm", "poetry", "conda",
        "curl", "wget", "ssh", "scp", "rsync", "ftp",
        "docker", "docker-compose", "kubectl", "helm", "terraform", "vagrant",
        "aws", "az", "gcloud", "heroku",
        "sudo", "su", "runas",
        "systemctl", "service", "launchctl",
        "reg", "regedit", "certutil", "netsh",
    }
)


def _basename(argv0: str) -> str:
    name = Path(argv0).name.lower()
    if name.endswith(".exe"):
        name = name[: -len(".exe")]
    return name


def _same_executable(argv0: str, python_executable: str | None) -> bool:
    """True iff `argv0` refers to the SAME real interpreter as
    `python_executable` -- either the exact path Orch already trusts, or a
    bare name (`python`/`python3`) that resolves on `PATH` to that same
    real file. Never accepts an arbitrary DIFFERENT Python installation
    just because its basename looks right.

    `python_executable=None` (Phase 4B M7: `orch.runtime_env
    .reference_python_executable()` returns this in a FROZEN build with no
    external Python found on `PATH`) always returns `False` -- there is no
    trusted interpreter to compare against, never a guessed one, and this
    is specifically NEVER `Orch.exe` itself (see that function's own
    docstring "TWO DIFFERENT 'WHICH PYTHON' QUESTIONS").
    """
    if python_executable is None:
        return False
    if argv0 == python_executable:
        return True
    if _basename(argv0) not in {"python", "python3"}:
        return False
    import shutil

    resolved = shutil.which(argv0)
    if resolved is None:
        return False
    try:
        return os.path.realpath(resolved) == os.path.realpath(python_executable)
    except OSError:
        return False


def is_trusted_python_executable(argv0: str, python_executable: str | None) -> bool:
    """Public wrapper around `_same_executable` -- the SAME trusted-
    interpreter identity rule `run_project_command`/`run_tests` validation
    already uses, exposed for `orch.verification_requirement`'s required-
    command matching so that module never re-implements or drifts from
    this identity check.
    """
    return _same_executable(argv0, python_executable)


def _module_resolves_in_project(module: str, project_root: Path) -> bool:
    """Fail-closed structural check: does `module` (a dotted path, e.g.
    `"taskflow"` or `"taskflow.cli"`) resolve to a real, non-symlinked
    `.py` file or package under `project_root` (optionally under a `src/`
    layout)? Never resolves against the standard library or installed
    site-packages -- only within the project's own source tree.
    """
    parts = module.split(".")
    if not parts or any(not p.isidentifier() for p in parts):
        return False
    rel = Path(*parts)
    for base in (project_root, project_root / "src"):
        for candidate in (base / rel / "__init__.py", base / (str(rel) + ".py")):
            # Check the LEAF component for symlink-ness BEFORE resolving --
            # see `validate_project_command_spec`'s identical ordering note.
            if candidate.is_symlink():
                continue
            if not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if is_path_within_root(project_root, resolved):
                return True
    return False


@dataclass(frozen=True)
class ProjectCommandValidation:
    """The result of validating one `CommandSpec` for `run_project_command`.

    `dangerous`, when `ok` is `False`, distinguishes a step Orch should
    outright DENY (a disallowed executable, a path escape) from one that
    merely needs a human to look at it (HUMAN_APPROVAL_REQUIRED) -- see
    `orch.plan_permissions`'s use of this field. Meaningless when `ok` is
    `True`.
    """

    ok: bool
    reason: str = ""
    dangerous: bool = False


def validate_project_command_spec(
    spec: CommandSpec, project_root: Path | str, python_executable: str | None
) -> ProjectCommandValidation:
    """See module docstring. Never raises -- always returns a result."""
    project_root = Path(project_root).resolve()
    argv = spec.argv
    if not argv:
        return ProjectCommandValidation(False, "Command has no arguments.", dangerous=True)

    try:
        resolved_cwd = (project_root / spec.cwd).resolve() if spec.cwd != "." else project_root
    except OSError:
        return ProjectCommandValidation(False, "Command working directory could not be resolved.", dangerous=True)
    if not is_path_within_root(project_root, resolved_cwd):
        return ProjectCommandValidation(False, "Command working directory escapes the project root.", dangerous=True)

    executable = argv[0]
    if _basename(executable) in _DISALLOWED_EXECUTABLE_BASENAMES:
        return ProjectCommandValidation(
            False, f"Executable '{executable}' is not an approved project-verification executable.", dangerous=True
        )
    if not _same_executable(executable, python_executable):
        return ProjectCommandValidation(
            False, f"Executable '{executable}' is not the trusted Python interpreter Orch is using.", dangerous=False
        )

    rest = argv[1:]
    if not rest:
        return ProjectCommandValidation(False, "Missing a module ('-m NAME') or script path argument.", dangerous=False)

    if rest[0] == "-m":
        if len(rest) < 2 or not rest[1] or rest[1].startswith("-"):
            return ProjectCommandValidation(False, "'-m' requires a non-empty module name.", dangerous=False)
        module = rest[1]
        if not _module_resolves_in_project(module, project_root):
            return ProjectCommandValidation(
                False, f"Module '{module}' does not resolve to a real file inside the project's own source tree.",
                dangerous=False,
            )
        return ProjectCommandValidation(True)

    script = rest[0]
    if script.startswith("-"):
        return ProjectCommandValidation(
            False, f"Unrecognized option '{script}' -- only '-m MODULE' or a project-relative script path is accepted.",
            dangerous=False,
        )
    script_path = Path(script)
    if script_path.is_absolute() or ".." in script_path.parts:
        return ProjectCommandValidation(False, "Script path must be project-relative with no '..' traversal.", dangerous=True)
    if script_path.suffix != ".py":
        return ProjectCommandValidation(False, "Script path must end in '.py'.", dangerous=False)
    # Unresolved candidate first -- `Path.is_symlink()` here checks the
    # LEAF component itself without following it; resolving first (as
    # `is_path_within_root` does internally) would silently dereference
    # exactly the symlink this check exists to catch. Mirrors
    # `orch.file_application._validate_target`'s identical two-step order.
    candidate = project_root / script_path
    if not is_path_within_root(project_root, candidate):
        return ProjectCommandValidation(False, "Script path escapes the project root.", dangerous=True)
    if candidate.is_symlink():
        return ProjectCommandValidation(False, "Script path must not be a symlink.", dangerous=True)
    if not candidate.is_file():
        return ProjectCommandValidation(False, f"Script '{script}' does not exist in the project.", dangerous=False)
    return ProjectCommandValidation(True)


# Installed Python test-runner modules `run_tests` may launch -- deliberately
# a small, generic (never project-specific) allowlist, NOT resolved against
# the project's own source tree (unlike `_module_resolves_in_project`,
# which `run_project_command` uses): `pytest`/`unittest` are legitimately
# installed dependencies, not project source.
_TEST_RUNNER_MODULE_ALLOWLIST: frozenset[str] = frozenset({"pytest", "unittest"})


def validate_test_command_spec(
    spec: CommandSpec, project_root: Path | str, python_executable: str | None
) -> ProjectCommandValidation:
    """Fail-closed validation for the `run_tests` executor action.

    Narrower in purpose than `validate_project_command_spec` but SAME
    trusted-interpreter identity and project-relative-`cwd` requirements
    (see module docstring): `run_tests` exists specifically to launch the
    CURRENT trusted Python interpreter's `pytest`/`unittest` module --
    installed test runners, never a project-source module -- so, unlike
    `run_project_command`, this never requires the module to resolve
    inside the project's own source tree, and never accepts a bare
    standalone test-runner executable (e.g. a literal `"pytest"` found on
    `PATH`) as `argv[0]` -- see this milestone's "RUN_TESTS COMMAND
    FIDELITY": Orch must never depend on a standalone `pytest`
    installation existing on `PATH` outside the trusted interpreter's own
    environment.
    """
    project_root = Path(project_root).resolve()
    argv = spec.argv
    if not argv:
        return ProjectCommandValidation(False, "Command has no arguments.", dangerous=True)

    try:
        resolved_cwd = (project_root / spec.cwd).resolve() if spec.cwd != "." else project_root
    except OSError:
        return ProjectCommandValidation(False, "Command working directory could not be resolved.", dangerous=True)
    if not is_path_within_root(project_root, resolved_cwd):
        return ProjectCommandValidation(False, "Command working directory escapes the project root.", dangerous=True)

    executable = argv[0]
    if _basename(executable) in _DISALLOWED_EXECUTABLE_BASENAMES:
        return ProjectCommandValidation(
            False, f"Executable '{executable}' is not an approved test-runner executable.", dangerous=True
        )
    if not _same_executable(executable, python_executable):
        return ProjectCommandValidation(
            False,
            f"Executable '{executable}' is not the trusted Python interpreter Orch is using -- run_tests must "
            "never depend on a standalone test-runner executable found on PATH.",
            dangerous=False,
        )

    rest = argv[1:]
    if len(rest) < 2 or rest[0] != "-m" or rest[1] not in _TEST_RUNNER_MODULE_ALLOWLIST:
        allowed = ", ".join(sorted(_TEST_RUNNER_MODULE_ALLOWLIST))
        return ProjectCommandValidation(
            False, f"run_tests requires '-m MODULE' where MODULE is one of: {allowed}.", dangerous=False,
        )
    return ProjectCommandValidation(True)
