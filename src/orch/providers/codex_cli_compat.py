"""Narrow Codex CLI `exec` capability preflight.

Codex CLI's `exec` subcommand's flag surface has already changed once
under Orch: codex-cli 0.151.0 -> 0.152.1 silently dropped `-a/
--ask-for-approval` from `codex exec --help` (it remains a top-level
`codex`/interactive-mode flag, but `exec` -- Orch's only non-interactive
entry point -- no longer accepts it at all). Passing it anyway makes
`codex exec` exit immediately with a parser error before any model
invocation happens -- exactly the first live-orchestration failure this
module exists to prevent from recurring silently.

Rather than hard-coding a NEW assumption that goes stale on the next
Codex release, every real Codex-CLI-backed adapter
(`orch.providers.codex.CodexAnalyzer`,
`orch.providers.openai_manager.OpenAIManagerProvider`) checks, before ever
invoking `codex exec` with a real prompt, that the specific flags Orch's
read-only/ephemeral/subscription-safe invocation depends on are still
documented by the INSTALLED CLI's own `codex exec --help` output -- never
a hard-coded version number. If a required flag has disappeared, Orch
fails closed (`ProviderStatus.UNAVAILABLE`) rather than guessing a
replacement flag or syntax.

`--ask-for-approval` is deliberately NOT in `REQUIRED_EXEC_FLAGS`: Codex
0.152.1 removed it from `codex exec --help` entirely, and `codex exec`
has no attached interactive terminal to prompt against in the first
place -- Orch's original reason for passing `--ask-for-approval never`
("never block on an approval prompt no human can see, and return
execution failures straight to the model") describes `codex exec`'s own
unconditional non-interactive behavior today, not something Orch's
command line has to opt into. `--approve-for-me` (routes approvals through
automatic review under the WORKSPACE-WRITE sandbox) and
`--dangerously-bypass-approvals-and-sandbox` (skips sandboxing entirely)
are NEVER passed by Orch -- both would broaden the sandbox beyond
`read-only`, which no confirmed safety requirement justifies (see
`orch.providers.codex`'s module docstring "ISOLATION").
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from orch.providers.base import ProviderStatus

# Flags Orch's `codex exec` invocation depends on for read-only isolation,
# subscription-only safety, or output capture -- see
# `CodexAnalyzer`/`OpenAIManagerProvider`'s `_build_exec_command`. Verified
# present in `codex exec --help` as of codex-cli 0.152.1 (checked live
# against the installed binary, not documentation). `--ask-for-approval` is
# deliberately absent -- see module docstring.
REQUIRED_EXEC_FLAGS: tuple[str, ...] = (
    "--json",
    "--sandbox",
    "--skip-git-repo-check",
    "--ignore-user-config",
    "--ignore-rules",
    "--ephemeral",
    "--output-last-message",
)

# The specific `--sandbox` value Orch's command line always passes --
# checked separately from `REQUIRED_EXEC_FLAGS` since it is a flag VALUE,
# not a flag name, but exactly as safety-critical: Orch must never invoke
# `codex exec` with a different sandbox mode merely because "read-only"
# stopped being an accepted value.
REQUIRED_SANDBOX_VALUE = "read-only"

DEFAULT_CAPABILITY_CHECK_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class CliCapabilityResult:
    """Adapter-agnostic outcome of one `check_codex_exec_capabilities` call.

    Mirrors `orch.providers.codex_account.BillingPreflightResult`'s shape
    (`proceed`/`status`/`message`/`diagnostic`) so every adapter converts a
    non-proceeding result into its own response type the same one-or-two
    -line way it already does for the billing preflight.
    """

    proceed: bool
    status: ProviderStatus = ProviderStatus.UNAVAILABLE
    message: str = ""
    diagnostic: str = ""


def check_codex_exec_capabilities(
    *,
    executable: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout_seconds: float = DEFAULT_CAPABILITY_CHECK_TIMEOUT_SECONDS,
) -> CliCapabilityResult:
    """Run `codex exec --help` and confirm every flag in
    `REQUIRED_EXEC_FLAGS` (and the `--sandbox read-only` value) is still
    documented by the installed CLI. Never invokes a model -- `--help`
    only. Any missing flag, non-zero exit, timeout, or launch failure
    fails CLOSED (`proceed=False`); this never guesses a replacement flag
    or syntax.
    """
    command = [executable, "exec", "--help"]
    try:
        result = runner(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return CliCapabilityResult(
            proceed=False,
            status=ProviderStatus.UNAVAILABLE,
            message="Codex executable could not be launched to verify CLI compatibility.",
        )
    except subprocess.TimeoutExpired:
        return CliCapabilityResult(
            proceed=False,
            status=ProviderStatus.UNAVAILABLE,
            message="Codex CLI compatibility check ('codex exec --help') timed out.",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CliCapabilityResult(
            proceed=False,
            status=ProviderStatus.UNAVAILABLE,
            message="Codex CLI compatibility check could not be run.",
            diagnostic=str(exc),
        )

    if result.returncode != 0:
        combined = f"{result.stdout}\n{result.stderr}"
        return CliCapabilityResult(
            proceed=False,
            status=ProviderStatus.UNAVAILABLE,
            message="Codex CLI compatibility check ('codex exec --help') exited with an error.",
            diagnostic=combined[:2000],
        )

    help_text = result.stdout
    missing = [flag for flag in REQUIRED_EXEC_FLAGS if flag not in help_text]
    if REQUIRED_SANDBOX_VALUE not in help_text:
        missing.append(f"--sandbox {REQUIRED_SANDBOX_VALUE}")

    if missing:
        return CliCapabilityResult(
            proceed=False,
            status=ProviderStatus.UNAVAILABLE,
            message=(
                "The installed Codex CLI's 'codex exec' no longer documents required flag(s): "
                f"{', '.join(missing)}. Orch will not invoke Codex with a guessed replacement syntax."
            ),
            diagnostic=help_text[:2000],
        )

    return CliCapabilityResult(proceed=True)
