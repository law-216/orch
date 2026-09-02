"""Shared Codex-CLI subscription/billing preflight and transport helpers.

Every Codex-CLI-backed adapter in this codebase --
`orch.providers.codex.CodexAnalyzer` (the worker/analyzer role) and
`orch.providers.openai_manager.OpenAIManagerProvider` (the manager role) --
launches the SAME `codex` executable and must apply the SAME subscription/
billing safety gate before ever invoking `codex exec`. This module is that
ONE shared place, so there is never a second, independently-drifting copy
of the classification logic (see "Subscription-Safe Real OpenAI Manager
Transport" milestone's "avoid duplicate billing logic").

Nothing here is adapter-specific: no `AnalysisResponse`/`PlanResponse`/
`ManagerResponse` types are referenced. `run_billing_preflight` returns a
small, adapter-agnostic `BillingPreflightResult`; each adapter converts a
non-proceeding result into its own response type (one or two lines), and
otherwise keeps 100% of its own transport/prompt/parsing code untouched.

CONFIRMED CLI CAPABILITIES (see `orch.providers.codex`'s module docstring
for the full investigation this relies on -- reproduced here only at the
level this module needs): `codex doctor --json` emits a redacted,
structured diagnostic report including `checks["auth.credentials"]["details"]`
(a `"stored auth mode"` of `"chatgpt"` or otherwise, and a `"stored API
key"` true/false flag) and `checks["config.load"]["details"]["model provider"]`
(observed as `"openai"` for a normal ChatGPT-backed install). Re-verified
against a real, freshly-run `codex doctor --json` on the currently
installed `codex-cli 0.151.0` for the above milestone -- the exact same
shape as before, no new fields.

BILLING-SOURCE SAFETY -- ChatGPT auth is NOT proof of included-only usage.
`_VERIFIED_INCLUDED_USAGE_SIGNALS` (a `codex doctor --json`-report-based
mechanism) is EMPTY BY DESIGN and STAYS EMPTY: `codex doctor --json`,
`codex --help`, `codex login --help`, `codex debug --help`, and `codex
features list` expose no usage/credit/allowance field, and the
interactive-only `/status` slash command has no non-interactive/JSON
equivalent -- it is deliberately NOT scraped (see "BIAS TOWARD
FAIL-CLOSED"). `_classify_billing_source` is kept (and still tested) as a
documented, inert placeholder for that specific mechanism; it is no longer
what `run_billing_preflight` uses to make its live decision -- see below.

APP-SERVER ACCOUNT/RATE-LIMIT PREFLIGHT -- the ACTUAL authoritative signal.
Unlike the CLI-flag/doctor surface above, `codex`'s app-server protocol
(`codex app-server --stdio`, a real, documented newline-delimited JSON-RPC
interface -- confirmed via `codex app-server --help` and
`codex app-server generate-json-schema` against the installed `codex-cli
0.151.0` binary, i.e. the schema the binary ITSELF generates, not
documentation or GitHub `main`) exposes exactly what is needed:
`account/read` returns `{"account": {"type": "chatgpt"|"apiKey"|
"amazonBedrock", "planType": <PlanType enum>, "email": ...},
"requiresOpenaiAuth": bool}`, and `account/rateLimits/read` returns
`{"rateLimits": <RateLimitSnapshot>, "rateLimitsByLimitId": {<limit_id>:
<RateLimitSnapshot>, ...} | null, "rateLimitResetCredits": ... | null}`,
where a `RateLimitSnapshot` carries `primary`/`secondary`
(`{usedPercent, resetsAt, windowDurationMins}`, either may be `null` =
not applicable), `rateLimitReachedType` (`null` = no limit reached),
`spendControlReached` (bool, `null` = unavailable/ambiguous), and
`credits` (`{hasCredits, unlimited, balance}` or `null`). Verified for
REAL against the installed binary via a disposable stdio JSON-RPC
session (`initialize` -> `initialized` -> `account/read` ->
`account/rateLimits/read` -> terminate): a real ChatGPT `plus` account
returned `primary.usedPercent=0`, `rateLimitReachedType=null`,
`spendControlReached=false`, TWO buckets in `rateLimitsByLimitId`
(`codex`, `base_model_inference`), and `credits={hasCredits: false,
unlimited: false, balance: "0"}` (this account has zero purchased
credits, separate from `rateLimitResetCredits`, which is an EARNED,
free, backend-granted reset token -- NEVER confused with purchased/
flexible paid credits by this module; `rateLimitResetCredits` is not
even inspected by the classifier below, since it never green-or-red-lights
anything on its own).

CREDITS ARE NEVER THEMSELVES A SIGNAL, in either direction: OpenAI's
documented billing order is "included plan usage first, credits only
after included limits are reached" -- so `classify_account_rate_limits`
below NEVER inspects `credits.*` to decide whether to proceed; it decides
PURELY from whether every relevant included-usage bucket is healthy
(`rateLimitReachedType is null`, `spendControlReached is False`, and every
present `primary`/`secondary` window's `usedPercent < 100`). If every
bucket is healthy, it proceeds -- REGARDLESS of whether purchased credits
also happen to be present (they would only ever be drawn on AFTER included
usage is exhausted, which this already positively ruled out). If any
bucket is exhausted, it reports `USAGE_LIMITED` -- REGARDLESS of whether
purchased credits exist that could technically keep a request going,
because proceeding on those would be paid usage, which
`subscription_only=True, allow_paid_fallback=False` must never do.

MULTI-BUCKET / MODEL-MAPPING AMBIGUITY: `OpenAIManagerProvider` never
selects an explicit model (see that module's "MODEL SELECTION" -- it lets
`codex exec`'s own default apply), so which `rateLimitsByLimitId` bucket a
given call would actually draw from is not knowable in advance. The
conservative rule this module applies (see `classify_account_rate_limits`):
when `rateLimitsByLimitId` is present and non-empty, EVERY bucket in it
must be healthy to proceed -- one exhausted bucket blocks the whole
request, even if the "true" bucket a given call would use might be a
different, still-healthy one. This never requires guessing which bucket
applies; it simply never proceeds while ANY reported bucket looks
exhausted.

BIAS TOWARD FAIL-CLOSED: this module never scrapes free-form, interactive,
human-oriented terminal output (e.g. the TUI's `/status` rendering), never
reads OAuth/session tokens directly, and never calls a model-invoking
app-server method (`thread/start`, `turn/start`, or any other) from the
preflight -- ONLY `initialize`/`initialized`/`account/read`/
`account/rateLimits/read`. Any missing/unexpected/ambiguous field, a
malformed JSON-RPC message, a timeout, or an unsupported/unavailable
app-server is always treated as "cannot confirm" (`BILLING_UNCERTAIN`),
never guessed around -- see `query_account_rate_limits`/
`classify_account_rate_limits`.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from orch.billing import BillingCategory
from orch.providers.base import ProviderStatus

# Bounded read/handshake timeout for the app-server account/rate-limit
# preflight -- this is metadata retrieval only (never a model turn), so it
# is deliberately much shorter than a provider call's own
# `DEFAULT_TIMEOUT_SECONDS`. A caller may still pass a smaller
# `timeout_seconds` (e.g. in tests); this is only the production default.
APP_SERVER_PREFLIGHT_TIMEOUT_SECONDS = 15.0

# Variables that could redirect Codex to separately billed API-key usage or
# an alternate cloud provider (e.g. Amazon Bedrock) instead of the user's
# ChatGPT subscription session. Kept as an explicit, documented
# allowlist-of-blocklist rather than a heuristic prefix match, so additions
# are a deliberate, reviewed decision.
BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY = frozenset(
    {
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    }
)

_USAGE_LIMIT_MARKERS = (
    "usage limit",
    "usage_limit",
    "rate limit exceeded",
    "quota exceeded",
    "limit reached",
    "plan usage limit",
    "resets at",
)

_AUTH_REQUIRED_MARKERS = (
    "not logged in",
    "not signed in",
    "please log in",
    "please sign in",
    "codex login",
    "authentication required",
    "please authenticate",
    "log in to continue",
    "no credentials found",
)

_SESSION_ID_KEYS = ("thread_id", "session_id", "conversation_id")


def _looks_like_usage_limit(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _USAGE_LIMIT_MARKERS)


def _looks_like_auth_required(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _AUTH_REQUIRED_MARKERS)


def _strip_markdown_fence(text: str) -> str:
    """Strip a single leading/trailing ``` fence, if present.

    Codex is explicitly instructed not to use fences; this is a small,
    defensive allowance for that instruction being followed imperfectly.
    It never substitutes for strict JSON parsing and schema validation --
    those still run on whatever this returns.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        if first_newline != -1:
            stripped = stripped[first_newline + 1 :]
        if stripped.endswith("```"):
            stripped = stripped[:-3]
    return stripped.strip()


def _looks_true(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def _classify_subscription_safety(report: object) -> tuple[bool, str]:
    """Decide whether `codex doctor --json`'s report confirms a safe, ChatGPT-
    subscription-backed Codex configuration.

    Returns `(True, "")` only when the report confidently shows ChatGPT-mode
    stored credentials with no stored API key, and (if present) a default
    model provider of `"openai"`. Any missing/unexpected structure is
    treated as "cannot confirm" -- returns `(False, reason)` -- per this
    module's documented safety guarantee: refuse rather than guess.
    """
    if not isinstance(report, dict):
        return False, "Codex's diagnostic report was not a JSON object."

    checks = report.get("checks")
    if not isinstance(checks, dict):
        return False, "Codex's diagnostic report did not include health checks."

    auth = checks.get("auth.credentials")
    if not isinstance(auth, dict) or not isinstance(auth.get("details"), dict):
        return False, "Codex's authentication status could not be confidently determined."

    auth_details = auth["details"]
    auth_mode = str(auth_details.get("stored auth mode", "")).strip().lower()
    stored_api_key = _looks_true(auth_details.get("stored API key"))

    if auth_mode != "chatgpt":
        return False, (
            "Codex is not signed in with a ChatGPT subscription session "
            f"(stored auth mode: '{auth_mode or 'unknown'}'). Run `codex login` to sign in with "
            "ChatGPT; Orch will not invoke Codex in subscription-only mode otherwise."
        )
    if stored_api_key:
        return False, (
            "Codex has a stored API key alongside ChatGPT credentials, so Orch cannot confidently "
            "guarantee this analysis would stay on subscription-only billing. Orch will not invoke "
            "Codex in this configuration."
        )

    config_check = checks.get("config.load")
    if isinstance(config_check, dict) and isinstance(config_check.get("details"), dict):
        provider = str(config_check["details"].get("model provider", "")).strip().lower()
        if provider and provider != "openai":
            return False, (
                f"Codex is configured to use model provider '{provider}' instead of the default "
                "ChatGPT-backed 'openai' provider. Orch will not risk invoking a non-subscription "
                "provider (e.g. Amazon Bedrock or a direct API key)."
            )

    return True, ""


# Explicitly supported, version-verified (check_name, detail_key,
# expected_value) signals that `codex doctor --json` may use to confirm the
# next request would draw on included ChatGPT subscription allowance. EMPTY
# BY DESIGN -- see module docstring "BILLING-SOURCE SAFETY". Do NOT add an
# entry here based on a field name that merely looks plausible -- only add
# one after confirming it against a real, released Codex CLI's actual
# documented/observed schema, alongside a regression test pinned to that
# version.
_VERIFIED_INCLUDED_USAGE_SIGNALS: tuple[tuple[str, str, str], ...] = ()


def _classify_billing_source(report: object) -> tuple[BillingCategory | None, str]:
    """Classify what `orch.billing.BillingCategory` the NEXT Codex request
    would draw from, using ONLY explicitly supported, version-verified
    signals from `codex doctor --json` (`_VERIFIED_INCLUDED_USAGE_SIGNALS`).

    Returns `(BillingCategory.INCLUDED_SUBSCRIPTION_USAGE, "")` only when a
    signal in that tuple is present and matches. The tuple is empty as of
    this writing, so this function currently ALWAYS returns
    `(None, reason)` -- callers MUST treat that as "cannot confirm," never
    as "safe to proceed." This deliberately does NOT probe unknown,
    renamed, or merely plausible-looking field names: an unverified guess
    is not a safety guarantee. `None` here is also deliberately not
    `OTHER_PAID_PROVIDER_USAGE` or similar -- this is a "we don't know"
    state, not a claim that paid usage IS happening.
    """
    if isinstance(report, dict) and _VERIFIED_INCLUDED_USAGE_SIGNALS:
        checks = report.get("checks")
        if isinstance(checks, dict):
            for check_name, detail_key, expected_value in _VERIFIED_INCLUDED_USAGE_SIGNALS:
                check = checks.get(check_name)
                if not isinstance(check, dict):
                    continue
                details = check.get("details")
                if not isinstance(details, dict) or detail_key not in details:
                    continue
                if str(details[detail_key]).strip().lower() == expected_value:
                    return BillingCategory.INCLUDED_SUBSCRIPTION_USAGE, ""

    return None, (
        "The installed Codex CLI does not expose a verified, explicitly supported signal "
        "confirming the next request would use only included ChatGPT subscription allowance, "
        "rather than purchased/flexible credits or an automatic credit top-up. Orch cannot "
        "verify this would stay within subscription-only usage."
    )


def _find_id_in_mapping(obj: object) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in _SESSION_ID_KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    for value in obj.values():
        if isinstance(value, dict):
            for key in _SESSION_ID_KEYS:
                nested = value.get(key)
                if isinstance(nested, str) and nested:
                    return nested
    return None


def _extract_session_id_from_jsonl(text: str) -> str | None:
    """Best-effort, generic extraction of a session/thread id from Codex's
    ``--json`` JSONL event stream -- intentionally generic rather than
    schema-exact (Codex's exact JSONL event schema was never verified
    against a real invocation, to avoid consuming real usage during
    inspection). Returns `None` rather than guessing if nothing
    recognizable is found.
    """
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        found = _find_id_in_mapping(event)
        if found:
            return found
    return None


def build_child_environment(
    *, subscription_only: bool, base_env: Mapping[str, str]
) -> dict[str, str]:
    """Return a new environment dict safe to pass to a Codex child process.

    Never mutates `base_env`. When `subscription_only` is True, strips
    variables in `BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY` (matched
    case-insensitively by name) so the child process cannot be redirected
    to separately billed API-key or alternate-cloud-provider (e.g. Amazon
    Bedrock) authentication. All other values -- `PATH`, user
    profile/home variables, `CODEX_HOME`, terminal-related values, etc. --
    pass through unchanged.
    """
    child_env = dict(base_env)
    if subscription_only:
        for key in list(child_env.keys()):
            if key.upper() in BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY:
                del child_env[key]
    return child_env


@dataclass(frozen=True)
class BillingPreflightResult:
    """The complete, adapter-agnostic result of one `run_billing_preflight`
    call.

    `proceed=True` means it is safe to invoke `codex exec` next -- either
    the full classification confirmed it, or `subscription_only`/
    `allow_paid_fallback` explicitly opted out of the relevant gate.
    `proceed=False` carries the exact `status`/`message`/`diagnostic` a
    caller should return immediately, in ITS OWN response type, without
    ever invoking `codex exec`.
    """

    proceed: bool
    status: ProviderStatus = ProviderStatus.AUTH_REQUIRED
    message: str = ""
    diagnostic: str = ""


# ---------------------------------------------------------------------------
# App-server (JSON-RPC over stdio) account/rate-limit preflight -- see
# module docstring "APP-SERVER ACCOUNT/RATE-LIMIT PREFLIGHT". A narrow,
# read-only client: exactly `initialize` -> `initialized` -> `account/read`
# -> `account/rateLimits/read` -> terminate. NEVER `thread/start`,
# `turn/start`, `codex exec`, or any other model-invoking method. This is
# deliberately NOT a general-purpose app-server SDK.
# ---------------------------------------------------------------------------


class _AppServerTransport:
    """Minimal newline-delimited JSON-RPC transport over a `subprocess.Popen`-
    shaped child process's stdio.

    A background reader thread drains `stdout` into a queue so `recv` can
    apply a real, bounded timeout on Windows (where `select()` does not
    work on pipes) without blocking indefinitely on a hung/unresponsive
    process. `stderr` is drained into a small bounded ring buffer purely
    for diagnostics (never parsed for a safety decision -- see module
    docstring "BIAS TOWARD FAIL-CLOSED").
    """

    def __init__(self, proc: object) -> None:
        self._proc = proc
        self._out_queue: "queue.Queue[str]" = queue.Queue()
        self._stderr_tail: "deque[str]" = deque(maxlen=200)
        self._out_thread = threading.Thread(target=self._drain_stdout, daemon=True)
        self._err_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._out_thread.start()
        self._err_thread.start()

    def _drain_stdout(self) -> None:
        try:
            for line in self._proc.stdout:
                self._out_queue.put(line)
        except (OSError, ValueError):
            pass

    def _drain_stderr(self) -> None:
        try:
            for line in self._proc.stderr:
                self._stderr_tail.append(line)
        except (OSError, ValueError):
            pass

    def send(self, message: dict) -> None:
        line = json.dumps(message)
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def recv(self, timeout_seconds: float) -> dict | None:
        """Return the next parsed JSON-RPC message (response OR
        notification), or `None` on timeout, EOF, or a non-JSON-object
        line. Never raises for a malformed line -- the caller decides how
        to treat "nothing usable arrived."
        """
        try:
            line = self._out_queue.get(timeout=max(0.0, timeout_seconds))
        except queue.Empty:
            return None
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @property
    def stderr_tail(self) -> str:
        return "".join(self._stderr_tail)[-2000:]

    def close(self) -> None:
        try:
            self._proc.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass


def _launch_app_server_transport(
    executable: str, cwd: str, env: dict[str, str], popen_factory: Callable[..., object]
) -> _AppServerTransport:
    proc = popen_factory(
        [executable, "app-server", "--stdio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd,
        bufsize=1,
    )
    return _AppServerTransport(proc)


def _recv_matching_response(transport: _AppServerTransport, expected_id: int, timeout_seconds: float) -> dict | None:
    """Read messages until one is a RESPONSE (has `result`/`error`) whose
    `id` matches `expected_id`, silently skipping any server-initiated
    NOTIFICATIONS (no `id`) in between -- the real app-server interleaves
    notifications (e.g. `remoteControl/status/changed`) with responses on
    the same stream (confirmed against the real installed binary). Returns
    `None` once the OVERALL deadline is exhausted.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        message = transport.recv(remaining)
        if message is None:
            return None
        if message.get("id") == expected_id and ("result" in message or "error" in message):
            return message
        # else: a notification, or a response to something else -- skip.


@dataclass(frozen=True)
class AccountRateLimitResult:
    """Bounded, adapter-agnostic result of querying the REAL installed
    Codex app-server's `account/read` + `account/rateLimits/read`. Never
    carries a token/secret -- only the specific fields
    `classify_account_rate_limits` needs.

    `available=False` means the app-server could not be queried at all
    (unsupported, timed out, malformed, or errored) -- the classifier
    always treats that as `BILLING_UNCERTAIN`, never as a reason to fall
    back to a different, less-verified mechanism (see module docstring
    "FALLBACK BEHAVIOR").
    """

    available: bool
    account: dict | None = None
    rate_limits_payload: dict | None = None
    error: str = ""


def query_account_rate_limits(
    *,
    executable: str,
    cwd: str,
    env: dict[str, str],
    timeout_seconds: float,
    popen_factory: Callable[..., object] = subprocess.Popen,
) -> AccountRateLimitResult:
    """Launch `codex app-server --stdio`, perform the `initialize` ->
    `initialized` handshake, then issue ONLY `account/read` and
    `account/rateLimits/read` -- never a model-invoking method. Always
    terminates the process before returning, on every path (success,
    timeout, or error).
    """
    try:
        transport = _launch_app_server_transport(executable, cwd, env, popen_factory)
    except (OSError, subprocess.SubprocessError) as exc:
        return AccountRateLimitResult(available=False, error=f"Could not launch 'codex app-server': {exc}")

    try:
        try:
            transport.send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "orch", "version": "1"}}})
        except (OSError, ValueError) as exc:
            return AccountRateLimitResult(available=False, error=f"Could not write to 'codex app-server': {exc}")

        init_response = _recv_matching_response(transport, 1, timeout_seconds)
        if init_response is None or not isinstance(init_response.get("result"), dict):
            return AccountRateLimitResult(
                available=False,
                error=f"'codex app-server' did not respond to 'initialize' in time or was unsupported. stderr: {transport.stderr_tail[:500]}",
            )

        try:
            transport.send({"method": "initialized"})
            transport.send({"id": 2, "method": "account/read", "params": {}})
        except (OSError, ValueError) as exc:
            return AccountRateLimitResult(available=False, error=f"Could not write to 'codex app-server': {exc}")

        account_response = _recv_matching_response(transport, 2, timeout_seconds)
        if account_response is None or not isinstance(account_response.get("result"), dict):
            return AccountRateLimitResult(available=False, error="'codex app-server' did not respond to 'account/read' in time.")

        try:
            transport.send({"id": 3, "method": "account/rateLimits/read"})
        except (OSError, ValueError) as exc:
            return AccountRateLimitResult(available=False, error=f"Could not write to 'codex app-server': {exc}")

        rate_limits_response = _recv_matching_response(transport, 3, timeout_seconds)
        if rate_limits_response is None or not isinstance(rate_limits_response.get("result"), dict):
            return AccountRateLimitResult(
                available=False, error="'codex app-server' did not respond to 'account/rateLimits/read' in time."
            )

        account_result = account_response["result"]
        rate_limits_result = rate_limits_response["result"]
        account_payload = account_result.get("account")
        return AccountRateLimitResult(
            available=True,
            account=account_payload if isinstance(account_payload, dict) else None,
            rate_limits_payload=rate_limits_result,
        )
    finally:
        transport.close()


def _rate_limit_bucket_is_healthy(bucket: object) -> bool | None:
    """Classify ONE `RateLimitSnapshot`-shaped bucket. Returns `True` if
    positively healthy, `False` if positively exhausted/reached, `None` if
    any required field is missing/malformed -- ambiguous, never guessed
    around (see module docstring "BIAS TOWARD FAIL-CLOSED"). Never
    inspects `credits`/`rateLimitResetCredits` -- see module docstring
    "CREDITS ARE NEVER THEMSELVES A SIGNAL".
    """
    if not isinstance(bucket, dict):
        return None

    if bucket.get("rateLimitReachedType") is not None:
        return False

    spend_control_reached = bucket.get("spendControlReached")
    if not isinstance(spend_control_reached, bool):
        return None  # schema: `None` means "unavailable", not "not reached" -- ambiguous.
    if spend_control_reached:
        return False

    for window_key in ("primary", "secondary"):
        window = bucket.get(window_key)
        if window is None:
            continue  # not applicable for this bucket -- nothing to check.
        if not isinstance(window, dict):
            return None
        used_percent = window.get("usedPercent")
        if not isinstance(used_percent, int) or isinstance(used_percent, bool):
            return None
        if used_percent >= 100:
            return False

    return True


def classify_account_rate_limits(result: AccountRateLimitResult) -> BillingPreflightResult:
    """The conservative subscription-safety decision from a
    `query_account_rate_limits` result -- see module docstring
    "APP-SERVER ACCOUNT/RATE-LIMIT PREFLIGHT" and "MULTI-BUCKET /
    MODEL-MAPPING AMBIGUITY".

    PROCEED only when: `account.type == "chatgpt"`; `planType` is a
    positively-identified plan (not missing, not `"unknown"`); AND every
    reported applicable rate-limit bucket (`rateLimitsByLimitId` when
    present and non-empty, else the single backward-compatible
    `rateLimits`) is healthy. An API-key or non-ChatGPT account blocks
    (`AUTH_REQUIRED`). Any bucket positively exhausted blocks
    (`USAGE_LIMITED`) -- REGARDLESS of credit availability. Any missing/
    ambiguous required field, or the app-server being unavailable at all,
    blocks (`BILLING_UNCERTAIN`) -- never a guess in the permissive
    direction.
    """
    if not result.available:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message=result.error or "Could not query Codex's account/rate-limit state via the app-server protocol.",
        )

    account = result.account
    if not isinstance(account, dict):
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex's app-server did not report account information.",
        )

    account_type = account.get("type")
    if account_type == "apiKey":
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message="Codex is authenticated with an API key, not a ChatGPT subscription session; Orch will not invoke it in subscription-only mode.",
        )
    if account_type != "chatgpt":
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message=f"Codex's account type ('{account_type or 'unknown'}') is not a ChatGPT subscription session.",
        )

    plan_type = account.get("planType")
    if not isinstance(plan_type, str) or not plan_type or plan_type == "unknown":
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex could not positively identify a ChatGPT subscription plan type.",
        )

    payload = result.rate_limits_payload
    if not isinstance(payload, dict):
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex's app-server did not report rate-limit state.",
        )

    by_limit_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_limit_id, dict) and by_limit_id:
        buckets = list(by_limit_id.values())
    else:
        single = payload.get("rateLimits")
        buckets = [single] if isinstance(single, dict) else []

    if not buckets:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex did not report any rate-limit bucket to evaluate.",
        )

    for bucket in buckets:
        healthy = _rate_limit_bucket_is_healthy(bucket)
        if healthy is None:
            return BillingPreflightResult(
                proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
                message="Codex's rate-limit bucket data is incomplete or ambiguous; refusing to guess.",
            )
        if healthy is False:
            return BillingPreflightResult(
                proceed=False, status=ProviderStatus.USAGE_LIMITED,
                message="Codex's included ChatGPT usage for this account appears to be exhausted (or a rate limit was reached).",
            )

    return BillingPreflightResult(proceed=True)


# ---------------------------------------------------------------------------
# NO_PAID_FALLBACK POLICY -- a DISTINCT question from
# `classify_account_rate_limits`'s "can Orch identify the exact internal
# subscription bucket a request would use?". This policy instead asks:
# "can this request silently result in ADDITIONAL PAID USAGE at all?" --
# see the "No-Paid-Fallback Guard + Live Orchestration Readiness"
# milestone. The two are never conflated: the strict classifier stays
# fully available and unweakened (`classify_account_rate_limits`,
# `run_billing_preflight`'s default behavior); this is an explicit,
# separately-invoked, narrower policy for first-live-test readiness only.
#
# The reasoning this policy relies on, spelled out (never overstated):
#   - Exact bucket certainty: UNAVAILABLE (`base_model_inference`'s
#     `spendControlReached` can be `null` -- see module docstring
#     "MULTI-BUCKET / MODEL-MAPPING AMBIGUITY"; this policy does NOT
#     require every bucket to be unambiguous).
#   - Ability for the account to silently consume EXISTING purchased
#     credits: NONE, but ONLY because `hasCredits=False` and
#     `balance="0"` are POSITIVELY observed on every bucket that reports
#     credit info -- if that ever changes, this policy fails closed.
#   - Ability to AUTOMATICALLY ACQUIRE new credits (auto-reload/auto-top-
#     up): NOT observable via the app-server protocol at all (no field
#     exposes it) -- prevented ONLY by a HUMAN's explicit, session-scoped
#     confirmation that it is off (see `NoPaidFallbackContext`), never by
#     anything Orch itself can verify from provider output.
# This is deliberately NOT presented as stronger proof than it is.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoPaidFallbackContext:
    """The one HUMAN-supplied, session-scoped fact this policy needs that
    no provider can ever supply: whether the human has explicitly
    confirmed, for THIS session/invocation only, that automatic reload/
    auto-top-up is OFF on their account.

    This must NEVER be inferred, NEVER supplied by an AI provider, and
    NEVER treated as a permanent account fact -- a caller must construct a
    fresh `NoPaidFallbackContext` for each invocation (see
    `orch.orchestrator`'s `--confirm-auto-reload-off` CLI wiring); nothing
    in this module persists it anywhere, and it is never read back from
    disk. Defaults to `False` -- absence always fails closed.
    """

    human_auto_reload_confirmed_off: bool = False


def _credits_block_reason(credits: object) -> str | None:
    """Inspect one bucket's `credits` sub-object for the NO_PAID_FALLBACK
    policy specifically. Returns a non-empty block reason if purchased
    credits are present/ambiguous, or `None` if this bucket positively
    shows zero spendable credits (or does not track credits at all, which
    is `None`/not applicable -- see module docstring "CREDITS ARE NEVER
    THEMSELVES A SIGNAL" for why a missing `credits` sub-object is treated
    as "not applicable" the same way a missing `secondary` window is,
    never as "unknown, therefore proceed").
    """
    if credits is None:
        return None  # not applicable for this bucket -- nothing to check.
    if not isinstance(credits, dict):
        return "Codex's credit information for a rate-limit bucket was malformed."

    has_credits = credits.get("hasCredits")
    if not isinstance(has_credits, bool):
        return "Codex's credit availability could not be positively confirmed as zero."
    unlimited = credits.get("unlimited")
    if not isinstance(unlimited, bool):
        return "Codex's credit availability could not be positively confirmed as zero."
    if unlimited:
        return "Codex reports unlimited credit capacity on this account; this policy requires zero spendable credits."
    if has_credits:
        return "Codex reports purchased/flexible credits are present on this account."

    balance = credits.get("balance")
    if balance is not None and str(balance).strip() not in ("", "0", "0.0", "0.00"):
        return f"Codex reports a non-zero credit balance ('{balance}') on this account."
    return None


def classify_no_paid_fallback(
    result: AccountRateLimitResult, *, context: NoPaidFallbackContext
) -> BillingPreflightResult:
    """The NO_PAID_FALLBACK decision -- see module docstring. PROCEED only
    when ALL of: the human has confirmed (THIS call) that auto-reload is
    off; auth is positively ChatGPT (never apiKey/unknown); the plan type
    is positively identified; the canonical rate-limit window is not
    explicitly exhausted; and EVERY bucket that reports credit info shows
    zero, non-unlimited credits. Never requires `spendControlReached`/
    `rateLimitReachedType` to be unambiguous on every bucket -- that is
    `classify_account_rate_limits`'s stricter, separate question.
    """
    # The human confirmation gate comes FIRST, before even inspecting
    # provider output -- absence is fail-closed regardless of how healthy
    # everything else looks (see module docstring "HUMAN AUTO-RELOAD
    # CONFIRMATION").
    if not context.human_auto_reload_confirmed_off:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message=(
                "Human confirmation that automatic reload/auto-top-up is OFF was not supplied for "
                "this session; refusing to risk paid usage. This must be explicitly confirmed for "
                "every invocation -- it is never inferred, never AI-supplied, and never a permanent "
                "account fact."
            ),
        )

    if not result.available:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message=result.error or "Could not query Codex's account/rate-limit state via the app-server protocol.",
        )

    account = result.account
    if not isinstance(account, dict):
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex's app-server did not report account information.",
        )

    account_type = account.get("type")
    if account_type == "apiKey":
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message="Codex is authenticated with an API key, not a ChatGPT subscription session; Orch will not invoke it in subscription-only mode.",
        )
    if account_type != "chatgpt":
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message=f"Codex's account type ('{account_type or 'unknown'}') is not a ChatGPT subscription session.",
        )

    plan_type = account.get("planType")
    if not isinstance(plan_type, str) or not plan_type or plan_type == "unknown":
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex could not positively identify a ChatGPT subscription plan type.",
        )

    payload = result.rate_limits_payload
    if not isinstance(payload, dict):
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex's app-server did not report rate-limit state.",
        )

    canonical = payload.get("rateLimits")
    if not isinstance(canonical, dict):
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
            message="Codex did not report a canonical rate-limit bucket to evaluate.",
        )

    # Exhaustion check -- the canonical bucket ONLY (this policy does not
    # require multi-bucket certainty; see module docstring). A genuinely
    # exhausted included window is a resumable wait, not a billing block.
    if canonical.get("rateLimitReachedType") is not None:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.USAGE_LIMITED,
            message="Codex's included ChatGPT usage for this account appears to be exhausted (rate limit reached).",
        )
    for window_key in ("primary", "secondary"):
        window = canonical.get(window_key)
        if isinstance(window, dict):
            used_percent = window.get("usedPercent")
            if isinstance(used_percent, int) and not isinstance(used_percent, bool) and used_percent >= 100:
                return BillingPreflightResult(
                    proceed=False, status=ProviderStatus.USAGE_LIMITED,
                    message="Codex's included ChatGPT usage for this account appears to be exhausted.",
                )

    # Credit check -- across the canonical bucket AND every bucket in
    # `rateLimitsByLimitId`, if present, since different buckets may
    # report different credit info and ANY sign of spendable credits
    # anywhere on the account must block (see module docstring "CREDITS
    # ARE NEVER THEMSELVES A SIGNAL" -- for THIS policy specifically,
    # credits are the exact thing being ruled out, unlike the strict
    # classifier which never inspects them at all).
    by_limit_id = payload.get("rateLimitsByLimitId")
    buckets_for_credit_check: list[object] = [canonical]
    if isinstance(by_limit_id, dict):
        buckets_for_credit_check.extend(by_limit_id.values())

    for bucket in buckets_for_credit_check:
        if not isinstance(bucket, dict):
            return BillingPreflightResult(
                proceed=False, status=ProviderStatus.BILLING_UNCERTAIN,
                message="Codex reported a malformed rate-limit bucket.",
            )
        block_reason = _credits_block_reason(bucket.get("credits"))
        if block_reason is not None:
            return BillingPreflightResult(proceed=False, status=ProviderStatus.BILLING_UNCERTAIN, message=block_reason)

    return BillingPreflightResult(proceed=True)


def _run_doctor_auth_check(
    *,
    executable: str,
    cwd: str,
    env: dict[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout_seconds: float,
) -> BillingPreflightResult | None:
    """Run `codex doctor --json` and classify auth/install safety ONLY
    (`_classify_subscription_safety`) -- shared by `run_billing_preflight`
    and `run_no_paid_fallback_preflight`, so both policies apply the exact
    same cheap, already-proven auth gate before their DIFFERENT usage/
    billing-source checks. Returns `None` when safe to proceed to that
    next check, otherwise a `BillingPreflightResult` to return immediately.
    """
    command = [executable, "doctor", "--json"]
    try:
        result = runner(
            command, cwd=cwd, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.UNAVAILABLE,
            message="Codex executable could not be launched for the subscription-safety check.",
        )
    except subprocess.TimeoutExpired:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message=(
                "Could not verify Codex's authentication/provider configuration in time; "
                "refusing to risk unintended billing."
            ),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message=(
                "Could not verify Codex's authentication/provider configuration; refusing to "
                "risk unintended billing."
            ),
            diagnostic=str(exc),
        )

    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        return BillingPreflightResult(
            proceed=False, status=ProviderStatus.AUTH_REQUIRED,
            message="Codex's diagnostic report could not be parsed; refusing to risk unintended billing.",
            diagnostic=result.stdout[:2000],
        )

    is_safe, reason = _classify_subscription_safety(report)
    if not is_safe:
        return BillingPreflightResult(proceed=False, status=ProviderStatus.AUTH_REQUIRED, message=reason)
    return None


def run_billing_preflight(
    *,
    executable: str,
    cwd: str,
    env: dict[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout_seconds: float,
    subscription_only: bool,
    allow_paid_fallback: bool,
    popen_factory: Callable[..., object] = subprocess.Popen,
    human_auto_reload_confirmed_off: bool = False,
) -> BillingPreflightResult:
    """Run `codex doctor --json` for auth/install safety, then (when
    `allow_paid_fallback` is False) the app-server account/rate-limit
    preflight for the AUTHORITATIVE usage/billing observation -- the ONE
    shared subscription/billing safety preflight every Codex-CLI-backed
    adapter (`CodexAnalyzer`, `OpenAIManagerProvider`) uses, so there is
    exactly one place that decides this (see module docstring).

    Returns `BillingPreflightResult(proceed=True)` immediately, without
    running `codex doctor` OR the app-server check, when `subscription_only`
    is False -- mirrors every adapter's existing "subscription-only mode
    only" gating exactly.

    `human_auto_reload_confirmed_off`, when True, switches the usage/
    billing-source decision from the STRICT, always-available
    `classify_account_rate_limits` (proves every reported rate-limit
    bucket is unambiguous -- see "MULTI-BUCKET / MODEL-MAPPING AMBIGUITY")
    to the DISTINCT, narrower `classify_no_paid_fallback` (proves this
    request cannot silently draw on paid usage -- see "NO_PAID_FALLBACK
    POLICY"). Defaults to False, so EVERY existing caller's behavior is
    completely unchanged unless it explicitly opts in.
    """
    if not subscription_only:
        return BillingPreflightResult(proceed=True)

    doctor_result = _run_doctor_auth_check(executable=executable, cwd=cwd, env=env, runner=runner, timeout_seconds=timeout_seconds)
    if doctor_result is not None:
        return doctor_result

    # ChatGPT auth alone is NOT proof the next request stays within
    # included subscription usage (see module docstring "BILLING-SOURCE
    # SAFETY") -- purchased credits and auto-top-up can both be active on
    # an otherwise normal ChatGPT-authenticated session. Skipped entirely
    # when the caller has explicitly set allow_paid_fallback. The
    # AUTHORITATIVE observation is the app-server account/rate-limit
    # preflight (see module docstring "APP-SERVER ACCOUNT/RATE-LIMIT
    # PREFLIGHT") -- never the doctor-report-based `_classify_billing_source`
    # (kept only as a documented, inert placeholder; see that function's
    # docstring).
    if not allow_paid_fallback:
        account_result = query_account_rate_limits(
            executable=executable, cwd=cwd, env=env,
            timeout_seconds=min(timeout_seconds, APP_SERVER_PREFLIGHT_TIMEOUT_SECONDS),
            popen_factory=popen_factory,
        )
        if human_auto_reload_confirmed_off:
            return classify_no_paid_fallback(
                account_result, context=NoPaidFallbackContext(human_auto_reload_confirmed_off=True)
            )
        return classify_account_rate_limits(account_result)

    return BillingPreflightResult(proceed=True)


def run_no_paid_fallback_preflight(
    *,
    executable: str,
    cwd: str,
    env: dict[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout_seconds: float,
    popen_factory: Callable[..., object] = subprocess.Popen,
    human_auto_reload_confirmed_off: bool,
) -> BillingPreflightResult:
    """Standalone entry point for the NO_PAID_FALLBACK policy -- see module
    docstring "NO_PAID_FALLBACK POLICY". Equivalent to calling
    `run_billing_preflight` with `subscription_only=True,
    allow_paid_fallback=False, human_auto_reload_confirmed_off=<given>`,
    but named for exactly what it checks -- useful for a standalone
    readiness check (e.g. `orch orchestrate`'s first-live-test preflight)
    that is not tied to a specific `CodexAnalyzer`/`OpenAIManagerProvider`
    instance's own `subscription_only`/`allow_paid_fallback` settings.
    """
    doctor_result = _run_doctor_auth_check(executable=executable, cwd=cwd, env=env, runner=runner, timeout_seconds=timeout_seconds)
    if doctor_result is not None:
        return doctor_result

    account_result = query_account_rate_limits(
        executable=executable, cwd=cwd, env=env,
        timeout_seconds=min(timeout_seconds, APP_SERVER_PREFLIGHT_TIMEOUT_SECONDS),
        popen_factory=popen_factory,
    )
    return classify_no_paid_fallback(
        account_result, context=NoPaidFallbackContext(human_auto_reload_confirmed_off=human_auto_reload_confirmed_off)
    )
