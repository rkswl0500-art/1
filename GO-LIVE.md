# 실운영 1단계 전환 체크리스트 (GO-LIVE)

v17~v19(7일 캘린더 창 · 읽기 전용 드라이런 · 무료 플랜 전환 패키지)까지 **모의·읽기 전용 검증만** 마친 상태에서,
실제로 켜는 순서를 세 단계로 나눈 문서입니다. **전부 `.env` 스위치 한 줄로 켜고 끄며, 롤백도 한 줄입니다.**

- 기본값은 그대로 **꺼져 있습니다**: `DIGEST_BRIEFING=0` · `PROACTIVE=0` · `WEEKLY_BRIEF=0` · `ALLOW_PAID_API=0`.
- 순서를 건너뛰지 마세요: **1단계 1주 확인 → 2단계 1주 확인 → 3단계**.
- 이 문서의 명령은 Windows PC · 프로젝트 폴더의 PowerShell 기준입니다(`.venv\Scripts\python.exe`).

## 0. 공통 준비 (전 단계 공통 · 한 번만)

```powershell
.\deploy\setup-windows.ps1                      # .venv·의존성·pytest·--dry-run·--doctor (외부 게시 0)
notepad .env                                      # 아래 값을 채웁니다
```

`.env` 에 채울 것:

| 키 | 값 | 이유 |
| --- | --- | --- |
| `SLACK_BOT_TOKEN` | 봇 토큰(`xoxb-…`) | 게시용 |
| `SLACK_CHANNEL` | 알림 받을 채널 ID | 게시 채널 |
| `SHEET_ID` | 업무 원장 시트 ID | 원장 동기화 |
| `GEMINI_API_KEY` / `OPENROUTER_API_KEY` / `GROQ_API_KEY` 중 1개 | 무료 키 | 토론·요약(무료 한도) |
| `EXECUTION_MODE` | `cloud`(PC에 Ollama 없으면) · `local`(Ollama 있으면) | 모델 경로 |
| `JARVIS_ROLE` | `pc` | 없으면 데몬이 운영 주체를 묻고 멈춥니다 |
| `ALLOW_PAID_API` | `0` | 유료 단가 모델 차단(그대로 두세요) |
| `DAILY_TOKENS` · `DAILY_USD` | 예: `100000` · `1` | 하루 상한(넘으면 자정까지 멈춤) |
| `WATCH_CALENDAR` | `1` | 실시간 캘린더(gog 읽기 전용) |
| `CALENDAR_WINDOW_HOURS` | 비우거나 `168` | v17 기본 7일 창(48 로 줄이면 예전 동작) |

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --check-deploy --deploy-mode cloud   # 실패 0 확인 (SLACK·SHEET·키 채운 뒤)
.\.venv\Scripts\python.exe -m debate.jarvis --doctor --online                   # Slack auth.test(무료) 확인
.\.venv\Scripts\python.exe -m debate.jarvis --pipeline-dry-run --pipeline-src data\snapshots-raw --pipeline-out downloads\jarvis-dryrun --pipeline-export
#  ↑ 읽기 전용 드라이런: gog 캘린더 export → 스냅샷 → 주간/통합/능동/대시보드 → downloads\jarvis-dryrun\run-…\pipeline-report.md
#    결과가 "정상" 또는 "부분 성공(카드·예산 스냅샷이 오래됨)"이면 OK. 외부 게시 0.
```

- 카드·고정비 스냅샷은 오래되면(48시간 초과) 자동으로 빠집니다 — 쓰려면 `data\snapshots-raw\raw-cards.json` 을 새로 채워
  `--build-snapshots data\snapshots-raw --snapshots-out state\snapshots` (스냅샷은 카드 별칭·금액만, 개인정보 금지).
- **Slack 무료 플랜 전환(2027-01-02)**: 전날 `.\.venv\Scripts\python.exe -m debate.jarvis --archive` →
  `.\scripts\free-plan-prep.ps1` (= `--free-plan-prep`: 아카이브 전체 재검증 + 점검표 갱신) → 전환 뒤 `.env` 에 `SLACK_FREE_PLAN=1`.
  - `--free-plan-prep` 는 명시적인 **워크스페이스 ID**(`SLACK_TEAM_ID`)와 **대상 채널 ID 목록**(`SLACK_TARGET_CHANNELS`, 쉼표 구분 — 2026-12-26 읽기 전용 확인: 접근 가능한 대화 9개 중 아카이브한 5개)을 manifest 와 대조합니다. 채널별 **최신** 백업(검증된 manifest 시각 기준 24시간 이내 · complete · 누락 없음 · 조회 범위가 전체 조회 또는 전체까지 이어지는 연속 사슬)이 아니면 실패합니다.
  - 연동 앱 수는 읽기 전용 API 로 셀 수 없습니다: Slack → 도구 및 설정 → 앱 관리(slack.com/apps/manage)에서 세어 `SLACK_APP_COUNT` 에 적으세요(한도 10).
  - 2026-12-26 읽기 전용 점검: 접근 가능한 대화 9개(공개 3 · 비공개 1 · DM 5) 중 5개를 아카이브(검증 ok) · 관찰된 앱 계정 1개(ChatGPT) — 전체 설치 앱 목록은 Slack 앱 관리에서 직접 확인.

## 1단계 — 읽기 전용 + 통합 출근 브리핑 (`DIGEST_BRIEFING=1`) · **1주**

`.env` 에 한 줄만 켭니다(다른 것 OFF 유지):

```dotenv
DIGEST_BRIEFING=1
PROACTIVE=0
WEEKLY_BRIEF=0
```

> ⚠ **1단계의 '읽기 전용'은 입력(캘린더 `gog --readonly` · 스냅샷)만 뜻합니다.** `--once` 와 데몬은 읽기 전용이 아닙니다 —
> 기존 Slack 채널 감지(`WATCH_SLACK=1` 이면) · 안건 토론(무료 모델) · 게시 · 원장(`SHEET_ID`) 쓰기가 **함께 실행**됩니다.
> **운영자(정렬님) 승인이 있을 때만** 켜세요. 처음에는 테스트용 채널로 확인하고, 실제 채널이면 출근 60분 전 창에 켜서 통합 브리핑 1통만 나가게 합니다.

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --once          # ⚠ 실제 실행: 게시·원장 쓰기 가능 (출근 60분 전 창이면 통합 브리핑 1통)
.\scripts\register.ps1 -Mode Task                           # 로그인할 때 자동 시작 (끄기: Stop-ScheduledTask -TaskName jarvis-daemon)
```

- 조용한 시간(`QUIET_START` · `QUIET_END` · `QUIET_AUTO`)은 **기본 OFF** 입니다 — 1단계에서는 그대로 두고(출근 브리핑은 P1/조용한 시간과 무관하게 창에 1통),
  **2단계 `PROACTIVE=1` 전에** `.env` 에 `QUIET_START=23:00` · `QUIET_END=07:00` (또는 `QUIET_AUTO=1` — 나이트 20:00~08:00·수면 창 연동)을 넣으세요.

**1주 동안 볼 것 (매일 1분)**

- [ ] 출근 60분 전 **통합 브리핑 1통**(3교대 · 오늘 근무 · 카드/고정비 · API 한도)이 나왔는지 · 같은 근무에 두 번 나가지 않았는지
- [ ] 7일 창이라 미리 보이는 다음 근무가 맞는지(나이트 08:00 로깅 → 실제 20:00 보정 표시 · 데이 기록은 최대 12시간 보정 표시)
- [ ] 잘못 보낸 알림이 없는지 → 있으면 `PROACTIVE`/`WEEKLY_BRIEF` 는 켜지 말고 `data\snapshots-raw`·`state\snapshots` 를 고칩니다
- [ ] `logs\token_usage.jsonl` 의 하루 토큰·USD 가 `DAILY_TOKENS`·`DAILY_USD` 안인지
- [ ] 매일 1회 `--pipeline-dry-run` 으로 같은 날 데이터가 정상(정상/부분 성공)인지 가끔 확인

## 2단계 — 능동 알림 (`PROACTIVE=1`) · **1주**

```dotenv
DIGEST_BRIEFING=1
PROACTIVE=1
WEEKLY_BRIEF=0
```

```powershell
Stop-ScheduledTask -TaskName jarvis-daemon; Start-ScheduledTask -TaskName jarvis-daemon   # .env 다시 읽기
```

**1주 동안 볼 것**

- [ ] 능동 알림이 **스스로 말을 거는** 빈도가 적절한지(카드 실적 마감 · 고정비 · 예산 50/80% · 주간 과로 48시간 · 출근 알림)
- [ ] 같은 알림이 반복되지 않는지(ISO 주 단위 · 쿨다운 24시간/12시간 · 주간 과로 168시간)
- [ ] 조용한 시간(23:00~07:00 · 나이트 후 수면 창)에 P1 이 보류되는지, P0(2시간 이내 일정)만 나가는지
- [ ] 오탐이 있으면 먼저 스냅샷을 고치고, 그래도 문제면 1단계로 롤백

## 3단계 — 주간 브리핑 (`WEEKLY_BRIEF=1`)

```dotenv
DIGEST_BRIEFING=1
PROACTIVE=1
WEEKLY_BRIEF=1
```

```powershell
Stop-ScheduledTask -TaskName jarvis-daemon; Start-ScheduledTask -TaskName jarvis-daemon
```

**볼 것**

- [ ] 일요일 21:00~21:59 한 번만 나가는지(키 `weekly:YYYY-MM-DD` — 같은 날 두 번 없음)
- [ ] '지난 7일 근무시간(조회 범위 검증)' · '다음 주 3교대 합계' · `⚠ 근무 충돌` 줄 — 일반 일정 제목은 `일정` 으로 익명화돼 나오는지
- [ ] 카드·예산 스냅샷이 오래됐으면 '없음 — 건너뜀'으로 솔직하게 나오는지(지어내지 않음)

## 롤백 — 한 줄 (데몬 중지 → `--rollback-switches` → **자동 재시작 없음**: 직접 확인 후 재시작)

> Windows PowerShell 5.1 의 `Get-Content`/`Set-Content` 는 UTF-8 `.env` 를 깨뜨릴 수 있고 문자열 검색은 `PROACTIVE = "true"` 같은 줄을 놓칩니다.
> 그래서 롤백은 jarvis 자신(`--rollback-switches`)이 합니다: `.env` 에서 세 스위치(`DIGEST_BRIEFING`·`PROACTIVE`·`WEEKLY_BRIEF`)의 **모든 줄**(공백·따옴표·중복 포함)을 지우고 각각 `KEY=0` 한 줄로 다시 써 UTF-8(무BOM) 로 원자적 저장한 뒤 **dotenv 파싱 결과**로 세 키가 각각 정확히 `0` 인지 확인합니다.
> **데몬은 자동으로 다시 켜지 않습니다** — `load_dotenv()` 는 이미 있는 **시스템(사용자/컴퓨터) 환경변수**를 덮어쓰지 않기 때문에, 시스템 환경변수에 `PROACTIVE=true` 등이 남아 있으면 `.env` 가 0 이어도 데몬은 켜진 상태로 돌아갑니다. 운영자가 아래를 확인한 뒤 직접 재시작하세요.

```powershell
Stop-ScheduledTask -TaskName jarvis-daemon; & .\.venv\Scripts\python.exe -m debate.jarvis --rollback-switches; [Environment]::GetEnvironmentVariable('DIGEST_BRIEFING','User'), [Environment]::GetEnvironmentVariable('PROACTIVE','User'), [Environment]::GetEnvironmentVariable('WEEKLY_BRIEF','User'), [Environment]::GetEnvironmentVariable('DIGEST_BRIEFING','Machine'), [Environment]::GetEnvironmentVariable('PROACTIVE','Machine'), [Environment]::GetEnvironmentVariable('WEEKLY_BRIEF','Machine')
```

- 위 출력(User·Machine 각 세 줄)이 모두 비어 있거나 `0` 이면 안전합니다 → 운영자가 직접 `.\scripts\register.ps1 -Mode Task` 또는 `Start-ScheduledTask -TaskName jarvis-daemon` 로 다시 켭니다.
- 시스템 환경변수에 `1`·`true` 등이 남아 있으면 지웁니다(예: `[Environment]::SetEnvironmentVariable('PROACTIVE',$null,'User')` · 관리자 PowerShell 에서 `'Machine'`) → 새 PowerShell 창에서 다시 확인한 뒤 재시작합니다.
- 한 단계만 되돌리려면 같은 `--rollback-switches` 가 세 스위치를 모두 0 으로 만듭니다 — 일부만 켜고 싶으면 재시작 전에 `.env` 에서 그 줄만 `=1` 로 바꿉니다.
- 자동 시작을 끄려면: `Disable-ScheduledTask -TaskName jarvis-daemon` · 완전히 빼려면 `Unregister-ScheduledTask -TaskName jarvis-daemon -Confirm:$false`.
- 롤백해도 이미 쌓인 스냅샷·아카이브·원장은 그대로 남습니다(지우지 않습니다).

## 안전 규칙 (항상)

- `ALLOW_PAID_API=0` 유지 — 켜기 전에는 과금 위험을 직접 판단하세요.
- 공개 Git 저장소에 `.env` · `state\` · `logs\` · `archive\` · `reports\` · `downloads\`(실데이터)를 **절대 커밋하지 않습니다**.
- 무료 플랜 전환(2027-01-02) 전에는 `--archive` → `scripts\free-plan-prep.ps1` → `SLACK_FREE_PLAN=1`.
- 한 state 는 한 주체만: PC↔클라우드를 옮길 때는 먼저 실행 중인 쪽을 끄고 `--set-owner-mode` 로 바꿉니다.

## 4단계(선택) — 지능형 코어 v20~v22 (`SIGNALS_ENABLED=0` · `BOT_COMMANDS_ENABLED=0` **기본 OFF**)

v20 시그널 수집기 · v21 대화형 봇 · v22 브리핑 연계는 모두 **기본 꺼짐**이며, 켜지 않아도 기존 동작은 그대로입니다.

- **시그널 수집(읽기 전용 · 유료 호출 0)** — 오프라인 픽스처로 먼저 확인:
  - `--collect-signals --signals-fixture examples\signals\raw-signals.example.json --signals-dry-run`
  - 저장: `--collect-signals --signals-fixture <파일> --signals-out state\snapshots` → `--validate-signals state\snapshots\signals.json`
  - 실공개 피드 수집은 `.env` 에 `SIGNALS_ENABLED=1` + `--collect-signals --signals-url https://... --signals-live` 일 때만(공개 https 호스트만 · DNS 공인 IP 확인 · 429/5xx 백오프 · 회로 차단기 · 실패 시 기존 스냅샷 유지). 단위·범위·신선도는 `SIGNALS_FX_RULES` 등으로 조절하며, **알려진 지표의 단위는 고정**입니다.
  - 한계: `verified=true` 는 **형식·신선도 검증** 통과일 뿐 출처 내용의 사실 검증이 아닙니다.
- **대화형 봇(읽기 전용 · 외부 호출 0)** — 로컬 테스트 `--ask "상태"` · `--ask "시그널"` · `--ask "근무"` (명령: 상태·근무·카드·시그널·브리핑·주간·무료전환·도움말).
  Slack 응답은 `.env` 에 `BOT_COMMANDS_ENABLED=1` 일 때만 켜지며, `BOT_ALLOWED_USERS`·`BOT_ALLOWED_CHANNELS` 를 **설정하면 목록 밖은 전부 차단**(빈 값이면 전부 차단). `--bot-dry-run event.json` 으로 페이로드 한 건을 게시 없이 확인합니다.
- **브리핑·능동 연계** — `state\snapshots\signals.json` 이 있으면 통합 브리핑·주간 브리핑(일요일 21:00)에 시그널 절이 붙고, FX 단계 돌파와 뉴스 alert 가 능동 트리거가 됩니다. 외부 피드 시그널은 **기본 전부 P1**(조용한 시간 보류)이고, 조용한 시간·수면 시간에도 보내려면 `.env` 에 `PROACTIVE_SIGNAL_P0=1` 을 명시적으로 켜야 alert 만 P0 가 됩니다. 본문에는 "자동 형식·신선도 검증만 통과(사실 미검증)" 문구가 붙고, 개인정보가 섞인 피드 항목은 수집 단계에서 격리됩니다.
- **통합 리허설**: `--replay-v22` (오프라인 · 실제 외부 HTTP 0 · 유료 0) — 신선/오래됨/형식오류/모순 피드 · 중복 · 허용목록 차단 · 429·회로 차단기 · 조용한 시간 · 파이프라인 통합 · XSS/PII.
- 롤백: `.env` 에서 두 줄을 지우거나 `SIGNALS_ENABLED=0` · `BOT_COMMANDS_ENABLED=0` · `PROACTIVE_SIGNAL_P0=0` 으로 되돌리고 재시작하면 됩니다.
