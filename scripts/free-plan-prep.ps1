#Requires -Version 5.1
<#
.SYNOPSIS
    Slack 무료 플랜 전환 전 백업 증분·재검증 스크립트.

.DESCRIPTION
    전환(2027-01-02) 전날 한 번 돌리는 마무리 스크립트입니다.
      1) --archive   : 지금 채널의 새 스냅샷(증분 run)을 ARCHIVE_DIR/index.json 에 더합니다(읽기 전용).
      2) --free-plan-prep : 아카이브 전체를 다시 검증하고 점검표(ARCHIVE_DIR/free-plan-checklist.md)를
                           갱신한 뒤 요약을 출력합니다(외부 호출 0 · Slack 을 부르지 않음).
    유료 API 호출 없음. 아카이브 원문은 공개 Git 에 커밋하지 않습니다.

.PARAMETER Python
    파이썬 실행 파일 경로(.venv 가 있으면 그쪽). 기본: \.venv\Scripts\python.exe

.PARAMETER SkipArchive
    새 스냅샷(--archive)을 건너뛰고 재검증·점검표만 갱신합니다.

.EXAMPLE
    .\scripts\free-plan-prep.ps1
    .\scripts\free-plan-prep.ps1 -SkipArchive
#>
[CmdletBinding()]
param(
    [string]$Python = ".venv\Scripts\python.exe",
    [switch]$SkipArchive
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $root
if (-not (Test-Path $Python)) {
    $Python = "python"
    Write-Host ".venv Python 이 없어 PATH 의 python 을 씁니다 (.\deploy\setup-windows.ps1 먼저 실행 권장)." -ForegroundColor Yellow
}
if (-not $SkipArchive) {
    Write-Host "== 1/2 새 스냅샷 (--archive, 읽기 전용) ==" -ForegroundColor Cyan
    & $Python -m debate.jarvis --archive
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[실패] --archive 종료 코드 $LASTEXITCODE — 위 출력의 누락 구간을 확인하고 다시 실행하세요." -ForegroundColor Red
        exit $LASTEXITCODE
    }
} else {
    Write-Host "== 1/2 새 스냅샷 건너뜀 (-SkipArchive) ==" -ForegroundColor Yellow
}
Write-Host "== 2/2 재검증 + 점검표 (--free-plan-prep) ==" -ForegroundColor Cyan
& $Python -m debate.jarvis --free-plan-prep
if ($LASTEXITCODE -ne 0) {
    Write-Host "[실패] --free-plan-prep 종료 코드 $LASTEXITCODE (2 검증 실패 · 3 점검표 실패 항목)" -ForegroundColor Red
    exit $LASTEXITCODE
}
Write-Host "[완료] 아카이브 재검증과 무료 플랜 점검표 갱신을 마쳤습니다." -ForegroundColor Green
exit 0
