#ifndef Wersja
  #define Wersja "1.0"
#endif

[Setup]
AppId={{FB074A13-8733-4938-9C25-8F91324FDAB8}
AppName=Konwerter filmów
AppVersion={#Wersja}
AppVerName=Konwerter filmów {#Wersja}
DefaultDirName={autopf}\Konwerter Filmow
DefaultGroupName=Konwerter filmów
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=Output
OutputBaseFilename=Konwerter_Filmow_Instalator
SetupIconFile=ikona.ico
UninstallDisplayIcon={app}\Konwerter_Filmow.exe
UninstallDisplayName=Konwerter filmów
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Languages]
Name: "polish"; MessagesFile: "compiler:Languages\Polish.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\Konwerter_Filmow\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Konwerter filmów"; Filename: "{app}\Konwerter_Filmow.exe"
Name: "{autodesktop}\Konwerter filmów"; Filename: "{app}\Konwerter_Filmow.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Konwerter_Filmow.exe"; Description: "Uruchom Konwerter filmów"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Konwerter_Filmow.exe"; Flags: nowait; Check: WizardSilent
