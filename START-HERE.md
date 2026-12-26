# 시작 여기서 — 드라이런에서 실전까지 3줄

Windows PC 에서 **프로젝트 폴더 안의 PowerShell** 에 아래 3줄이면 됩니다.
(`.\deploy\setup-windows.ps1` 이 `.venv` 를 만들고 pytest·`--dry-run`·`--doctor` 까지 돌립니다.)

```powershell
.\deploy\setup-windows.ps1
.\.venv\Scripts\python.exe -m debate.jarvis --replay-v11
.\.venv\Scripts\python.exe -m debate.jarvis --once
```

| 줄 | 하는 일 | 외부로 나가는 것 |
| --- | --- | --- |
| 1 | 설치·테스트·모의 실행(`--dry-run`)까지 | **없음** |
| 2 | 통합 리허설(**50/50**, v10 39 + v11 11) | **없음** (외부 HTTP 0 · 유료 0) |
| 3 | ⚠ **실전 1회** — Slack 채널에 실제 게시 | Slack 글 1회 (`.env` 의 `SLACK_CHANNEL`) |

> 3줄 전에 **`.env`** 를 채웁니다: `SLACK_BOT_TOKEN` · `SLACK_CHANNEL` · `SHEET_ID` · 무료 API 키 1개(`GEMINI_API_KEY` / `OPENROUTER_API_KEY` / `GROQ_API_KEY`), `EXECUTION_MODE=cloud`(PC에 Ollama가 없으면). `.env` 는 `.gitignore` 되고 **절대 커밋하지 않습니다**.

## 3줄을 치기 전에 (1분)
```powershell
.\deploy\setup-windows.ps1 -SkipTests       # .venv · .env.example 복사만 먼저 하고 싶을 때
notepad .env                                # 위 값을 채운다
.\.venv\Scripts\python.exe -m debate.jarvis --doctor --online   # [✓] 만 남으면 OK
```

## 잘 되면 켜는 것 — 자동 시작
```powershell
.\scripts\register.ps1 -Mode Task           # 로그인 때 자동 시작 (끄기: -Mode Task -Remove)
```

## 통합 출근 브리핑(선택) — 60분 전 한 통
`.env` 에 두 줄을 더하고, 카드·고정비는 로컬 스냅샷으로 넣습니다. (기본 `DIGEST_BRIEFING=0` 은 기존 출근 브리핑 그대로)
```dotenv
DIGEST_BRIEFING=1
WATCH_CALENDAR=1
```
```powershell
# 원본(raw-calendar/raw-cards/raw-budget.json) → 정제된 스냅샷 (화이트리스트만 · 개인정보 버림)
.\.venv\Scripts\python.exe -m debate.jarvis --build-snapshots inbox\snapshots --snapshots-out state\snapshots
# 모양은 examples\snapshots\ 를 복사해서 채운다. 검증만 하려면:
.\.venv\Scripts\python.exe -m debate.jarvis --validate-snapshots state\snapshots
# 미리보기(파일 안 씀):
.\.venv\Scripts\python.exe -m debate.jarvis --digest --dry-run --digest-calendar state\snapshots\calendar.json --digest-cards state\snapshots\cards.json
```
- 출근 판정은 실시간 캘린더(`WATCH_CALENDAR=1`, gog)로만 합니다. 오래된 스냅샷 캘린더로 자동 발송하지 않습니다.
- 스냅샷에는 **카드 별칭·금액만** 넣습니다(카드번호·명의자·계좌·거래처·메모 금지 — `--build-snapshots` 가 자동으로 버리고, 별칭에 숫자 4자리 이상·`*`·`@` 가 있으면 거부합니다).

## 클라우드(무료 VM · GitHub Actions)로 돌릴 때
1. Docker: `docker compose up -d --build` (state/·logs/·archive/ 를 호스트 폴더로 마운트, `--cloud`).
2. GitHub Actions: `deploy/jarvis-cloud.yml` 을 웹 UI 로 `.github/workflows/` 에 옮긴다(앱 권한 제약으로 저장소에는 `deploy/` 에 둠). Secrets: `SLACK_BOT_TOKEN` · `SLACK_CHANNEL` · 무료 API 키 · `SHEET_ID`. `JARVIS_ROLE=cloud` 가 들어 있습니다.
3. **한 state 는 한 주체만**: PC↔클라우드를 옮길 때는 먼저 실행 중인 쪽을 끄고 `--set-owner-mode cloud|pc` 로 모드를 바꿉니다(살아 있는 임대가 있으면 거부).
4. 배포 전 점검: `.\.venv\Scripts\python.exe -m debate.jarvis --check-deploy --deploy-mode cloud` — `.env` 없이 돌리면 실패 4건은 정상입니다(필수 키 자리 비어 있음).

## 안전 스위치 (켜져 있는지 확인)
- `ALLOW_PAID_API=0` — 유료 단가 모델은 호출 자체를 막습니다. 이 값을 1로 바꾸기 전에는 과금 위험을 직접 판단하세요.
- `DAILY_TOKENS` · `DAILY_USD` — 하루 상한. 넘으면 KST 자정까지 호출이 멈춥니다.
- Slack 무료 플랜 전환 **2027-01-02**: 전환 전 마지막 `--archive`, `--verify-archive <폴더>` 로 무결성 확인, 전환 뒤 `.env` 에 `SLACK_FREE_PLAN=1`. 아카이브 원문은 공개 Git 에 올리지 않습니다.

자세한 설명은 `GUIDE.md`(처음 설치) · `JARVIS.md`(기능별) · `RECOVERY.md`(장애 조치) · `CLOUD.md`(클라우드) 를 보세요.
