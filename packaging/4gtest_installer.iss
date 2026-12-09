; 4Gtest 1.38 Inno Setup 6 安装脚本
; 编译：
;   ISCC.exe /DAppVersion=1.38 /DAppVersion4=1.38.0.0 packaging\4gtest_installer.iss
; 说明：
;   * 按当前用户安装，不请求管理员权限；
;   * 只替换程序文件，不打包数据库/日志/照片/gui.ini；
;   * 卸载时保留运行数据，避免误删现场勘察成果。

#define AppName "4G 射频信号全量采集工具"
#define AppShortName "4Gtest"
#ifndef AppVersion
  #define AppVersion "1.38"
#endif
#ifndef AppVersion4
  #define AppVersion4 "1.38.0.0"
#endif
#define AppPublisher "4Gtest contributors"
#define AppCopyright "Copyright (C) 2026 4Gtest contributors"

[Setup]
AppId={{48F7BB91-2905-4C47-A5A3-47B569B9369A}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppCopyright={#AppCopyright}
VersionInfoVersion={#AppVersion4}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} 安装程序
VersionInfoProductName={#AppName}
DefaultDirName={localappdata}\Programs\{#AppShortName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename={#AppShortName}-Setup-{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
UsePreviousAppDir=yes
CloseApplications=yes
RestartApplications=no
ChangesAssociations=no
ChangesEnvironment=no
CreateUninstallRegKey=yes
Uninstallable=yes
UninstallDisplayIcon={app}\{#AppShortName}.exe
LicenseFile=EULA.txt

[Languages]
Name: "chinesesimplified"; MessagesFile: ".\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
; onedir 应用目录（含 _internal 下的 Python/Qt/PDFium/adb/APK/schema）
Source: "..\dist\{#AppShortName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

; 把许可与说明额外放到 {app}\docs，方便开始菜单直接打开
Source: "EULA.txt"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "README-Windows.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "INNO_CHINESE_LICENSE.txt"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\COPYRIGHT"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\THIRD_PARTY_NOTICES.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\DISCLAIMER.md"; DestDir: "{app}\docs"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppShortName}.exe"; WorkingDir: "{app}"
Name: "{group}\用户协议"; Filename: "{app}\docs\EULA.txt"
Name: "{group}\安装与使用说明"; Filename: "{app}\docs\README-Windows.md"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\{#AppShortName}.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppShortName}.exe"; Description: "启动 {#AppName}"; Flags: nowait postinstall skipifsilent
