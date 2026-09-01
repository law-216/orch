"""Dedicated, shell-free executor for a validated `orch.command_spec.CommandSpec`.

This is the ONLY place any Orch code ever launches a subprocess on behalf
of a plan step (see `orch.executor`, the only caller). It consumes
EXCLUSIVELY an already-validated `CommandSpec.argv`/`cwd` -- never a v1
`PlanStep.proposed_command`, never raw provider text, never a shell
string. There is no code path here (or anywhere in this module) that
constructs a shell command line: `subprocess.Popen` is always called with
`shell=False` and `argv` as a plain list, so nothing in any argument is
ever interpreted by a shell (no `|`, `&&`, `$(...)`, `*`, environment
expansion, or quoting semantics of any kind).

SIDE-EFFECT LIMITATION (read before assuming more safety than exists):
`shell=False` and a revalidated, project-relative `cwd` are NOT an OS
filesystem sandbox. A test/build/lint process launched this way executes
arbitrary code with the current user's own OS permissions and can read or
write anywhere that user can, exactly as if launched by hand from a
terminal in that directory. This module (and Orch's first `orch start`
milestone as a whole) is intended for projects a human has deliberately
chosen to run on their own machine -- it does not claim to contain,
isolate, or sandbox what the launched process itself does. A real sandbox
(container/VM/OS-level restriction) is explicitly out of scope for this
milestone and is not invented here.

ENVIRONMENT SANITIZATION: `.env` files are never read or loaded by this
module. The child process inherits a copy of the CALLING process's
environment (never the real `os.environ` object itself -- see
`sanitize_subprocess_environment`) with a conservative, name-pattern-based
denylist of obvious provider/API-credential-shaped variable names
stripped (see `_looks_like_secret_env_var_name`). This is a heuristic, not
an exhaustive audit: it will not catch a secret stored under an
unrelated-looking name. Ordinary variables a normal build/test toolchain
needs -- `PATH`, `HOME`/`USERPROFILE`, language/runtime variables, `TEMP`,
etc. -- are never stripped.

TIMEOUT AND OUTPUT BOUNDS: every invocation has a finite timeout
(`DEFAULT_COMMAND_TIMEOUT_SECONDS` unless the caller overrides it) --
there is no unbounded process. Captured stdout/stderr are bounded to
`MAX_CAPTURED_OUTPUT_CHARS` each; anything beyond that is dropped (not
buffered in memory) and `CommandResult.stdout_truncated`/`stderr_truncated`
records that truncation happened, so a bounded capture is never mistaken
for a command's complete output.

INTERRUPTION: a `KeyboardInterrupt` raised while a child process is
active (Ctrl-C during `Popen.communicate()`) is caught here specifically
so the child can be killed before the interrupt propagates -- otherwise a
raw Ctrl-C would leave an orphaned process running after Orch itself has
already unwound. This module re-raises `KeyboardInterrupt` after killing
the child so `orch.executor`'s run-level cancellation handling (rollback,
persisting a CANCELLED run) still runs.

NO RETRY: a failed or timed-out command is never automatically retried
here -- see `orch.executor`'s "NO AUTONOMOUS REPAIR LOOP YET" scope note.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from orch.command_spec import CommandSpec
from orch.errors import InvalidCommandSpecError
from orch.permissions import is_path_within_root
from orch.run_model import CommandResult

# A future GUI needs to show test/build output, but nothing here may buffer
# an unbounded amount of it -- a runaway process must never be able to
# balloon a RunRecord (or this process's own memory) without limit.
MAX_CAPTURED_OUTPUT_CHARS = 200_000

# Centralized default so every command-bearing step (run_tests/run_build/
# run_linter) shares one documented limit rather than each call site
# picking its own number. Generous enough for an ordinary project's test
# suite; callers may override per invocation.
DEFAULT_COMMAND_TIMEOUT_SECONDS = 600.0

# Name FRAGMENTS (matched case-insensitively as a substring of the
# environment variable's name) that conservatively suggest a credential/
# secret. Deliberately broad-but-simple rather than an exhaustive registry
# of every possible provider's variable naming convention -- see module
# docstring "ENVIRONMENT SANITIZATION" for why this is a heuristic, not a
# guarantee. Never matches generic infrastructure variables like PATH,
# HOME, TEMP, LANG, etc.
_SECRET_NAME_FRAGMENTS: tuple[str, ...] = (
    "API_KEY",
    "APIKEY",
    "SECRET",
    "ACCESS_TOKEN",
    "AUTH_TOKEN",
    "_TOKEN",
    "PASSWORD",
    "PRIVATE_KEY",
    "CREDENTIAL",
)

# Explicit, known provider/cloud-credential variable names -- kept as an
# additional exact-match belt alongside the fragment-based heuristic above
# (mirrors `orch.providers.claude`/`orch.providers.codex`'s own
# subscription-safety denylists).
_SECRET_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "NPM_TOKEN",
    }
)


def _looks_like_secret_env_var_name(name: str) -> bool:
    upper = name.upper()
    if upper in _SECRET_EXACT_NAMES:
        return True
    return any(fragment in upper for fragment in _SECRET_NAME_FRAGMENTS)


def sanitize_subprocess_environment(base_env: Mapping[str, str]) -> dict[str, str]:
    """Return a new environment dict safe to pass to a launched command.

    Never mutates `base_env` (or the real `os.environ`, if that is what a
    caller passed). Strips only variables that look like a
    credential/secret by name (see module docstring) -- ordinary
    toolchain variables (`PATH`, `HOME`/`USERPROFILE`, language/runtime
    variables, etc.) always pass through unchanged, so ordinary Python/
    Node/etc. execution is never broken by this. `.env` files are never
    read here or anywhere in this module.
    """
    return {key: value for key, value in base_env.items() if not _looks_like_secret_env_var_name(key)}


def _resolve_and_validate_cwd(command_spec: CommandSpec, project_root: Path) -> Path:
    """Revalidate `command_spec.cwd` against the REAL filesystem, right now.

    `orch.command_spec.CommandSpec.from_dict` already rejected an absolute
    or `..`-escaping `cwd` string at parse time, and
    `orch.execution_preflight` already confirmed it resolved inside the
    project root at preflight time -- but this call may happen a
    meaningful amount of time (and several other steps) after that
    preflight, so this module re-resolves and re-checks immediately before
    ever launching a process, exactly like `orch.change_set_validator`'s
    identical parent-symlink/junction defense. Raises
    `InvalidCommandSpecError` (never a bare assertion) if the cwd no
    longer resolves safely.
    """
    candidate = project_root / command_spec.cwd
    if not is_path_within_root(project_root, candidate):
        raise InvalidCommandSpecError(
            f"CommandSpec cwd '{command_spec.cwd}' no longer resolves inside the project root "
            f"'{project_root}'; refusing to launch."
        )
    if not candidate.is_dir():
        raise InvalidCommandSpecError(
            f"CommandSpec cwd '{command_spec.cwd}' (resolved: '{candidate}') is not a directory."
        )
    return candidate


def _truncate(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_CAPTURED_OUTPUT_CHARS:
        return text, False
    return text[:MAX_CAPTURED_OUTPUT_CHARS], True


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def execute_command_spec(
    command_spec: CommandSpec,
    project_root: Path | str,
    *,
    timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
) -> CommandResult:
    """Execute `command_spec.argv` with `shell=False`, never a shell string.

    `env`, when given, is sanitized (see `sanitize_subprocess_environment`)
    and used instead of `os.environ`; this is how tests and a future
    caller inject a controlled environment. `popen`, when given, replaces
    `subprocess.Popen` -- this is how deterministic tests simulate a slow
    or misbehaving process without a real one, while the executor's own
    integration tests still exercise a REAL local subprocess by leaving
    this at its default.

    Raises `InvalidCommandSpecError` if `command_spec.cwd` does not
    presently resolve to a real, safe, in-project directory (see
    `_resolve_and_validate_cwd`) -- this is checked immediately before
    launch, not merely trusted from an earlier preflight.

    Re-raises `KeyboardInterrupt` after killing an active child process
    (see module docstring "INTERRUPTION") so a caller's run-level
    cancellation handling still executes.
    """
    root = Path(project_root).resolve()
    resolved_cwd = _resolve_and_validate_cwd(command_spec, root)
    child_env = sanitize_subprocess_environment(env if env is not None else os.environ)

    started_at = _utc_now_iso()
    process = popen(
        list(command_spec.argv),
        cwd=str(resolved_cwd),
        shell=False,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    timed_out = False
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            stdout, stderr = process.communicate()
    except KeyboardInterrupt:
        process.kill()
        process.communicate()
        raise

    completed_at = _utc_now_iso()
    stdout_bounded, stdout_truncated = _truncate(stdout or "")
    stderr_bounded, stderr_truncated = _truncate(stderr or "")

    return CommandResult(
        argv=tuple(command_spec.argv),
        cwd=command_spec.cwd,
        return_code=None if timed_out else process.returncode,
        started_at=started_at,
        completed_at=completed_at,
        stdout=stdout_bounded,
        stderr=stderr_bounded,
        timed_out=timed_out,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
    )
