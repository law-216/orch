; Phase 4B M7 -- Inno Setup script for Orch's per-user Windows installer.
;
; SIGNING: M7 only creates a signing SEAM (the `SignTool=` directive
; below, commented out) -- there is no purchased code-signing certificate
; yet and this script never establishes an unsafe permanent
; signing-password-via-command-line design. This produces an UNSIGNED
; build; [Code]'s InitializeWizard below labels that honestly in the
; wizard UI itself rather than silently shipping an unsigned installer
; that looks signed. A future milestone that adds real signing only needs
; to uncomment `SignTool=` and pass a tool that reads its credential from
; a secure store/CI secret -- never a plaintext password on this file's
; own command line.
;
; PER-USER, NO ADMIN REQUIRED: `PrivilegesRequired=lowest` + an
; `{localappdata}`-rooted `DefaultDirName` -- this installer never asks
; for elevation and never writes outside the current user's own profile.
;
; NEVER DELETES USER DATA: this script contains no [UninstallDelete]
; entries and never references `ORCH_HOME`/`%LOCALAPPDATA%\Orch`
; (the user-data directory `orch.user_dirs.get_orch_home` resolves,
; DELIBERATELY separate from `{app}`, this installer's own program-files
; directory) anywhere. Uninstalling removes only the files THIS installer
; itself copied under `{app}` -- projects, provider-settings.json, the
; project registry, and Windows Credential Manager entries all survive an
; uninstall or upgrade untouched. See this milestone's "ORCH_HOME remains
; outside installation directory" / "installer never deletes user
; projects/settings/credentials normally" requirements.

#define MyAppName "Orch"
#define MyAppVersion "0.1.1"
#define MyAppPublisher "Orch"
#define MyAppExeName "OrchLauncher.exe"
#define MyCliExeName "Orch.exe"
; Stable across releases so Inno Setup recognizes an upgrade-in-place
; (same install location, same Start Menu entries) rather than a fresh
; install -- generated once for Orch, never regenerated per-build.
#define MyAppId "{B8B6D8B0-6C7A-4B6D-9F0B-3E6C9B8C7A11}"

[Setup]
AppId={{#MyAppId}}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=commandline
OutputDir=Output
OutputBaseFilename=OrchSetup-{#MyAppVersion}-unsigned
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; No purchased certificate yet -- see this file's top-of-file "SIGNING"
; comment. Left commented out deliberately, not deleted, so the seam is
; visible to the next milestone that adds real signing.
; SignTool=orchsign $f
UninstallDisplayIcon={app}\{#MyCliExeName}
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
; The entire onedir bundle produced by build-windows.ps1 -- Orch.exe,
; OrchLauncher.exe, and the shared _internal\ payload (including bundled
; web\dist -- see orch.spec's "RESOURCE LAYOUT CONTRACT"). Recursive,
; whole-directory copy so nothing in that bundle is hand-enumerated (and
; therefore possibly forgotten) here.
Source: "..\dist\Orch\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
; Start Menu launcher -- the browser-backed, windowed entry point (see
; orch.launcher's module docstring). No tray icon, no second UI toolkit.
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
; Explicit, graceful "Quit Orch" action (see this milestone's requirement
; "explicit graceful Quit Orch") -- runs `Orch.exe stop`, the SAME
; loopback-only, control-id-gated shutdown route `orch stop` always uses
; (see orch.api.routes.system / orch.instance_lock) -- never a raw
; process kill. `runminimized` keeps the console CLI's own brief output
; from stealing focus; it does not suppress the window entirely (Inno
; Setup shortcuts have no fully-hidden console option), which is an
; accepted, documented limitation for this milestone -- no updater/tray
; work is in scope to build a nicer wrapper for this yet.
Name: "{group}\Quit Orch"; Filename: "{app}\{#MyCliExeName}"; Parameters: "stop"; Flags: runminimized
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: postinstall nowait skipifsilent

[Code]
// Graceful pre-upgrade stop: if a previous install's Orch.exe is already
// running, its onedir files (Orch.exe/OrchLauncher.exe/_internal\*) would
// otherwise be locked and unwritable when this installer tries to
// overwrite them during an upgrade. This calls the SAME graceful
// `orch stop` path as the "Quit Orch" shortcut -- never TerminateProcess
// or any other forceful kill -- and simply lets it finish (or time out
// harmlessly against `orch stop`'s own bounded wait) before file copy
// begins. A no-op, and never an error, when nothing is running yet
// (`orch stop` itself reports "not running" and exits cleanly) or on a
// first-ever install (the exe does not exist yet).
procedure GracefullyStopExistingInstance();
var
  ExistingCli: String;
  ResultCode: Integer;
begin
  ExistingCli := ExpandConstant('{app}\{#MyCliExeName}');
  if FileExists(ExistingCli) then
  begin
    Exec(ExistingCli, 'stop', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  GracefullyStopExistingInstance();
  Result := '';
end;

procedure InitializeWizard();
begin
  // Honest, visible labeling of the unsigned build -- see this file's
  // top-of-file "SIGNING" comment. Never presented as though it were
  // signed.
  WizardForm.WelcomeLabel2.Caption :=
    WizardForm.WelcomeLabel2.Caption + #13#10#13#10 +
    'This is an UNSIGNED private-beta build of Orch. Windows SmartScreen ' +
    'may warn that the publisher could not be verified -- this is expected ' +
    'until a future release adds code signing.';
end;
