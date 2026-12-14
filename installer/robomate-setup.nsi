; robomate-setup.nsi — NSIS installer for robomate
; Detects MSYS2, installs uv + Python + robomate, configures harnesses.
; Built by GitHub Actions; see .github/workflows/build-installer.yml

;---------------------------------------------------------------------------
; Pass the selected commit to makensis as ROBOMATE_REF.
; ROBOMATE_VERSION is a display and filename label.
;---------------------------------------------------------------------------

!ifndef ROBOMATE_VERSION
  !define ROBOMATE_VERSION "dev"
!endif
!ifndef ROBOMATE_REF
  !error "Define ROBOMATE_REF as a full, lowercase commit SHA."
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
Unicode true
RequestExecutionLevel user
SetCompressor /SOLID zlib

;---------------------------------------------------------------------------
; Modern UI 2
;---------------------------------------------------------------------------

!include "MUI2.nsh"
!include "nsDialogs.nsh"
!include "LogicLib.nsh"

!define MUI_ABORTWARNING

Var MSYS2_DIR
Var CORP_MODE
Var CHECKOUT_DIR
Var SETUP_LOG
Var SETUP_EXIT

;---------------------------------------------------------------------------
; Pages
;---------------------------------------------------------------------------

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
Page custom envDetectPage envDetectPageLeave
Page custom optionsPage optionsPageLeave
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_SHOWREADME ""
!define MUI_FINISHPAGE_SHOWREADME_TEXT "Open setup log"
!define MUI_FINISHPAGE_SHOWREADME_FUNCTION openLog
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

    ; --- Build detection summary ---
    StrCpy $1 "Environment Detection$\r$\n"
    StrCpy $1 "$1==============================$\r$\n$\r$\n"

    ${If} $MSYS2_DIR != ""
        StrCpy $1 "$1[OK]  MSYS2 found: $MSYS2_DIR$\r$\n"
    ${Else}
        StrCpy $1 "$1[!!]  MSYS2 not found.$\r$\n"
        StrCpy $1 "$1      Install MSYS2 from https://www.msys2.org/$\r$\n"
        StrCpy $1 "$1      Then re-run this installer.$\r$\n"
    ${EndIf}

    ; Check for harnesses
    StrCpy $1 "$1$\r$\nHarness CLIs on PATH:$\r$\n"

    nsExec::ExecToStack '"$SYSDIR\cmd.exe" /d /c "$SYSDIR\where.exe" claude 2>nul'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  claude (Claude Code)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  claude not found$\r$\n"
    ${EndIf}

    nsExec::ExecToStack '"$SYSDIR\cmd.exe" /d /c "$SYSDIR\where.exe" codex 2>nul'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  codex (Codex CLI)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  codex not found$\r$\n"
    ${EndIf}

    nsExec::ExecToStack '"$SYSDIR\cmd.exe" /d /c "$SYSDIR\where.exe" opencode 2>nul'
    Pop $0
    Pop $2
    ${If} $0 == 0
        StrCpy $1 "$1  [OK]  opencode (OpenCode)$\r$\n"
    ${Else}
        StrCpy $1 "$1  [--]  opencode not found$\r$\n"
    ${EndIf}

    nsExec::ExecToStack '"$SYSDIR\cmd.exe" /d /c "$SYSDIR\where.exe" agy 2>nul'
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
    ; Use a monospace font for alignment
    CreateFont $0 "Consolas" 9
    SendMessage $envLabel ${WM_SETFONT} $0 1

    nsDialogs::Show
FunctionEnd

; Use the same detection path for interactive and silent invocation.
!macro FindMsys2At candidate
    ${If} ${FileExists} "${candidate}\usr\bin\bash.exe"
    ${AndIf} ${FileExists} "${candidate}\usr\bin\env.exe"
        StrCpy $MSYS2_DIR "${candidate}"
        Return
    ${EndIf}
!macroend

Function .onInit
    StrCpy $CORP_MODE "0"
    !insertmacro FindMsys2At "C:\msys64"
    !insertmacro FindMsys2At "$PROGRAMFILES\MSYS2"
    !insertmacro FindMsys2At "$PROGRAMFILES64\MSYS2"
    ReadRegStr $0 HKCU "Software\MSYS2" "InstallDir"
    ${If} $0 != ""
        !insertmacro FindMsys2At "$0"
    ${EndIf}
FunctionEnd

Function envDetectPageLeave
    ${If} $MSYS2_DIR == ""
        MessageBox MB_OK|MB_ICONSTOP "Install MSYS2 from https://www.msys2.org/ and run the installer again."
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

    ${NSD_CreateCheckbox} 0 32u 100% 12u "Use Windows certificate trust for uv (corporate proxies)"
    Pop $corpCheck
    ${NSD_SetState} $corpCheck $CORP_MODE

    ${NSD_CreateCheckbox} 0 52u 100% 12u "Clone a checkout for scripted runs (start-run.py, agent-launcher.py)"
    Pop $checkoutCheck


    ${NSD_CreateLabel} 20u 68u 60u 12u "Checkout path:"
    Pop $0

    ${NSD_CreateText} 80u 66u 220u 14u "$PROFILE\robomate"
    Pop $checkoutInput
    ${If} $CHECKOUT_DIR != ""
        ${NSD_SetState} $checkoutCheck ${BST_CHECKED}
        ${NSD_SetText} $checkoutInput $CHECKOUT_DIR
    ${Else}
        EnableWindow $checkoutInput 0
    ${EndIf}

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
        ${NSD_GetText} $checkoutInput $CHECKOUT_DIR
        ${If} $CHECKOUT_DIR == ""
            MessageBox MB_OK|MB_ICONSTOP "Enter a path for the source checkout."
            Abort
        ${EndIf}
    ${Else}
        StrCpy $CHECKOUT_DIR ""
    ${EndIf}
FunctionEnd

;---------------------------------------------------------------------------
; Install section
;---------------------------------------------------------------------------

; Pass wizard choices as data through the process environment.
!macro SetSetupEnvironment name value
    StrCpy $0 "${value}"
    System::Call 'Kernel32::SetEnvironmentVariableW(w "${name}", w r0) i .r1'
    ${If} $1 == 0
        SetErrorLevel 1
        Abort "Could not set ${name} for setup."
    ${EndIf}
!macroend

Section "Install" SecInstall
    ${If} $MSYS2_DIR == ""
        SetErrorLevel 1
        Abort "MSYS2 is required. Install it from https://www.msys2.org/ and retry."
    ${EndIf}
    InitPluginsDir
    SetOutPath $PLUGINSDIR
    File "setup.sh"
    ClearErrors
    CreateDirectory "$LOCALAPPDATA\robomate"
    ${If} ${Errors}
        SetErrorLevel 1
        Abort "Could not create the setup log directory."
    ${EndIf}

    StrCpy $SETUP_LOG "$LOCALAPPDATA\robomate\setup.log"
    !insertmacro SetSetupEnvironment "ROBOMATE_REF" "${ROBOMATE_REF}"
    !insertmacro SetSetupEnvironment "ROBOMATE_CHECKOUT" "$CHECKOUT_DIR"
    !insertmacro SetSetupEnvironment "CORP_MODE" "$CORP_MODE"
    !insertmacro SetSetupEnvironment "LOG_FILE" "$SETUP_LOG"

    DetailPrint "Running setup via MSYS2 UCRT64. Log: $SETUP_LOG"
    nsExec::ExecToLog '"$MSYS2_DIR\usr\bin\env.exe" MSYSTEM=UCRT64 MSYS2_PATH_TYPE=inherit CHERE_INVOKING=1 /usr/bin/bash --login ./setup.sh'
    Pop $SETUP_EXIT
    ${If} $SETUP_EXIT != 0
        SetErrorLevel 1
        Abort "Setup failed ($SETUP_EXIT). See the details and $SETUP_LOG."
    ${EndIf}
SectionEnd

Function openLog
    ExecShell "open" "$SETUP_LOG"
FunctionEnd
