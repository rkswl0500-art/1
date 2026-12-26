# 시작 여기서 — 모의 실행 3줄, 실전은 승인 후에

Windows PC 에서 **프로젝트 폴더 안의 PowerShell** 기준입니다.
아래 **① 모의 실행 3줄**은 외부로 아무것도 보내지 않습니다(외부 게시 0 · 유료 호출 0).

## ① 모의 실행 (안전 — 여기까지만 쳐도 점검 끝)
```powershell
.\deploy\setup-windows.ps1
.\.venv\Scripts\python.exe -m debate.jarvis --replay-v11
.\.venv\Scripts\python.exe -m debate.jarvis --replay-week
.\.venv\Scripts\python.exe -m debate.jarvis --doctor --online
```
| 줄 | 하는 일 | 외부로 나가는 것 |
| --- | --- | --- |
| 1 | 설치(`.venv`) · pytest · `--dry-run` · `--doctor` | **없음** |
| 2 | 통합 리허설 **50/50** (v10 39 + v11 11) | **없음** (외부 HTTP 0 · 유료 0) |
| 2.5 | 7일 3교대 카오스 리플레이 **16/16** (168시간 · 672틱 · v13~v16 풀스택) | **없음** (Slack·제공자 모두 스텁 · 유료 0) |
| 3 | 한국어 체크리스트 진단(Slack `auth.test` 만 무료로 확인) | **없음**(조회만) |

## ② 실전 전환 (정렬님 승인이 있을 때만 — 실제로 보냅니다)
> ⚠ 아래 `--once` 는 **실제로 Slack 채널에 게시합니다** — 그 틱에서 처리할 알림이 여러 건이면 **여러 건**이 나가고, `SHEET_ID` 를 채웠으면 **Google 시트(원장)에도 씁니다**. 한 번만 보낸다는 보장이 없으니, 먼저 테스트용 채널·작은 `DAILY_TOKENS` 로 확인하세요.

```powershell
notepad .env                                        # SLACK_BOT_TOKEN · SLACK_CHANNEL · SHEET_ID · 무료 API 키 1개 · EXECUTION_MODE=cloud · JARVIS_ROLE=pc
.\.venv\Scripts\python.exe -m debate.jarvis --check-deploy --deploy-mode cloud
.\.venv\Scripts\python.exe -m debate.jarvis --once
```
- `.env` 값: `SLACK_BOT_TOKEN` · `SLACK_CHANNEL` · `SHEET_ID` · 무료 API 키 1개(`GEMINI_API_KEY` / `OPENROUTER_API_KEY` / `GROQ_API_KEY`), `EXECUTION_MODE=cloud`(PC에 Ollama가 없으면), **`JARVIS_ROLE=pc`**. `JARVIS_ROLE` 이 없으면 데몬은 운영 주체를 추측하지 않고 안내하며 멈춥니다 — 대신 `--set-owner-mode pc` 로 먼저 정해도 됩니다.
- `.env` 는 `.gitignore` 되고 **절대 커밋하지 않습니다**.
- 문제가 없으면 자동 시작(로그인할 때): `.\scripts\register.ps1 -Mode Task` (PM2를 쓰면 `-Mode PM2`).
  끄는 법: 자동 시작만 멈추기 `Disable-ScheduledTask -TaskName jarvis-daemon` · 지금 실행 중인 데몬 멈추기 `Stop-ScheduledTask -TaskName jarvis-daemon` · 다시 켜기 `Start-ScheduledTask -TaskName jarvis-daemon` · 완전히 빼기 `Unregister-ScheduledTask -TaskName jarvis-daemon -Confirm:$false`.

## 통합 출근 브리핑(선택) — 60분 전 한 통
`.env` 에 두 줄을 더하고, 카드·고정비는 로컬 스냅샷으로 넣습니다. (기본 `DIGEST_BRIEFING=0` 은 기존 출근 브리핑 그대로)
```dotenv
DIGEST_BRIEFING=1
WATCH_CALENDAR=1
```
```powershell
# 원본(raw-calendar/raw-cards/raw-budget.json) → 정제된 스냅샷 (화이트리스트만 · 개인정보 버림)
# data\ 는 .gitignore 됨 — 원본은 저장소 밖이나 data\ 아래에 둡니다 (예: data\snapshots-raw)
.\.venv\Scripts\python.exe -m debate.jarvis --build-snapshots data\snapshots-raw --snapshots-out state\snapshots
# 모양은 examples\snapshots\raw\ 를 복사해서 채운다. 검증만 하려면:
.\.venv\Scripts\python.exe -m debate.jarvis --validate-snapshots state\snapshots
# 미리보기(파일 안 씀 · 외부 호출 0):
.\.venv\Scripts\python.exe -m debate.jarvis --digest --dry-run --digest-calendar state\snapshots\calendar.json --digest-cards state\snapshots\cards.json --digest-budget state\snapshots\budget.json
```
- 출근 판정은 실시간 캘린더(`WATCH_CALENDAR=1`, gog)로만 합니다. 오래된 스냅샷 캘린더로 자동 발송하지 않습니다.
- 스냅샷에는 **카드 별칭·금액만** 넣습니다(카드번호·명의자·계좌·거래처·메모 금지 — `--build-snapshots` 가 자동으로 버리고, 별칭에 숫자 4자리 이상·`*`·`@`·`://` 가 있으면 거부합니다). 근무(오피스·데이·나이트) 외 일정 제목은 `일정` 으로 익명화됩니다.

## 클라우드(무료 VM · GitHub Actions)로 돌릴 때
1. Docker: `docker compose up -d --build` (state/·logs/·archive/ 를 호스트 폴더로 마운트, `--cloud`).
2. GitHub Actions: `deploy/jarvis-cloud.yml` 을 웹 UI 로 `.github/workflows/` 에 옮긴다(앱 권한 제약으로 저장소에는 `deploy/` 에 둠). Secrets: `SLACK_BOT_TOKEN` · `SLACK_CHANNEL` · 무료 API 키 · `SHEET_ID`. `JARVIS_ROLE=cloud` 가 들어 있습니다.
3. **한 state 는 한 주체만**: PC↔클라우드를 옮길 때는 먼저 실행 중인 쪽을 끄고 `--set-owner-mode cloud|pc` 로 모드를 바꿉니다(살아 있는 임대가 있으면 거부).
4. 배포 전 점검: `.\.venv\Scripts\python.exe -m debate.jarvis --check-deploy --deploy-mode cloud` — `.env` 없이 돌리면 실패 4건은 정상입니다(필수 키 자리 비어 있음).

## 안전 스위치 (켜져 있는지 확인)
- `ALLOW_PAID_API=0` — 유료 단가 모델은 호출 자체를 막습니다. 이 값을 1로 바꾸기 전에는 과금 위험을 직접 판단하세요.
- `DAILY_TOKENS` · `DAILY_USD` — 하루 상한. 넘으면 KST 자정까지 호출이 멈춥니다.
- Slack 무료 플랜 전환 **2027-01-02**: 전환 전 마지막 `--archive` → `scripts\free-plan-prep.ps1` (또는 `--free-plan-prep`: 아카이브 전체 재검증+점검표 갱신) → `--verify-archive <폴더>` 로 무결성 확인, 전환 뒤 `.env` 에 `SLACK_FREE_PLAN=1`. 아카이브 원문은 공개 Git 에 올리지 않습니다.

## v13~v16 새 기능 (모두 기본 OFF · 외부 호출 0 으로 먼저 확인)

| 하고 싶은 것 | 명령 |
| --- | --- |
| 읽기 전용 입력 커넥터 상태 | `python -m debate.jarvis --connectors` |
| 3교대 출퇴근·수면·피로도 계산 | `python -m debate.jarvis --shift-plan --shift-calendar state/snapshots/calendar.json` |
| 능동 트리거 후보 미리보기 | `python -m debate.jarvis --proactive --connectors-dir state/snapshots` |
| 일요일 21:00 주간 브리핑 미리보기 | `python -m debate.jarvis --weekly --dry-run --weekly-now 2026-12-27T21:00:00+09:00` |
| 로컬 상태 대시보드 HTML 한 장 | `python -m debate.jarvis --render-status --status-out reports/status.html` |
| v18 읽기 전용 드라이런 한 번에 | `python -m debate.jarvis --pipeline-dry-run --pipeline-src data/raw --pipeline-out downloads/jarvis-dryrun --pipeline-export` |
| 개인정보 유출 방지 스캔 | `python -m debate.jarvis --pii-scan` · `--pii-scan --pii-history` |
| 7일 3교대 카오스 리플레이 | `python -m debate.jarvis --replay-week` |

- 실운영 1단계 전환 순서는 **`GO-LIVE.md`** 에 있습니다 — 1단계 읽기 전용+`DIGEST_BRIEFING=1` 1주 → 2단계 `PROACTIVE=1` → 3단계 `WEEKLY_BRIEF=1`, 롤백 한 줄 포함.
- 실운영에서 켜려면 `.env` 에 `PROACTIVE=1` · `WEEKLY_BRIEF=1` 중 필요한 것만 넣습니다(기본 OFF — 넣기 전에는 아무것도 달라지지 않습니다). 3교대 입력은 `JARVIS_CONNECTORS_DIR`, 금지어 목록은 `JARVIS_PII_DENYLIST` 입니다.
- v17: 데몬 캘린더 조회 창은 기본 **7일(168시간)** 입니다 — 주간 브리핑이 '다음 주 3교대 전체'를 합계로 보여 주고 다음 주 일정 충돌도 잡습니다. 예전처럼 앞으로 48시간만 보려면 `.env` 에 `CALENDAR_WINDOW_HOURS=48` 을 넣습니다(1~336).
- 대시보드 HTML 은 실데이터가 들어가므로 `reports/`(무시된 경로) 또는 저장소 밖에만 씁니다 — 공개 Git 에 커밋하지 않습니다.

자세한 설명은 `GUIDE.md`(처음 설치) · `JARVIS.md`(기능별) · `RECOVERY.md`(장애 조치) · `CLOUD.md`(클라우드) 를 보세요.
- v20~v22 지능형 코어 스위치(모두 **기본 OFF**): `SIGNALS_ENABLED=0` (실공개 피드 수집만 켬 — 오프라인 픽스처·`--ask`·`--replay-v22` 는 스위치 없이 안전) · `BOT_COMMANDS_ENABLED=0` (Slack 봇 응답만 켬 — 로컬 `--ask` 는 명시 실행이라 항상 가능). 켤 때는 `BOT_ALLOWED_USERS`·`BOT_ALLOWED_CHANNELS` 로 허용 범위를 먼저 정하고, `--replay-v22` 로 오프라인 리허설을 한 번 돌린 뒤 켭니다.
