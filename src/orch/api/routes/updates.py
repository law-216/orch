"""Phase 4B M8 -- secure updater API: read-only status plus the
loopback-gated, `confirm`-required mutation routes that check, download,
change channel, and install an update.

TRUST BOUNDARY: identical to Phase 4A M6's provider/credential/billing
mutation routes (`require_loopback_client`/`require_trusted_origin`/
`require_json_content_type` -- see `orch.api.deps`) on every mutating
route below; `GET /status` carries none of them, exactly like `GET
/providers`. `POST /install` additionally requires `require_no_active_run`
(reused verbatim from M6 -- see `orch.active_run_guard`) and
`require_same_instance` (Phase 4B M7's `instance_control_id` mechanism,
reused the same way `orch.api.routes.system.shutdown` does) -- a request
that gets everything else right but doesn't know this running instance's
own control id, or arrives while a project is genuinely mid-execution, is
still refused.

`--unsafe-allow-remote` never weakens any of this -- it only changes what
`uvicorn` binds to (see `orch.cli._cmd_ui`), never these per-request checks.

INSTALL NEVER RUNS INLINE: `POST /install` only launches
`OrchUpdaterHelper.exe` and returns -- the helper itself (a SEPARATE
process, see `orch.updater.helper`) is what requests Orch's own graceful
shutdown, waits for it, independently re-verifies the staged artifact, and
runs the installer. This route never shuts Orch down itself (it couldn't
safely -- see that module's docstring on why the helper is the one that
issues the shutdown request). Every pre-flight check (packaged build,
helper binary present, control id available) happens BEFORE
`UpdateService.begin_install()` ever transitions durable state to
`INSTALLING` -- a request this route is going to refuse never leaves state
looking like an install is in progress.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, Request

from orch import __version__
from orch.api.deps import (
    get_update_orch_home,
    get_update_service,
    require_json_content_type,
    require_loopback_client,
    require_no_active_run,
    require_same_instance,
    require_trusted_origin,
)
from orch.api.errors import conflict, unprocessable
from orch.api.schemas import (
    UpdateCheckResponseSchema,
    UpdateChannelChangeRequest,
    UpdateDownloadRequest,
    UpdateInstallRequest,
    UpdateInstallResponse,
    UpdateStatusSchema,
    update_status_schema,
)
from orch.runtime_env import installed_executable_dir
from orch.updater.channels import UpdateChannel
from orch.updater.helper import build_helper_argv
from orch.updater.preferences import UpdatePreferences, default_preferences_path, save_preferences
from orch.updater.service import UpdateNotReadyError, UpdateService
from orch.updater.state import UpdateStateRecord, UpdateStatus
from orch.user_dirs import get_orch_home

router = APIRouter(prefix="/updates", tags=["updates"])

_MUTATION_DEPENDENCIES = [
    Depends(require_loopback_client),
    Depends(require_trusted_origin),
    Depends(require_json_content_type),
]

_INSTALLER_LOG_FILENAME = "install.log"


def _instance_id(request: Request) -> str | None:
    return getattr(request.app.state, "instance_control_id", None)


@router.get("/status", response_model=UpdateStatusSchema)
def get_update_status(request: Request, service: UpdateService = Depends(get_update_service)) -> UpdateStatusSchema:
    """Read-only. Re-validates any persisted `READY_TO_INSTALL` claim
    against the actual staged file first -- see
    `UpdateService.current_state`. See `UpdateStatusSchema.instance_id`'s
    own docstring for why this safely includes the instance control id.
    """
    return update_status_schema(current_version=__version__, record=service.current_state(), instance_id=_instance_id(request))


@router.post("/check", response_model=UpdateCheckResponseSchema, dependencies=_MUTATION_DEPENDENCIES)
def check_for_update(service: UpdateService = Depends(get_update_service)) -> UpdateCheckResponseSchema:
    """Fetch + verify + compare only -- never downloads or installs
    anything (see `orch.updater.service.UpdateService.check_for_update`).
    No `confirm` field: checking is non-destructive."""
    result = service.check_for_update()
    return UpdateCheckResponseSchema(
        available=result.available,
        current_version=result.current_version,
        channel=result.channel.value,
        available_version=result.available_version,
        release_notes_url=result.release_notes_url,
        error=result.error,
    )


@router.put("/channel", response_model=UpdateStatusSchema, dependencies=_MUTATION_DEPENDENCIES)
def change_channel(
    body: UpdateChannelChangeRequest,
    service: UpdateService = Depends(get_update_service),
    orch_home_override: Path | None = Depends(get_update_orch_home),
) -> UpdateStatusSchema:
    """Change the trusted, user-local channel preference. Requires
    `confirm: true` -- never inferred, exactly like
    `CredentialRemoveRequest.confirm`. This is the ONLY way the channel
    preference ever changes -- no project/roadmap/AI-authored content is
    ever consulted (see `orch.updater.channels`'s module docstring).
    """
    if not body.confirm:
        raise unprocessable(code="ConfirmationRequired", message="Changing the update channel requires confirm=true.")
    try:
        channel = UpdateChannel(body.channel)
    except ValueError:
        raise unprocessable(code="UnknownChannel", message=f"'{body.channel}' is not a recognized update channel.") from None

    home = get_orch_home(override=orch_home_override)
    save_preferences(UpdatePreferences(schema_version=1, channel=channel), path=default_preferences_path(orch_home=home))
    return update_status_schema(current_version=__version__, record=service.current_state())


@router.post("/download", response_model=UpdateStatusSchema, dependencies=_MUTATION_DEPENDENCIES)
def download_update(
    body: UpdateDownloadRequest,
    service: UpdateService = Depends(get_update_service),
    orch_home_override: Path | None = Depends(get_update_orch_home),
) -> UpdateStatusSchema:
    """Re-verify and download the artifact into staging -- requires
    `confirm: true`. Never installs anything (see
    `orch.updater.service.UpdateService.download_and_stage`)."""
    if not body.confirm:
        raise unprocessable(code="ConfirmationRequired", message="Downloading an update requires confirm=true.")
    home = get_orch_home(override=orch_home_override)
    record = service.download_and_stage(orch_home=home)
    return update_status_schema(current_version=__version__, record=record)


@router.post(
    "/install",
    response_model=UpdateInstallResponse,
    dependencies=[*_MUTATION_DEPENDENCIES, Depends(require_no_active_run), Depends(require_same_instance)],
)
def install_update(
    body: UpdateInstallRequest,
    request: Request,
    service: UpdateService = Depends(get_update_service),
) -> UpdateInstallResponse:
    """Launch `OrchUpdaterHelper.exe` and return -- see module docstring
    "INSTALL NEVER RUNS INLINE". Requires `confirm: true`, a verified
    `READY_TO_INSTALL` state, and a packaged (frozen) install -- there is
    no installed onedir bundle to self-update from a source checkout.
    """
    if not body.confirm:
        raise unprocessable(code="ConfirmationRequired", message="Installing an update requires confirm=true.")

    # Every pre-flight check happens BEFORE `begin_install()` -- see module
    # docstring. A refused request never leaves durable state claiming an
    # install is in progress.
    current = service.current_state()
    if current.status != UpdateStatus.READY_TO_INSTALL or not (
        current.staged_path and current.staged_sha256 and current.staged_size is not None
    ):
        raise conflict(
            code="UpdateNotReadyToInstall",
            message="No verified update is staged and ready to install. Check for and download an update first.",
        )

    install_dir = installed_executable_dir()
    if install_dir is None:
        raise conflict(
            code="UpdateRequiresPackagedBuild",
            message="Self-update is only available in a packaged Orch installation.",
        )
    helper_exe = install_dir / "OrchUpdaterHelper.exe"
    if not helper_exe.is_file():
        raise conflict(code="UpdaterHelperMissing", message="The updater helper is missing from this installation.")

    control_id = getattr(request.app.state, "instance_control_id", None)
    if not control_id:
        raise conflict(
            code="InstanceControlIdUnavailable",
            message="This instance has no control id to hand off to the updater helper.",
        )
    host = getattr(request.app.state, "orch_host", "127.0.0.1")
    port = getattr(request.app.state, "orch_port", 8765)

    try:
        installing: UpdateStateRecord = service.begin_install()
    except UpdateNotReadyError as exc:
        raise conflict(code="UpdateNotReadyToInstall", message=str(exc)) from None

    staged_path = Path(installing.staged_path)
    log_path = staged_path.parent / _INSTALLER_LOG_FILENAME
    argv = build_helper_argv(
        helper_exe, installer_path=staged_path, sha256=installing.staged_sha256, size=installing.staged_size,
        install_dir=install_dir, host=host, port=port, control_id=control_id, log_path=log_path,
    )
    subprocess.Popen(argv, close_fds=True)

    return UpdateInstallResponse(status=UpdateStatus.INSTALLING.value)
