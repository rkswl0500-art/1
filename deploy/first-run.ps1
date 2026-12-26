# jarvis-daemon 처음 실행 마법사 (Windows PowerShell 5.1+)
#   .\deploy\first-run.ps1
#   1) .env 가 없으면 템플릿 생성 -> 2) 메모장으로 열어 빈칸 채우기 -> 3) --init-env-check 점검 -> 4) 다음 안내
# 외부 호출·유료 API 호출 0. 비밀값은 화면에 찍지 않습니다.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }

$envPath = Join-Path $root ".env"
if (-not (Test-Path $envPath)) {
    Write-Host "[1/4] .env 가 없어서 템플릿을 만듭니다..."
    & $python -m debate.jarvis --write-env-template
    if ($LASTEXITCODE -ne 0) { Write-Host "템플릿 생성 실패"; exit 1 }
    Write-Host "[2/4] 메모장에서 .env 를 엽니다 - 필수 3개(SLACK_BOT_TOKEN, SLACK_CHANNEL, SHEET_ID)와"
    Write-Host "      SLACK_TARGET_CHANNELS, SLACK_FREE_PLAN_DATE, SLACK_APP_COUNT 를 채우고 저장하세요."
    Start-Process notepad.exe $envPath -Wait
} else {
    Write-Host "[1/4] .env 가 이미 있습니다 - 덮어쓰지 않습니다."
}

Write-Host "[3/4] 준비 상태를 점검합니다..."
& $python -m debate.jarvis --init-env-check
$code = $LASTEXITCODE

if ($code -eq 0) {
    Write-Host ""
    Write-Host "[4/4] 준비 완료! 다음 순서:"
    Write-Host "  1) python -m debate.jarvis --replay-v26        (오프라인 리허설)"
    Write-Host "  2) 자동 시작 등록(.\scripts\register.ps1)은 운영자 승인 뒤에 - TONIGHT-START.md ② 참고"
    Write-Host "  자세한 순서: TONIGHT-START.md"
} else {
    Write-Host ""
    Write-Host "[4/4] 아직 채울 항목이 있습니다 - 위 '지금 할 일'을 보고 .env 를 고친 뒤 다시 실행하세요:"
    Write-Host "  .\deploy\first-run.ps1"
}
exit $code
