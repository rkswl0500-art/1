# jarvis-daemon 배포 전 점검 (Windows PowerShell 5.1+)
#   .\deploy\preflight.ps1 [-Mode cloud|hybrid|local]
# 유료 모델·Slack 호출 없음. 종료 코드 0 통과 / 1 실패 항목 있음.
param(
    [ValidateSet("local", "hybrid", "cloud")]
    [string]$Mode
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }

$forward = @()
if ($Mode) { $forward += "--mode"; $forward += $Mode }

& $python (Join-Path $root "deploy\check-env.py") @forward
exit $LASTEXITCODE
