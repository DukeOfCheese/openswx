; Inno Setup script: a Windows installer for the PyInstaller build (dist\openswx).
; Build:  .venv\Scripts\python packaging\build.py   (the app, the launchers, then ISCC on this script)
; Output: dist\openswx-setup-<version>.exe
; Installs per user. The install folder ({userpf}\openswx by default) holds only two small launchers
; (packaging\launcher.cs, compiled by build.py into build-new\launcher); the PyInstaller runtime (its exe and
; _internal) goes to %LOCALAPPDATA%\openswx\runtime, which the launchers find through
; HKCU\Software\openswx\RuntimeDir. The launchers are for the command line (the folder goes on PATH); the
; shortcuts, the post-install launch and the file types start the runtime's openswx.exe directly, so the app
; still opens if a launcher is missing (an antivirus can quarantine a small unsigned launcher, and Windows then
; hides a shortcut whose target is gone, leaving only "Uninstall openswx"). Adds Start menu / optional desktop
; shortcuts and the same file associations as `openswx-cli register-file-types`, each behind its own task:
; .oswprt / .oswasm / .oswdrw open in openswx; it is offered in "Open with" for STEP / IGES / Parasolid files and,
; only when the unticked SOLIDWORKS task is chosen, for .sldprt / .sldasm / .slddrw (issue #49). Other programs'
; types are offered through Applications\openswx.exe\SupportedTypes only: nothing is written under their keys and
; their default program is never changed. Uninstall removes all of it, and resets a per-user default (Explorer's
; UserChoice) that still points at openswx, so the type goes back to the program that had it before ([Code]).

#define AppName "openswx"
#ifndef AppVersion
  #define AppVersion "0.8.0"
#endif
#define SourceDir "..\dist\openswx"
#define LauncherDir "..\build-new\launcher"
#define RuntimeDir "{localappdata}\openswx\runtime"

[Setup]
AppId={{8C5E1E42-3F7B-4C1A-9B8E-0A5D2F7C61B3}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=openswx contributors
DefaultDirName={userpf}\{#AppName}
DefaultGroupName={#AppName}
; per user: the runtime lives in this user's AppData
PrivilegesRequired=lowest
UninstallFilesDir={#RuntimeDir}\uninstall
ChangesAssociations=yes
; (the optional PATH entry: open terminals see it after the installer tells Windows)
ChangesEnvironment=yes
OutputDir=..\dist
OutputBaseFilename=openswx-setup-{#AppVersion}
SetupIconFile=openswx.ico
UninstallDisplayIcon={#RuntimeDir}\openswx.exe
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "assoc"; Description: "Open openswx files (.oswprt, .oswasm, .oswdrw) with openswx"; GroupDescription: "File associations:"
Name: "assoccad"; Description: "Offer openswx in ""Open with"" for STEP, IGES and Parasolid files (their default program is not changed)"; GroupDescription: "File associations:"
Name: "assocsw"; Description: "Offer openswx in ""Open with"" for SOLIDWORKS files (.sldprt, .sldasm, .slddrw); SOLIDWORKS stays the default program"; GroupDescription: "File associations:"; Flags: unchecked
Name: "addtopath"; Description: "Add openswx to PATH (so ""openswx-cli"" works in a terminal, e.g. ""openswx-cli token"")"; GroupDescription: "Command line:"

[InstallDelete]
; an upgrade replaces the runtime as a whole (no stale modules from the previous version)
Type: filesandordirs; Name: "{#RuntimeDir}\_internal"

[Files]
Source: "{#LauncherDir}\openswx.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#LauncherDir}\openswx-cli.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "..\NOTICE"; DestDir: "{app}"; DestName: "NOTICE.txt"; Flags: ignoreversion
; (the two at the top of the app folder are for the portable zip; packages' own licence files deeper down stay)
Source: "{#SourceDir}\*"; Excludes: "\LICENSE.txt,\NOTICE.txt"; DestDir: "{#RuntimeDir}"; Flags: ignoreversion recursesubdirs createallsubdirs

[UninstallDelete]
Type: filesandordirs; Name: "{#RuntimeDir}"

[Icons]
Name: "{group}\openswx"; Filename: "{#RuntimeDir}\openswx.exe"
Name: "{group}\Uninstall openswx"; Filename: "{uninstallexe}"
Name: "{autodesktop}\openswx"; Filename: "{#RuntimeDir}\openswx.exe"; Tasks: desktopicon

[Registry]
; the install folder (openswx-cli.exe) on this user's PATH, once; removed again by the uninstaller ([Code])
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; ValueData: "{olddata};{app}"; Check: NeedsAddPath(ExpandConstant('{app}')); Tasks: addtopath
; where the launchers find the runtime
Root: HKCU; Subkey: "Software\openswx"; ValueType: string; ValueName: "RuntimeDir"; ValueData: "{#RuntimeDir}"; Flags: uninsdeletekey
; openswx's own formats
Root: HKA; Subkey: "Software\Classes\.oswprt"; ValueType: string; ValueName: ""; ValueData: "openswx.Part"; Flags: uninsdeletevalue uninsdeletekeyifempty; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Part"; ValueType: string; ValueName: ""; ValueData: "openswx Part"; Flags: uninsdeletekey; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Part\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"",0"; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Part\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"" ""%1"""; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.oswasm"; ValueType: string; ValueName: ""; ValueData: "openswx.Assembly"; Flags: uninsdeletevalue uninsdeletekeyifempty; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Assembly"; ValueType: string; ValueName: ""; ValueData: "openswx Assembly"; Flags: uninsdeletekey; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Assembly\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"",0"; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Assembly\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"" ""%1"""; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.oswdrw"; ValueType: string; ValueName: ""; ValueData: "openswx.Drawing"; Flags: uninsdeletevalue uninsdeletekeyifempty; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Drawing"; ValueType: string; ValueName: ""; ValueData: "openswx Drawing"; Flags: uninsdeletekey; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Drawing\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"",0"; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\openswx.Drawing\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"" ""%1"""; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.oswprt\OpenWithProgids"; ValueType: string; ValueName: "openswx.Part"; ValueData: ""; Flags: uninsdeletevalue uninsdeletekeyifempty; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.oswasm\OpenWithProgids"; ValueType: string; ValueName: "openswx.Assembly"; ValueData: ""; Flags: uninsdeletevalue uninsdeletekeyifempty; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.oswdrw\OpenWithProgids"; ValueType: string; ValueName: "openswx.Drawing"; ValueData: ""; Flags: uninsdeletevalue uninsdeletekeyifempty; Tasks: assoc
; openswx as a program ("Open with" lists it for exactly its SupportedTypes; without that list it would be
; offered for every type). Other programs' types are named only here: nothing is written under .sldasm etc.
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "openswx"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"",0"
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{#RuntimeDir}\openswx.exe"" ""%1"""
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".oswprt"; ValueData: ""
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".oswasm"; ValueData: ""
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".oswdrw"; ValueData: ""
; STEP / IGES / Parasolid (task assoccad, ticked by default; their default program is left alone)
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".step"; ValueData: ""; Tasks: assoccad
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".stp"; ValueData: ""; Tasks: assoccad
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".igs"; ValueData: ""; Tasks: assoccad
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".iges"; ValueData: ""; Tasks: assoccad
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".x_t"; ValueData: ""; Tasks: assoccad
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".x_b"; ValueData: ""; Tasks: assoccad
; SOLIDWORKS files: only when the user ticks task assocsw (unticked by default; SOLIDWORKS stays the default)
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".sldprt"; ValueData: ""; Tasks: assocsw
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".sldasm"; ValueData: ""; Tasks: assocsw
Root: HKA; Subkey: "Software\Classes\Applications\openswx.exe\SupportedTypes"; ValueType: string; ValueName: ".slddrw"; ValueData: ""; Tasks: assocsw

[Run]
Filename: "{#RuntimeDir}\openswx.exe"; Description: "{cm:LaunchProgram,openswx}"; Flags: nowait postinstall skipifsilent

[Code]
// the user's PATH (HKCU\Environment) already holds `dir`?
function NeedsAddPath(Dir: string): Boolean;
var
  Paths: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', Paths) then
  begin
    Result := True;
    exit;
  end;
  Result := Pos(';' + Uppercase(Dir) + ';', ';' + Uppercase(Paths) + ';') = 0;
end;

const
  FileExts = 'Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\';
  NeutralTypes = '.step,.stp,.igs,.iges,.x_t,.x_b';
  SolidworksTypes = '.sldprt,.sldasm,.slddrw';
  OwnTypes = '.oswprt,.oswasm,.oswdrw';

// a ProgID openswx registers (or Windows' name for the program itself)?
function IsOurProgId(ProgId: string): Boolean;
begin
  ProgId := Lowercase(ProgId);
  Result := (ProgId = 'openswx.file') or (ProgId = 'applications\openswx.exe') or (ProgId = 'openswx.part')
    or (ProgId = 'openswx.assembly') or (ProgId = 'openswx.drawing');
end;

procedure DeleteKeyIfEmpty(Key: string);
var
  Names: TArrayOfString;
begin
  if not RegKeyExists(HKEY_CURRENT_USER, Key) then
    exit;
  if RegGetSubkeyNames(HKEY_CURRENT_USER, Key, Names) and (GetArrayLength(Names) > 0) then
    exit;
  if RegGetValueNames(HKEY_CURRENT_USER, Key, Names) and (GetArrayLength(Names) > 0) then
    exit;
  RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, Key);
end;

// Take openswx off one extension: the "Open with" entry openswx 0.5.0 wrote under the type's own key (and the
// key, if that left it empty), the entry Explorer copied into its own list, and, with ResetChoice, the user's
// default when it points at openswx, so the type opens with the program registered for it before.
procedure CleanType(Ext: string; ResetChoice: Boolean);
var
  ProgId: string;
begin
  RegDeleteValue(HKEY_CURRENT_USER, 'Software\Classes\' + Ext + '\OpenWithProgids', 'openswx.File');
  DeleteKeyIfEmpty('Software\Classes\' + Ext + '\OpenWithProgids');
  DeleteKeyIfEmpty('Software\Classes\' + Ext);
  RegDeleteValue(HKEY_CURRENT_USER, FileExts + Ext + '\OpenWithProgids', 'openswx.File');
  if ResetChoice and RegQueryStringValue(HKEY_CURRENT_USER, FileExts + Ext + '\UserChoice', 'ProgId', ProgId)
     and IsOurProgId(ProgId) then
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, FileExts + Ext + '\UserChoice');
end;

// CleanType for each extension in a comma-separated list; with Supported, also drops it from openswx's own
// SupportedTypes (an earlier install's task that is now unticked)
procedure CleanTypes(List: string; ResetChoice, Supported: Boolean);
var
  P: Integer;
  Ext: string;
begin
  List := List + ',';
  while List <> '' do
  begin
    P := Pos(',', List);
    Ext := Copy(List, 1, P - 1);
    Delete(List, 1, P);
    CleanType(Ext, ResetChoice);
    if Supported then
      RegDeleteValue(HKEY_CURRENT_USER, 'Software\Classes\Applications\openswx.exe\SupportedTypes', Ext);
  end;
end;

// install / upgrade: remove what openswx 0.5.0 wrote under other programs' types (issue #49). For a type whose
// task is unticked, openswx also comes off its "Open with" list, and a default still pointing at openswx goes
// back to the program registered for the type (SOLIDWORKS for .sldasm).
procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep <> ssPostInstall then
    exit;
  RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\Classes\openswx.File');
  CleanTypes(SolidworksTypes, not WizardIsTaskSelected('assocsw'), not WizardIsTaskSelected('assocsw'));
  CleanTypes(NeutralTypes, not WizardIsTaskSelected('assoccad'), not WizardIsTaskSelected('assoccad'));
end;

// uninstall: take every openswx file association off (all types, whatever was ticked) and the install folder
// off the user's PATH again (other entries are left as they are)
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Paths, Dir: string;
  P: Integer;
begin
  if CurUninstallStep <> usPostUninstall then
    exit;
  RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, 'Software\Classes\openswx.File');
  CleanTypes(SolidworksTypes, True, False);
  CleanTypes(NeutralTypes, True, False);
  CleanTypes(OwnTypes, True, False);
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', Paths) then
    exit;
  Dir := ExpandConstant('{app}');
  P := Pos(';' + Uppercase(Dir) + ';', ';' + Uppercase(Paths) + ';');
  if P = 0 then
    exit;
  // P is the position of Dir in ';' + Paths: remove it with its separator
  Paths := ';' + Paths + ';';
  Delete(Paths, P, Length(Dir) + 1);
  if (Length(Paths) > 0) and (Paths[1] = ';') then
    Delete(Paths, 1, 1);
  if (Length(Paths) > 0) and (Paths[Length(Paths)] = ';') then
    Delete(Paths, Length(Paths), 1);
  RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', Paths);
end;
