#Requires -Version 5.1
<#
.SYNOPSIS
    jarvis-daemon Windows 준비 스크립트 — 설치부터 점검까지 한 번에.

.DESCRIPTION
    Python 3.12 확인 → .venv 생성(있으면 재사용) → 의존성 설치 →
    .env 가 없을 때만 .env.example 복사(있으면 그대로 둠) → pytest →
    --dry-run → --doctor 까지 차례로 실행한다.
    실제 Slack 게시·시트 쓰기·유료 API 호출은 하지 않는다.

.PARAMETER Cloud
    --dry-run --cloud 도 함께 확인한다.

.PARAMETER Online
    --doctor --online (Slack auth.test·Ollama 확인, 무료)까지 실행한다.

.PARAMETER SkipTests
    pytest 를 건너뛴다.

.EXAMPLE
    .\deploy\setup-windows.ps1
    .\deploy\setup-windows.ps1 -Cloud -Online
#>
[CmdletBinding()]
param(
    [string]$Python = "py",
    [string]$PythonArg = "-3.12",
    [switch]$Cloud,
    [switch]$Online,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $root
Write-Host "== jarvis-daemon Windows 준비 ==" -ForegroundColor Cyan
Write-Host "프로젝트 폴더: $root"

# 1) Python 3.12 확인
try {
    if ($Python -eq "py") {
        & py $PythonArg --version
    } else {
        & $Python --version
    }
    if ($LASTEXITCODE -ne 0) { throw "exit $LASTEXITCODE" }
} catch {
    Write-Host "[실패] Python 3.12 를 찾을 수 없습니다. https://www.python.org/downloads/ 에서 3.12 를 설치하세요." -ForegroundColor Red
    exit 1
}

# 2) 가상환경 (있으면 재사용, Python 3.12 인지 확인)
$venv = Join-Path $root ".venv"
$venvPy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "== 1/5 가상환경 만들기 (.venv) ==" -ForegroundColor Cyan
    if ($Python -eq "py") { & py $PythonArg -m venv $venv } else { & $Python -m venv $venv }
    if ($LASTEXITCODE -ne 0) { throw "venv 생성 실패" }
} else {
    Write-Host "== 1/5 가상환경 재사용 ==" -ForegroundColor Cyan
}
try {
    $venvVersion = (& $venvPy -c "import sys; print(str(sys.version_info.major) + '.' + str(sys.version_info.minor))").Trim()
} catch {
    Write-Host "[실패] .venv 의 Python 을 실행할 수 없습니다. .venv 폴더를 지우고 다시 실행하세요." -ForegroundColor Red
    exit 1
}
if ($venvVersion -ne "3.12") {
    Write-Host "[실패] .venv 의 Python 이 $venvVersion 입니다(3.12 필요). .venv 폴더를 지우고 다시 실행하세요." -ForegroundColor Red
    exit 1
}
Write-Host ".venv Python $venvVersion 확인"

# 3) 의존성
Write-Host "== 2/5 의존성 설치 ==" -ForegroundColor Cyan
& $venvPy -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    Write-Host "[실패] pip 업그레이드 실패. 네트워크를 확인하고 다시 실행하세요." -ForegroundColor Red
    exit 1
}
& $venvPy -m pip install -e ".[dev,api]"
if ($LASTEXITCODE -ne 0) { throw "pip install 실패" }

# 4) .env (있으면 건드리지 않는다)
Write-Host "== 3/5 .env 준비 ==" -ForegroundColor Cyan
$envPath = Join-Path $root ".env"
if (-not (Test-Path $envPath)) {
    Copy-Item (Join-Path $root ".env.example") $envPath
    Write-Host ".env 가 없어 .env.example 을 복사했습니다. 키와 채널 ID 를 채우세요." -ForegroundColor Yellow
} else {
    Write-Host ".env 가 이미 있어 그대로 둡니다."
}

# 5) 검증 (모의 실행 — 외부 요청 0)
if (-not $SkipTests) {
    Write-Host "== 4/5 테스트 (pytest) ==" -ForegroundColor Cyan
    & $venvPy -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "pytest 실패" }
} else {
    Write-Host "== 4/5 테스트 건너뜀 (-SkipTests) ==" -ForegroundColor Cyan
}
Write-Host "== 5/5 모의 실행 (--dry-run, 외부 요청 0) ==" -ForegroundColor Cyan
& $venvPy -m debate.jarvis --dry-run
if ($LASTEXITCODE -ne 0) { throw "--dry-run 실패" }
if ($Cloud) {
    & $venvPy -m debate.jarvis --dry-run --cloud
    if ($LASTEXITCODE -ne 0) { throw "--dry-run --cloud 실패" }
}
Write-Host "== 진단 (--doctor) ==" -ForegroundColor Cyan
if ($Online) {
    & $venvPy -m debate.jarvis --doctor --online
} else {
    & $venvPy -m debate.jarvis --doctor
}
$doctorCode = $LASTEXITCODE

Write-Host ""
Write-Host "== 다음 단계 ==" -ForegroundColor Cyan
Write-Host "1. .env 에 SLACK_BOT_TOKEN, SLACK_CHANNEL, SHEET_ID 와 무료 API 키를 채웁니다."
Write-Host "2.  .\.venv\Scripts\python.exe -m debate.jarvis --doctor --online   (Slack, Ollama 확인)"
Write-Host "3.  .\.venv\Scripts\python.exe -m debate.jarvis --replay          (24시간 리플레이 증거)"
Write-Host "4.  .\.venv\Scripts\python.exe -m debate.jarvis --once            (한 번 실제 실행. Slack 게시, 시트 쓰기를 합니다)"
Write-Host "5.  .\scripts\register.ps1 -Mode Task                             (로그인 시 자동 시작)"
Write-Host "종료 코드: 0 성공 · 1 설치, 검증 실패 · 2 진단(--doctor) 실패"
Write-Host "자세한 설명은 JARVIS.md 를 보세요."
if ($doctorCode -ne 0) {
    Write-Host "참고: --doctor 에 실패 항목이 있습니다(대개 .env 값 미입력). 위 체크리스트를 먼저 채우고 다시 실행하세요." -ForegroundColor Yellow
    exit 2
}
Write-Host "[완료] 설치, 검증, 진단 모두 통과했습니다." -ForegroundColor Green
exit 0
