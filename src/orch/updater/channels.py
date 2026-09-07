"""Phase 4B M8 -- release channel model.

Three channels, exactly as specified: `stable` (default), `beta`, `dev`.
A channel is a TRUSTED, USER-LOCAL preference (see `orch.updater
.preferences.UpdatePreferences`) -- nothing here reads or is reachable from
`.orch/`, a roadmap, or any AI-authored content; changing it always requires
an explicit human action through `orch.api.routes.updates`. Nothing in this
module ever mutates that preference -- it only answers "given the user's
channel, is a manifest published on THIS channel eligible to be considered
as an update".

ELIGIBILITY, NOT PROMOTION: a `beta` user considers both `beta`- and
`stable`-published manifests (so a promoted stable release is visible
without a separate beta-channel publish); `dev` considers all three. A
`stable` user considers `stable` only. This is a widening/superset
relationship in one direction only (`stable` subset of `beta` subset of
`dev`) -- never the reverse, so a `stable` user is never offered a `beta`/
`dev` build merely because one happens to be newer (see module docstring
"CHANNEL CONFUSION" threat in the M8 audit).
"""

from __future__ import annotations

from enum import Enum


class UpdateChannel(str, Enum):
    STABLE = "stable"
    BETA = "beta"
    DEV = "dev"


DEFAULT_CHANNEL = UpdateChannel.STABLE

_ELIGIBLE_MANIFEST_CHANNELS: dict[UpdateChannel, frozenset[UpdateChannel]] = {
    UpdateChannel.STABLE: frozenset({UpdateChannel.STABLE}),
    UpdateChannel.BETA: frozenset({UpdateChannel.STABLE, UpdateChannel.BETA}),
    UpdateChannel.DEV: frozenset({UpdateChannel.STABLE, UpdateChannel.BETA, UpdateChannel.DEV}),
}


def is_manifest_eligible(*, user_channel: UpdateChannel, manifest_channel: UpdateChannel) -> bool:
    """True iff a manifest published on `manifest_channel` should ever be
    considered for a user whose own preference is `user_channel`. See
    module docstring "ELIGIBILITY, NOT PROMOTION".
    """
    return manifest_channel in _ELIGIBLE_MANIFEST_CHANNELS[user_channel]
