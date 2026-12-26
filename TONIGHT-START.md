# 오늘 밤 3분 시작 — 집에 오면 이 순서대로 (v26)

> **무엇이 밖으로 나가나**: `--replay-v26`·`--digest --dry-run`·`--archive-all --dry-run`·`--update-* --dry-run`·`--validate-snapshots`·`--init-env-check` 는 **외부 게시 0 · 유료 호출 0 · 시트 쓰기 0**. `git pull`·`pip install` 은 인터넷 **내려받기만**, 실제 `--archive-all` 은 Slack **읽기만**(메시지 변경 0 · 유료 0). **⑤ `DIGEST_BRIEFING=1` 만이 Slack 게시·시트 쓰기를 실제로 하므로 운영자 승인 뒤에만** 켭니다. 되돌림도 한 줄(⑥).

## ① 받기 · 설치 · 점검 — PowerShell (프로젝트 폴더)

```powershell
git pull origin claude/ai-debate-room-architecture-749t6v
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"        # .venv 없으면: .\deploy\setup-windows.ps1
.\.venv\Scripts\python.exe -m debate.jarvis --init-env-check
```

- `--init-env-check` 가 **지금 할 일**을 번호로 알려줍니다(비밀값은 화면에 찍지 않음). `.env` 가 없으면 마법사: `.\deploy\first-run.ps1`.
- 오프라인 리허설(외부 호출 0): `python -m debate.jarvis --replay-v26` → **35/35 통과**면 준비 완료.

## ② `.env` 에 채울 값 — 이 10개만

| 키 | 넣을 값 | 비고 |
| --- | --- | --- |
| `SLACK_BOT_TOKEN` | `xoxb-…` 봇 토큰 | Slack 앱 → OAuth & Permissions |
| `SLACK_CHANNEL` | 채널 ID (`C…`) | 브리핑이 나갈 채널 |
| `SHEET_ID` | 원장 시트 ID | 데몬 시작 시 필요 |
| `GEMINI_API_KEY` | 무료 키 1개 (`AIza…`) | `OPENROUTER_API_KEY`·`GROQ_API_KEY` 중 하나만 있어도 됨 |
| `SLACK_TARGET_CHANNELS` | 아카이브 채널 ID 쉼표 목록 (`C…,C…`) | `--archive-all`·무료 전환 대상 |
| `SLACK_TEAM_ID` | `T…` 워크스페이스 팀 ID | 무료 전환 게이트가 manifest.team 과 대조 |
| `SLACK_CHANNEL_COUNT` | 대상 채널 수(위 목록 개수, 예 `3`) | 무료 전환 게이트 필수 |
| `SLACK_FREE_PLAN_DATE` | `2027-01-02` | 무료 플랜 전환일(90일 경계) |
| `SLACK_APP_COUNT` | 연동 앱 개수(한도 10) | Slack → 도구 및 설정 → 앱 관리에서 세기 |
| `JARVIS_ROLE` | `pc` | 이 PC 가 운영 주체 |

- 안전값: `ALLOW_PAID_API=0` · `DAILY_TOKENS=100000` · `DAILY_USD=1` · 모든 `*_ENABLED=0`(기본 OFF). `.env` 는 `.gitignore` — 커밋 금지. `--write-env-template` 은 있는 `.env` 를 절대 덮어쓰지 않습니다.

## ③ 카드 · 예산 갱신 — 10초 (먼저 `--dry-run`)

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --update-card --card-alias "신한 B.Big" --spent 247990 --target 270000 --dry-run
.\.venv\Scripts\python.exe -m debate.jarvis --update-card --card-alias "신한 B.Big" --spent 247990 --target 270000
.\.venv\Scripts\python.exe -m debate.jarvis --update-budget --tokens 1200 --usd 0 --limit-tokens 100000 --limit-usd 1 --paused 0 --dry-run
```

- `--dry-run` 을 빼면 저장(0600 원자 저장 → `--validate-snapshots` 즉시 검증).
- 있으면 **그 카드 한 장만** 갱신(`observed_at`=지금), 다른 카드·고정비의 옛 관측 시각은 그대로 → 48시간 넘으면 브리핑에 ⚠ 관측 오래됨·합계 제외.
- 카드번호(원본)·전화번호·이메일·4자리 숫자 별칭은 거부(카드 별칭만). 같은 이름 카드가 둘이면 거부.
- 예산은 6개 값을 지어내지 않습니다 — 같은 날짜 `state/budget.json` 이 있으면 그 값이 기본값, 날짜가 다르면 옮기지 않음. 확인: `--validate-snapshots state\snapshots`

## ④ 무료 플랜 전환 준비 — 다채널 아카이브 (Slack 읽기만 · 운영자 승인 뒤)

```powershell
# .env 에 ARCHIVE_ALL_ENABLED=1 을 넣은 다음 (읽기 전용 · 메시지 변경 0 · 유료 0)
.\.venv\Scripts\python.exe -m debate.jarvis --archive-all --dry-run   # 모의 2채널 · 네트워크 0
.\.venv\Scripts\python.exe -m debate.jarvis --archive-all
```

- 채널마다 24시간 안 최신 검증 백업이 있으면 건너뛰고, 없으면 **전체 재수집**(스레드 답글 누락 방지). 일부 실패해도 계속하고 **다시 실행하면 이어서** 받습니다(실패 시 종료 코드 2).
- `무료전환`(봇) · 주간 브리핑에 **D-day · 아카이브 검증 X/Y · 연동 앱 수 안내**가 같은 숫자로. `gate_ok` 는 대상·워크스페이스·채널 수·앱 수·백업이 모두 통과해야 참.

## ⑤ 1단계 스위치 — `DIGEST_BRIEFING=1` (운영자 승인 뒤 · 한 줄)

```dotenv
DIGEST_BRIEFING=1
WATCH_CALENDAR=1
```

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --digest --dry-run   # 미리보기: 파일 안 씀 · 외부 호출 0
```

- 켜면 데몬이 **Slack 브리핑 게시·원장 시트 쓰기**를 실제로 합니다 — 운영자 승인 뒤에만.
- 나머지(`PROACTIVE`·`WEEKLY_BRIEF`·`SIGNALS_ENABLED`·`AUTO_REFRESH_SIGNALS`·`BOT_COMMANDS_ENABLED`)는 **일단 0 그대로**. 환율 재수집은 `SIGNALS_ENABLED=1` + `AUTO_REFRESH_SIGNALS=1` (`config/signals.yaml` 의 example.com 자리표시자를 실제 공개 피드 주소로 바꾼 뒤).

## ⑥ 되돌리기 — v19 `--rollback-switches` (문자 치환 금지)

```powershell
Stop-ScheduledTask -TaskName jarvis-daemon; & .\.venv\Scripts\python.exe -m debate.jarvis --rollback-switches; [Environment]::GetEnvironmentVariable('DIGEST_BRIEFING','User'), [Environment]::GetEnvironmentVariable('PROACTIVE','User'), [Environment]::GetEnvironmentVariable('WEEKLY_BRIEF','User'), [Environment]::GetEnvironmentVariable('DIGEST_BRIEFING','Machine'), [Environment]::GetEnvironmentVariable('PROACTIVE','Machine'), [Environment]::GetEnvironmentVariable('WEEKLY_BRIEF','Machine')
```

- `--rollback-switches` 가 `.env` 의 세 스위치(`DIGEST_BRIEFING`·`PROACTIVE`·`WEEKLY_BRIEF`)를 dotenv 파싱으로 모두 0 으로 다시 씁니다(자동 재시작 없음). 위 환경변수가 비어 있지 않으면 시스템 값이 `.env` 를 덮어쓰니 지우세요 — 확인 후 직접 `Start-ScheduledTask`.
- 자동 시작 해제: `Unregister-ScheduledTask -TaskName jarvis-daemon -Confirm:$false`
- 아카이브·스냅샷·`.env` 는 전부 로컬(`archive/`·`state/`·`.env`, git 무시)이라 지워도 저장소는 그대로.
