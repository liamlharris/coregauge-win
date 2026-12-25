; CoreGauge-Setup.exe: per-user installer (no admin), also used for self-updates.
; Needs /DAppVersion=x.y.z /DAppExe=<CoreGauge.exe> /DAgentDir=<folder with CoreGaugeAgent.exe>
; /DPawnioDir=<folder filled by get_pawnio_modules.ps1>.
; src/update.rs runs it with /VERYSILENT /RELAUNCH=window|tray.
#define Root AddBackslash(SourcePath) + "..\.."

[Setup]
; Never change AppId: it is how a newer installer finds the existing install.
AppId={{8B5E9E0B-5D0C-4C55-9C7E-0F0B8B6C7A41}
AppName=CoreGauge
AppVersion={#AppVersion}
AppVerName=CoreGauge {#AppVersion}
AppPublisher=CoreGauge
AppPublisherURL=https://coregauge.app
AppSupportURL=https://coregauge.app/support.html
VersionInfoVersion={#AppVersion}
; Per-user and writable: settings live next to the app, and updates need no UAC prompt.
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\CoreGauge
DisableDirPage=yes
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputBaseFilename=CoreGauge-Setup
SetupIconFile={#Root}\ui\app-icon.ico
UninstallDisplayIcon={app}\CoreGauge.exe
UninstallDisplayName=CoreGauge
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
; StopProcesses below does this; Restart Manager cannot close a windowless agent.
CloseApplications=no

[Tasks]
Name: startup; Description: "Start CoreGauge when I sign in (in the tray)"; Check: FreshInstall
Name: desktopicon; Description: "Create a desktop shortcut"; Flags: unchecked; Check: FreshInstall

[InstallDelete]
; Modules a newer agent no longer ships must not linger.
Type: filesandordirs; Name: "{app}\pulse-agent\_internal"
; The agent's name before 1.1.1.
Type: files; Name: "{app}\pulse-agent\PulseAgent.exe"

[Files]
Source: "{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Root}\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "{#AgentDir}\*"; DestDir: "{app}\pulse-agent"; Flags: ignoreversion recursesubdirs createallsubdirs
; For CPU temperature (src/cputemp.rs). Not in the Store package, see packaging/README.md.
Source: "{#PawnioDir}\*"; DestDir: "{app}\pawnio"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\CoreGauge"; Filename: "{app}\CoreGauge.exe"
Name: "{userdesktop}\CoreGauge"; Filename: "{app}\CoreGauge.exe"; Tasks: desktopicon

[Registry]
; Same value the app's own "Start with Windows" switch writes (set_autostart in src/main.rs).
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "CoreGauge"; ValueData: """{app}\CoreGauge.exe"" --minimized"; Tasks: startup
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "PulseWin"; Flags: deletevalue; Tasks: startup

[Run]
Filename: "{app}\CoreGauge.exe"; Description: "Open CoreGauge"; Flags: nowait postinstall skipifsilent
Filename: "{app}\CoreGauge.exe"; Flags: nowait; Check: Relaunch('window')
Filename: "{app}\CoreGauge.exe"; Parameters: "--minimized"; Flags: nowait; Check: Relaunch('tray')

[UninstallDelete]
; Token, pairings, history and logs, like a Store uninstall.
Type: filesandordirs; Name: "{app}\pulse-agent"
Type: files; Name: "{app}\coregauge.json"
; Setup does not count the folder as its own when AdoptPairing created it.
Type: dirifempty; Name: "{app}"

[Code]
var
  IsFresh: Boolean;

function InitializeSetup: Boolean;
begin
  IsFresh := not FileExists(ExpandConstant('{localappdata}\Programs\CoreGauge\CoreGauge.exe'));
  Result := True;
end;

function FreshInstall: Boolean;
begin
  Result := IsFresh;
end;

function Relaunch(Mode: String): Boolean;
begin
  Result := WizardSilent and (CompareText(ExpandConstant('{param:RELAUNCH|}'), Mode) = 0);
end;

{ Keep the token and pairings of an older copy, so phones stay paired. }
procedure AdoptPairing(OldDir: String);
var
  NewDir: String;
begin
  NewDir := ExpandConstant('{app}\pulse-agent');
  if FileExists(NewDir + '\config.json') or not FileExists(OldDir + '\config.json') then
    exit;
  ForceDirectories(NewDir);
  CopyFile(OldDir + '\config.json', NewDir + '\config.json', True);
  CopyFile(OldDir + '\agent_id.json', NewDir + '\agent_id.json', True);
  CopyFile(OldDir + '\relay_secret.json', NewDir + '\relay_secret.json', True);
  CopyFile(OldDir + '\view_key.json', NewDir + '\view_key.json', True);
end;

{ Folder of our agent when Command runs it from source with Python, else ''. }
function SourceAgentDir(Command: String): String;
var
  P: Integer;
  Separator, Script, Name: String;
  Code: AnsiString;
begin
  Result := '';
  P := Pos('agent.py', Lowercase(Command));
  if P = 0 then
    exit;
  Script := Copy(Command, 1, P + 7);
  if Copy(Command, P + 8, 1) = '"' then
    Separator := '"'
  else
    Separator := ' ';
  while Pos(Separator, Script) > 0 do
    Delete(Script, 1, Pos(Separator, Script));
  Name := Lowercase(ExtractFileName(Script));
  if (Pos(':\', Script) <> 2) or ((Name <> 'agent.py') and (Name <> 'supervise_agent.py')) then
    exit;
  { Other programs have an agent.py too. }
  if LoadStringFromFile(ExtractFileDir(Script) + '\agent.py', Code) and (Pos('class PulseServer', String(Code)) > 0) then
    Result := ExtractFileDir(Script);
end;

{ Stop Windows from starting the old copy at sign-in, where it would take the
  port first and never be updated. Its script moves to the old copy's folder. }
procedure DisableOldAutostart(OldDir: String);
var
  Script: String;
  Text: AnsiString;
  Code: Integer;
begin
  Script := ExpandConstant('{userstartup}\PulseAgent.vbs');
  if LoadStringFromFile(Script, Text) and (Pos(Lowercase(OldDir + '\'), Lowercase(String(Text))) > 0) then
    RenameFile(Script, OldDir + '\PulseAgent.vbs.old');
  { Set up by FIX_FIREWALL.bat; does nothing when there is no such task. }
  Exec(ExpandConstant('{sys}\schtasks.exe'), '/Change /TN "PulseAgentSupervisor" /DISABLE', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

{ Stop copies of the agent run with Python, supervisor included. }
function StopSourceAgents(Wmi: Variant): Integer;
var
  Found, Proc: Variant;
  I, Count: Integer;
  Dir: String;
begin
  Result := 0;
  Found := Wmi.ExecQuery('SELECT * FROM Win32_Process WHERE Name LIKE ''python%''');
  Count := Found.Count;
  for I := 0 to Count - 1 do
  begin
    Proc := Found.ItemIndex(I);
    if VarIsNull(Proc.CommandLine) then
      continue;
    Dir := SourceAgentDir(Proc.CommandLine);
    if Dir = '' then
      continue;
    AdoptPairing(Dir);
    DisableOldAutostart(Dir);
    Result := Result + 1;
    try
      Proc.Terminate(0);
    except
      Log('Already gone: agent in ' + Dir);
    end;
  end;
end;

{ Stop CoreGauge and its agent. Returns how many were still running.
  Everywhere: include copies outside our folder, which would hold the agent's
  port. The Microsoft Store copy is always left alone. }
function StopOnce(Everywhere: Boolean): Integer;
var
  Locator, Wmi, Found, Proc: Variant;
  I, Count: Integer;
  Path: String;
begin
  Result := 0;
  Locator := CreateOleObject('WbemScripting.SWbemLocator');
  Wmi := Locator.ConnectServer('.', 'root\cimv2');
  Found := Wmi.ExecQuery('SELECT * FROM Win32_Process WHERE Name=''CoreGauge.exe'' OR Name=''CoreGaugeAgent.exe'' OR Name=''PulseAgent.exe''');
  Count := Found.Count;
  if Everywhere then
    Result := StopSourceAgents(Wmi);
  for I := 0 to Count - 1 do
  begin
    Proc := Found.ItemIndex(I);
    if VarIsNull(Proc.ExecutablePath) then
      continue;
    Path := Proc.ExecutablePath;
    if Pos('\windowsapps\', Lowercase(Path)) > 0 then
      continue;
    if Pos(Lowercase(ExpandConstant('{app}\')), Lowercase(Path)) <> 1 then
    begin
      if not Everywhere then
        continue;
      if CompareText(ExtractFileName(Path), 'CoreGauge.exe') <> 0 then
        AdoptPairing(ExtractFileDir(Path));
    end;
    Result := Result + 1;
    try
      Proc.Terminate(0);
    except
      Log('Already gone: ' + Path);
    end;
  end;
end;

function StopProcesses(Everywhere: Boolean): Boolean;
var
  Tries: Integer;
begin
  Result := True;
  try
    for Tries := 1 to 20 do
    begin
      if StopOnce(Everywhere) = 0 then
        exit;
      Sleep(500);
    end;
    Result := False;
  except
    Log('Could not list processes: ' + GetExceptionMessage);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not StopProcesses(IsFresh) then
    Result := 'CoreGauge is still running and could not be stopped. Quit it, then run this installer again.';
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
var
  Value: String;
  Code: Integer;
begin
  if Step <> usUninstall then
    exit;
  StopProcesses(False);
  { Set up by the app as administrator, so removing it takes one too. }
  if DirExists(ExpandConstant('{commonpf64}\CoreGauge CPU temperature')) then
    ShellExec('runas', ExpandConstant('{app}\CoreGauge.exe'), '--remove-cpu-temp', '', SW_HIDE, ewWaitUntilTerminated, Code);
  { The app's own switch may have written this after setup ran. }
  if RegQueryStringValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'CoreGauge', Value)
    and (Pos(Lowercase(ExpandConstant('{app}\')), Lowercase(Value)) > 0) then
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'CoreGauge');
end;
