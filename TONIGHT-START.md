# 오늘 밤 3분 시작 — 집에 오면 이 순서대로 (v26)

> **원칙**: 이 문서의 ①~④ 는 전부 오프라인입니다(외부 게시 0 · 유료 호출 0 · 시트 쓰기 0).
> 실제로 무언가를 켜는 건 **⑤ 한 줄(`DIGEST_BRIEFING=1`)** 뿐이고, 되돌리는 것도 **한 줄**입니다.

## ① 받기 · 설치 · 점검 — PowerShell 3줄 (프로젝트 폴더에서)

```powershell
git pull origin claude/ai-debate-room-architecture-749t6v
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"        # .venv 가 없으면 먼저: .\deploy\setup-windows.ps1
.\.venv\Scripts\python.exe -m debate.jarvis --init-env-check
```

- `--init-env-check` 가 **지금 할 일**을 번호로 알려줍니다(비밀값은 화면에 찍지 않습니다).
- `.env` 가 없으면 마법사 한 줄: `.\deploy\first-run.ps1` (템플릿 생성 → 메모장 → 점검).
- 리허설(외부 호출 0): `python -m debate.jarvis --replay-v26` → **33/33 통과**가 나오면 준비 완료.

## ② `.env` 에 채울 값 — 이 8개만

| 키 | 넣을 값 | 비고 |
| --- | --- | --- |
| `SLACK_BOT_TOKEN` | `xoxb-…` 봇 토큰 | Slack 앱 → OAuth & Permissions |
| `SLACK_CHANNEL` | 채널 ID (`C…`) | 브리핑이 나갈 채널 |
| `SHEET_ID` | 원장 시트 ID | 데몬 시작 시 필요 |
| `GEMINI_API_KEY` | 무료 키 1개 (`AIza…`) | `OPENROUTER_API_KEY`·`GROQ_API_KEY` 중 하나만 있어도 됨 |
| `SLACK_TARGET_CHANNELS` | 아카이브할 채널 ID 를 쉼표로 (`C…,C…`) | `--archive-all`·무료 전환 점검 대상 |
| `SLACK_FREE_PLAN_DATE` | `2027-01-02` | 무료 플랜 전환일(90일 경계 계산) |
| `SLACK_APP_COUNT` | Slack 연동 앱 개수(한도 10) | Slack → 도구 및 설정 → 앱 관리에서 세어 적기 |
| `JARVIS_ROLE` | `pc` | 이 PC 가 운영 주체 |

- 그대로 두면 되는 안전값: `ALLOW_PAID_API=0` · `DAILY_TOKENS=100000` · `DAILY_USD=1` · 모든 `*_ENABLED=0`(기본 OFF).
- `.env` 는 `.gitignore` 됩니다 — 커밋하지 마세요. `--write-env-template` 은 **이미 있는 `.env` 를 절대 덮어쓰지 않습니다**.

## ③ 카드 실적 갱신 — 10초 (JSON 손대지 않기)

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --update-card --card-alias "신한 B.Big" --spent 247990 --target 270000
```

- 새 카드면 추가, 있으면 **그 카드 한 장만** 갱신 → `observed_at`=지금(파일 `as_of`=쓰기 시각). 다른 카드·고정비의 옛 관측 시각은 그대로 → 48시간 넘은 항목은 브리핑에서 ⚠ 관측 오래됨·합계 제외.
- 카드번호(원본)·전화번호·이메일·4자리 숫자가 섞인 별칭은 **거부**됩니다(카드 별칭만). 같은 이름 카드가 둘이면 거부.
- 예산 갱신(값을 지어내지 않으니 6개 모두): `--update-budget --tokens 1200 --usd 0 --limit-tokens 100000 --limit-usd 1 --paused 0` (같은 날짜 `state/budget.json` 이 있으면 그 값이 기본값, 같은 날이 아니면 옮기지 않음).
- 미리 보기: 둘 다 `--dry-run` 을 붙이면 파일을 쓰지 않습니다.
- 스냅샷이 신선한지: `python -m debate.jarvis --validate-snapshots state\snapshots`

## ④ 무료 플랜 전환 준비 — 다채널 아카이브 한 번에

```powershell
# .env 에 ARCHIVE_ALL_ENABLED=1 을 넣은 다음 (읽기 전용 · 메시지 변경 0)
.\.venv\Scripts\python.exe -m debate.jarvis --archive-all
```

- 채널마다 24시간 안 최신 검증 백업이 있으면 건너뛰고, 없으면 **전체 재수집**으로 받습니다(스레드 답글 누락 방지). 일부 실패해도 나머지를 계속하고 **다시 실행하면 이어서** 받습니다(실패 시 종료 코드 2).
- 끝나면 `무료전환`(봇) · 주간 브리핑 `Slack 무료 플랜` 절에 **D-day · 아카이브 검증 X/Y · 연동 앱 수 안내**가 같은 숫자로 나옵니다.
- 미리 보기(네트워크 0): `python -m debate.jarvis --archive-all --dry-run`

## ⑤ 1단계 스위치 켜기 — `DIGEST_BRIEFING=1` (한 줄)

```dotenv
DIGEST_BRIEFING=1
WATCH_CALENDAR=1
```

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --digest --dry-run   # 미리보기: 파일 안 씀 · 외부 호출 0
```

- 나머지(`PROACTIVE`·`WEEKLY_BRIEF`·`SIGNALS_ENABLED`·`AUTO_REFRESH_SIGNALS`·`BOT_COMMANDS_ENABLED`)는 **일단 0 그대로**. 하루 돌려 보고 다음 단계로.
- 실시간 환율 재수집을 켜려면 `SIGNALS_ENABLED=1` + `AUTO_REFRESH_SIGNALS=1` (기본 OFF · 레지스트리는 `config/signals.yaml` 의 example.com 자리표시자를 실제 공개 피드 주소로 바꾼 뒤).

## ⑥ 되돌리기 — 한 줄

```powershell
(Get-Content .env) -replace '^DIGEST_BRIEFING=1', 'DIGEST_BRIEFING=0' | Set-Content .env
```

- 데몬까지 멈추려면: `Stop-ScheduledTask -TaskName jarvis-daemon` · 자동 시작 해제: `Unregister-ScheduledTask -TaskName jarvis-daemon -Confirm:$false`
- 아카이브·스냅샷·`.env` 는 전부 로컬(`archive/`·`state/`·`.env`, 모두 git 무시)이라 지워도 저장소는 그대로입니다.

## 한눈 요약

| 하고 싶은 것 | 명령 |
| --- | --- |
| 준비 상태 점검 | `python -m debate.jarvis --init-env-check` |
| 오프라인 리허설 | `python -m debate.jarvis --replay-v26` |
| 카드 10초 갱신 | `python -m debate.jarvis --update-card --card-alias "신한 B.Big" --spent 247990 --target 270000` |
| 채널 전체 아카이브 | `python -m debate.jarvis --archive-all` (`ARCHIVE_ALL_ENABLED=1`) |
| 브리핑 1단계 켜기 | `.env` 에 `DIGEST_BRIEFING=1` |
| 되돌리기 | `.env` 에 `DIGEST_BRIEFING=0` |
