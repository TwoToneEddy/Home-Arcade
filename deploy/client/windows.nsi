Unicode true
Name "Home Arcade"
OutFile "${OUT}"
Icon "${ICON}"
UninstallIcon "${ICON}"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\Home Arcade"
SetCompressor /SOLID lzma
!include "MUI2.nsh"
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchClient
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Function LaunchClient
  Exec '"$INSTDIR\runtime\pythonw.exe" -m homearcade.client'
FunctionEnd

Section
  ; Remove the previous version's files, so none of them are left behind.
  RMDir /r "$INSTDIR\runtime"
  SetOutPath "$INSTDIR\runtime"
  File /r "${RUNTIME}/*"
  SetOutPath "$INSTDIR"
  File /oname=HomeArcade.ico "${ICON}"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateShortcut "$SMPROGRAMS\Home Arcade.lnk" "$INSTDIR\runtime\pythonw.exe" "-m homearcade.client" "$INSTDIR\HomeArcade.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\HomeArcade" "DisplayName" "Home Arcade"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\HomeArcade" "DisplayIcon" "$INSTDIR\HomeArcade.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\HomeArcade" "UninstallString" '"$INSTDIR\Uninstall.exe"'
SectionEnd

Section "Uninstall"
  Delete "$SMPROGRAMS\Home Arcade.lnk"
  RMDir /r "$INSTDIR\runtime"
  Delete "$INSTDIR\HomeArcade.ico"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\HomeArcade"
SectionEnd
