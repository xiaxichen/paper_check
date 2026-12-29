; Internal trial installer, Windows 11 AMD64. All writes are per-user.
; Build files are generated from the exact hashed staging tree (release.py).
Unicode true
RequestExecutionLevel user
ManifestSupportedOS all
ManifestDPIAware true
SetCompressor /FINAL lzma
SetCompressorDictSize 16
SetDatablockOptimize on
CRCCheck force
ShowInstDetails show
ShowUninstDetails show
SetOverwrite off
Name "文档自查"
Caption "文档自查 · Windows 安装程序"
BrandingText "文档自查　/　Windows 11 x64　/　试装版 1020"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\Papercheck"
VIProductVersion "1.0.1020.0"
VIAddVersionKey /LANG=2052 "ProductName" "文档自查"
VIAddVersionKey /LANG=2052 "FileDescription" "文档自查 Windows 个人试装版"
VIAddVersionKey /LANG=2052 "ProductVersion" "1.0.1020.0"
VIAddVersionKey /LANG=2052 "FileVersion" "1.0.1020.0"
VIAddVersionKey /LANG=2052 "LegalCopyright" "Papercheck · 内部试用"

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "WinVer.nsh"
!include "Win\COM.nsh"
!include "FileFunc.nsh"
!define UNKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Local.Papercheck.Desktop"
!define PROTO "Software\Classes\papercheck-review"
!define WV2 "Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
!define EXE "Papercheck.exe"
!define VERSION "1.0.1020"
!define PRODUCTID "Local.Papercheck.Desktop"
!define MUI_ICON "..\..\desktop\windows\Papercheck.ico"
!define MUI_UNICON "..\..\desktop\windows\Papercheck.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "安装文档自查"
!ifdef WITH_WEBVIEW
!define MUI_WELCOMEPAGE_TEXT "Windows 11 x64  内部试装版 1020$\r$\n$\r$\n本程序将安装在当前账户中，并创建开始菜单入口。已包含审稿环境和本机文字识别模型。$\r$\n$\r$\n如缺少 WebView2，将使用随包的微软离线安装器。请先确认具备 VC++ x64 运行库。$\r$\n$\r$\n建议先退出旧版。重装会保留个人项目、历史记录与模型设置。"
!else
!define MUI_WELCOMEPAGE_TEXT "Windows 11 x64  内部试装版 1020$\r$\n$\r$\n适用于已具备 WebView2 和 VC++ x64 运行库的电脑。包含审稿环境和本机文字识别模型。$\r$\n$\r$\n本程序只安装到当前账户，并创建开始菜单入口。建议先退出旧版。重装会保留个人项目、历史记录与模型设置。"
!endif
!define MUI_FINISHPAGE_TITLE "安装已完成"
!define MUI_FINISHPAGE_TEXT "$FinishText"
!define MUI_FINISHPAGE_TEXT_LARGE
!define MUI_FINISHPAGE_RUN "$INSTDIR\PapercheckCheck.exe"
!define MUI_FINISHPAGE_RUN_TEXT "运行本机自检（使用合成稿）"
!define MUI_FINISHPAGE_SHOWREADME "$INSTDIR\欢迎使用.html"
!define MUI_FINISHPAGE_SHOWREADME_TEXT "打开快速使用说明"
!define MUI_FINISHPAGE_SHOWREADME_NOTCHECKED
!define MUI_UNCONFIRMPAGE_TEXT_TOP "将移除文档自查程序及本次创建的入口。个人项目、历史记录、已保存的模型凭据、自检报告与导出文件保留在当前账户中。需要清除已保存的密钥时，请先在应用的模型设置里移除相应模型。"
Var FinishText
Var Mutex
Var InstallGate
Var Stage
Var Backup
Var Owned
Var RemoveFailed
Var HomePin
Var ParentPin
Var Lock
Var ReturnCode
Var Existing
Var Registered
Var EdgePresent
Var VCPresent

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_PAGE_CUSTOMFUNCTION_SHOW FinishOptions
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH
!insertmacro MUI_LANGUAGE "SimpChinese"

!ifdef SIGN_HOOK
!uninstfinalize '"${SIGN_HOOK}" "%1"' = 0
!endif

!macro Refuse code message
  SetErrorLevel ${code}
  MessageBox MB_ICONSTOP|MB_OK "${message}" /SD IDOK
  Abort
!macroend

!macro PinBase name handle
  ; Request LIST_DIRECTORY as well as READ_ATTRIBUTES so sharing rules apply.
  System::Call 'kernel32::CreateFileW(w "${name}",i 0x81,i 3,p 0,i 3,i 0x02200000,p 0)p.r0'
  StrCpy ${handle} $0
  System::Call 'kernel32::GetFinalPathNameByHandleW(p r0,w .r1,i ${NSIS_MAX_STRLEN},i 0)i.r2'
  System::Call 'kernel32::GetFileAttributesW(w "${name}")i.r3'
  IntOp $3 $3 & 0x410
  ${If} $3 != 16
  ${OrIf} $0 P= -1
  ${OrIf} $2 == 0
  ${OrIf} $2 >= ${NSIS_MAX_STRLEN}
  ${OrIf} $1 != "\\?\${name}"
    !insertmacro Refuse 11 "安装路径无法验证。请检查个人应用目录的本机权限和目录链接。"
  ${EndIf}
!macroend

!macro DefinePreflight prefix
Function ${prefix}Check
  SetShellVarContext current
  System::Call 'kernel32::SetDllDirectoryW(w "")'
  System::Call 'kernel32::SetCurrentDirectoryW(w "$SYSDIR")'
  SetRegView 64
  ${IfNot} ${IsNativeAMD64}
    !insertmacro Refuse 10 "本试装版适用于 Windows 11 x64。请确认处理器架构。"
  ${EndIf}
  ${IfNot} ${AtLeastWin11}
  ${OrIf} ${IsServerOS}
    !insertmacro Refuse 10 "请使用 Windows 11 x64 桌面系统运行本试装版。"
  ${EndIf}
  System::Call 'kernel32::CreateMutexW(p 0,i 0,w "Local\Papercheck.SetupOrCheck.v1")p.r0 ?e'
  Pop $1
  StrCpy $Mutex $0
  ${If} $0 == 0
  ${OrIf} $1 == 183
    !insertmacro Refuse 12 "另一个安装程序、卸载程序或本机自检正在运行，请等待它结束。"
  ${EndIf}
  ; The workbench holds this gate from process startup until it owns .desktop.lock.
  ; In particular, a first launch cannot race us while the lock file is absent.
  System::Call 'kernel32::CreateMutexW(p 0,i 0,w "Local\Papercheck.InstallGate.v1")p.r0 ?e'
  Pop $1
  StrCpy $InstallGate $0
  ${If} $0 P= 0
  ${OrIf} $1 = 183
    !insertmacro Refuse 12 "文档自查正在启动或安装。请等待操作完成，退出工作台后再试。"
  ${EndIf}
  StrLen $0 "$LOCALAPPDATA\Programs\Papercheck"
  ${If} $0 > 120
    !insertmacro Refuse 11 "安装目录路径过长，请使用较短的本机用户配置路径。"
  ${EndIf}
  !insertmacro PinBase "$LOCALAPPDATA" $HomePin
  CreateDirectory "$LOCALAPPDATA\Programs"
  !insertmacro PinBase "$LOCALAPPDATA\Programs" $ParentPin
  ; Attribute-only access would ignore FileShare.None. Open an existing file
  ; for real read access without ever creating the private storage root.
  StrCpy $Lock 0
  System::Call 'kernel32::CreateFileW(w "$LOCALAPPDATA\Papercheck\.desktop.lock",i 0x80000000,i 0,p 0,i 3,i 0x00200000,p 0)p.r0 ?e'
  Pop $1
  ${If} $0 P<> -1
    StrCpy $Lock $0
  ${ElseIf} $1 = 32
    !insertmacro Refuse 12 "文档自查正在使用中。请先保存审查进度、等待导出完成并退出窗口。"
  ${ElseIf} $1 <> 2
  ${AndIf} $1 <> 3
    !insertmacro Refuse 11 "无法检查工作台的占用情况。请核对当前账户的个人应用数据目录权限。"
  ${EndIf}
  ClearErrors
FunctionEnd
!macroend
!insertmacro DefinePreflight ""
!insertmacro DefinePreflight "un."

!macro FinishMaintenance
  ${If} $Lock P<> 0
    System::Call 'kernel32::CloseHandle(p $Lock)'
  ${EndIf}
  System::Call 'kernel32::CloseHandle(p $ParentPin)'
  System::Call 'kernel32::CloseHandle(p $HomePin)'
  System::Call 'kernel32::CloseHandle(p $InstallGate)'
  System::Call 'kernel32::CloseHandle(p $Mutex)'
!macroend

Function .onInit
  Call Check
  StrCpy $ReturnCode 0
  StrCpy $FinishText "可以从开始菜单打开文档自查或本机自检。首次使用时请先完成自检，再配置获准使用的模型。"
FunctionEnd

Function un.onInit
  Call un.Check
  ${If} $INSTDIR != "$LOCALAPPDATA\Programs\Papercheck"
    !insertmacro Refuse 11 "安装位置已经变化，请从系统的已安装应用列表操作。"
  ${EndIf}
FunctionEnd

Function FinishOptions
  ; When prerequisites are absent, point to the repair instructions first.
  ${If} $ReturnCode >= 20
  ${AndIf} $ReturnCode <= 22
    ${NSD_Uncheck} $mui.FinishPage.Run
    ${NSD_Check} $mui.FinishPage.ShowReadme
  ${EndIf}
FunctionEnd

Function DetectComponents
  StrCpy $VCPresent 0
  StrCpy $EdgePresent 0
  IfFileExists "$WINDIR\Sysnative\MSVCP140.dll" 0 +3
  IfFileExists "$WINDIR\Sysnative\MSVCP140_1.dll" 0 +2
  StrCpy $VCPresent 1
  ReadRegStr $0 HKLM "SOFTWARE\WOW6432Node\${WV2}" "pv"
  ${If} $0 == ""
  ${OrIf} $0 == "0.0.0.0"
    ReadRegStr $0 HKCU "Software\${WV2}" "pv"
  ${EndIf}
  ${If} $0 != ""
  ${AndIf} $0 != "0.0.0.0"
    StrCpy $EdgePresent 1
  ${EndIf}
  ClearErrors
FunctionEnd

; The generated macros list only application files. Unrelated files are never recursively deleted.
!include "${DELETE_LIST}"

!macro RemoveTree root
  StrCpy $Owned "${root}"
  StrCpy $RemoveFailed 0
  !insertmacro RemovePayload
!macroend

; Read the existing link target without resolving, executing or rewriting it.
; A user may have replaced a shortcut at the same path after the first install.
!macro DefineShortcutReader prefix
Function ${prefix}ShortcutTarget
  StrCpy $7 ""
  System::Call 'kernel32::GetFileAttributesW(w r6)i.r8'
  IntOp $8 $8 & 0x410
  StrCmp $8 0 0 done
  !insertmacro ComHlpr_CreateInProcInstance ${CLSID_ShellLink} ${IID_IShellLink} r8 ".r9"
  StrCmp $9 0 0 done
  ${IUnknown::QueryInterface} $8 '("${IID_IPersistFile}",.r9).R0'
  ${If} $R0 = 0
    ${IPersistFile::Load} $9 '(r6,${STGM_READ}).R0'
    ${If} $R0 = 0
      ${IShellLink::GetPath} $8 '(.r7,${NSIS_MAX_STRLEN},0,0).R0'
      StrCmp $R0 0 +2
      StrCpy $7 ""
    ${EndIf}
    ${IUnknown::Release} $9 ""
  ${EndIf}
  ${IUnknown::Release} $8 ""
done:
FunctionEnd
!macroend
!insertmacro DefineShortcutReader ""
!insertmacro DefineShortcutReader "un."

!macro VerifyShortcut path exe
  ${If} ${FileExists} "${path}"
    StrCmp $Registered 1 0 shortConflict
    StrCpy $6 "${path}"
    Call ShortcutTarget
    StrCmp $7 "$INSTDIR\${exe}" 0 shortConflict
  ${EndIf}
!macroend

!macro RemoveShortcut path exe
  StrCpy $6 "${path}"
  Call un.ShortcutTarget
  StrCmp $7 "$INSTDIR\${exe}" 0 +2
  Delete "$6"
!macroend

Function VerifyDestination
  StrCpy $Existing 0
  StrCpy $Registered 0
  System::Call 'advapi32::RegOpenKeyExW(p 0x80000001,w "${UNKEY}",i 0,i 0x20119,*p .r0)i.r1'
  ${If} $1 = 0
    System::Call 'advapi32::RegCloseKey(p r0)'
    ReadRegStr $0 HKCU "${UNKEY}" "InstallLocation"
    ReadRegStr $4 HKCU "${UNKEY}" "ProductId"
    ReadRegDWORD $5 HKCU "${UNKEY}" "Build"
    ${If} $0 != "$INSTDIR"
    ${OrIf} $4 != "${PRODUCTID}"
    ${OrIf} $5 <> 1020
      !insertmacro Refuse 13 "检测到其他版本或登记信息不完整。请先核对当前账户中已安装的文档自查。"
    ${EndIf}
    StrCpy $Registered 1
  ${ElseIf} $1 <> 2
    !insertmacro Refuse 11 "无法核对卸载登记。请检查当前账户的安装权限。"
  ${EndIf}
  !insertmacro VerifyShortcut "$SMPROGRAMS\文档自查.lnk" "Papercheck.exe"
  !insertmacro VerifyShortcut "$SMPROGRAMS\文档自查 - 本机自检.lnk" "PapercheckCheck.exe"
  ReadRegStr $1 HKCU "${PROTO}\shell\open\command" ""
  ${If} $1 != ""
  ${AndIf} $1 != '"$INSTDIR\Papercheck.exe" --notice "%1"'
    !insertmacro Refuse 13 "文档自查通知入口已指向其他程序，请先检查旧版安装。"
  ${EndIf}
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR")i.r2 ?e'
  Pop $3
  ${If} $2 == -1
    ${If} $3 != 2
    ${AndIf} $3 != 3
      !insertmacro Refuse 11 "请确认应用目录的读取权限。"
    ${EndIf}
    Return
  ${EndIf}
  IntOp $2 $2 & 0x410
  ${If} $2 != 16
  ${OrIf} $Registered <> 1
    !insertmacro Refuse 13 "目标文件夹已存在，或检测到其他版本。请保留原文件，通过系统卸载旧程序后再试。"
  ${EndIf}
  StrCpy $Existing 1
  Return
shortConflict:
  !insertmacro Refuse 13 "检测到同名开始菜单快捷方式。请先核对并保留原有入口，再重新安装。"
FunctionEnd

Function ComponentAdvice
  Call DetectComponents
  StrCpy $ReturnCode 0
  ${If} $VCPresent == 0
    StrCpy $ReturnCode 20
    StrCpy $FinishText "应用已安装。请先安装或修复 Microsoft Visual C++ x64 运行库，再运行本机自检。如无权限，请联系单位 IT。"
  ${EndIf}
  ${If} $EdgePresent == 0
    StrCpy $FinishText "应用已安装。Windows 未登记可用的 WebView2。请先安装微软 WebView2 x64 运行时，并核对 VC++ x64 组件，再运行本机自检。"
    ${If} $VCPresent == 0
      StrCpy $ReturnCode 22
    ${Else}
      StrCpy $ReturnCode 21
    ${EndIf}
  ${EndIf}
FunctionEnd

Section "文档自查" Main
  StrCpy $INSTDIR "$LOCALAPPDATA\Programs\Papercheck"
  Call VerifyDestination
  Call DetectComponents
!ifdef WITH_WEBVIEW
  ${If} $EdgePresent == 0
    InitPluginsDir
    SetOutPath "$PLUGINSDIR"
    DetailPrint "正在准备随包提供的 WebView2 x64 运行时…"
    SetCompress off
    File /oname=WebView2Setup.exe "${EDGE_FILE}"
    SetCompress auto
    IfFileExists "$PLUGINSDIR\WebView2Setup.exe" 0 edgeFailed
    ClearErrors
    ExecWait '"$PLUGINSDIR\WebView2Setup.exe" /silent /install' $0
    IfErrors edgeFailed
    DetailPrint "WebView2 安装器已退出，返回值 $0。正在复核组件。"
    Goto edgeDone
edgeFailed:
    DetailPrint "WebView2 安装未启动。可从本机自检查看处理方式。"
edgeDone:
    ClearErrors
  ${EndIf}
!endif
  SetOutPath "$TEMP"
  DetailPrint "正在核对安装位置…"
  GetTempFileName $Stage "$LOCALAPPDATA\Programs"
  IfErrors failStage
  StrCpy $Stage "$Stage.stage"
  ; The temporary token and staging directory have different names.
  StrCpy $0 "$Stage" -6
  Delete "$0"
  IfErrors failStage
  System::Call 'kernel32::CreateDirectoryW(w "$Stage",p 0)i.r0'
  StrCmp $0 0 failStage
  ClearErrors
  SetDetailsPrint textonly
  DetailPrint "正在展开工作台、文档引擎和离线识别资源…"
  SetDetailsPrint none
  !include "${INSTALL_LIST}"
  WriteUninstaller "$Stage\Uninstall.exe"
  IfErrors rollbackStage
  IfFileExists "$Stage\Uninstall.exe" 0 rollbackStage
  SetDetailsPrint both
  SetOutPath "$TEMP"
  IfFileExists "$Stage\Papercheck.exe" 0 rollbackStage
  IfFileExists "$Stage\PapercheckCheck.exe" 0 rollbackStage
  IfFileExists "$Stage\python\python.exe" 0 rollbackStage
  IfFileExists "$Stage\payload-files.json" 0 rollbackStage
  StrCpy $Backup "$Stage.previous"
  ${If} $Existing == 1
    ClearErrors
    Rename "$INSTDIR" "$Backup"
    IfErrors rollbackStage
  ${EndIf}
  ClearErrors
  Rename "$Stage" "$INSTDIR"
  IfErrors restoreOld
  DetailPrint "正在登记当前用户的开始菜单和通知入口…"
  ClearErrors
  WriteRegStr HKCU "${UNKEY}" "DisplayName" "文档自查"
  WriteRegStr HKCU "${UNKEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNKEY}" "DisplayIcon" "$INSTDIR\Papercheck.exe"
  WriteRegStr HKCU "${UNKEY}" "ProductId" "${PRODUCTID}"
  WriteRegDWORD HKCU "${UNKEY}" "Build" 1020
  WriteRegStr HKCU "${UNKEY}" "Publisher" "文档自查 · 内部试用"
  WriteRegStr HKCU "${UNKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNKEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNKEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNKEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNKEY}" "EstimatedSize" ${INSTALL_KB}
  ; A usable uninstall entry is mandatory. Optional shell integration can be
  ; retried without preventing repair of a registered installation.
  IfErrors registryRollback
  WriteRegStr HKCU "${PROTO}" "" "URL:Papercheck Review"
  WriteRegStr HKCU "${PROTO}" "URL Protocol" ""
  WriteRegStr HKCU "${PROTO}\DefaultIcon" "" '"$INSTDIR\Papercheck.exe",0'
  WriteRegStr HKCU "${PROTO}\shell\open\command" "" '"$INSTDIR\Papercheck.exe" --notice "%1"'
  ; Preserve the AppUserModelID and ToastActivatorCLSID stamped by the host.
  IfFileExists "$SMPROGRAMS\文档自查.lnk" +2 0
    CreateShortCut "$SMPROGRAMS\文档自查.lnk" "$INSTDIR\Papercheck.exe" "" "$INSTDIR\Papercheck.exe" 0
  IfFileExists "$SMPROGRAMS\文档自查 - 本机自检.lnk" +2 0
    CreateShortCut "$SMPROGRAMS\文档自查 - 本机自检.lnk" "$INSTDIR\PapercheckCheck.exe" "" "$INSTDIR\PapercheckCheck.exe" 0
  IfErrors registrationError
  IfFileExists "$DESKTOP\文档自查.lnk" skipDesktop 0
  ClearErrors
  CreateShortCut "$DESKTOP\文档自查.lnk" "$INSTDIR\Papercheck.exe" "" "$INSTDIR\Papercheck.exe" 0
  IfErrors skipDesktop
  WriteRegDWORD HKCU "${UNKEY}" "OwnDesktop" 1
skipDesktop:
  Call ComponentAdvice
  Goto done
registrationError:
  StrCpy $FinishText "程序文件已安装，个别系统入口登记失败。请核对当前账户安装策略，重新运行安装包修复。"
  StrCpy $ReturnCode 24
done:
  ${If} $Existing == 1
    !insertmacro RemoveTree "$Backup"
    ${If} $RemoveFailed = 1
    ${OrIf} ${FileExists} "$Backup\*.*"
      DetailPrint "原安装目录有保留的文件，位置为 $Backup"
      MessageBox MB_OK|MB_ICONINFORMATION "新版本已安装。旧目录中有占用或额外文件，已保留在 $Backup。请核对后再清理。" /SD IDOK
    ${EndIf}
  ${EndIf}
  ClearErrors
  !insertmacro FinishMaintenance
  SetErrorLevel $ReturnCode
  Goto end
registryRollback:
  DetailPrint "未能写入卸载登记，正在恢复安装前的状态…"
  Rename "$INSTDIR" "$Stage"
  IfErrors rollbackFailed
  ${If} $Registered = 0
    DeleteRegKey HKCU "${UNKEY}"
  ${EndIf}
restoreOld:
  ${If} $Existing == 1
    ClearErrors
    Rename "$Backup" "$INSTDIR"
    IfErrors rollbackFailed
  ${EndIf}
rollbackStage:
  SetDetailsPrint both
  SetOutPath "$TEMP"
  !insertmacro RemoveTree "$Stage"
failStage:
  !insertmacro Refuse 14 "安装未完成。请确认磁盘空间、当前账户安装权限和程序占用情况。个人审稿数据已保留。"
rollbackFailed:
  ${If} $Existing = 0
    !insertmacro Refuse 15 "卸载登记和文件回滚未完成。请关闭占用程序，并联系维护人员核对 $INSTDIR。"
  ${EndIf}
  !insertmacro Refuse 15 "恢复原安装目录时遇到文件占用。原程序已保留在 $Backup。请关闭占用程序，联系维护人员。"
end:
SectionEnd

Section "Uninstall"
  SetOutPath "$TEMP"
  ReadRegStr $0 HKCU "${UNKEY}" "InstallLocation"
  ReadRegStr $1 HKCU "${UNKEY}" "ProductId"
  ReadRegDWORD $2 HKCU "${UNKEY}" "Build"
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR")i.r3'
  IntOp $3 $3 & 0x410
  ${If} $0 != "$INSTDIR"
  ${OrIf} $1 != "${PRODUCTID}"
  ${OrIf} $2 != 1020
  ${OrIf} $3 != 16
    !insertmacro Refuse 13 "当前卸载程序与已登记的安装位置或版本不一致，请核对。"
  ${EndIf}
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR\Papercheck.exe")i.r0'
  IntOp $0 $0 & 0x410
  ${If} $0 = 0
    ClearErrors
    ExecWait '"$INSTDIR\Papercheck.exe" --unregister' $0
    ${If} ${Errors}
    ${OrIf} $0 <> 0
      DetailPrint "系统通知历史清理未完成，仍可在通知中心手动清除。"
    ${EndIf}
  ${EndIf}
  SetDetailsPrint textonly
  DetailPrint "正在移除应用文件，保留个人项目、审查历史、凭据与导出…"
  SetDetailsPrint none
  !insertmacro RemoveTree "$INSTDIR"
  SetDetailsPrint both
  StrCmp $RemoveFailed 1 unFailed
  IfFileExists "$INSTDIR\Papercheck.exe" unFailed
  IfFileExists "$INSTDIR\python\python.exe" unFailed
  ; Only after all managed files have been removed should we drop the
  ; retry entry, owned shortcuts and the matching notification protocol.
  ReadRegStr $0 HKCU "${PROTO}\shell\open\command" ""
  StrCmp $0 '"$INSTDIR\Papercheck.exe" --notice "%1"' 0 +2
  DeleteRegKey HKCU "${PROTO}"
  !insertmacro RemoveShortcut "$SMPROGRAMS\文档自查.lnk" "Papercheck.exe"
  !insertmacro RemoveShortcut "$SMPROGRAMS\文档自查 - 本机自检.lnk" "PapercheckCheck.exe"
  ReadRegDWORD $0 HKCU "${UNKEY}" "OwnDesktop"
  ${If} $0 = 1
    !insertmacro RemoveShortcut "$DESKTOP\文档自查.lnk" "Papercheck.exe"
  ${EndIf}
  ClearErrors
  DeleteRegKey HKCU "${UNKEY}"
  IfErrors unRegistryFailed
  !insertmacro FinishMaintenance
  SetErrorLevel 0
  Goto end
unFailed:
  !insertmacro Refuse 16 "部分文件仍在使用或目录类型异常。卸载入口已保留。请关闭占用程序、检查目录链接后重试。"
unRegistryFailed:
  !insertmacro Refuse 16 "程序文件已移除，卸载登记清理失败。请联系维护人员核对当前用户的安装登记。"
end:
SectionEnd

