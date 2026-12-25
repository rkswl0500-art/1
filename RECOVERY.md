# Jarvis 장애 복구·롤백 가이드

상태 파일과 복구 원칙, 자주 생기는 장애의 조치 순서, 코드·설정 롤백 방법을 정리했습니다.

## 0. 먼저 기억할 것
- 상태 파일: `state/processed.json`(진행·완료 목록), `state/budget.json`(오늘 사용량·호출 중지), `state/breaker.json`(제공자 회로). 각각 직전 유효본이 `*.bak` 에 남습니다.
- 사용 로그: `logs/token_usage.jsonl` — 호출 단위 기록(call_id 포함). 예산 복구·대조의 기준입니다. **지우지 마세요.**
- Slack 아카이브: `archive/slack/.../messages.json` — 지난 메시지·`[DOPI-REQ]`/`[DOPI-DONE]`/`[안건]`/`[상태]`/`[TOKEN-LOG]` 기록.
- 원칙: **조용히 0으로 초기화하지 않습니다.** 손상·확인이 안 되면 호출을 멈추고 사람이 대조합니다.

## 1. 먼저 멈추기 (비상 정지)
1. 자동 실행: `.\scripts\register.ps1 -Mode Task -Remove` (또는 작업 스케줄러에서 `jarvis` 사용 안 함)
2. GitHub Actions: 저장소 → Actions → 워크플로 비활성화(Disable workflow)
3. 실행 중이면 PowerShell 창에서 Ctrl+C

## 2. 증상별 복구

### 2-1. `hold: state recovered from .bak` 오류가 뜬다
`processed.json` 이 손상돼 `.bak`(한 박자 이전 상태)에서 복구됐고, 중복 게시를 막으려고 외부 게시를 멈춘 상태입니다.
1. Slack 채널에서 마지막 게시 시각 이후의 글을 확인합니다. `.bak` 이후에 이미 나간 글이 있는지 봅니다.
2. 다 나간 것으로 확인되면: `state/processed.json` 에서 `"hold"` 항목을 지우고 저장합니다(JSON 문법 유지: `"hold": "recovered_from_bak",` 줄 삭제).
3. `python -m debate.jarvis --doctor` 로 `상태 복구 보류(hold)` 항목이 사라졌는지 확인한 뒤 `--once` 로 재개합니다.
4. 이미 나간 글의 작업 키가 `done` 에 없다면 다시 게시될 수 있습니다 — 그 경우 해당 글을 지우거나, 작업 키를 `state.processed.json` 의 `done` 배열에 추가해 건너뛰게 합니다.

### 2-2. `ambiguous digest` 오류가 뜬다
조용한 시간 동안 모은 보류 알림을 보내는 도중 멈춘 경우입니다. 확인 후에만 지웁니다.
- **게시 성공 확인됨** → `state/processed.json` 의 `digest` 에 있던 작업 키(`keys`)를 `done` 으로 옮기고 `digest` 삭제
- **게시 안 됨 확인됨** → `digest` 만 삭제하고 다음 주기에 다시 시도
- **확인 불가** → 그대로 두세요(보류 유지, 중복 발송 안 함)

### 2-3. 예산 (`budget.json`) 손상 · 호출 중지
- `paused: true` 는 정상 동작입니다(일일 상한 도달 → KST 자정에 자동 해제). `--doctor` 에 `오늘 예산: 호출 중지 상태` 로 보입니다.
- `corrupt: true` (원본·`.bak` 모두 손상 또는 필수 필드 누락): 사용 로그로 사용량은 채워 두었지만 **확인 전까지 호출이 멈춰 있습니다.**
  1. `logs/token_usage.jsonl` 의 오늘 줄 수·합계와 Slack 게시 내역을 대조합니다.
  2. 맞으면 `state/budget.json` 에서 `"corrupt"`, `"paused"` 를 지우고(`"paused": false` 로) 저장 → 재개. 맞지 않으면 그대로 두고 사람이 판단합니다.
- `.bak` 복구만 된 경우: 상태 사용량은 로그 합계보다 작아지지 않게 자동으로 올려집니다. `--doctor` 로 `state/budget.json` 정상인지 확인하세요.
- 사용량을 줄이고 싶으면 `DAILY_TOKENS`·`DAILY_USD` 를 조정합니다(기본은 자정 초기화).

### 2-4. 회로 차단 (`state/breaker.json`)
- 제공자(예: groq-free)가 429·타임아웃·401 로 연속 실패하면 잠시 차단되고 다음 무료 제공자로 폴백합니다. 쿨다운이 지나면 자동으로 한 번 시험합니다.
- 급히 다시 쓰고 싶으면 `python -m debate.jarvis --doctor` 로 상태를 본 뒤, `state/breaker.json` 의 해당 제공자 항목을 지우거나 파일 전체를 백업 후 삭제합니다(회로 초기화 = 다음 호출부터 다시 시도).
- `401/403` 은 키 문제이므로 회로만 지우지 말고 `.env` 의 키를 먼저 고칩니다.

### 2-5. `processed.json` 이 깨졌다 / 둘 다 깨졌다
- 원본만 깨짐 → `.bak` 에서 자동 복구 + `hold`(2-1 절차).
- 원본이 없고 `.bak` 만 있음 → `.bak` 으로 복구 + `hold`.
- 둘 다 깨짐 → 조용히 초기화하지 않고 오류로 멈춥니다. 백업(아래 2-6)이나 Slack 아카이브에서 직전 상태를 복원하세요. 최후 수단으로 새 상태로 시작하려면 `state/processed.json`·`.bak` 을 다른 폴더로 **이동(보관)** 후 다시 실행합니다(지난 메시지가 중복 처리될 수 있음).

### 2-6. GitHub Actions 체크포인트 복원
1. 저장소 → Actions → 해당 실행 → Artifacts 에서 `jarvis-<run_id>-<attempt>`(state.gpg) 다운로드
2. 복호화: `gpg --batch --pinentry-mode loopback -o saved.tar -d state.gpg` (암호는 `STATE_PASSWORD` 시크릿과 같은 값)
3. 압축 해제: `tar xf saved.tar` — `state/processed.json`, `state/budget.json`, 있으면 `state/breaker.json`·`state/*.bak`, `logs/token_usage.jsonl` 이 풀립니다.
4. 사용 기록이 있는데 `logs/token_usage.jsonl` 이 없으면 워크플로가 자동 초기화하지 않고 멈춥니다. 로그를 함께 복원하거나, 예산 대조 후 사람이 판단합니다.

### 2-7. 실제로 뭐가 나갔는지 확인할 때
- Slack 아카이브: `python -m debate.jarvis --archive` (또는 `--archive --dry-run` 으로 미리 보기) → `archive/slack/<team>/<channel>/<시각>/messages.json`·`summary.md`. `index.json` 에 실행별 목록과 SHA-256 이 있습니다.
- 토큰·비용: `python -m debate.jarvis --doctor` 또는 운영 중 `[비용]`·`[TOKEN-REPORT]` 명령, `logs/token_usage.jsonl`.

## 3. 코드 롤백
1. 되돌릴 지점 찾기: `git log --oneline --merges` (예: PR 머지 커밋 `d37c05d`)
2. 머지 커밋 되돌리기: `git revert -m 1 d37c05d` → 충돌 해결 → `git push`
3. 또는 이전 ZIP(예: `jarvis-daemon-v7.zip`)을 풀어 그 폴더에서 실행합니다. 상태 파일(`state/`, `logs/`)은 새 코드 폴더로 **복사**하면 이어서 동작합니다.
4. 되돌린 뒤에는 `python -m pytest -q` 와 `python -m debate.jarvis --dry-run` 으로 확인합니다.

## 4. 설정 되돌리기
- `.env` 는 고치기 전에 `.env.bak-YYYYMMDD` 로 복사해 둡니다(스크립트는 기존 `.env` 를 덮어쓰지 않습니다).
- 값 하나씩 되돌린 뒤 `--doctor` → `--dry-run` → `--once` 순으로 확인합니다.

## 5. 비밀값 사고 (토큰·키 노출)
1. Slack: 해당 앱 → 토큰 회전(재설치/재발급) → `.env` 의 `SLACK_BOT_TOKEN` 교체
2. 무료 API 키: 제공자 콘솔에서 키 삭제·재발급 → `.env` 교체
3. Actions 시크릿도 같은 값으로 교체, `STATE_PASSWORD` 는 새 값으로 바꾸고 이전 아티팩트는 삭제
4. 도구 출력·로그·아카이브에서 키 모양 문자열(`sk-`·`xoxb-`·`gsk_`·`AIza`)은 자동 마스킹(`***`)되지만, 이미 나간 기록은 직접 확인합니다.

## 6. 증거 남기기 (복구 후)
```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --doctor > doctor.txt
.\.venv\Scripts\python.exe -m debate.jarvis --replay --out reports\replay-after-recovery
```
`reports\replay-after-recovery\replay-report.md` 와 `doctor.txt` 를 보관하면 원인·조치를 나중에 되짚기 쉽습니다.
