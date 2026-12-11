; WinResMon インストーラー定義（Inno Setup 6）
; GitHub Actions から: ISCC.exe /DMyAppVersion=1.2.3 installer.iss
; 事前に PyInstaller で dist\WinResMon\ が作られている必要があります

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#define MyAppName "WinResMon"
#define MyAppExeName "WinResMon.exe"

[Setup]
AppId={{6C3B7E2A-9D41-4F2B-8A57-1E0D5C9B7A31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=shaekman
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; 常に「自分だけ」にインストール（管理者権限・UAC 確認は不要）
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=Output
OutputBaseFilename=WinResMon-Setup-{#MyAppVersion}
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "japanese"; MessagesFile: "compiler:Languages\Japanese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "dist\WinResMon\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{#MyAppName}（ブラウザで開く）"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--browser"
Name: "{group}\{#MyAppName}（管理者として起動）"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--elevate"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

; スナップショット（%LOCALAPPDATA%\WinResMon）はアンインストール後も残します。
; 不要なら手動でフォルダを削除してください。

[Code]
// ---------------------------------------------------------------------------
// 前のバージョンが入っていれば、インストールの前に自動でアンインストールする。
// %LOCALAPPDATA%\WinResMon のデータ（スナップショット・通信の記録・設定）は消えない。
// ---------------------------------------------------------------------------
const
  UninstKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{6C3B7E2A-9D41-4F2B-8A57-1E0D5C9B7A31}_is1';

var
  PrevFound: Boolean;
  PrevRoot: Integer;
  PrevCmd, PrevVer: String;

function FindPrevious(): Boolean;
var
  Roots: array[0..2] of Integer;
  i: Integer;
begin
  Result := False;
  // 通常は「自分だけ」インストール（HKCU）。古い開発版は全ユーザー（HKLM）の場合がある
  Roots[0] := HKCU; Roots[1] := HKLM64; Roots[2] := HKLM32;
  for i := 0 to 2 do
  begin
    if (Roots[i] <> HKLM64) or IsWin64 then
    begin
      if RegQueryStringValue(Roots[i], UninstKey, 'UninstallString', PrevCmd) then
      begin
        if not RegQueryStringValue(Roots[i], UninstKey, 'DisplayVersion', PrevVer) then
          PrevVer := '不明';
        PrevRoot := Roots[i];
        Result := True;
        Exit;
      end;
    end;
  end;
end;

function InitializeSetup(): Boolean;
begin
  PrevFound := FindPrevious();
  if PrevFound then
    Log('WRM: previous version ' + PrevVer + ' found: ' + PrevCmd)
  else
    Log('WRM: no previous version found');
  Result := True;
end;

function IsAppRunning(): Boolean;
var
  RC: Integer;
  Tmp: String;
  S: AnsiString;
begin
  Result := False;
  Tmp := ExpandConstant('{tmp}\wrm_tasklist.txt');
  if Exec(ExpandConstant('{cmd}'), '/C tasklist /FI "IMAGENAME eq {#MyAppExeName}" /NH > "' + Tmp + '"',
          '', SW_HIDE, ewWaitUntilTerminated, RC) then
    if LoadStringFromFile(Tmp, S) then
      Result := Pos(Lowercase('{#MyAppExeName}'), Lowercase(String(S))) > 0;
end;

procedure StopApp();
var
  RC, i: Integer;
begin
  // まず普通に閉じる（ウィンドウを閉じるのと同じ）。終わらなければ強制終了
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, RC);
  for i := 1 to 10 do
  begin
    if not IsAppRunning() then Break;
    Sleep(500);
  end;
  if IsAppRunning() then
    Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, RC);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM WinResMonNetAgent.exe', '', SW_HIDE, ewWaitUntilTerminated, RC);
  Sleep(1000);
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo,
  MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
begin
  Result := '';
  if PrevFound then
    Result := '前のバージョン:' + NewLine + Space + PrevVer +
              '（インストールの前に自動でアンインストールします。スナップショットなどのデータは残ります）' + NewLine + NewLine;
  if MemoDirInfo <> '' then Result := Result + MemoDirInfo + NewLine + NewLine;
  if MemoGroupInfo <> '' then Result := Result + MemoGroupInfo + NewLine + NewLine;
  if MemoTasksInfo <> '' then Result := Result + MemoTasksInfo + NewLine + NewLine;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  RC, i: Integer;
begin
  Result := '';
  if not PrevFound then Exit;

  if IsAppRunning() then
  begin
    if SuppressibleMsgBox('起動中の WinResMon を終了してから、前のバージョン（' + PrevVer + '）をアンインストールします。' + #13#10 +
                          '保存していない通信の記録は失われます。続けますか？',
                          mbConfirmation, MB_OKCANCEL, IDOK) <> IDOK then
    begin
      Result := 'インストールを中止しました。WinResMon を終了してから、もう一度実行してください。';
      Exit;
    end;
    Log('WRM: stopping running app');
    StopApp();
    if IsAppRunning() then
    begin
      Result := 'WinResMon を終了できませんでした（管理者として実行中の可能性があります）。' + #13#10 +
                'WinResMon のウィンドウを閉じてから、もう一度インストールしてください。';
      Exit;
    end;
  end;

  // ShellExec なら、全ユーザー向けの古い版（管理者権限が必要）でも UAC の確認を出して実行できる
  if ShellExec('', RemoveQuotes(PrevCmd), '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART', '',
               SW_HIDE, ewWaitUntilTerminated, RC) then
    Log('WRM: uninstaller exit code ' + IntToStr(RC))
  else
    Log('WRM: could not start uninstaller, error ' + IntToStr(RC));

  // アンインストーラーは自分の複製を作って動き、最後に unins000.exe 自体を消す。
  // 登録が消えたあとも後片付けが続くので、旧アンインストーラーのファイルが消えるまで待つ
  // （待たないと、新しくインストールしたアンインストーラーまで消されてしまう）
  for i := 1 to 120 do
  begin
    if (not RegValueExists(PrevRoot, UninstKey, 'UninstallString')) and
       (not FileExists(RemoveQuotes(PrevCmd))) then Break;
    Sleep(500);
  end;
  Sleep(1500);
  if FileExists(RemoveQuotes(PrevCmd)) then
    Log('WRM: old uninstaller file still exists: ' + PrevCmd);

  if RegValueExists(PrevRoot, UninstKey, 'UninstallString') then
  begin
    Log('WRM: previous version is still registered');
    if SuppressibleMsgBox('前のバージョンを自動でアンインストールできませんでした。' + #13#10 +
                          'このまま上書きでインストールを続けますか？',
                          mbError, MB_YESNO, IDYES) <> IDYES then
      Result := 'インストールを中止しました。「設定 → アプリ」から WinResMon をアンインストールしてから、もう一度実行してください。';
  end
  else
    Log('WRM: previous version removed');
end;
