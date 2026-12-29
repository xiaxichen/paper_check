; Standalone, non-elevating preflight for build 1020. The installed copy and
; the separately distributed copy run exactly the same fixed entry points.
Unicode true
RequestExecutionLevel user
ManifestSupportedOS all
ManifestDPIAware true
SetCompressor /SOLID lzma
Name "文档自查 · 本机自检"
Caption "文档自查 · 本机自检"
BrandingText "Windows 11 x64    /    试装版 1020"
ShowInstDetails show
AutoCloseWindow true
CompletedText "本轮检查已结束"
!ifndef OUTFILE
  !define OUTFILE "PapercheckCheck.exe"
!endif
OutFile "${OUTFILE}"
VIProductVersion "1.0.1020.0"
VIAddVersionKey /LANG=2052 "ProductName" "文档自查"
VIAddVersionKey /LANG=2052 "FileDescription" "文档自查 · 本机自检"
VIAddVersionKey /LANG=2052 "FileVersion" "1.0.1020.0"
VIAddVersionKey /LANG=2052 "ProductVersion" "1.0.1020.0"
VIAddVersionKey /LANG=2052 "OriginalFilename" "PapercheckCheck.exe"
VIAddVersionKey /LANG=2052 "LegalCopyright" "文档自查"

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "WinVer.nsh"
!include "x64.nsh"
!include "nsDialogs.nsh"
!define MUI_ICON "../../desktop/windows/Papercheck.ico"
!define MUI_PAGE_HEADER_TEXT "正在检查本机环境"
!define MUI_PAGE_HEADER_SUBTEXT "使用合成样稿和本机模拟答复。检查可能需要几分钟。"
!define MUI_INSTFILESPAGE_FINISHHEADER_TEXT "本轮检查已结束"
!define MUI_INSTFILESPAGE_FINISHHEADER_SUBTEXT "请查看检查结果和处理建议。"
!insertmacro MUI_PAGE_INSTFILES
Page custom Results
!insertmacro MUI_LANGUAGE "SimpChinese"

!define WEBVIEW_KEY "Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
!define CHECK_ROOT "$LOCALAPPDATA\PapercheckChecks"
!define PRODUCT "$LOCALAPPDATA\Programs\Papercheck"
Var Mutex
Var Pins
Var CoreOnly
Var RunName
Var RunDir
Var Txt
Var Report
Var Headline
Var Advice
Var Result
Var PlatformOK
Var Installed
Var Probe
Var PythonExit
Var OriginalEnv
Var OriginalErrorMode

Function .onInit
  StrCpy $OriginalEnv 0
  StrCpy $Mutex 0
  SetErrorLevel 3
  SetShellVarContext current
  System::Call 'kernel32::SetErrorMode(i 0x8003)i.r0'
  StrCpy $OriginalErrorMode $0
  System::Call 'kernel32::SetDllDirectoryW(w "")'
  System::Call 'kernel32::SetCurrentDirectoryW(w "$SYSDIR")'
  StrCpy $CoreOnly 0
  ${GetParameters} $0
  ${GetOptions} "$0" "/COREONLY" $1
  ${IfNot} ${Errors}
  ${AndIf} $1 == ""
    StrCpy $CoreOnly 1
  ${EndIf}
FunctionEnd

; Pin a regular file (0) or directory (16) until both children have exited.
; Reject junctions, device paths, aliases and reparse points. A substituted
; ancestor changes the normalized final path. Keep handles on the NSIS stack.
Function PinPath
  System::Call 'kernel32::GetFileAttributesW(w r0)i.r2'
  IntOp $2 $2 & 0x410
  IntCmp $2 $1 0 invalid invalid
  StrCpy $3 1
  StrCmp $1 0 +2
    StrCpy $3 3
  System::Call 'kernel32::CreateFileW(w r0,i 0x80,i r3,p 0,i 3,i 0x02200000,p 0)p.r2'
  IntCmp $2 -1 invalid
  System::Call 'kernel32::GetFinalPathNameByHandleW(p r2,w .r3,i ${NSIS_MAX_STRLEN},i 0)i.r4'
  IntCmpU $4 ${NSIS_MAX_STRLEN} reject 0 reject
  StrCmp $3 "\\?\$0" 0 reject
  Push $2
  IntOp $Pins $Pins + 1
  ClearErrors
  Return
reject:
  System::Call 'kernel32::CloseHandle(p r2)'
invalid:
  SetErrors
FunctionEnd

!macro Pin Path Type Failure
  StrCpy $0 "${Path}"
  StrCpy $1 ${Type}
  Call PinPath
  IfErrors ${Failure}
!macroend

; Give each fresh run its own protected, inheritable ACL for the current user.
; The file names are fixed. No user-selected path or environment override is
; used to find the software or choose a report destination.
Function NewRun
  StrCpy $0 "$LOCALAPPDATA" 2 1
  StrCmp $0 ":\" 0 invalid
  StrCpy $0 "$LOCALAPPDATA" 3
  System::Call 'kernel32::GetDriveTypeW(w r0)i.r1'
  IntCmp $1 3 0 invalid invalid
  System::Call 'kernel32::GetVolumeInformationW(w r0,p 0,i 0,p 0,p 0,p 0,w .r1,i 32)i.r2'
  StrCmp $2 0 invalid
  StrCmp $1 "NTFS" +2
  StrCmp $1 "ReFS" 0 invalid
  !insertmacro Pin "$LOCALAPPDATA" 16 invalid
  System::Call 'ole32::CoCreateGuid(g .r0)i.r1'
  StrCmp $1 0 0 invalid
  StrCpy $1 $0 8 1
  StrCpy $2 $0 4 10
  StrCpy $3 $0 4 15
  StrCpy $4 $0 4 20
  StrCpy $5 $0 12 25
  StrCpy $RunName "Run-$1$2$3$4$5"
  StrLen $0 $RunName
  IntCmp $0 36 0 invalid invalid
  StrCpy $RunDir "${CHECK_ROOT}\$RunName"
  StrLen $0 "$RunDir\Papercheck-check.html"
  IntCmpU $0 260 invalid 0 invalid
  System::Call 'kernel32::CreateDirectoryW(w "${CHECK_ROOT}",p 0)i.r0 ?e'
  Pop $1
  StrCmp $0 0 0 +2
  StrCmp $1 183 0 invalid
  !insertmacro Pin "${CHECK_ROOT}" 16 invalid

  System::Call 'advapi32::OpenProcessToken(p -1,i 8,*p .r0)i.r1'
  StrCmp $1 0 invalid
  System::Alloc 128
  Pop $1
  System::Call 'advapi32::GetTokenInformation(p r0,i 1,p r1,i 128,*i .r2)i.r3'
  System::Call 'kernel32::CloseHandle(p r0)'
  StrCmp $3 0 freeToken
  System::Call '*$1(p .r2)'
  System::Call 'advapi32::ConvertSidToStringSidW(p r2,*p .r4)i.r3'
freeToken:
  System::Free $1
  StrCmp $3 0 invalid
  System::Call '*$4(&w184 .r0)'
  System::Call 'kernel32::LocalFree(p r4)'
  System::Call 'advapi32::ConvertStringSecurityDescriptorToSecurityDescriptorW(w "D:P(A;OICI;FA;;;$0)",i 1,*p .r1,p 0)i.r2'
  StrCmp $2 0 invalid
  System::Call '*(i 12,p r1,i 0)p.r3'
  System::Call 'kernel32::CreateDirectoryW(w "$RunDir",p r3)i.r0'
  System::Free $3
  System::Call 'kernel32::LocalFree(p r1)'
  StrCmp $0 0 invalid
  !insertmacro Pin "$RunDir" 16 invalid
  ClearErrors
  Return
invalid:
  SetErrors
FunctionEnd

; A 32-bit NSIS process must inspect the native x64 DLLs, never SysWOW64.
; Read IMAGE_FILE_HEADER.Machine without loading any DLL into this process.
Function CheckAMD64
  ClearErrors
  FileOpen $1 "$0" r
  IfErrors invalid
  FileReadByte $1 $2
  FileReadByte $1 $3
  StrCmp $2 77 0 closeInvalid
  StrCmp $3 90 0 closeInvalid
  FileSeek $1 60 SET
  System::Call 'kernel32::ReadFile(p r1,*i .r2,i 4,*i .r3,p 0)i.r4'
  StrCmp $3 4 0 closeInvalid
  FileSeek $1 $2 SET
  System::Call 'kernel32::ReadFile(p r1,*i .r2,i 4,*i .r3,p 0)i.r4'
  StrCmp $3 4 0 closeInvalid
  IntCmp $2 0x4550 0 closeInvalid closeInvalid
  FileReadByte $1 $2
  FileReadByte $1 $3
  IfErrors closeInvalid
  StrCmp $2 100 0 closeInvalid
  StrCmp $3 134 0 closeInvalid
  FileClose $1
  ClearErrors
  Return
closeInvalid:
  FileClose $1
invalid:
  SetErrors
FunctionEnd

Function FindInstall
  StrCpy $Installed "damaged"
  System::Call 'kernel32::GetFileAttributesW(w "${PRODUCT}")i.r0 ?e'
  Pop $1
  ${If} $0 = -1
    ${If} $1 = 2
    ${OrIf} $1 = 3
      StrCpy $Installed "absent"
    ${EndIf}
    Return
  ${EndIf}
  !insertmacro Pin "$LOCALAPPDATA\Programs" 16 done
  !insertmacro Pin "${PRODUCT}" 16 done
  !insertmacro Pin "${PRODUCT}\payload-files.json" 0 done
  !insertmacro Pin "${PRODUCT}\Papercheck.exe" 0 done
  Call CheckAMD64
  IfErrors done
  !insertmacro Pin "${PRODUCT}\python" 16 done
  !insertmacro Pin "${PRODUCT}\python\python.exe" 0 done
  Call CheckAMD64
  IfErrors done
  !insertmacro Pin "${PRODUCT}\python\python312.dll" 0 done
  !insertmacro Pin "${PRODUCT}\python\python312._pth" 0 done
  !insertmacro Pin "${PRODUCT}\python\Lib" 16 done
  !insertmacro Pin "${PRODUCT}\python\Lib\site-packages" 16 done
  !insertmacro Pin "${PRODUCT}\python\Lib\site-packages\papercheck_diagnostics.py" 0 done
  StrCpy $Installed "ready"
done:
FunctionEnd

; WebView2 Evergreen uses the machine 32-bit view or the current user's
; native view. Only a positive version qualifies. Never log registry text.
Function WebViewRegistered
  SetRegView 32
  ReadRegStr $0 HKLM "${WEBVIEW_KEY}" "pv"
  SetRegView 64
  ReadRegStr $1 HKCU "${WEBVIEW_KEY}" "pv"
  SetRegView 32
  ${For} $2 0 1
    StrLen $3 $0
    System::Call 'shlwapi::StrSpnW(w r0,w "0123456789.")i.r4'
    ${If} $3 = $4
    ${AndIf} $0 > 0
      ClearErrors
      Return
    ${EndIf}
    StrCpy $0 $1
  ${Next}
  SetErrors
FunctionEnd

!macro Note Text
  ClearErrors
  FileWriteUTF16LE $Txt "${Text}$\r$\n"
  IfErrors writeError
!macroend

!macro Flush
  System::Call 'kernel32::FlushFileBuffers(p $Txt)i.r0'
  StrCmp $0 0 writeError
!macroend

!macro CheckVC Name
  StrCpy $0 "$WINDIR\Sysnative\${Name}"
  Call CheckAMD64
  ${If} ${Errors}
    StrCpy $Result 1
    !insertmacro Note "[需处理] 未找到有效的 x64 ${Name}。请安装或修复微软 VC++ x64 运行库。"
  ${Else}
    !insertmacro Note "[通过] 已找到 x64 ${Name}。"
  ${EndIf}
!macroend

!macro SetChildEnv Key Value
  System::Call 'kernel32::SetEnvironmentVariableW(w "${Key}",w "${Value}")i.r0'
  StrCmp $0 0 childError
!macroend

!macro RequireOutput Extension FirstByte LastByte
  !insertmacro Pin "$RunDir\Papercheck-check.${Extension}" 0 childError
  ClearErrors
  FileOpen $1 "$0" r
  IfErrors childError
  FileReadByte $1 $2
  FileSeek $1 -1 END $3
  FileReadByte $1 $4
  FileClose $1
  IfErrors childError
  IntCmpU $3 64 0 childError 0
  StrCmp $2 ${FirstByte} 0 childError
  StrCmp $4 ${LastByte} 0 childError
!macroend

Section
  StrCpy $Pins 0
  StrCpy $Result 3
  StrCpy $Headline "自检未完成"
  StrCpy $Advice "请检查本机个人文件夹的权限、可用空间和路径，使用本地 NTFS 或 ReFS 磁盘后重试。"
  DetailPrint "准备独立的本机报告目录…"
  Call NewRun
  IfErrors finish
  ; CREATE_NEW only. Keep a readable TXT even if a child crashes.
  System::Call 'kernel32::CreateFileW(w "$RunDir\Papercheck-check.txt",i 0x40000000,i 1,p 0,i 1,i 0x80,p 0)p.r0'
  IntCmp $0 -1 finish
  StrCpy $Txt $0
  ClearErrors
  FileWriteUTF16LE /BOM $Txt "文档自查 · Windows 11 x64 本机自检    构建 1020$\r$\n"
  IfErrors writeError
  StrCpy $Report "$RunDir\Papercheck-check.txt"
  !insertmacro Note "[通过] 已在独立的个人目录创建本轮报告。"
  System::Call 'kernel32::CreateMutexW(p 0,i 0,w "Local\Papercheck.SetupOrCheck.v1")p.r0 ?e'
  Pop $1
  StrCpy $Mutex $0
  ${If} $Mutex = 0
  ${OrIf} $1 = 183
    StrCpy $Advice "安装、卸载或另一次自检正在进行，或系统限制了访问。请稍后重试。"
    !insertmacro Note "[未执行] $Advice"
    Goto summarize
  ${EndIf}

  StrCpy $Result 0
  StrCpy $PlatformOK 1
  DetailPrint "检查系统、VC++ x64 组件和 WebView2 注册…"
  ${If} ${IsNativeAMD64}
    !insertmacro Note "[通过] 处理器架构为 x64。"
  ${Else}
    StrCpy $PlatformOK 0
    !insertmacro Note "[需处理] 请使用 x64 电脑运行此试装版。"
  ${EndIf}
  ${If} ${AtLeastWin11}
  ${AndIfNot} ${IsServerOS}
    !insertmacro Note "[通过] Windows 桌面系统版本符合要求。"
  ${Else}
    StrCpy $PlatformOK 0
    !insertmacro Note "[需处理] 请使用 Windows 11 桌面系统。"
  ${EndIf}
  !insertmacro CheckVC "MSVCP140.dll"
  !insertmacro CheckVC "MSVCP140_1.dll"
  Call WebViewRegistered
  ${If} ${Errors}
    !insertmacro Note "[提示] 未检出 WebView2 运行时注册。请查看实际启动结果，必要时安装或修复 WebView2。"
  ${Else}
    !insertmacro Note "[通过] 检出 WebView2 运行时注册。"
  ${EndIf}
  Call FindInstall
  ${If} $Installed == "ready"
    !insertmacro Note "[通过] 已找到应用和自检入口。"
  ${ElseIf} $Installed == "absent"
    !insertmacro Note "[未执行] 尚未安装文档自查。请先安装，再运行本工具进行完整自检。"
  ${Else}
    StrCpy $Result 1
    !insertmacro Note "[需处理] 安装文件缺失、类型错误或路径异常。请使用原试装包重新安装。"
  ${EndIf}
  ${If} $PlatformOK == 0
    StrCpy $Result 1
    StrCpy $Headline "请核对系统要求"
    StrCpy $Advice "本试装版适用于 Windows 11 x64。请查看基础报告，再在符合要求的电脑上运行。"
    Goto summarize
  ${EndIf}
  ${If} $Installed != "ready"
    ${If} $Installed == "absent"
      ${If} $Result == 0
        StrCpy $Result 2
      ${EndIf}
      StrCpy $Headline "尚未安装文档自查"
      StrCpy $Advice "系统预检已完成。请查看基础报告，按提示准备运行库，安装文档自查后再次自检。"
    ${Else}
      StrCpy $Headline "请修复文档自查"
      StrCpy $Advice "安装文件或安装路径异常。请使用原试装包重新安装，再运行自检。"
    ${EndIf}
    Goto summarize
  ${EndIf}
  !insertmacro Flush

  ; Never inherit a download folder as the working directory or let a
  ; caller-controlled LOCALAPPDATA send Python to another run directory.
  System::Call 'kernel32::SetCurrentDirectoryW(w "$RunDir")i.r0'
  StrCmp $0 0 childError
  System::Call 'kernel32::GetEnvironmentStringsW()p.r0'
  StrCpy $OriginalEnv $0
  StrCmp $OriginalEnv 0 childError
  !insertmacro SetChildEnv "LOCALAPPDATA" "$LOCALAPPDATA"
  !insertmacro SetChildEnv "TEMP" "$RunDir"
  !insertmacro SetChildEnv "TMP" "$RunDir"
  !insertmacro SetChildEnv "PATH" "$WINDIR\System32;$WINDIR"
  ${If} $CoreOnly == 1
    StrCpy $Probe "unverified"
    !insertmacro Note "[未执行] 按 /COREONLY 参数跳过桌面显示、消息通信和原生保存检查。"
  ${Else}
    DetailPrint "测试桌面显示和本机消息往返…"
    nsExec::Exec /TIMEOUT=60000 '"${PRODUCT}\Papercheck.exe" --probe-webview'
    Pop $Probe
    ${If} $Probe == "timeout"
      StrCpy $Probe 44
    ${ElseIf} $Probe != "0"
    ${AndIf} $Probe != "41"
    ${AndIf} $Probe != "42"
    ${AndIf} $Probe != "43"
    ${AndIf} $Probe != "44"
      StrCpy $Probe 45
    ${EndIf}
    ${If} $Probe == "0"
      !insertmacro Note "[通过] 桌面显示与消息通信正常。"
    ${Else}
      StrCpy $Result 1
      !insertmacro Note "[需处理] 桌面探针返回 $Probe。请检查 WebView2、安装文件和本机策略。"
    ${EndIf}
  ${EndIf}
  !insertmacro Flush
  DetailPrint "检查安装文件、文档处理、模拟审查和离线识别…"
  nsExec::Exec /TIMEOUT=240000 '"${PRODUCT}\python\python.exe" -IB -X utf8 -m papercheck_diagnostics $RunName $Probe'
  Pop $PythonExit
  ${If} $PythonExit == "timeout"
    !insertmacro Note "[异常] 文档组件检查超时。请检查机器负载后重试。"
    Goto childError
  ${EndIf}
  StrCmp $PythonExit "0" inspect
  StrCmp $PythonExit "1" inspect
  StrCmp $PythonExit "2" inspect childError
inspect:
  ; The UTF-8 writer emits {...} and <...> with no BOM or trailing EOL.
  ; Reject missing, linked, empty and visibly truncated reports.
  !insertmacro RequireOutput "json" 123 125
  !insertmacro RequireOutput "html" 60 62
  StrCpy $Report "$RunDir\Papercheck-check.html"
  ${If} $PythonExit == "1"
  ${OrIf} $Result == 1
    StrCpy $Result 1
    StrCpy $Headline "有项目需要处理"
    StrCpy $Advice "请查看详细报告中的“需处理”项目。如需修复系统组件，可同时查看同目录的基础报告。"
  ${ElseIf} $PythonExit == "2"
  ${OrIf} $CoreOnly == 1
    StrCpy $Result 2
    StrCpy $Headline "有项目待核实"
    StrCpy $Advice "请查看详细报告中的待核实或未执行项目。双击自检工具可以重新运行全部检查。"
  ${Else}
    StrCpy $Result 0
    StrCpy $Headline "本机自检通过"
    StrCpy $Advice "已用合成样稿完成本机检查。实际模型服务和系统通知可在文档自查中试用。"
  ${EndIf}
  Goto summarize
childError:
  StrCpy $Result 3
  StrCpy $Advice "详细检查未完成。请查看基础报告，检查磁盘空间和运行库，必要时使用原试装包重新安装。"
summarize:
  !insertmacro Note ""
  !insertmacro Note "结果 $Result  ·  $Headline"
  !insertmacro Note "$Advice"
  !insertmacro Flush
  Goto finish
writeError:
  StrCpy $Result 3
  StrCpy $Headline "报告保存失败"
  StrCpy $Advice "报告可能未写完整。请检查个人文件夹的写入权限和磁盘剩余空间，再运行自检。"
finish:
  ${If} $Txt != ""
    FileClose $Txt
  ${EndIf}
  System::Call 'kernel32::SetCurrentDirectoryW(w "$SYSDIR")'
  ; Restore the launching environment before opening the user's report viewer.
  ${If} $OriginalEnv != 0
    System::Call 'kernel32::SetEnvironmentStringsW(p $OriginalEnv)'
    System::Call 'kernel32::FreeEnvironmentStringsW(p $OriginalEnv)'
  ${EndIf}
  System::Call 'kernel32::SetErrorMode(i $OriginalErrorMode)'
  ${DoWhile} $Pins > 0
    Pop $0
    System::Call 'kernel32::CloseHandle(p r0)'
    IntOp $Pins $Pins - 1
  ${Loop}
  ${If} $Mutex != 0
    System::Call 'kernel32::CloseHandle(p $Mutex)'
  ${EndIf}
  DetailPrint "$Headline"
  SetErrorLevel $Result
SectionEnd

Function OpenReport
  Pop $0
  ClearErrors
  ExecShell "open" "$Report"
  IfErrors 0 +2
    MessageBox MB_OK|MB_ICONINFORMATION "打开报告失败，请在报告文件夹中手动打开。"
FunctionEnd

Function OpenFolder
  Pop $0
  ClearErrors
  ExecShell "open" "$RunDir"
  IfErrors 0 +2
    MessageBox MB_OK|MB_ICONINFORMATION "请按 Win + R，输入 %LOCALAPPDATA%\PapercheckChecks，找到本轮报告。"
FunctionEnd

Function Results
  !insertmacro MUI_HEADER_TEXT "$Headline" "文档自查 · Windows 本机自检"
  nsDialogs::Create 1018
  Pop $0
  StrCmp $0 error 0 +2
    Abort
  ${NSD_CreateLabel} 0 6u 100% 35u "$Advice"
  Pop $0
  ${If} $Report != ""
    ${NSD_CreateButton} 0 47u 97u 20u "打开报告"
    Pop $0
    ${NSD_OnClick} $0 OpenReport
    ${NSD_CreateButton} 104u 47u 97u 20u "打开报告文件夹"
    Pop $0
    ${NSD_OnClick} $0 OpenFolder
    ${NSD_CreateLabel} 0 82u 100% 24u "报告保存在本机。如需反馈，可先查看再提供 JSON 或 TXT 文件。"
    Pop $0
    ${NSD_CreateLabel} 0 114u 100% 24u "本轮目录　$RunName"
    Pop $0
  ${EndIf}
  GetDlgItem $0 $HWNDPARENT 1
  SendMessage $0 ${WM_SETTEXT} 0 "STR:完成"
  nsDialogs::Show
FunctionEnd
