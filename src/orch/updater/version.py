"""Phase 4B M8 -- version parsing/comparison for the updater.

PEP 440, not SemVer: Orch's own `orch.__version__` ("0.1.0") is already
PEP-440-shaped, and `pyproject.toml` uses plain setuptools with no SemVer
tooling. The third-party `packaging` package (PyPI's own reference PEP 440
implementation -- not invented here) gives correct ordering
(`0.1.9 < 0.1.10`, never a lexicographic comparison) plus native pre-release
(`0.2.0b1`) / dev-release (`0.2.0.dev1`) segment ordering that maps directly
onto the beta/dev channel model (see `orch.updater.channels`) -- a final
release always orders ABOVE its own pre-release/dev segments for the same
release number, exactly matching "more mature channel, same target version
wins."

Lazily imports `packaging` (see this package's `pyproject.toml` `updater`
extra) -- never imported at module load time, so importing
`orch.updater.version` itself never requires the extra to be installed;
only actually calling `parse_version`/`is_newer` does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from orch.errors import OrchError

if TYPE_CHECKING:
    from packaging.version import Version


class InvalidVersionError(OrchError):
    """A version string is not valid PEP 440 -- never guessed around."""


def parse_version(raw: str) -> "Version":
    """Parse `raw` as a PEP 440 version. Raises `InvalidVersionError` (a
    controlled `OrchError`, never a raw `packaging` exception) for anything
    that does not parse -- a malformed version string from an untrusted
    manifest must never be silently coerced into "no update"/"update" by
    accident.
    """
    from packaging.version import InvalidVersion
    from packaging.version import Version as _Version

    try:
        return _Version(raw)
    except InvalidVersion as exc:
        raise InvalidVersionError(f"'{raw}' is not a valid PEP 440 version: {exc}") from None


def is_strictly_newer(candidate: str, *, than: str) -> bool:
    """True iff `candidate` is a strictly newer PEP 440 version than
    `than`. Used for the default, upgrade-only GUI flow (see
    `orch.updater.service`'s "ANTI-ROLLBACK") -- equal or older is never
    "newer", so a same-version manifest is correctly reported as "no
    update", never re-offered.
    """
    return parse_version(candidate) > parse_version(than)
