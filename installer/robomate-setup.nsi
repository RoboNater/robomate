; robomate-setup.nsi — NSIS installer for robomate
; Detects MSYS2, installs uv + Python + robomate, configures harnesses.
; Built by GitHub Actions; see .github/workflows/build-installer.yml

;---------------------------------------------------------------------------
; Build-time defines (set by makensis -D or in the workflow)
;   ROBOMATE_VERSION  display version          (default "dev")
;   ROBOMATE_REF      git ref to pin           (default "latest")
;   ROBOMATE_SOURCE   git URL or PyPI name     (default git+https://...)
;---------------------------------------------------------------------------

!ifndef ROBOMATE_VERSION
  !define ROBOMATE_VERSION "dev"
!endif
!ifndef ROBOMATE_REF
  !define ROBOMATE_REF "latest"
!endif
!ifndef ROBOMATE_SOURCE
  !define ROBOMATE_SOURCE "git+https://github.com/RoboNater/robomate.git"
!endif

; Normalize each hex digit to x, then require exactly 40 digits.
!searchreplace ref_check "${ROBOMATE_REF}" "x" "!"
!macro NormalizeHex digit
    !searchreplace ref_next "${ref_check}" "${digit}" "x"
    !undef ref_check
    !define ref_check "${ref_next}"
    !undef ref_next
!macroend
!insertmacro NormalizeHex 0
!insertmacro NormalizeHex 1
!insertmacro NormalizeHex 2
!insertmacro NormalizeHex 3
!insertmacro NormalizeHex 4
!insertmacro NormalizeHex 5
!insertmacro NormalizeHex 6
!insertmacro NormalizeHex 7
!insertmacro NormalizeHex 8
!insertmacro NormalizeHex 9
!insertmacro NormalizeHex a
!insertmacro NormalizeHex b
!insertmacro NormalizeHex c
!insertmacro NormalizeHex d
!insertmacro NormalizeHex e
!insertmacro NormalizeHex f
!if "${ref_check}" != "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
  !error "ROBOMATE_REF must be a full, lowercase commit SHA."
!endif
!undef ref_check

;---------------------------------------------------------------------------
; General
;---------------------------------------------------------------------------

Name "robomate ${ROBOMATE_VERSION}"
OutFile "robomate-setup-${ROBOMATE_VERSION}.exe"
InstallDir "$PROFILE\robomate-installer"
RequestExecutionLevel user
SetCompressor /SOLID lzma

;---------------------------------------------------------------------------
; Modern UI 2
;---------------------------------------------------------------------------

!include "MUI2.nsh"
!include "nsDialogs.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "WordFunc.nsh"

!define MUI_ABORTWARNING

Var MSYS2_DIR
Var MSYS2_BASH
Var MSYS2_FOUND
Var CORP_MODE
Var CHECKOUT_DIR
Var WANT_CHECKOUT
Var SETUP_LOG
Var SETUP_EXIT

;---------------------------------------------------------------------------
; Pages
;---------------------------------------------------------------------------

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "resources\license.txt"
Page custom envDetectPage envDetectPageLeave
Page custom optionsPage optionsPageLeave
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_LANGUAGE "English"

;---------------------------------------------------------------------------
; Environment detection page
;---------------------------------------------------------------------------

Var envDialog
Var envLabel

Function envDetectPage
    nsDialogs::Create 1018
    Pop $envDialog
    ${If} $envDialog == error
        Abort
    ${EndIf}

    ; --- Detect MSYS2 ---
    StrCpy $MSYS2_FOUND "0"
    StrCpy $MSYS2_DIR ""

    ; Check common locations for MSYS2
    ${If} ${FileExists} "C:\msys64\usr\bin\bash.exe"
        StrCpy $MSYS2_DIR "C:\msys64"
        StrCpy $MSYS2_FOUND "1"
        Goto msys2_done
    ${EndIf}
    ${If} ${FileExists} "C:\msys64\msys2_shell.cmd"
        StrCpy $MSYS2_DIR "C:\msys64"
        StrCpy $MSYS2_FOUND "1"
        Goto msys2_done
    ${EndIf}
    ${If} ${FileExists} "C:\Program Files\msys64\usr\bin\bash.exe"
        StrCpy $MSYS2_DIR "C:\Program Files\msys64"
        StrCpy $MSYS2_FOUND "1"
        Goto msys2_done
    ${EndIf}
    ${If} ${FileExists} "C:\Program Files\msys64\msys2_shell.cmd"
        StrCpy $MSYS2_DIR "C:\Program Files\msys64"
        StrCpy $MSYS2_FOUND "1"
        Goto msys2_done
    ${EndIf}
    ${If} ${FileExists} "$PROGRAMFILES\msys64\usr\bin\bash.exe"
        StrCpy $MSYS2_DIR "$PROGRAMFILES\msys64"
        StrCpy $MSYS2_FOUND "1"
        Goto msys2_done
    ${EndIf}
    ${If} ${FileExists} "$PROGRAMFILES\MSYS2\usr\bin\bash.exe"
        StrCpy $MSYS2_DIR "$PROGRAMFILES\MSYS2"
        StrCpy $MSYS2_FOUND "1"
        Goto msys2_done
    ${EndIf}
    ; Check registry (MSYS2 sometimes registers here)
    ReadRegStr $0 HKCU "Software\MSYS2" "InstallDir"
    ${If} $0 != ""
        ${If} ${FileExists} "$0\usr\bin\bash.exe"
            StrCpy $MSYS2_DIR $0
            StrCpy $MSYS2_FOUND "1"
            Goto msys2_done
        ${EndIf}
        ${If} ${FileExists} "$0\msys2_shell.cmd"
            StrCpy $MSYS2_DIR $0
            StrCpy $MSYS2_FOUND "1"
        ${EndIf}
    ${EndIf}
    msys2_done:
    ${If} $MSYS2_FOUND == "1"
        StrCpy $MSYS2_BASH "$MSYS2_DIR\usr\bin\bash.exe"
    ${EndIf}

    ; --- Build detection summary ---
    StrCpy $1 "Environment Detection$\r$\n"
    StrCpy $1 "$1==============================$\r$\n$\r$\n"
    ${If} $MSYS2_FOUND == "1"
        StrCpy $1 "$1[OK]  MSYS2 found: $MSYS2_DIR$\r$\n"
    ${Else}
        StrCpy $1 "$1[!!]  MSYS2 not found.$\r$\n"
        StrCpy $1 "$1      Install MSYS2 from https://www.msys2.org/$\r$\n"
        StrCpy $1 "$1      Then re-run this installer.$\r$\n"
    ${EndIf}

    ; Check for uv in known locations
    IfFileExists "$PROFILE\.local\bin\uv.exe" 0 +3
        StrCpy $1 "$1[OK]  Standalone uv found: $PROFILE\.local\bin\uv.exe$\r$\n"
        Goto uv_done
    ; Check MSYS2 home
    ${If} $MSYS2_FOUND == "1"
        IfFileExists "$MSYS2_DIR\home\$USERNAME\.local\bin\uv.exe" 0 +3
            StrCpy $1 "$1[OK]  Standalone uv found: $MSYS2_DIR\home\$USERNAME\.local\bin\uv.exe$\r$\n"
            Goto uv_done
    ${EndIf}
    StrCpy $1 "$1[--]  uv not found — will be installed$\r$\n"
    uv_done:

    ; Check for harnesses
    StrCpy $1 "$1$\r$\nHarness CLIs on PATH:$\r$\n"
    nsExec::ExecToStack '"$SYSDIR\where.exe" claude'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  claude (Claude Code)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  claude not found$\r$\n"
    ${EndIf}
    nsExec::ExecToStack '"$SYSDIR\where.exe" codex'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  codex (Codex CLI)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  codex not found$\r$\n"
    ${EndIf}
    nsExec::ExecToStack '"$SYSDIR\where.exe" opencode'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  opencode (OpenCode)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  opencode not found$\r$\n"
    ${EndIf}
    nsExec::ExecToStack '"$SYSDIR\where.exe" agy'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  agy (Antigravity)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  agy not found$\r$\n"
    ${EndIf}
    StrCpy $1 "$1$\r$\nrobomate version to install: ${ROBOMATE_VERSION} (${ROBOMATE_REF})"

    ${NSD_CreateLabel} 0 0 100% 100% $1
    Pop $envLabel
    CreateFont $0 "Consolas" 9
    SendMessage $envLabel ${WM_SETFONT} $0 1
    nsDialogs::Show
FunctionEnd

Function envDetectPageLeave
    ${If} $MSYS2_FOUND != "1"
        MessageBox MB_YESNO "MSYS2 was not found. The installer requires MSYS2.$\r$\n$\r$\nInstall MSYS2 from https://www.msys2.org/ first.$\r$\n$\r$\nContinue anyway?" IDYES +2
        Abort
    ${EndIf}
FunctionEnd

;---------------------------------------------------------------------------
; Options page
;---------------------------------------------------------------------------

Var optDialog
Var corpCheck
Var checkoutCheck
Var checkoutInput

Function optionsPage
    nsDialogs::Create 1018
    Pop $optDialog
    ${If} $optDialog == error
        Abort
    ${EndIf}
    ${NSD_CreateLabel} 0 0 100% 24u "Installation Options"
    Pop $0
    CreateFont $1 "Segoe UI" 11 700
    SendMessage $0 ${WM_SETFONT} $1 1
    ${NSD_CreateCheckbox} 0 32u 100% 12u "Corporate mode (apply SSL certificate fixes for proxy environments)"
    Pop $corpCheck
    ${NSD_SetState} $corpCheck ${BST_UNCHECKED}
    ${NSD_CreateCheckbox} 0 52u 100% 12u "Clone a checkout for scripted runs (start-run.py, agent-launcher.py)"
    Pop $checkoutCheck
    ${NSD_SetState} $checkoutCheck ${BST_UNCHECKED}
    ${NSD_CreateLabel} 20u 68u 60u 12u "Checkout path:"
    Pop $0
    ${NSD_CreateText} 80u 66u 220u 14u "$PROFILE\robomate"
    Pop $checkoutInput
    EnableWindow $checkoutInput 0
    ${NSD_OnClick} $checkoutCheck optionsToggleCheckout
    nsDialogs::Show
FunctionEnd

Function optionsToggleCheckout
    ${NSD_GetState} $checkoutCheck $0
    ${If} $0 == ${BST_CHECKED}
        EnableWindow $checkoutInput 1
    ${Else}
        EnableWindow $checkoutInput 0
    ${EndIf}
FunctionEnd

Function optionsPageLeave
    ${NSD_GetState} $corpCheck $0
    ${If} $0 == ${BST_CHECKED}
        StrCpy $CORP_MODE "1"
    ${Else}
        StrCpy $CORP_MODE "0"
    ${EndIf}
    ${NSD_GetState} $checkoutCheck $0
    ${If} $0 == ${BST_CHECKED}
        StrCpy $WANT_CHECKOUT "1"
        ${NSD_GetText} $checkoutInput $CHECKOUT_DIR
    ${Else}
        StrCpy $WANT_CHECKOUT "0"
        StrCpy $CHECKOUT_DIR ""
    ${EndIf}
FunctionEnd

;---------------------------------------------------------------------------
; Install section
;---------------------------------------------------------------------------

Section "Install" SecInstall
    SetOutPath $INSTDIR
    SetDetailsPrint textonly
    ; Extract setup.sh
    File "setup.sh"
    ; Build an env file that setup.sh sources — avoids quoting issues in the NSIS→bash command line.
    StrCpy $SETUP_LOG "$INSTDIR\setup.log"
    FileOpen $0 "$INSTDIR\setup-env.sh" w
    FileWrite $0 '#!/usr/bin/env bash$\n'
    FileWrite $0 'export ROBOMATE_SOURCE="${ROBOMATE_SOURCE}"$\n'
    FileWrite $0 'export ROBOMATE_REF="${ROBOMATE_REF}"$\n'
    FileWrite $0 'export INSTALL_UV=1$\n'
    FileWrite $0 'export INSTALL_PYTHON=1$\n'
    FileWrite $0 'export PYTHON_VERSION=3.12$\n'
    FileWrite $0 'export CORP_MODE=$CORP_MODE$\n'
    ; Convert LOG_FILE path to forward slashes for bash
    StrCpy $1 $SETUP_LOG
    ${WordReplace} $1 "\" "/" "+" $2
    FileWrite $0 'export LOG_FILE="$2"$\n'
    ${If} $WANT_CHECKOUT == "1"
        StrCpy $1 $CHECKOUT_DIR
        ${WordReplace} $1 "\" "/" "+" $2
        FileWrite $0 'export ROBOMATE_CHECKOUT="$2"$\n'
    ${EndIf}
    FileClose $0
    ; Build a runner script that sources the env then runs setup.sh.
    StrCpy $1 $INSTDIR
    ${WordReplace} $1 "\" "/" "+" $3
    FileOpen $0 "$INSTDIR\run-setup.sh" w
    FileWrite $0 '#!/usr/bin/env bash$\n'
    FileWrite $0 'export MSYSTEM=UCRT64$\n'
    FileWrite $0 'source "$3/setup-env.sh"$\n'
    FileWrite $0 'exec bash "$3/setup.sh"$\n'
    FileClose $0
    ; Run through MSYS2 bash
    DetailPrint "Running setup via MSYS2 UCRT64 bash..."
    DetailPrint "This may take several minutes (downloading packages)..."
    nsExec::ExecToLog '"$MSYS2_BASH" --login "$INSTDIR\run-setup.sh"'
    Pop $SETUP_EXIT
    ${If} $SETUP_EXIT == 0
        DetailPrint "Setup completed successfully!"
    ${Else}
        DetailPrint "Setup finished with errors (exit code: $SETUP_EXIT)"
        DetailPrint "Check the log at: $SETUP_LOG"
    ${EndIf}
    ; Copy log to a user-visible location
    CopyFiles /SILENT "$SETUP_LOG" "$PROFILE\robomate-setup.log"
SectionEnd

;---------------------------------------------------------------------------
; Finish page customization
;---------------------------------------------------------------------------

!define MUI_FINISHPAGE_SHOWREADME ""
!define MUI_FINISHPAGE_SHOWREADME_TEXT "Open setup log"
!define MUI_FINISHPAGE_SHOWREADME_FUNCTION openLog

Function openLog
    ExecShell "open" "$PROFILE\robomate-setup.log"
FunctionEnd
