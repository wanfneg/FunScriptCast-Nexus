; Rust 版安装包（无 Python 运行时）
; 由 build\build_rust.ps1 调用：ISCC /DMyAppVersion=... /DStageDir=<dist> nexus-rust.iss
;
; 与 Python 版 setup.iss 的差异：
;   · 不再安装 runtime\（Python 嵌入运行时）与 vision-runtime\
;   · 本安装包只带 Rust 宿主、ui-legacy、ffmpeg/ffprobe；不再随包携带 AI 字幕/视觉识别/翻译等模型及运行时、adb

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif
#ifndef StageDir
  #define StageDir "..\..\artifacts\app-rust"
#endif

#define MyAppName "FunScriptCast-Nexus"
; 显示名与 Python 版相同：两版共用安装目录与快捷方式名，便于覆盖升级
#define MyDisplayName "FunScriptCast-Nexus"
#define MyAppExeName "FunScriptCast-Nexus.exe"
#define MyAppPublisher "FunScriptCast-Nexus"

[Setup]
AppId={{8F3C1D42-5B7A-4E19-9C2D-7A1B6E4F0C31}
AppName={#MyDisplayName}
SetupIconFile=..\..\tools\icon.ico
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
; 免管理员安装（对齐 Python 版 setup.iss）：装进当前用户目录，不需要 UAC 提权
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\..\artifacts\installer-rust
OutputBaseFilename={#MyAppName}-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
; 安装/卸载前关掉正在跑的宿主，否则文件被占用
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\{#MyAppExeName}

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[InstallDelete]
; 从 Python 版或旧版 Rust 升级时，清掉旧运行时，以及已剥离的三模块
; （AI 字幕 / 视觉识别 / 翻译 / adb 文件同步）残留的运行时、模型、工具与私有配置。
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\vision-runtime"
Type: filesandordirs; Name: "{app}\ui"
Type: filesandordirs; Name: "{app}\vendor\vision"
Type: filesandordirs; Name: "{app}\vendor\audiocpp"
Type: filesandordirs; Name: "{app}\vendor\llama"
Type: filesandordirs; Name: "{app}\vendor\llama-vulkan"
Type: filesandordirs; Name: "{app}\runtime\ort"
Type: filesandordirs; Name: "{app}\tools\adb"
Type: filesandordirs; Name: "{app}\var\data\subtitle_config.json"

[Files]
Source: "{#StageDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
; 外部工具：ffmpeg/ffprobe 用于媒体库时长/缩略图（放 {app} 根，Windows 优先从 exe 目录找）
Source: "{#StageDir}\ffmpeg.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\ffprobe.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\version.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\README.md"; DestDir: "{app}"; Flags: ignoreversion; Check: FileExistsAtPath('{#StageDir}\README.md')
Source: "{#StageDir}\ui-legacy\*"; DestDir: "{app}\ui-legacy"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{app}\var\data"
Name: "{app}\var\logs"
Name: "{app}\var\run"

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
; 桌面快捷方式名加后缀：与 Python 版同名快捷方式会同位覆盖（Python 版桌面名不带后缀）
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务:"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 界面下载的更新包与交接日志，卸载时一并清掉；var 下的设置、日志等用户数据保留不清。
Type: filesandordirs; Name: "{app}\var\data\update"

[UninstallRun]
; 开机自启动键必须删：残留会导致卸载后每次开机报"找不到程序"
Filename: "reg.exe"; Parameters: "delete ""Software\Microsoft\Windows\CurrentVersion\Run"" /v ""FunScriptCast-Nexus"" /f"; Flags: runhidden; RunOnceId: "DelAutostart"

[Code]
{ 可选文件的存在性判断：README 不是每次都有，
  没有就跳过对应条目，而不是让 ISCC 报"源文件不存在"。 }
function FileExistsAtPath(Path: String): Boolean;
begin
  Result := FileExists(Path);
end;
