"""Phase 4B M8 -- Orch's secure update foundation.

See each submodule's own docstring for its specific responsibility. As a
group, this package is the ONE place Orch ever parses/verifies a release
manifest, stages/verifies a downloaded installer, or hands off to the
updater helper process -- mirrors why `orch.instance_lock`/
`orch.execution_lock`/`orch.recovery_claim` are each their own small,
independently auditable module rather than merged/shared code.

UPDATES ARE CODE EXECUTION: nothing in this package ever runs a downloaded
artifact, changes what Orch trusts, or installs anything without an
explicit, human-confirmed action reaching `orch.updater.service
.UpdateService` through the loopback-only `/api/v1/updates/*` routes (see
`orch.api.routes.updates`). A compromised or malformed feed can at most make
this package refuse to find/verify an update -- never make it execute
unverified software.
"""

from __future__ import annotations
