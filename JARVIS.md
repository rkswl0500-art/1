# jarvis-daemon v17 운영 안내

클라우드 및 하이브리드 운영은 [CLOUD.md](CLOUD.md)를 참고한다. 아래 로컬 설정은 EXECUTION_MODE=local 기준이다.

AI Debate Room b92b86d 기반 전체 소스다. 기존 CLI와 UI는 README.md를 참고한다. dobby 폴더에 `dobby-os` 원본과 맞춘 `ledger.gs`·`dopi-bridge.cjs`·`runner.cjs`(러너는 `SHEET_ID` 환경변수화와 batch-update 절대경로만 다름)를 포함한다. 인증 정보는 포함하지 않는다.

## 설치와 격리 테스트

Windows PowerShell에서 압축을 풀고 프로젝트 루트로 이동한다. Python 3.12, Ollama, Node.js, gog CLI가 필요하다. PM2는 해당 방식을 고를 때만 설치한다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,api]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m debate.jarvis --dry-run
Copy-Item .env.example .env -Confirm
ollama pull qwen2.5:14b
ollama pull llama3.1:8b
ollama list
```

dry-run은 임시 폴더에서 실제 consensus 엔진과 Node.js 브리지·러너를 실행한다. 모델·Slack·원장 입력은 모의 데이터다. DONE과 REQ의 변경 계획을 검사한다. 네트워크 요청이 없다. TESTS.txt와 DRY-RUN.txt는 Linux에서 실행한 기록이다.

12GB 환경에서는 Ollama의 OLLAMA_MAX_LOADED_MODELS와 OLLAMA_NUM_PARALLEL을 각각 1로 둔 뒤 Ollama를 다시 시작한다. 데몬도 발언을 직렬로 처리한다. 모델 교체 지연, 컨텍스트 크기, 다른 GPU 사용량에 따라 CPU로 일부 넘어갈 수 있다. 실행 중 ollama ps로 확인한다.

## .env 설정

- Slack 앱을 #dobi-briefing에 초대하고 channels:history 및 chat:write 권한을 부여한다. 비공개면 groups:history를 사용한다. SLACK_BOT_TOKEN을 채운다. 기본 300초, INTERVAL은 300~600초다. 한 번의 작업이 끝난 뒤 대기한다.
- 최초 시작 시점부터 감시한다. 기존 미처리 안건도 포함하려면 첫 시작 전에 OLDEST에 시작 직전 Slack ts를 넣는다. 0은 전체 기록을 읽으며 이전 시스템의 완료 내역은 자동 이관되지 않는다. 최초 수집 전에 범위를 정한다.
- 기본 MODELS는 두 로컬 모델이다. 한 모델만 쓰면 서로 다른 역할 두 명을 같은 모델로 구성한다. 혼합 예시는 아래와 같다. 외부 모델을 넣으면 안건과 토론 내용이 해당 제공자에게 전송된다. 선택한 키와 모델 제공 여부를 확인한다.

```dotenv
MODELS=ollama/llama3.1:8b,gemini-free/gemini-3.6-flash,openrouter-free/meta-llama/llama-3.3-70b:free,groq-free/llama-3.3-70b-versatile
```

- RATES의 각 배열은 입력과 출력 100만 토큰당 USD 단가다. 0은 무료 할당량을 가정한다. 과금 계정이면 실행 전 실제 단가로 바꾼다. 로컬 전기료는 제외한다. 데몬 호출만 집계하며 기존 웹 UI와 CLI의 별도 호출은 제외한다.
- DAILY_TOKENS와 DAILY_USD 중 하나라도 다음 호출의 추정 예산을 감당하지 못하면 Slack에 경고하고 한국 시간 다음 날까지 모델 호출을 멈춘다. 입력 UTF-8 바이트와 여유분, 최대 출력량으로 사전 예약하고 실제 usage로 정산한다. 오류·누락·비정상 종료 시 예약량을 비용으로 간주한다. 추정치와 실제 청구는 다를 수 있으므로 유료 제공자 한도도 설정한다.
- 일반 예시 `[안건] 회의록 자동화 방안`. 봇과 답글을 제외한 최상위 메시지만 읽는다. 최대 3라운드 만장일치, 미합의 시 절충안과 검토 필요 상태를 남긴다. DONE은 토론 종료를 뜻한다.
- 외부 인계 예시 `[DEBATE] [실행] 배포 결과 조회`. EXEC_USERS에 쉼표로 구분한 Slack 사용자 ID를 넣는다. 허용된 작성자와 명시적 실행 표식, 합의가 모두 있어야 REQ를 보낸다. 기본 허용 목록은 비어 있다. 외부 변경이나 결제는 자동 수행하지 않는다.

## DOBBY 연결과 검증

첨부된 두 파일(`dopi-bridge.cjs`, `runner.cjs`) 모두 `ledger.gs`를 요구한다. `dobby/ledger.gs`는 `dobby-os`의 실제 `ledger.gs` 원본과 같은 내용이다. 상태 서열 `stateStages`(`예정·대기·미착수·신규·접수 전` < `진행 중·진행·착수·처리 중` < `잠정·검수 수용·증거 대조·인증 대기` < `완료·종결`; `미완료`와 모르는 상태는 서열 밖), `isDowngrade` 되돌림 가드(`allowDowngrade:true`일 때만 허용, `잠정`·`완료` 행은 서열 밖 상태로 덮지 못함), 다중 패치 `planLedger`, 빈 행을 건너뛰고 마지막 데이터 행 다음에 새 ID를 추가하는 계산, 문자열/유한수 값 처리, 기본 dry-run인 `syncWith`, Apps Script용 `syncLedger`·`runSyncLedgerDryRun`을 그대로 포함한다. B6:M6 헤더가 다르거나 원장에 같은 ID가 두 번 있거나 모르는 열·허용되지 않는 값이 오면 fail-closed로 멈춘다. `dobby/ledger.test.cjs`가 이 규약을 합성 그리드로 검사한다(`node --test dobby/ledger.test.cjs`, pytest `test_dobby_ledger_node_regression_suite`가 함께 실행). 같은 원장을 동시에 수정하는 다른 작업이 있으면 쓰기 직전에 충돌할 수 있다.

1. 기존 .env에서 RUNNER_ARGS를 제거하고 DOBBY_DIR=./dobby로 지정한다. SHEET_ID에 대상 스프레드시트 ID를 설정한다. 동봉한 runner.cjs는 dobby-os 원본에서 고정 문서 ID를 SHEET_ID 환경변수로 바꾸고 batch-update 파일에 절대경로를 사용하도록 한 것 말고는 같다. dopi-bridge.cjs는 원본과 같다. 외부 러너로 교체하면 사전 계획의 문서 ID가 SHEET_ID와 일치해야 한다.
2. Node.js 22 이상과 러너 규약을 지원하는 gog 실행 파일을 PATH에 등록한다. 작업 계정에서 인증한다. gog --readonly sheets get 문서ID "업무 원장!B6:M" 결과는 ok=true 및 data.values가 있는 JSON이어야 한다. 쓰기는 sheets batch-update --data-json @파일 --input RAW --no-input 형식을 요구한다. 일반 gog 배포판과 옵션이 다를 수 있다. 먼저 복제 시트에서 확인한다.
3. 먼저 테스트 채널과 복제 시트를 양쪽에 설정한다. OLDEST를 지정하고 테스트 안건 한 건을 올린 후 아래 명령을 실행한다. --once는 실제 게시·쓰기 경로이므로 범위에 주의한다.

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --once
Get-Content state\processed.json -Encoding UTF8
Get-Content logs\token_usage.jsonl -Tail 10
```

4. 스레드의 TOKEN-LOG와 DOPI 메시지를 확인한다. dopi-bridge.cjs의 ok와 patches를 검사하고 gog sheets get으로 업무 원장 B6:M을 조회한다. 같은 업무 ID가 한 행에만 있고 상태가 비어 있지 않으며 J열에 해당 안건의 JV 식별자가 있어야 완료 처리한다. 미반영이면 messages와 grid를 담은 단일 JSON 파일로 runner.cjs --input 파일 --out 폴더 --strict --json을 실행한다. 계획과 문서 ID를 대조하고 원장이 바뀌지 않은 경우에만 --apply --yes --writer gog를 추가한다. 러너가 모든 변경 셀을 재검증한 뒤 데몬도 원장을 다시 읽는다. state/runner에는 입력 스냅샷과 보고서가 남으므로 비공개로 관리한다. 러너가 표식을 보존하지 않거나 신규 DONE을 거절하면 보류된다. 테스트와 운영은 다른 설치 폴더로 분리한다.

## 상시 실행

작업 스케줄러 방식은 아래 첫 명령을 사용한다. PM2를 쓰려면 나머지 두 명령만 실행한다.

```powershell
.\scripts\register.ps1 -Mode Task

npm install -g pm2
.\scripts\register.ps1 -Mode PM2
```

둘 다 현재 사용자 로그인 시 시작한다. PM2 방식은 pm2 save와 로그인 시 resurrect를 사용하며 같은 계정의 기존 PM2 앱도 저장한다. PC 전원·네트워크·로그인과 Ollama 실행을 유지하고 절전 모드를 해제한다. 재부팅 후 로그인 전에는 실행되지 않는다. 중지는 Stop-ScheduledTask -TaskName jarvis-daemon 또는 pm2 stop jarvis-daemon을 사용한다.

## 장애와 확장

- state/processed.json의 jobs는 대기 작업, done은 필터 제외를 포함한 처리 완료 키 목록이다. 게시 후 원장 오류가 나면 다음 주기에 원장 단계부터 재시도한다. Slack 게시 응답이 불명확하면 sending 상태로 보류한다. 데몬을 멈추고 스레드를 대조하여 게시됐으면 posted에 답글 ts를 문자열로 기록하고 sending 키를 지운다. 미게시가 확실하면 sending만 지워 재시도한다. TOKEN-LOG는 장애 시 중복될 수 있다.
- state/budget.json과 logs/token_usage.jsonl, state/debates.db는 보존한다. 안건과 모델 응답이 포함될 수 있으므로 .env와 함께 접근 권한을 제한한다. 파일 잠금으로 같은 폴더의 동시 실행을 차단한다.


## v2 외부 신호 감지

기존 설치는 Slack 입력만 활성화된다. gog 기본 계정에 Calendar와 Gmail 읽기 권한을 연결하고 .env에 아래 값을 넣은 뒤 재시작한다. 각 WATCH 값을 0으로 바꾸면 해당 입력의 신규 수집을 중지한다. 기존 대기 작업은 계속 처리하며 Slack 출력과 원장 설정은 필요하다.

```dotenv
WATCH_SLACK=1
WATCH_CALENDAR=1
WATCH_GMAIL=1
GMAIL_MODEL=qwen2.5:14b
```

- 기본 캘린더에서 오피스, 데이, 나이트 또는 데이 근무, [나이트] 같은 제목으로 근무 시간을 등록한다. 자정을 넘는 근무는 다음 날 종료로 등록한다. 종일 일정은 KST 자정부터 종료일 자정 직전까지로 본다. 앞으로 캘린더 조회 창(v17: `CALENDAR_WINDOW_HOURS`, 기본 168시간=7일 · 48로 줄이면 v16 이전과 같음)과 겹치는 일정 중 근무와 겹치거나 2시간 이내 시작하는 일반 일정을 선별한다. 종료와 시작이 맞닿으면 충돌이 아니다. calendar:<event_id>:<updated> 단위로 한 번만 알리므로 충돌을 이미 알린 일정은 임박 시 재공지하지 않는다.
- 받은편지함 최근 2일을 조회한다. 발신자, 제목, 라벨과 제공되는 미리보기만 로컬 Ollama로 분류한다. GMAIL_MODEL은 qwen2.5:14b 또는 llama3.1:8b다. 분류 오류 시 유료 모델로 전환하지 않고 조회 기간 내 다시 시도한다. 제외한 메일도 gmail:<message_id>로 done에 기록한다. 분류 토큰은 비용 0으로 일일 한도 및 TOKEN-LOG에 포함한다.
- 선별된 제목은 토론 모델과 브리핑 채널, 원장에 전달될 수 있다. 외부 모델 전송을 피하려면 MODELS도 기본 Ollama로 유지한다. 외부 신호는 DONE으로만 게시한다. REQ는 기존 Slack 승인 조건을 따른다.
- --dry-run은 세 입력과 분류기를 모의 구현으로 대체하고 두 번 폴링한다. 실제 계정 권한, gog 버전 호환성, 모델 분류 정확도는 별도 확인이 필요하다. --once는 실제 게시와 원장 쓰기가 발생할 수 있다.

## v3 상태 및 출근 브리핑

- SLACK_CHANNEL을 #dobi-briefing의 채널 ID로 지정한다. WATCH_SLACK=1이면 최상위 메시지에 단독으로 쓴 `[상태]` 또는 `[STATUS]`를 다음 폴링에서 발견하는 즉시 스레드로 답한다. 기존 INTERVAL은 300~600초다. Ollama의 로컬 GET /api/tags가 실패해도 나머지 정보를 표시한다.
- WATCH_CALENDAR=1이면 BRIEFING_MINUTES(기본 60, 1~1440)분 전부터 출근 직전까지 첫 조회 때 채널에 게시한다. 창은 폴링 간격보다 길게 잡는다. 근무일은 시작일의 KST 날짜다. 나이트는 08시로 기록해도 20시, 오피스와 데이는 08시로 보정한다. 충돌 계산은 원래 일정 길이를 보존한다. 종일 근무 기록은 24시간으로 계산하므로 정확한 충돌 판정에는 근무 길이를 지정한다.
- 조회 시점부터 24시간 동안의 일정 중 충돌 우선 10건을 표시한다. WATCH_GMAIL=1이면 최근 이틀 받은편지함에서 IMPORTANT, STARRED 또는 기존 로컬 분류 통과 메일의 제목을 최대 5건 표시한다. 프로모션은 제외한다. 채널 멤버에게 제목이 공개된다.
- 두 알림은 유료 모델과 원장 호출 없이 예산 중지 중에도 작동한다. 기존 안건과 일정·메일 토론은 별도로 MODELS 설정을 따른다. 전체를 로컬로 운영하려면 기본 Ollama 모델을 유지한다. 처리 키는 `status:<ts>`, `briefing:<YYYY-MM-DD>:<근무명>`이다. 게시 결과가 불명확하면 위 sending 복구 절차를 따른다.

## Slack 아카이브와 무료 플랜 대비 (선행)

dobi 워크스페이스의 Slack Pro 체험은 2027-01-01에 끝나고 2027-01-02 무료 플랜으로 자동 전환된다(업그레이드하지 않으면 결제 없음). 무료 플랜에서는 90일 이전 메시지·파일 열람이 막히므로 전환 전에 채널 기록을 로컬에 남긴다. `--archive`는 Slack GET(`conversations.history`·`conversations.replies`·`auth.test`)만 쓰며 모델 호출이나 게시는 없다.

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --archive --dry-run   # 모의 Slack 검증, 네트워크 없음, 유료 호출 0
.\.venv\Scripts\python.exe -m debate.jarvis --archive             # 실제 채널 스냅샷 (읽기 전용)
```

- 저장 경로: `ARCHIVE_DIR`(기본 `archive/slack`) 아래 `<team_id>/<channel_id>/<YYYYMMDDTHHMMSS+0900>/`에 `messages.json`·`summary.md`·`manifest.json`, 그리고 실행 이력 `index.json`. `archive/`는 .gitignore에 있어 커밋되지 않는다.
- `messages.json`: 최상위 메시지(`messages`), 스레드 답글(`threads`), `[DOPI-REQ]`·`[DOPI-DONE]`·`[안건]`·`[상태]`·`[TOKEN-LOG]` 신호(`signals`), DOPI-DONE이 없는 미완료 업무(`pending_tasks`), 누락 구간(`missing_ranges`). 첨부파일은 id·name·size·mimetype 메타데이터만 남기고 내려받지 않는다.
- `manifest.json`: 요청/수집 범위, 개수, 누락 구간, 파일별 SHA-256, `complete`(누락이 없을 때만 true).
- Slack의 `conversations.history`는 스레드 답글을 다 주지 않으므로 `thread_ts`가 달린 메시지는 `conversations.replies`로 따로 받는다. 얻지 못한 구간은 성공으로 처리하지 않고 `missing_ranges`에 남긴다.
- `SLACK_FREE_PLAN=0`(기본, 전환 전)이면 `OLDEST`부터 끝까지 받는다. 전환 뒤 `SLACK_FREE_PLAN=1`로 켜면 `OLDEST`가 90일보다 오래돼 있을 때 90일 경계로 자르고 그 앞 구간을 `free_plan_90d_limit` 누락으로 기록한다. 경계는 `inclusive=true`로 요청하고, OLDEST가 정확히 90일 경계면 자르지 않는다.
- 중간 페이지에서 API 오류·권한 오류·타임아웃이 나도 이미 받은 페이지는 저장한다. 실패 구간은 `missing_ranges`(`history_api_error`·`thread_api_error`)로, 답글 수가 `reply_count`보다 적으면 `reply_count_mismatch`로, 중복 ts가 나오면 `duplicate_ts`·`duplicate_reply_ts`로, Slack이 이력 제한을 알리면(`is_limited`) `slack_is_limited`로 남기고 `complete=false`, 종료 코드 2로 끝난다. 호출 전에 600초 시간 예산을 검사하고, 각 요청은 남은 시간만큼 `asyncio.wait_for`로 자른다(초과 시 `time_budget_exceeded`).
- 아카이브 파일은 0600·폴더는 0700 권한으로 쓰고, Git 저장소 안이면서 `.gitignore`로 무시되지 않는 출력 경로(`--out`)는 거부한다. 원문이 커밋으로 새는 것을 막기 위해서다.
- Slack API가 HTTP 429(`Retry-After`) 또는 `ratelimited`를 주면 짧게 쉬었다가 최대 3회까지 다시 보낸다. 다만 `Retry-After`가 상한(기본 30초)을 넘으면 기다려서 다시 보내지 않고 그 자리에서 보류한다(아카이브에서는 해당 구간 누락으로 기록).

## v5 알림 우선순위·조용한 시간·비용 리포트

- 알림은 세 단계다. **P0**는 바로 보낸다 — `[상태]`·`[비용]` 요청 응답, 출근 브리핑, Daily Cap Kill-switch, 과금 의심 API 경고(결제 실패·크레딧 소진), 2시간 이내 임박 일정. **P1**은 조용한 시간에 보류했다가 끝나면 보낸다 — 예산 임계치 경고, API 한도 경고, 근무 충돌 일정, 중요 메일. **P2**는 일반 `[안건]` 토론 결과다.
- 조용한 시간은 기본 꺼져 있다(기존 설치 유지). `QUIET_START=23:00`·`QUIET_END=07:00`을 넣으면 고정 시간(한국 시간)으로 켜진다. `QUIET_AUTO=1`이면 캘린더 근무(나이트 08:00 로깅 → 20:00~익일 08:00 보정, 최대 12시간)에서 수면 창을 정한다: 오피스·데이 근무일과 휴무는 `QUIET_START`~`QUIET_END`(기본 23:00~07:00) P0만, 나이트 근무 중(20:00~08:00)은 P0·P1 허용(P2는 보류), 나이트 퇴근 후 09:00~17:00은 P0만. 캘린더를 못 읽으면 마지막으로 성공한 근무(`state.last_shifts`)로 같은 판정을 하고, 그마저 없으면 기본 시간만 쓴다.
- 조용한 시간 동안 보류된 알림(예산·API 경고)은 끝나면 `*조용한 시간 보류 알림* N건` 한 메시지로 묶어 보낸다. 보류 중에 이미 지나간 일정 알림은 보내지 않고 버린다.
- `[TOKEN-REPORT]`·`[TOKEN]`·`[비용]`을 채널에 단독으로 쓰면 그 스레드에 오늘 모델별 호출 수·토큰·USD와 예산 잔여를 답한다. `[상태]`·출근 브리핑에도 오늘 호출 수·토큰 합계가 붙는다.
- `ALERT_THRESHOLDS`(기본 50,80)에 도달하면 날짜+임계치당 한 번 경고한다. 100%는 기존 Kill-switch 경고가 맡는다. 예산 상태와 token_usage.jsonl 합계가 다르면(중단·추정 정산) 리포트에 차이를 적는다.
- Gmail의 API 한도·과금 경고는 모델 호출 없는 규칙으로 먼저 판정한다(예산이 멈춰 있어도 계속 작동). 신뢰하는 발신 도메인(openai.com·google.com·openrouter.ai·groq.com)과 경고 키워드가 둘 다 맞아야 하고, 프로모션·스팸 라벨은 뺀다. 결제 실패·크레딧 소진·유료 전환은 P0(1시간 구간), 한도·할당량 경고는 P1(기본 6시간 구간, `API_ALERT_BUCKET_HOURS`)으로 제공자별로 묶어 한 번만 알린다.
- 기존 v4 동작(조용한 시간 꺼짐, P1/P2 즉시 발송)은 기본값으로 유지된다. `.env.example`의 새 값은 설치자가 직접 켠다.
- 보류 중이던 일정이 2시간 이내로 임박하면 기존 작업 키를 버리지 않고 P0로 올린다. P0 임박 일정은 모델·예산과 무관하게 `⏰ 임박 일정 알림` 규칙 메시지를 먼저 바로 보내고, 대응안 토론은 `debate:<일정키>` 별도 작업으로 그 알림의 스레드에 붙는다(무료 키가 없거나 예산이 멈춰 있으면 토론은 대기).
- 조용한 시간 동안 `filter_logs`(메일 분류 토큰 로그) 요약은 보내지 않고 깨어 있을 때 보낸다. 보류 알림 요약은 10건씩 나눠 보내고 남은 건 다음 주기에 다시 보낸다(유실 없음). 요약 게시 도중 종료됐을 수 있으면 `state.digest`(`keys`·`body`)가 남아 재게시하지 않고 보류한다. 복구는 Slack 스레드를 대조해: 게시 성공을 확인했으면 해당 `keys`를 `done`으로 옮기고 `digest`를 지운다. 게시되지 않은 것을 확인했으면 `digest`만 지우면 다음 주기에 다시 보낸다. 확인할 수 없으면 그대로 둔다(중복 발송 방지).
- 예산 중지 중에는 일반 메일만 건너뛰고(`continue`) 뒤의 API 경고 메일은 계속 잡는다. API 경고 판정은 `이름 <주소>`에서 실제 주소의 도메인을 정확히 비교하며(서브도메인만 허용, 표시 이름 위조·비슷한 도메인 불통과), 인증 헤더는 확인하지 않으므로 알림 본문에 그 사실을 밝힌다.
- 나이트 근무의 12시간(익일 08:00) 상한은 `briefing.schedule` 한 곳에서 정규화하고, 브리핑 표시·일정 충돌 판정·조용한 시간이 모두 이 값을 쓴다.

## v6 회로 차단기·상태 복구·진단

- **회로 차단기 (`state/breaker.json`)**: 프로바이더 호출이 실패하면(429·타임아웃·5xx) 연속 실패를 기록한다. `BREAKER_THRESHOLD`(기본 3)에 닿으면 `BREAKER_COOLDOWN_S`(기본 600초) 동안 그 제공자를 건너뛰고 다음 후보로 폴백한다. 쿨다운이 지나면 한 번 시험(반열림)해 보고 성공하면 닫고, 실패하면 쿨다운을 두 배(최대 `BREAKER_MAX_COOLDOWN_S`, 기본 3600초)로 늘린다. 401/403 같은 설정 오류는 한 번에 열고 최소 3600초 유지한다.
- **폴백 체인**: cloud 모드 후보 순서는 MODELS에 적은 원격 모델 → 키가 있는 나머지 무료 프리셋의 첫 모델(Gemini → OpenRouter → Groq 순) → 전부 열리면 규칙 필터만(토론 대기). 하이브리드에서 Ollama가 정상이어도 회로가 열려 있으면 클라우드로 간다. `[상태]`의 '폴백' 줄에 `groq-free 회로 열림 → gemini-free`처럼 표시한다. 회로가 새로 열리면 `⚠ 회로 차단` 알림(P1, 제공자·시간당 1회)을 남긴다.
- **토론 참가자 고정**: 토론은 시작 전 고른 참가자로만 돌린다. 도중 실패는 그 토론의 실패(미합의·중단)이며 참가자를 바꿔 끼우지 않는다. 폴백 제공자는 다음 주기의 새 토론으로 처음부터 시작한다.
- **원자적 저장과 복구**: `state/processed.json`·`state/budget.json`·`state/breaker.json`은 임시 파일 → replace로 쓰고, 이전 파일이 유효한 JSON이면 `*.bak`에 남긴다. 읽을 때 원본이 손상됐으면 `.bak`으로 복구한다(손상된 원본으로 저장해도 `.bak`은 덮어쓰지 않는다). processed.json을 복구하면 `⚠ 상태 복구` 알림(P1)이 한 번 나간다. 둘 다 깨졌으면 조용히 초기화하지 않고 오류로 멈춘다.
- **호출 단위 정산(call_id)**: 예약(`pending`)과 `logs/token_usage.jsonl` 행에 `call_id`를 남긴다. 로그에는 행이 써졌는데 상태 반영 전에 멈춘 경우 다시 청구하지 않고 반영만 하고, 로그에도 없으면 예약량 전액을 추정치로 청구한다.
- **무료 플랜 가드**: `SLACK_FREE_PLAN=1`이면 Slack 커서(`OLDEST`)가 90일보다 오래됐을 때 90일 경계로 자르고 잘린 구간을 `state.clamped_ranges`에 남긴다(최근 20건).
- **`jarvis-daemon --doctor [--online]`**: 한국어 체크리스트로 Python·의존성·`.env`(BOM 포함)·EXECUTION_MODE·Slack 토큰/채널·무료 API 키·MODELS·INTERVAL·예산·브리핑·조용한 시간·Node.js(22+)·dobby 스크립트·gog·SHEET_ID·state 파일 손상/복구 가능·예산 중지·폴더 쓰기·아카이브 경로 안전을 점검한다. `--online`을 주면 Slack `auth.test`(무료)와 Ollama `/api/tags`까지 확인한다. 유료 모델 호출은 0회이며 실패 항목이 있으면 종료 코드 1이다. 비밀값은 출력하지 않는다(토큰은 끝 4자리만).
- Actions 체크포인트에는 `logs/token_usage.jsonl`과 `state/breaker.json`도 포함된다(`deploy/jarvis-cloud.yml`, `CLOUD.md`).
- **회로 검사 위치·반열림 1회**: `BreakerGate`가 예산 예약(Guard)보다 바깥에서 회로를 먼저 검사한다. 회로가 열린 제공자는 호출·예산 예약·토큰 차감·실패 횟수 증가 없이 거부된다. 반열림 시험은 직렬 호출에서 한 번만 시도되고, 실패하면 바로 cooldown을 두 배로 늘려 다시 연다.
- **정상 팀과 예비 후보 분리**: 정상일 때는 primary(설정한 원격 모델, 없으면 키 있는 프리셋 전체)만 쓴다. primary가 모두 열렸을 때만 예비 후보(fallback)로 바꾸므로 참가자 수가 늘거나 다른 제공자가 섞이지 않는다. local 모드는 회로가 닫히면 `self.specs`를 자동으로 되돌린다.
- **`.bak` 복구 시 보류(hold)**: processed.json을 `.bak`에서 불러오면 `state.hold = "recovered_from_bak"`가 서서, 사람이 Slack 스레드를 대조하고 hold를 지울 때까지 외부 게시·원장 쓰기를 하지 않는다(틱이 오류로 알린다). doctor도 hold를 경고한다. 예산은 원본·백업이 모두 손상되면 오늘 사용 로그로 다시 계산하고, 로그도 없으면 조용히 0으로 초기화하지 않고 `paused`(호출 중지)로 선다. 복구 뒤에도 상태 사용량은 로그 합계보다 적어지지 않게 큰 쪽을 택한다. `.bak` 자체도 원자적으로 교체하며 Actions 체크포인트에 `state/*.bak`도 들어간다.
- **무료 플랜 경계**: 커서가 90일 경계로 잘리거나 경계와 같으면 `conversations.history`를 `inclusive=true`로 요청해 경계에 정확히 걸친 메시지도 받는다.
- **doctor 보강**: state 파일은 JSON 문법뿐 아니라 필수 필드(processed: channel·done·jobs / budget: day·tokens·usd·paused / breaker: providers)까지 확인하고, `hold`·`corrupt`·회로 차단기 설정(`BREAKER_*`)·`ALERT_THRESHOLDS`·`API_ALERT_BUCKET_HOURS`도 점검한다. 오류 메시지에 섞인 키 모양 문자열(`sk-`·`xoxb-`·`gsk_`·`AIza` 등)은 `***`로 지운다.
- **손상 복구의 안전장치**: 예산은 최초 실행과 손상을 구분하고, 원본·백업이 모두 손상이거나 필수 필드(`day·tokens·usd·paused`)가 없으면 오늘 사용 로그로 사용량을 다시 계산하되 `paused`·`corrupt`로 세워 사람이 대조할 때까지 호출을 중지한다(자정이 지나면 해제). processed.json은 원본이 없고 `.bak`만 있어도 복구하며 hold를 적용한다. 첫 실행에는 빈 `logs/token_usage.jsonl`을 만들어 두고, 사용 기록이 있는데 로그만 없는 경우에는 자동으로 빈 로그를 만들지 않는다(Actions 복원 단계도 같다).
- **호출 시각 기준(가상 시계)**: 회로 차단기 cooldown 등은 tick 시작 시각이 아니라 호출 순간의 시각(`Daemon.call_now`)으로 계산한다. `Daemon(..., clock=...)`로 가상 시계를 주입할 수 있고 리플레이 테스트가 이걸 쓴다.

## v7 24시간 리플레이·Windows 원클릭 준비

- `jarvis-daemon --replay [--out 폴더]` — 2026-12-27 하루(KST)를 가상 시계(`Daemon(clock=...)`)로 돌려 24개 항목을 검증하고 `replay-report.md`·`replay-report.json`을 남긴다(기본 `reports/replay-2026-12-27/`, `reports/`는 .gitignore). 모의 Slack·시각에 맞춰 공개되는 캘린더/메일·결정론적 FakeProvider·dry-run 원장만 쓰므로 **외부 요청 0회·유료 호출 0회**다.
- 리플레이가 다루는 하루: 00:05 조용한 시간에 [안건] 보류 → 01:30 OpenRouter 한도 경고 메일 → 06:00 [비용] 즉시 응답 → 07:00 보류 요약 + [안건]·주간 회의(근무 충돌) 토론 → 09:00 [실행] 안건 DOPI-REQ → 09:30 중요 메일 토론이 일일 토큰 상한에서 Kill-switch → 12:05 groq-free 429 회로 차단 → gemini-free 폴백 → 12:07 [상태] → 19:00 나이트 출근 브리핑 → 20:30 22:30 일정 임박 규칙 알림(P0, 토론은 별도 대기) → 20:35 나이트 근무 중 P2 [안건] 보류 → 23:40 보류 유지 → Slack 아카이브 완료. 검증 항목이 하나라도 실패하면 리포트에 ✗로 남고 종료 코드 1이다.
- `deploy/setup-windows.ps1` — Windows PowerShell에서 한 번 실행하면 Python 3.12 확인 → `.venv`(있으면 재사용하고 Python 3.12가 맞는지 확인, 아니면 멈추고 삭제 안내) → pip 업그레이드(실패 시 멈춤) → `pip install -e ".[dev,api]"` → `.env`가 없을 때만 `.env.example` 복사(있으면 그대로 둠) → pytest → `--dry-run`(`-Cloud`면 `--cloud`도) → `--doctor`(`-Online`이면 Slack·Ollama까지)를 차례로 실행한다. 실제 게시·시트 쓰기·유료 호출은 하지 않는다. `-SkipTests`로 테스트만 건너뛸 수 있다. 종료 코드는 0 성공 · 1 설치/검증 실패 · 2 진단(--doctor) 실패로 구분한다.
- 리플레이 검증(24항목): 하루 20항목 + 회로 차단기 실제 경로 3항목(429 예외를 내는 가짜 제공자로 차단→게이트 거부→폴백 호출·예산 정산) + 예상 밖 예외 1항목. 외부 HTTP는 `httpx.AsyncClient.send`를 막아 호출 횟수 0회를 실제로 세고, 아카이브는 모든 메시지 ts 집합을 기대 집합과 대조한다. 익일 00:00 예산 자동 초기화·데몬 재시작 복구·나이트 08:00 종료와 수면창 09:00~17:00 경계도 확인한다.

## v8 아카이브 대화록·무결성 검증·무료 플랜 점검표

- `--archive` 스냅샷은 이제 네 파일이다: `messages.json`(구조화 JSON) · `summary.md`(요약) · **`transcript.md`(사람이 읽는 Markdown 대화록)** · `manifest.json`(SHA-256 매니페스트). `transcript.md`는 날짜별로 묶어 `### HH:MM:SS · 사용자 · ts …` 제목 아래에 본문을 인용(>)하고, 스레드 답글은 부모 바로 아래 `#### ↳ …`로 붙이며, 첨부는 이름·크기·형식만 적는다. 매니페스트 `files`에 세 파일의 sha256·bytes가 모두 들어간다(`schema_version` 2).
- **`jarvis-daemon --verify-archive <폴더|루트>`** — 외부 요청 없이 아카이브를 다시 대조한다: 매니페스트의 파일별 SHA-256·바이트 크기, 필수 파일(messages.json·summary.md·transcript.md), JSON 구조와 스키마 버전, `archive_id`, `counts`와 messages.json 실제 건수(메시지·스레드·답글·신호·미완료). 폴더 대신 루트를 주면 `index.json`이 반드시 있어야 하고(없거나 `null`·빈 목록이면 실패), 루트 안에서 `archive_id`로 찾은 폴더만 검증하며 `manifest_sha256`·중복 ID·index의 channel·counts와 manifest의 일치, index에 없는 아카이브 폴더도 실패로 본다. 심볼릭 링크와 루트 밖 경로는 거부한다. 무결성(`ok`)과 수집 완전성(`complete`)은 따로 표시한다. 문제가 있으면 종료 코드 2. 매니페스트에 없는 파일은 경고만. `--archive` 실제 실행 뒤에는 **아카이브 루트 전체(index 포함)**를 자동 검증하고 실패하면 종료 코드 3이다. `index.json`이 손상돼 있으면 덮어쓰지 않고 `index.json.corrupt-<시각>`으로 보존한 뒤 루트 안의 manifest를 훑어 기록을 다시 채운다(지난 기록이 조용히 사라지지 않음).
- **무료 플랜 전환 점검표** — `--archive`가 아카이브 루트에 `free-plan-checklist.md`(0600)를 쓴다. 90일 경계(= 전환일 − 90일, 00:00 KST)와 남은 일수(D-n), 이미 전환된 시점(전환일 00:00부터) 구분, 경계 이전 가장 오래된 메시지 경고, 백업 최신성(`created_at`이 하루 넘게 지난 경우), 채널 수(`SLACK_CHANNEL_COUNT` 대비 — 검증되고 complete=true인 아카이브의 manifest 채널만 집계, 부분 수집·index 채널 변조는 세지 않음), 연동 앱 수(`SLACK_APP_COUNT` / 한도 10개: 10개는 한도 준수·추가 설치 불가, 11개 이상은 초과, 8개부터 주의)를 점검하고 체크리스트를 남긴다. `jarvis-daemon --free-plan-checklist`로 출력만 할 수도 있다. 전환일은 `.env`의 `SLACK_FREE_PLAN_DATE=YYYY-MM-DD`(예: `2027-01-02`).
- **대화록 안전 처리·방어**: 대화록의 본문은 HTML 태그와 외부 이미지 문법(`![…](…)`)을 무력화해 편집기에서 열어도 스크립트·외부 요청이 일어나지 않는다(원문은 messages.json에 그대로). 숫자가 아닌 ts가 들어와도 수집·정렬·대화록이 중단되지 않고, 범위 계산에서는 제외된다. 신호 추출은 코드 블록·인용(>) 줄을 예시로 보고 빼며, 여러 명을 멘션한 뒤의 태그도 잡는다. 미완료 업무 판정은 요청보다 뒤(또는 같은 시각)의 DOPI-DONE만 완료로 세고, 시각을 비교할 수 없으면 미완료로 남긴다.
- 무료 플랜 전환 전에는 `SLACK_FREE_PLAN=0`으로 과거 전체를 받고, 전환 뒤에는 `SLACK_FREE_PLAN=1`로 90일 경계 가드를 켠다. 아카이브 원문은 `.gitignore`의 `archive/` 또는 저장소 밖에만 두고 공개 저장소에 커밋하지 않는다.

## 처음 쓰는 사람을 위한 5줄 안내

(자세한 설치 순서는 `GUIDE.md`, 장애 조치·롤백은 `RECOVERY.md` 를 보세요.)

1. Windows PowerShell에서 `.\deploy\setup-windows.ps1` 실행 (Python 3.12 설치 후).
2. `.env`를 열어 `SLACK_BOT_TOKEN`·`SLACK_CHANNEL`·`SHEET_ID`와 무료 API 키 중 하나를 채운다.
3. `.\.venv\Scripts\python.exe -m debate.jarvis --doctor --online` 으로 체크리스트의 초록 [✓]를 확인한다.
4. `.\.venv\Scripts\python.exe -m debate.jarvis --replay` 로 하루 시뮬레이션과 증거 리포트를 확인한다.
5. `.\.venv\Scripts\python.exe -m debate.jarvis --once` 로 한 번 실행해 본다 — **이 명령은 실제로 Slack에 게시하고 시트에 쓴다.** .env를 채운 뒤에만 실행하고, 문제가 없으면 `.\scripts\register.ps1 -Mode Task` 로 자동 시작을 등록한다.

## v9 무중단 운영 패키징 — 폴백 알림·배포 점검·임대

- **알림 폴백(`src/debate/fallback.py`)** — Slack 게시가 실패하면 예외로 멈추지 않고 `logs/fallback/`에 보관한다: 사람이 읽는 일별 요약 `fallback-YYYY-MM-DD.md`, 실제로 보내지 않는 이메일 초안 `email-*.eml` + 페이로드 `email-*.json`(0600), 대기 큐 `queue.jsonl`, 상태 `state/fallback.json`. 게시 연속 실패 `FALLBACK_AFTER`(기본 2)회면 폴백 모드로 들어가 `FALLBACK_COOLDOWN_S`(기본 300초) 동안 Slack 호출을 쉬고, 쿨다운 뒤 probe 한 번이 성공하면 폴백 모드를 끄고 대기 큐를 순서대로 다시 전달한 뒤 `🛠 Slack 연결 복구 — 폴백 보관 알림 N건을 전달했습니다` 를 남긴다. 큐 항목은 재시도 횟수를 세어 `FALLBACK_MAX_RETRIES`(기본 5)를 넘으면 `dead` 로 표시하고, 연속 실패가 이어지면 `FALLBACK_ALERT_EVERY`(기본 10)회마다 경보를 남긴다. Slack 조회 실패는 따로 세어 `FALLBACK_AFTER`회 연속이면 경보하고, 조회 성공만으로 게시 폴백 모드는 풀지 않는다. 같은 (채널·스레드·본문) 알림은 큐에 중복으로 쌓지 않는다. 폴백으로 보관된 글은 게시 ts 가 없어 원장 동기화는 건너뛰고 `processed` 완료로 표시한다. `[상태]` 끝줄에 `알림 경로 · …` 가, `--doctor` 에 `Slack 폴백 상태` 가 나온다.
- **배포 전 점검(`src/debate/preflight.py`)** — `jarvis-daemon --check-deploy [--deploy-mode cloud]` 또는 `deploy/preflight.sh` / `deploy/preflight.ps1` / `deploy/check-env.py`. 외부 호출 0회로 `.env` 필수 키(SLACK_BOT_TOKEN·SLACK_CHANNEL, cloud/hybrid 는 무료 API 키 ≥1)·선택 키·값 형식·예시/자리표시자 값·`.gitignore` 안전 목록·배포 파일 존재와 **하드코딩 시크릿 스캔**(찾은 값은 출력하지 않고 파일:줄·종류만)을 점검한다. 실패가 있으면 종료 코드 1.
- **중복 실행 방지(`src/debate/lease.py`)** — 실행 시작 시 `state/lease.json` 에 주인(`JARVIS_OWNER` 또는 호스트:pid)과 heartbeat(ttl = INTERVAL×3)를 남기고, 다른 주인이 살아 있는 임대를 쥐고 있으면 이번 실행을 건너뛴다. 반복 실행은 매 주기 임대를 갱신하고, 끝나면 자기 임대만 지운다. state 폴더를 공유할 때만 서로 보이므로 로컬 PC와 클라우드 중 하나만 켠다(`CLOUD.md`).
- **배포 파일** — `docker-compose.yml`(state/logs/archive 호스트 마운트, `--cloud`, restart, read_only, mem_limit, doctor 헬스체크), `Dockerfile`(`deploy/` 포함·`HEALTHCHECK --doctor`), `deploy/jarvis-cloud.yml`(Poll 전 `--check-deploy --deploy-mode cloud` 단계, `JARVIS_OWNER=cloud-<run_id>`, 체크포인트에 `state/fallback.json`·`state/lease.json`·`logs/fallback/*` 포함).
- `.env.example` 에 `FALLBACK_AFTER`·`FALLBACK_COOLDOWN_S`·`FALLBACK_MAX_RETRIES`·`FALLBACK_ALERT_EVERY`·`FALLBACK_EMAIL_TO`·`JARVIS_OWNER` 를 추가했다.
- **v9 리뷰 보강** — ① 중복 게시 방지: 모든 게시에 본문 해시 12자리 고유 ID를 붙이고 `SlackWeb.post` 가 `client_msg_id`(ID→UUID5)와 `metadata.event_payload.id` 를 보낸다. 실패를 확정 실패와 게시 여부 불명(시간 초과·응답 유실: `ambiguous`)으로 나눠, 불명 항목은 큐에 `ambiguous` 로 두고 복구 뒤 채널 이력에서 같은 ID를 찾으면 재게시하지 않고 delivered 로 넘긴다. 못 찾으면 같은 `client_msg_id` 로 다시 보낸다. 원래 스레드(`thread_ts`)는 유지해 회신하고 `thread_not_found` 면 채널로 내려보낸다. ② 주기 복구·원장 인계: `flush_pending()` 을 Daemon 이 매 틱 끝에 불러 새 알림이 없어도 보관된 알림을 전달하고, 게시 성공 시에도 대기 항목이 있으면 바로 flush 한다. 폴백으로 보관된 원장 대상 글은 `state.pending_ledger[queued_id]` 에 남겨 나중에 전달된 ts 로 `ledger.sync` 를 마저 한다. ③ 운영 주체 모드: `state/owner-mode.json`(pc|cloud, `JARVIS_ROLE` 또는 cloud 모드면 cloud)을 처음 실행이 고정하고 반대 주체 실행은 종료 코드 2 로 거부 — `jarvis-daemon --set-owner-mode cloud|pc` 로만 전환. 임대는 실행별 token(uuid)을 쓰고 `state/lease.lock` FileLock 으로 감싸 같은 owner 이름의 다른 실행이 남의 임대를 지울 수 없다. ④ preflight: git 추적 파일(`git ls-files`)은 건너뜀 규칙보다 우선 검사, `.env.*`·`.eml` 도 스캔, 파일 수 한도 초과·읽기 실패는 ok=false. `SHEET_ID` 는 필수(Ledger 가 요구). `ALLOW_PAID_API`(기본 0): RATES 에 0 이 아닌 단가가 있는 모델은 cloud/hybrid 에서 Daemon 이 시작할 때 `ValueError('ALLOW_PAID_API')` 로 막고 preflight 도 fail. `DAILY_TOKENS=0` 도 fail. `.dockerignore` 에 `!deploy/` 추가(`COPY deploy` 성공), `preflight.ps1` 은 `param([ValidateSet(...)][string]$Mode)` 로 인자를 받는다. Actions 템플릿에 `JARVIS_ROLE=cloud`, 체크포인트에 `state/owner-mode.json` 포함.
- **v9 리뷰 보강 2** — ① 불명 게시는 확인될 때만 재전송한다: `_reconcile()` 이 `found`(이력에서 같은 ID 발견→delivered) / `absent`(이력 조회 성공·없음→재전송) / `unknown`(이력 없음·조회 실패·스레드 답글은 최상위 이력으로 확인 불가)을 돌려주고, `unknown` 이면 **재전송하지 않고 ambiguous 로 둔다**(다음 틱에 다시 대조). 메시지 ID는 업무별 키(`Daemon.post(key=…)` — 잡 ts·digest 키·daily-cap 등)의 해시를 쓰고, 키가 없으면 uuid. 같은 내용/키가 이미 대기 중이면 새 항목을 만들지 않고 그 항목을 재사용하며, 그 호출이 성공하면 대기 항목도 delivered 로 정리한다. ② 원장 재시도: `_sync_pending_ledger()` 가 일회성 목록이 아니라 폴백 큐의 `delivered + ts` 항목과 `state.pending_ledger` 를 매 틱 대조하므로, 원장 동기화가 실패하거나 재시작해도 다음 틱에 다시 시도한다. ③ 운영 주체 전환: `--set-owner-mode` 는 `lease.switch_mode()` 로 임대 잠금을 잡고 **살아 있는 임대(실행 중 데몬)가 있으면 거부**한다. `JARVIS_ROLE`·`--set-owner-mode` 로 명시하지 않으면 owner-mode 를 추측으로 초기화하지 않고 종료 코드 2 로 안내하며, 실행 루프는 매 주기 `owner-mode.json` 을 다시 확인해 바뀌면 멈춘다. ④ 단가 미확인 모델 보류: `RATES` 에 없고 단가표(`config/pricing.yaml`, `PricingTable.lookup`)에도 0 으로 적히지 않은 원격 모델은 무료로 가정하지 않고 호출을 보류한다(`held_models`, 폴백 사유 `단가 미확인 모델 보류 → 규칙 필터`). `ALLOW_PAID_API=1` 이면 미상 단가를 0 으로 보고 허용. ⑤ preflight 에 `민감 파일 Git 추적` 검사 — 패턴과 무관하게 `.env`·`.env.*`·`state/`·`logs/`·`archive/`·`*.eml` 이 git 추적 중이면 실패.
- **v9 리뷰 보강 3** — ① 같은 업무 키(또는 같은 내용)로 다시 `post()` 할 때 기존 항목이 `ambiguous` 면 바로 `_send` 하지 않고 `_reconcile()` 을 먼저 거친다(찾으면 delivered·그 ts 반환, unknown 이면 전송 없이 fallback 응답). ② `_reconcile()` 의 `absent` 판정을 엄격히: 실패 시각 이후만 보도록 `oldest` 를 주고, 조회 결과가 `limit`(200)개로 잘렸거나 `oldest` 를 쓸 수 없거나 이력에 metadata 가 하나도 없거나 스레드 답글이면 `unknown` → 재전송하지 않는다.
- **v9 리뷰 보강 4 (최종 원칙)** — 게시 여부 불명(`ambiguous`)은 이력에서 같은 ID(metadata)로 **확인(found)될 때만** delivered 로 넘기고, 확인하지 못하면(unknown) ambiguous 로 유지하며 **자동 재전송하지 않는다**. 확정 실패로 큐에 쌓인 항목(`queued`)만 자동 재시도한다. 불명 항목의 재전송은 사람이 채널을 대조한 뒤 `jarvis-daemon --fallback-approve <id>` 로 승인해야 하며(요약 파일 `logs/fallback/fallback-YYYY-MM-DD.md` 에 항목 id 표시), 승인되면 다음 틱에 같은 메시지 ID(client_msg_id·metadata)로 다시 보낸다.

## v10 — 출근 60분 전 통합 브리핑 & 통합 E2E 리플레이

- **`src/debate/daily_digest.py`** — 매일 챙기는 세 가지를 한 통의 출근 60분 전 브리핑으로 조립한다(네트워크 0).
  1. **3교대 근무**: 캘린더 스냅샷(이벤트 목록 JSON)을 `briefing.schedule()` 로 정규화(나이트 08:00 로깅 → 실제 20:00~익일 08:00, 최대 12시간). 다음 근무·출근까지 남은 시간·지금 근무 중 여부·앞으로 72시간 근무·출근 60분 창(`due`) 판정. 로깅 표기를 보정했으면 "로깅 08:00 → 실제 20:00 보정" 문구를 남긴다.
  2. **카드 캐시백·고정비**: 입력 JSON 스냅샷(시트에서 뽑은 같은 모양의 JSON) 요약. 스키마는 `daily_digest.SAMPLE_CARDS` 참고 —
     `{"as_of": ISO, "cards": [{"name","spend","target","rate","cap","cashback_so_far"}], "fixed_costs": [{"name","amount","due":"YYYY-MM-DD","autopay"}]}`.
     카드별 진행률·남은 실적·예상 캐시백(min(spend×rate, cap))·받을 캐시백, 7일 안 고정비(3일 내 수동 납부는 ⚠), 합계. **실제 카드번호·이름 등 개인정보는 넣지 않는다.**
     스키마가 어긋나면 `DigestInputError`(필드 경로 포함)로 멈춘다.
  3. **API 한도·비용·결제 경고 + 보류 알림**: 예산 스냅샷 `{"day","tokens","limit_tokens","usd","limit_usd","paused"}` 의 50/80% 임계 경고, 호출 중지, 유료 허용(ALLOW_PAID_API) 주의, USD 사용 기록 안내 + 조용한 시간 보류 알림(v5) 건수·내용 + 폴백 알림 상태 한 줄.
- **출력**: Markdown(`render_markdown`), 구조화 JSON, Slack Block Kit 호환 dict(`render_slack_blocks` → `{"text","blocks"}`: header + 경고 + 섹션별 section, 2800자 제한). 입력에서 온 이름·제목은 HTML 엔티티로 이스케이프.
- **CLI**: `python -m debate.jarvis --digest --dry-run` (샘플 입력으로 출력만, 파일 안 씀) ·
  `--digest --digest-calendar FILE --digest-cards FILE --digest-budget FILE [--out DIR]` → `digest.md` · `digest.json` · `digest.slack.json` (기본 `reports/digest-<날짜>`). 외부 호출 0.
- **통합 E2E 리플레이**: `python -m debate.jarvis --replay-v10 [--out DIR]` → `replay_v10.run_replay_v10()`.
  기존 24시간 리플레이(24항목)에 v8~v10 검증 15항목을 더해 **39/39** 를 확인하고 `replay-v10-report.md/json` 을 쓴다:
  ① 아카이브 무결성 검증·변조 탐지·무료 플랜 점검표(전환 전 D-6·경계 2026-10-04·앱 10개 한도 / 전환 후 경고)
  ② Slack 503 → 폴백 모드·로컬 요약·이메일 초안(발송 안 함) 2건 → 복구 후 전달 2건·복구 안내 / 시간 초과(불명)는 이력 대조로 재게시 없이 delivered
  ③ preflight 정상 구성 실패 0 · 결함 구성(SHEET_ID 누락·하드코딩 토큰) 검출
  ④ 19:00 나이트 출근 60분 전 통합 브리핑(08:00→20:00 보정, 샘플카드 82.4%·예상 캐시백 20,600원, 고정비 98,000원, 토큰 80% 돌파, 보류 2건, Slack Block 5개)
  + v10 구간 외부 요청 0·유료 호출 0. 리포트 폴더에 `base-replay/`(기존 리플레이 리포트·아카이브)·`digest/`(브리핑 산출물)·`fallback-scenario/`·`ambiguous-scenario/`·`preflight/` 가 남는다.
- **v10 리뷰 보강 1** — ① 예산 스냅샷 필수 필드 검증(`day` YYYY-MM-DD·`tokens`·`limit_tokens`>0·`usd`·`limit_usd`>0·`paused`는 bool만, 빈 `{}` 거부) — '한도 여유 있음' 거짓 정상 판정 금지. `ALLOW_PAID_API=1` 경고는 예산 스냅샷 유무와 무관하게 표시. ② 고정비 날짜는 스냅샷 `as_of` 가 아니라 **지금(now, KST)** 기준 — 0~7일 합계(`fixed_cost_total`)와 경과 항목(`overdue_fixed_costs`·`fixed_cost_overdue`) 분리, `autopay` 는 bool 만 허용. ③ 출력 단계 `_safe()` 이스케이프: Markdown·Slack Block 의 모든 줄(warnings 포함)에 HTML `& < >` 이스케이프와 `![` 이미지 문법 무효화 → `<!channel>` 멘션·태그·외부 이미지 차단(데이터에는 원문 유지). ④ `write_outputs` 는 아카이브와 같은 보호 — `archive.ensure_safe_out`(Git 저장소 안이면 .gitignore 된 경로만), 0600 파일·0700 폴더·원자적 쓰기. ⑤ replay-v10: 저장소 시크릿 스캔 ok 를 합격 조건에 포함, 유료 호출은 사용 로그(`base-state/logs/token_usage.jsonl`)에서 실측(`paid_model_calls`·`usage_log_rows`·USD 합계), 시나리오 폴더를 매번 비워 재실행에도 같은 결과. 테스트 +13건(야간 시작/종료 경계·60분 창 경계·캐시백 cap 경계·7일 경계·경과·멘션/이미지 이스케이프·빈 예산 거부).
- **v10 리뷰 보강 2** — ① `--digest` CLI 가 `.env` 를 읽고 `ALLOW_PAID_API` 환경값을 `paid_allowed` 로 넘긴다(1이면 '⚠ 유료 호출 허용' 경고 표시). `api_section(today=now.date())` — 예산 스냅샷 `day` 가 오늘이 아니면 '⚠ 예산 스냅샷 날짜가 오늘이 아닙니다' 경고를 내고 '한도 여유 있음'을 표시하지 않는다. 샘플 예산 날짜는 실행일로 맞춘다. ② replay-v10 의 외부 요청 0·유료 호출 0 판정은 **모든 시나리오가 끝난 뒤** 계산한다(나중 시나리오에서 생긴 차단 요청도 반영). 유료 호출은 사용 로그 `base-state/logs/token_usage.jsonl` 에서 실측하고, 로그가 없거나 비면 PASS 가 아니라 FAIL 이다.

## v11 — 통합 출근 브리핑 자동 배선 & blocks 폴백

v10 의 `daily_digest`(통합 브리핑 빌더·CLI)를 데몬의 출근 60분 전 브리핑 루프에 연결했다. **기본은 꺼져 있다**(`DIGEST_BRIEFING=0` 이면 기존 `*출근 브리핑*` 그대로).

- **켜는 법** — `.env` 에 `DIGEST_BRIEFING=1`, `WATCH_CALENDAR=1`. 카드·고정비 줄을 보려면 `DIGEST_SNAPSHOT_DIR`(기본 `state/snapshots`, `.gitignore` 됨)에 `cards.json` 을 둔다(스키마는 `daily_digest.SAMPLE_CARDS` — 실제 카드번호·명의자·계좌번호 같은 개인정보는 넣지 않는다).
- **출근 판정** — 실시간 캘린더 watcher 원본 행으로만 `daily_digest.due_keys()` 가 `briefing:YYYY-MM-DD:<교대>` 키를 낸다(기존 v3 `briefing.due()` 와 같은 키). 나이트 08:00 로깅은 실제 20:00~익일 08:00 으로 보정된다. 캘린더 조회가 실패한 틱은 건너뛰고, **오래된 스냅샷 캘린더로 자동 발송하지 않는다**(`calendar.json` 은 `--digest` CLI 미리보기·리허설용).
- **데이터 우선순위** — 예산은 데몬의 **live 예산 상태**(오늘 날짜·토큰·USD·paused·한도)가 우선이고 `budget.json` 스냅샷은 live 값이 검증을 못 넘을 때만 보조로 쓴다. 조용한 시간 보류 알림(state jobs 의 deferred)·비용 한 줄·폴백 상태 한 줄·중요 메일(있으면)·앞으로 24시간 일정도 함께 들어간다.
- **게시물** — `render_slack_blocks()` 의 `blocks`(header + 경고 + 섹션 section, 2800자 제한)와 평문 `text`(알림 미리보기)를 보낸다. `text` 는 `render_slack_blocks()["text"]` 이고, **Markdown 전문은 폴백 저장용**(로컬 요약 90자 미리보기·이메일 초안 본문)으로만 쓴다. 세 값은 job 에서 한 번 고정해 게시·복구 어디서도 다시 그리지 않는다.
- **우선순위·조용한 시간** — `notice="digest_briefing"` 은 P0(`notify.priority`). v5 조용한 시간 창 안(예: 23:00~07:30 의 07:00 데이 브리핑)에서도 나가고, 같은 시각 P1 알림은 보류된다. 익일 브리핑 창 밖이면 나가지 않는다.
- **중복 방지** — job 키가 기존과 같은 `briefing:날짜:교대` 라 같은 창에서 다시 틱해도, 데몬을 재시작해도 한 번만 게시된다. 메시지 ID 는 키 해시(entry id) → `client_msg_id`·`metadata.event_payload.id`.
- **blocks 폴백·복구(`fallback.py`·`slack_bridge.SlackWeb.post`)** — `post(..., blocks=None, fallback_text=None)`. 실패하면 큐 항목에 `text`·`blocks`·`fallback_text`·메시지 ID·channel·thread_ts 를 **불변 payload** 로 저장하고, 복구(`flush_pending`) 때 같은 메시지 ID·같은 blocks 로 다시 보낸다(재렌더링 없음). v9 의 불명(`ambiguous`) 규칙은 그대로 — 이력에서 같은 ID 를 확인(`found`)했을 때만 delivered, `unknown` 이면 자동 재전송 금지. 아직 안 나간 `queued` 항목만 페이로드를 맞춘다. `SlackWeb.post` 는 `blocks` 가 있으면 `chat.postMessage` payload 에 넣는다(blocks 를 모르는 스텁에는 전달하지 않는다).
- **안전 폴백** — `cards.json`·`budget.json` 이 깨졌거나 스키마가 어긋나면(`DigestInputError`) 기존 `briefing.render` 본문에 `⚠ 통합 브리핑 입력 오류(<필드 경로>) — 기본 출근 브리핑으로 대체` 한 줄을 붙여 **같은 job 키로** 게시한다(필드 경로만 남기고 개인정보 없음).
- **CLI** — `--digest-now ISO` (예: `--digest --dry-run --digest-now 2026-12-28T07:00:00+09:00 --digest-calendar FILE`)로 기준 시각을 고정해 미리보기를 만들 수 있다.
- **통합 E2E 리플레이** — `python -m debate.jarvis --replay-v11 [--out DIR]` → `replay_v11.run_replay_v11()`. v10 리포트(39항목) + v11 11항목 = **50/50**: 자동 배선·blocks·키 해시 메시지 ID / 재틱·재시작 중복 0 / 조용한 시간(P0 통과·P1 보류) / Slack 503 폴백 → 같은 ID·같은 blocks 복구 / 응답 유실→재시작→이력 대조(재전송 0) / 스냅샷 손상 → 기존 브리핑 폴백·같은 키 / 캘린더 조회 실패 → 자동 발송 안 함 / lease skip / 기본 off 호환 / 전체 종료 후 외부 요청 0·유료 호출 0(사용 로그 실측). 리포트는 `replay-v11-report.md/json`.
- **v11 리뷰 보강** — ① 불변 payload: 같은 업무 키로 다시 들어오면 큐에 고정된 최초 channel·text·blocks·fallback_text·메시지 ID 를 그대로 다시 보낸다(새 인자로 덮어쓰지 않음). 키가 있으면 키로만 매칭하고, 미리보기 text 가 같아도 다른 키는 합치지 않는다(키 없는 알림만 내용 매칭). ② `SlackWeb.history` 에 `include_all_metadata=true` 를 넣어 실제 Slack 이 `metadata.event_payload.id` 를 돌려주게 했다(불명 게시 이력 대조). ③ 캘린더 행은 `briefing.schedule` 정규화가 성공한 뒤에만 브리핑 입력으로 넘기고, `due_keys` 의 모양 오류(KeyError·ValueError·TypeError)는 틱을 죽이지 않고 이번 틱만 건넌다. ④ 폴백 큐 항목에 `priority`·`expires` 를 저장하고, 복구(`flush`) 때도 Daemon 이 틱마다 넘기는 조용한 시간 정책(우선순위 허용 집합)과 만료를 적용한다 — 조용한 시간에 P0 브리핑을 복구하면서 P1 까지 함께 내보내지 않고, 기한 지난 항목은 `expired` 로 표시하고 보내지 않는다. ⑤ 통합 브리핑의 '다음 일정' 섹션이 v3 브리핑처럼 근무와 겹치는 일정에 `⚠ 근무 충돌 ` 을 붙이고 충돌 일정을 앞에 정렬한다(근무 블록 자체는 근무 섹션에만).

## v12 — 스냅샷 어댑터·검증기, 한 장 런처, 무료 플랜 재검증

- **`src/debate/snapshots.py` (신규)** — 통합 브리핑 입력 스냅샷을 **원본(raw) JSON → 최소 스냅샷 JSON** 으로 만드는 읽기 전용 어댑터와 검증기(네트워크 0 · 유료 호출 0).
  - `raw-calendar.json` → `calendar.json` : 이벤트마다 `summary`·`start`·`end` 만. `attendees`(이메일)·`organizer`·`location`·`description`·`conferenceData`(회의 URL)·`id`·`visibility` 등은 세어서 보고하고 버린다. 취소(`status=cancelled`) 제외, 기준 시각 −24h ~ +8일 창만, 시간순. gog 래퍼(`{"data":{"result":[…]}}`)·`{"items":[…]}`·순수 목록 모두 받는다.
  - `raw-cards.json` → `cards.json` : `as_of`·`cards`·`fixed_costs` 만, 카드 항목은 `name`·`spend`·`target`·`rate`·`cap`·`cashback_so_far`, 고정비는 `name`·`amount`·`due`·`autopay` — 그 밖의 필드(`card_number`·`holder`·`account`·`merchant`·`approval_no`·`memo`·중첩 객체 등)는 모두 제거. **이름은 별칭만**: 4자리 이상 연속 숫자·`*`·`@` 가 있으면 개인정보로 보고 `SnapshotError` 로 거부한다. 숫자 문자열의 쉼표(`"182,000"`)는 정규화.
  - `raw-budget.json` → `budget.json` : `day`·`tokens`·`limit_tokens`·`usd`·`limit_usd`·`paused` 만. `limit_tokens`·`limit_usd` 가 없으면 `--budget-limit-tokens` / `--budget-limit-usd` 로 채운다(`state/budget.json` 복사본에 그대로 쓸 수 있음).
  - 검증기 `validate_calendar` · `validate_cards` · `validate_budget` : **화이트리스트 밖 필드가 하나라도 있으면 거부**(손으로 만든 스냅샷에 개인정보가 섞이는 것을 막음) + `daily_digest` 의 기존 검증기(`shift_plan`·`card_summary`·`api_section`) 통과 확인(오래된 예산 날짜는 경고).
  - 쓰기 보호는 v10 `write_outputs` 와 같다: `archive.ensure_safe_out`(Git 저장소 안이면 .gitignore 된 경로만) · 0600 파일 · 0700 폴더 · 원자적 쓰기. 검증에 실패한 스냅샷은 쓰지 않는다.
- **v12 리뷰 보강** — ① `_alias` 는 문자열만 받고(객체·숫자·`None` 은 `str()` 로 바꾸지 않고 거부), 별칭에 `://` 도 개인정보로 본다. 캘린더 `summary` 도 문자열만 허용하고 **근무(오피스·데이·나이트) 외 일정 제목은 `일정` 으로 익명화**한다(이름·장소·회의 URL 차단; 검증기도 익명화되지 않은 제목을 거부). ② 파일 쓰기는 `archive._atomic_text`/`fallback._atomic_text` 를 고유 이름 임시 파일(`tempfile.mkstemp`, O_EXCL) + `os.replace` + 0600 강제로 바꿔 고정 `.tmp` 심볼릭 링크로 대상 밖 파일이 덮어써지는 문제를 막는다. START-HERE 의 스냅샷 원본 경로는 `.gitignore` 된 `data\snapshots-raw` 로 바꿨다. ③ `--build-snapshots` 는 **모든 입력을 먼저 정제·검증**하고 오류가 하나라도 있으면 아무 파일도 쓰지 않는다(기존 스냅샷 보존). ④ `validate_calendar` 가 `summary`·`start`·`end` 의 타입·필수 필드(`dateTime`|`date` 정확히 하나)·시간 형식·`end > start` 를 엄격히 검사하고, `validate_snapshots` 는 `KeyError`·`ValueError`·`TypeError` 도 오류 리포트로 바꿔 종료 코드 2 로 처리한다. ⑤ `START-HERE.md` 는 **모의 실행 3줄**(`setup-windows.ps1` → `--replay-v11` → `--doctor --online`, 외부 게시 0)과 **승인 후 실전 전환**을 분리했다 — `--once` 는 한 건만 보낸다는 보장이 없고 시트 쓰기도 가능함을 명시, `JARVIS_ROLE=pc`(또는 `--set-owner-mode pc`)가 없으면 데몬이 멈춘다는 점을 안내, `register.ps1` 에 없는 `-Remove` 대신 `Disable-ScheduledTask`/`Unregister-ScheduledTask` 로 끄는 법을 적었다(GUIDE.md 의 같은 잘못도 고침).
- **CLI**
  - `python -m debate.jarvis --build-snapshots SRC_DIR [--snapshots-out DIR] [--snapshots-now ISO] [--budget-limit-tokens N] [--budget-limit-usd X]` — `SRC_DIR` 의 `raw-calendar.json`·`raw-cards.json`·`raw-budget.json` 중 있는 것을 정제해 `DIR`(기본 `DIGEST_SNAPSHOT_DIR` 또는 `state/snapshots`)에 쓰고, 만든 뒤 다시 검증한다. 버린 필드 수·검증 결과를 한글로 출력, 실패 시 종료 코드 2.
  - `python -m debate.jarvis --validate-snapshots DIR [--snapshots-now ISO]` — `calendar.json`·`cards.json`·`budget.json` 을 검증만 한다(없는 파일은 `missing` 으로 표시, 하나도 없으면 실패).
- **`examples/snapshots/`** — 더미(가명·가짜 수치) 템플릿. `raw/raw-calendar.json`·`raw-cards.json`·`raw-budget.json` 은 `--build-snapshots examples/snapshots/raw --snapshots-out <임시 폴더>` 로 그대로 연습할 수 있게 개인정보처럼 보이는 필드(참석자 이메일·장소·회의 URL·카드번호 별표·명의자·거래처·메모)를 넣어 두었다 — 정제기가 모두 버리는지 확인용. `calendar.example.json`·`cards.example.json`·`budget.example.json` 은 `--digest` 에 바로 넣는 스냅샷 모양 예시.
- **`START-HERE.md` (신규)** — 한 장 런처: Windows PowerShell 3줄(`setup-windows.ps1` → `--replay-v11` → `--once`), `.env`·`--doctor` 사전 점검, 자동 시작 등록, 통합 브리핑 켜기(`DIGEST_BRIEFING=1` + `--build-snapshots` + `--validate-snapshots` + `--digest` 미리보기), 클라우드(Docker·Actions·`--set-owner-mode`), 안전 스위치(`ALLOW_PAID_API=0`·`DAILY_TOKENS`·무료 플랜 2027-01-02). `GUIDE.md` 첫머리와 명령어 표에도 연결.
- **dobi Slack 무료 플랜(2027-01-02) 재검증** — 읽기 전용 백업 `/workspace/downloads/dobi-slack-backup-2026-12-26/archive` 에 `--verify-archive` 실행: 아카이브 5개 · 파일 15개 SHA-256 통과 · 모두 complete=true. `--free-plan-checklist` 재출력(채널 5개 확인, D-7, 90일 경계 2026-10-04; 연동 앱 수는 미지정 경고 유지): `/workspace/downloads/dobi-slack-free-plan-checklist-2026-12-26.md`. 공개 레포에는 백업 원문·개인 데이터 없음.
- **`tests/test_snapshots.py` (11건)** — 화이트리스트 정제·개인정보 제거(참석자·장소·회의 URL·카드번호·명의자·계좌·거래처·승인번호·메모·중첩 객체)·별칭 규칙·한도 채움·화이트리스트 밖 필드 거부·깨진 스냅샷 미저장·Git 비무시 경로 거부·예제 템플릿 검증·CLI 빌드→검증→`--digest` 미리보기(더미 카드번호가 출력에 없음).
- **v11 리뷰 보강 2** — ① 조용한 시간 정책(`notifier.set_policy`)을 틱의 **모든 게시 이전**(`alert()`·상태 응답·예산 경계 알림보다 먼저, `shift_from_state` 기준)에 걸고, 캘린더로 근무가 갱신되면 다시 건다. `post()` 가 대기 중인 같은 키를 재전송할 때도 정책을 확인한다 — 재시작 직후 P0 게시가 P1 대기 알림을 끌고 나가지 않는다. ② 불명(`ambiguous`) 항목은 만료보다 **이력 대조가 먼저**다 — 응답만 유실된 항목을 `expired` 로 잘못 적지 않는다. 만료는 아직 안 나간 `queued` 항목에만 적용한다. ③ 출근 브리핑 job(통합·기존 모두)에 `expires=출근 시각` 을 넣어, Slack 장애로 폴백 큐에 남은 브리핑이 출근 시각이 지난 뒤 복구돼도 보내지 않는다.
- **v11 리뷰 보강 3** — `post()` 의 직접 재전송 경로에서도 만료를 확인한다: 대기 중인 같은 키가 기한(`expires`)이 지났으면 `_send()` 전에 `expired` 로 내리고 보내지 않으며, 이미 `expired` 처리된 업무 키는 같은 키로 다시 불러도 부활하지 않는다(새 큐 항목도 만들지 않음 — 폴백 모드 blocked 분기 포함).
- **v12 리뷰 보강 2** — `--build-snapshots` 는 새 원본뿐 아니라 **바뀌지 않을 기존 스냅샷까지 쓰기 전에 검증**한다(출력 폴더의 기존 `cards.json` 이 깨져 있으면 새 캘린더도 쓰지 않고 기존 파일을 그대로 둠). 디스크 쓰기 실패로 일부만 갱신되면 `partial_write: true` 와 "파일 단위 원자성만 보장(묶음 전체는 아님) — 이미 새로 쓰인 파일 …" 을 오류·출력에 명시한다. START-HERE·GUIDE 의 끄기 안내에 `Stop-ScheduledTask`(실행 중인 데몬 멈추기)를 더했다.

## v13 — 읽기 전용 입력 커넥터 & 3교대 출퇴근·수면 계산기

- **`src/debate/connectors.py` (신규)** — 바깥 입력을 읽는 입구를 네 가지 읽기 전용 인터페이스로 모은다: `CalendarSource.events(start, end)` · `LedgerSource.rows()` · `CardsSource.snapshot()` · `BudgetSource.snapshot()`. 쓰기·게시·전송 메서드는 하나도 없다(네트워크 0).
  - 구현: 파일 기반 `FileCalendarSource`(calendar.json) · `FileCardsSource`(cards.json) · `FileBudgetSource`(budget.json) · `JsonLedgerSource`/`CsvLedgerSource`(ledger.json|csv), 환경변수 기반 `StateBudgetSource`(state/budget.json + `DAILY_TOKENS`/`DAILY_USD`), 결정론적 `Mock*`.
  - `ConnectorSet.from_dir(dir, now, env, allow_mock=False, state_dir=state)` — **실운영 기본값(`allow_mock=False`)에서는 파일이 없으면 데이터 없음(`source="none"`, 빈 소스)** 이다. Mock 자동 폴백은 하지 않는다. Mock 은 리플레이·드라이런이 `allow_mock=True`(CLI `--connectors-mock` / `JARVIS_CONNECTORS_MOCK=1`)를 명시했을 때만 쓴다.
  - 모든 커넥터마다 `ConnectorInfo`(source · path · ok · error · **as_of · age_hours · stale** · detail)를 남긴다. 카드 스냅샷은 `as_of` 가 48시간을 넘으면 stale, 예산은 `day` 가 오늘이 아니면 stale, 캘린더 파일은 7일을 넘으면 stale. 깨진 파일은 `ok=False` + `error` 로 드러내고 빈 소스로 둔다(몰래 Mock 으로 대체하지 않음).
  - CLI: `python -m debate.jarvis --connectors [--connectors-dir DIR] [--connectors-now ISO] [--connectors-mock]` → 출처·갱신 시각·유효기간을 한글 표로 출력(외부 호출 0). 환경변수 `JARVIS_CONNECTORS_DIR`.
- **`src/debate/shifts.py` (신규)** — 3교대 출퇴근·수면 창·출근 준비 창·조용한 시간·피로도 계산기(읽기 전용 · 네트워크 0). 정규화는 `briefing.schedule()` 하나만 쓴다(오피스·데이 08:00, **나이트 로깅 08:00 → 실제 20:00~익일 08:00 · 최대 12시간**).
  - `normalize` — 근무 행만 남기고 시간순 정렬, 같은 근무 중복 행 제거. `merge_intervals`/`hours_in` — **겹치는 근무는 합집합으로 합쳐 근무시간을 두 번 세지 않는다**.
  - `sleep_window` — **'권장 수면 시간대'이며 실제 수면 기록이 아니다**(결과에 항상 `disclaimer` 동봉). 나이트 근무 중 → 수면 창 없음 · 나이트 퇴근 후 → 09:00~17:00 · 그 외 → 23:00~07:00.
  - `prep_window` — 다음 근무 출근 `lead_minutes`(기본 60)분 전 ~ 출근 창과 지금이 그 안인지(`active`).
  - `quiet` — v5 `notify.evaluate` 에 그대로 위임(자동=근무 기반 기본값).
  - `fatigue` — 연속 교대(앞 근무 종료~다음 시작 < 24시간 묶음의 최장 길이)·교대 간 최소 휴식·7일 근무시간. **7일 근무시간은 데이터가 7일 이상을 덮을 때만 계산**하고, 짧으면 `weekly_hours=None` + 이유(`weekly_note`). 최소 휴식 < 11시간 / 연속 3교대 / 주 48시간 이상은 ⚠ 힌트.
  - CLI: `python -m debate.jarvis --shift-plan [--shift-calendar FILE] [--shift-now ISO] [--shift-lead MIN]` — 캘린더 파일이 없고 커넥터에도 없으면 **샘플(가짜)이라고 명시**하고 계산. 외부 호출 0.
- **`config/slack_agendas.example.json`** — 실명 `user_name`·Slack 사용자 ID 를 가명(`example_user` · `UEXAMPLE01`)으로 정리해 공개 저장소에 실명이 남지 않게 했다.
- **`tests/test_jarvis_v13.py` (20건)** — 읽기 전용 인터페이스(쓰기 메서드 없음)·파일 없음=`none`(Mock 자동 대체 없음)·출처/as_of/stale 기록·명시적 Mock 표시·깨진 파일 보고·state 예산+env 한도·ledger JSON/CSV·나이트 08:00→20:00 보정·겹침 합집합·수면 창 상태/면책·준비 창 경계·조용한 시간 위임·7일 피로도(부족 시 계산 불가)·연속/짧은 휴식 힌트·CLI(`--connectors`/`--shift-plan`)·예제 파일 실명 0건.
- **v13 리뷰 보강** — ① `--shift-plan` 의 자동 샘플 제거: 데이터 없음(`none`)·손상(`ok=False`)·정상 빈 일정(`[]`)·Mock 을 구분한다 — 없으면 "캘린더 데이터 없음 — 계산할 수 없습니다", 손상은 stderr + **종료 코드 2**, Mock 은 `--connectors-mock` 명시 시에만 "가짜 데이터" 표시. ② 7일 피로도 판정: 첫·마지막 일정 간격이 아니라 **지난 7일 안에 끝난 근무 + 데이터가 7일 이상을 덮는지**(또는 명시적 `coverage` 조회 범위가 지난 7일을 덮는지)로만 계산한다 — 미래 일정 두 개가 8일 떨어져 있어도 계산 불가. ③ `StateBudgetSource` 는 `day`·`tokens`·`usd`·`paused`(bool) 가 모두 있어야 하고, 한도는 파일 또는 `DAILY_TOKENS`/`DAILY_USD` 가 있을 때만 쓴다 — 빠진 값을 0·False·100,000 으로 정상화하지 않고 오류로 보고한다. ④ 커넥터는 첫 읽기에 데이터를 고정(캐시)해 한 평가 안에서 데이터와 출처 메타데이터가 엇갈리지 않는다. 파일이 바뀌면 `ConnectorSet.refresh(now)` 로 둘을 함께 다시 읽는다. ⑤ 캘린더 `events()` 필터는 원본 시각이 아니라 **정규화된 근무 구간**(나이트 08:00 로깅 → 20:00~익일 08:00)으로 비교한다.
- **v13 리뷰 보강 2** — ① 7일 근무시간은 **명시적 조회 범위(`coverage=(시작, 끝)`)가 지난 7일을 덮을 때만** 계산한다(`--shift-coverage-start/--shift-coverage-end`). coverage 가 없거나 짧으면 `weekly_hours=None` + 이유 — 과거 한 건과 먼 미래 한 건이 섞여도 숫자를 지어내지 않는다. 반대로 완전한 7일 조회 결과가 빈 목록이면 0시간이 정답이다. ② `ConnectorSet.env_snapshot` 은 `DAILY_TOKENS`·`DAILY_USD` 만 화이트리스트로 보관한다(다른 환경변수 비밀값이 repr·JSON 에 섞이지 않음). ③ 캘린더·원장 반환값은 깊은 복사, `StateBudgetSource` 는 캐시 우선 반환(원본 파일이 지워져도 refresh 전까지 고정 스냅샷 유지). ④ `--shift-calendar` 직접 입력에도 v12 `validate_calendar` 를 그대로 적용(시작=종료 같은 비정상 일정 거부), `--connectors` 는 손상된 소스(`ok=False`)가 하나라도 있으면 **종료 코드 2**.

## v14 — 능동 트리거 엔진 & 일요일 21:00 주간 브리핑 (둘 다 기본 OFF)

- **`src/debate/proactive.py` (신규)** — 결정론적 규칙 기반 **능동 트리거 엔진**(네트워크 · 유료 호출 0). 정기 리포트가 아니라 "지금 말 걸어야 할 때" 먼저 말을 거는 용도다.
  - **트리거**: `card_deadline`(카드 실적 마감 **D-7 / D-3 / D-1** — 아직 실적이 모자랄 때만) · `fixed_cost_due`(고정비 D-3/D-1 · 미납, 자동납부/수동 구분) · `budget_warning`(토큰/USD 50%·80% 돌파 · 호출 중지 `paused`) · `threshold`(로컬 signals JSON 의 환율·지수 등 임계치 `above`/`below`) · `fatigue`(연속 3교대 · 교대 간 휴식<11시간 · 주 48시간 이상 — 주간 근무시간은 **coverage 로 검증된 경우만**) · `pre_shift`(출근 준비 창 안 — 같은 근무 브리핑 키가 있으면 억제).
  - **점수·우선순위**: 0~100 점(종류 기본점 + 긴급도), 점수 내림차순. 모두 **P1** → v5 조용한 시간 창에서는 그대로 `deferred`(보류)되고 조용한 시간이 끝나면 나간다.
  - **알림 상태 통합**: `notification_view(key, state, entries)` 가 기존 장치의 `state.jobs`(pending · deferred) · `state.done` · 폴백 큐 `entries`(queued · ambiguous · delivered · expired · dead)를 하나로 모은다. `last_sent` 하나로 판단하지 않는다 — **활성 상태(pending·deferred·queued·ambiguous)면 다시 큐에 넣지 않고**, 나간 뒤(delivered·expired·dead)에는 키별 쿨다운(기본 24h, D-1 은 12h) 뒤에만 다시 말한다.
  - **중복 방지**: `dedupe_keys` — 예산 트리거는 v5 예산 경고 키(`budget:날짜:80` · `daily-cap:날짜`)가 이미 이력에 있으면 억제되고, `pre_shift` 는 그 근무의 브리핑 키(`briefing:날짜:교대`)가 있으면 억제된다.
  - **실운영에 Mock·오래된·손상된 데이터 금지**: 데몬은 live 캘린더 · live 예산 · `as_of` 가 48시간 이내인 카드 스냅샷 · 24시간 이내 신호만 쓴다. 어제 예산 스냅샷이면 예산 트리거를 내지 않고, 오래된/깨진 입력은 이유를 `proactive_last_error` 에 남기고 건넌다.
  - 초안은 짧은 한국어 1~2줄, 데이터에서 온 이름·문구는 HTML 이스케이프. 수면은 "권장 수면 시간대"로만 표현한다(실제 수면 기록 아님).
  - **CLI**: `python -m debate.jarvis --proactive [--proactive-now ISO] [--proactive-signals FILE] [--connectors-dir DIR] [--connectors-mock]` — 후보를 점수·종류·키·쿨다운·만료·초안으로 출력(외부 호출 0). 오래된 카드 스냅샷은 "오래됨 — 카드 트리거에서 제외" 표시.
- **`src/debate/weekly_brief.py` (신규)** — **일요일 21:00 주간 브리핑**: 지난 7일(토큰 사용 로그 기준) · 카드·고정비(**현재 스냅샷 기준** — '지난주 카드 실적'이라고 하지 않는다) · 예산(오늘 기준) · **다음 주 3교대**(나이트 보정 포함, 합집합 합계) · 다음 주 챙길 것. Markdown + Slack Block Kit + JSON.
  - **단일 스냅샷으로 과거 실적을 추정하지 않는다**: 지난주 숫자는 `at` 시각이 있는 토큰 사용 로그에서만 계산한다. 주간 근무시간은 `shifts.fatigue` 와 같이 **조회 범위가 지난 7일을 덮을 때만** 숫자로 낸다.
  - `due_key(now)` → 일요일 21:00~21:59 창에서만 `weekly:YYYY-MM-DD`.
  - **CLI**: `python -m debate.jarvis --weekly [--weekly-now ISO] [--weekly-calendar FILE] [--weekly-cards FILE] [--weekly-budget FILE] [--dry-run] [--out DIR]` — 파일을 하나도 안 주면 샘플(가짜)이라고 표시. 파일 입력은 v12 검증기(`validate_calendar/cards/budget`)를 그대로 적용하고 없거나 깨졌으면 종료 코드 2.
- **데몬 배선(기본 OFF)** — `PROACTIVE=1` 이면 tick 끝(예산 경고 큐 뒤)에서 트리거를 평가해 `state.jobs['proactive:<id>']`(notice=`proactive`, P1) 로 넣는다. `WEEKLY_BRIEF=1` 이면 일요일 21:00 창에서 키 `weekly:YYYY-MM-DD` 로 한 번만 게시(blocks + Markdown 폴백, 만료 일요일 24:00). 둘 다 `.env` 를 넣기 전에는 아무 동작도 바뀌지 않는다.
- **스냅샷 스키마 추가** — `cards.json` 의 카드 항목에 선택 필드 `deadline: "YYYY-MM-DD"`(실적 마감일) 허용(`snapshots.CARD_KEYS` · `daily_digest._card_entry`). 없으면 기존과 똑같이 동작한다. 3일 이내 마감 + 실적 미달이면 통합 브리핑 경고에도 `⚠ 카드 실적 마감 D-N — 남은 실적` 이 붙는다.
- **`tests/test_jarvis_v14.py` (25건)** — 카드 D-7/D-3/D-1 키 진행·점수 · 고정비 자동/수동/미납 · 예산 50/80/paused/오래된 날짜/거부 · 신호 방향·단위·오래됨·거부 · 피로도·출근 준비 문구(수면 단정 없음) · 점수 정렬·HTML 이스케이프 · `notification_view` 상태 통합 · 활성 상태 억제·dedupe·쿨다운(24h/12h) · 레코드 정리 · 주간 due_key·과거 실적 미추정·로그 경계·coverage 근무시간·이스케이프 · `deadline` 스냅샷 검증 · 데몬 기본 OFF/1회 게시/재틱·재시작/조용한 시간 보류→해제 후 게시/오래된·깨진 카드 무시/v5 예산 경고와 중복 0/폴백 큐 경유 복구 1회/만료 보류 폐기/신호 파일 임계치·오래된 신호/출근 준비 브리핑 억제/주간 21:00 1회 · CLI.
- **v14 리뷰 보강** — ① **최신성·검증 강화**: 신호는 `as_of` 가 없거나 · 24시간 초과 · 미래(5분 초과)면 건넌다. 카드 스냅샷은 `proactive.evaluate`·`build_weekly`·데몬 발송 경로 모두에서 v12 `snapshots.validate_cards`(화이트리스트)를 거치고 `as_of` 가 미래면 거부한다. ② **보내기 직전 재검증**: 데몬 tick 은 트리거를 다시 평가해 `cancel_invalid_proactive()` 로 보류·대기 중이던 능동 알림이 더 이상 유효하지 않으면(실적 충족 · 기준선 해소 등) 보내지 않고 취소한다(record 에 `cancelled_at`). 폴백 큐의 `ambiguous` 는 기존 이력 대조 규칙을 그대로 둔다. ③ **쿨다운·메시지 ID**: 쿨다운은 큐에 넣은 시각이 아니라 **실제 전달 시각**(`records.last_delivered` · 폴백 엔트리 `delivered_at`) 기준. 작업·메시지 키는 `proactive:<id>#<회차 YYYYMMDDTHHMM>` 로 분리해 논리 트리거 키(접두사)와 회차별 메시지 ID 를 나눴다 — 같은 트리거가 쿨다운 뒤 다시 나가도 `client_msg_id`·`metadata` ID 가 새로 붙는다. ④ **Kill-switch 중복 방지**: `alert()` 의 Daily Cap 게시 뒤 `daily-cap:날짜` 를 `alert_keys` 에 기록해 능동 엔진의 `paused` 트리거와 겹치지 않는다. ⑤ **주간 브리핑 정직성**: 데몬 캘린더는 미래 48시간만 조회하므로 `coverage` 를 넘겨 "앞으로 48시간까지만 덮어요 — 다음 주 3교대가 일부만 보일 수 있음(전체 7일 합계 없음)" 을 표시하고 7일 합계를 내지 않는다(CLI `--weekly-coverage-start/--weekly-coverage-end` 로 범위를 주면 합계). 사용 로그 파일이 없으면 `usage_rows=None` → "토큰 사용 로그 파일 없음"(0회로 지어내지 않음), `fake`/`mock` 모델 행은 합계에서 빼고 "모의 호출 N회 제외" 표시. Slack blocks 에도 샘플 데이터 context 블록과 `[샘플 데이터]` 를 넣는다.
- **v14 리뷰 보강 2** — ① **폴백 큐 재검증**: `FallbackNotifier.cancel_queued(predicate, reason)` 로 폴백 큐의 `queued` 능동 알림도 조건이 해소되면 전달하지 않고 취소(`status="cancelled"` · `cancel_reason`). `_apply_notifier_policy` 가 조용한 시간 정책과 함께 능동 항목의 재검증 결과(`_proactive_entry_allowed`)를 적용해 틱 중 자동 flush(게시 성공 시 내부 `_flush` 포함)도 검증된 항목만 내보낸다. `ambiguous`(게시 여부 불명)는 종전 이력 대조 규칙 그대로. ② **fail-closed**: tick 시작에 `_proactive_valid=None` 으로 비우고, 평가가 실패한 틱은 아무것도 보내지도 취소하지도 않는다(`_proactive_job_state` → hold). 캘린더를 못 읽어 검증할 수 없는 캘린더 기반 트리거(fatigue·pre_shift)도 취소하지 않고 보류. `sending`·`ambiguous` 는 기존 복구 규칙 유지. ③ 주간 `covers_next` 는 조회 **시작·종료 양쪽 경계**(시작 ≤ 지금, 종료 ≥ 지금+7일)를 검사 — 조회가 미래에서 시작하면 '향후 7일 예정된 근무 없음' 대신 '일부만 보일 수 있음'을 표시한다.
- **v14 리뷰 보강 3** — ① `cancel_invalid_proactive()` 는 `sending=True`(게시 중·불명) 작업을 취소 대상에서 제외한다 — 불명 게시 복구 규칙 유지. ② `_proactive_entry_allowed()` 는 `PROACTIVE=0`(OFF) 이면 능동 알림 항목의 전달도 막는다(남아 있던 폴백 큐 항목 포함). ON 이라도 그 틱에 재검증되기 전(hold)이면 전달하지 않는다.

## v15 — 제로 의존성 로컬 상태 대시보드 HTML + PII 유출 방지 가드

- **`src/debate/status_page.py` (신규)** — `python -m debate.jarvis --render-status [--status-out PATH] [--status-now ISO] [--status-calendar FILE] [--status-cards FILE] [--status-budget FILE] [--status-no-doctor]`
  - **한 장짜리 HTML**(외부 CDN·JS 라이브러리 0 · 인라인 CSS + 인라인 SVG): 엔진 상태·임대 주체(운영 주체 모드 · lease owner/heartbeat/ttl · hold · jobs/deferred/done) · **오늘부터 7일 3교대 타임라인**(SVG, 나이트 08:00→20:00 보정 표시, 지금 표시선, 권장 수면 시간대+면책) · **카드 실적 프로그레스 바**(마감 D-3 경고) · **API 토큰/USD 게이지**(paused·날짜 지남 경고) · **능동 알림·폴백 큐**(state.proactive.records · 보류/대기 능동 작업 · 폴백 큐 queued·ambiguous) · **Slack 무료 플랜 D-day**(90일 경계) · **doctor 체크 배지**(오프라인 진단).
  - 데이터가 없으면 "데이터 없음"으로 표시한다 — Mock·임의 값으로 채우지 않는다(기본 입력: `state/snapshots/{calendar,cards}.json` · `state/budget.json` · `state/processed.json` · `state/lease.json` · `state/fallback.json` · `logs/fallback/queue.jsonl`).
  - **XSS 방지**: 데이터에서 온 모든 문자열 `html.escape`(quote=True), CSP meta `default-src 'none'; style-src 'unsafe-inline'; img-src data:`, `<script>`·`<link>`·`src=`·`url(` 없음.
  - **로컬 전용 저장**: `write_status()` 는 `archive.ensure_safe_out` 으로 Git 저장소 안에서는 무시된(ignored) 경로에만 쓰고(기본 `reports/` — .gitignore), 0600 원자적 저장. 렌더 결과 HTML 을 `pii_guard.scan_text` 로 한 번 더 확인해 개인정보 의심이 있으면 **파일을 쓰지 않고 종료 코드 2**(값은 출력하지 않고 줄·종류만).
  - 실데이터 기반 미리보기는 `/workspace/downloads/jarvis-status-preview.html` 처럼 저장소 밖에만 둔다(공개 레포 미커밋).
- **`src/debate/pii_guard.py` (신규)** — `python -m debate.jarvis --pii-scan [PATH ...] [--pii-history] [--pii-deny 단어,단어]` · `python -m debate.pii_guard ...`
  - 찾는 것: 한국 **휴대폰**(01X-XXXX-XXXX · 01XXXXXXXXX · +82 10-…) · **유선 전화**(02·031·070 등) · **이메일**(공용·예시 도메인 example.com/invalid/org/net·*.example 과 메일 서비스 알림 도메인 openai.com·openrouter.ai·groq.com·google.com 및 그 서브도메인만 면제 — 나머지는 모두) · **카드번호**(4-4-4-4 모양 또는 **Luhn** 통과 13~19자리) · **주민등록번호 모양**(YYMMDD-성별자리 7자리, 체크섬과 무관하게 모양으로) · **금지 문자열**(`JARVIS_PII_DENYLIST`, 대소문자 무시).
  - 결과에는 **파일·줄·종류만** — 값은 화면·로그·JSON 어디에도 쓰지 않는다. git 이 추적하는 파일은 건너뜀 규칙(.gitignore·.env·logs)보다 우선해 검사한다. 한도·읽기 실패도 통과 아님(ok=False).
  - **`--pii-history`**: `git log --all -p -U0` 로 과거 커밋의 **추가 줄**도 같은 규칙으로 검사한다(보고만 — 공개 이력은 재작성하지 않는다).
  - **`preflight.py` 연동**: `run_preflight()` 에 **`개인정보(PII) 스캔`** 항목 추가(`--check-deploy` 에서도 표시). 발견 시 파일:줄:종류만.
  - 테스트 파일 자신도 스캔 대상이므로 가짜 번호·주소는 **실행 시 조립**한다(원문에 남지 않게). 같은 이유로 `tests/test_jarvis_v5.py` 의 가짜 위장 주소 1개를 예약 도메인(`*.example`)으로 바꿨다.
- **`tests/test_jarvis_v15.py` (14건)** — Luhn·카드(구분자/Luhn/긴 숫자 오탐 방지) · 휴대폰/유선/이메일 허용목록/주민번호/금지어 · 값 미출력 · denylist 환경변수 · 디렉토리 스캔 건너뜀 규칙 · 저장소 0건 · git 이력 보고 · CLI(발견 시 종료 1·값 미출력, 깨끗하면 0) · preflight PII 체크 · 대시보드 수집·렌더 섹션 · XSS 이스케이프·CSP·자기완결 · 데이터 없음 표시 · HTML PII 검사·저장 가드(git 무시 경로만, 0600) · CLI render-status(금지 문자열 시 종료 2·미저장).
- **v15 리뷰 보강** — ① **PII 검사 대상**: 이진 확장자만 건너뛰고 추적 중인 `.html` 등 텍스트 산출물도 검사한다. `--pii-scan logs/` 처럼 경로를 **명시**하면 logs·state·.env 건너뜀 규칙 없이 검사하고, 검사한 파일이 0개면 성공이 아니다. ② **DENYLIST**: CLI 가 `.env` 를 환경에 올린 **뒤** 환경변수를 복사한다. HTML 엔티티로 이스케이프된 금지 문자열도 잡는다(`html.unescape` 검사, `pii_check_html` 은 원본+디코딩 둘 다). ③ **민감정보 저장 보호**: 대시보드는 기본적으로 폴백 큐·능동 알림의 **본문을 표시하지 않는다**(상태·우선순위·키·시도 횟수만, `show_texts=True` 로만 표시). `write_status()` 는 최종 파일 경로 자체가 Git 추적 중이거나 무시되지 않으면 거부하고 심볼릭 링크·폴더 경로도 거부한다. ④ **거짓 정상 상태 제거**: 예산은 v13 `StateBudgetSource`(필수 필드·한도 엄격)로만 읽어 빠진 값을 지어내지 않는다(손상 이유를 참고에 표시). `state/processed.json` 이 없으면 "상태 파일 없음", 임대 heartbeat+ttl 이 지났으면 "임대 만료" 로 표시한다. ⑤ **SVG 타임라인 좌표**: 가로축을 **날짜 행마다 24시간**으로 통일 — 자정을 넘는 나이트 근무(20:00~익일 08:00)는 두 날짜 행에 나눠 그리고 현재 시각 표시선도 그날 행 안 좌표로 그린다.
- **v15 리뷰 보강 2** — ① **인코딩·위장 확장자**: 파일 내용으로 텍스트를 판별한다 — UTF-16(LE/BE · BOM 유무)·UTF-8 BOM 디코딩, `.png` 등 이진 확장자여도 내용이 텍스트면 검사. 추적·명시 파일이 이진이거나 해석 불가면 `errors` 에 "이진·해석 불가 — 검사하지 못함"으로 남기고 ok=False(미검사를 성공으로 처리하지 않음). ② **검사 결과의 유출 방지**: 보고·JSON 에 쓰는 파일명·경로의 금지 문자열을 `***` 로 가린다. ③ **엔진 정상 판정**: `lease._alive`(heartbeat_epoch · ttl_s — `now_epoch - heartbeat < ttl`) 경계와 일치해 임대 없음(`no_lease`) · 손상(`lease_corrupt`) · 만료(`lease_expired`, 경계 `==` 포함) · 정상(`ok`)을 구분한다. processed.json 이 있어도 임대가 없거나 손상·만료면 "정상"이 아니다.
- **v15 리뷰 보강 3** — ① **엄격 디코딩**: UTF-8 은 `errors="replace"` 없이 엄격히 디코딩(실패 시 CP949 — 한국 Windows 텍스트 — 시도, 그것도 실패하면 이진으로 보고 추적·명시 파일은 "해석 불가 — 검사하지 못함" 오류로 남긴다). ② **파일명·경로 마스킹 확장**: `_mask_label()` 이 금지 문자열뿐 아니라 전화번호·이메일(공용 도메인 면제)·카드번호(Luhn)·주민번호 모양까지 보고서 경로에서 `***` 로 가린다.


## v16 — 7일 3교대 카오스 & 풀스택 리플레이 + 패키징

- **`src/debate/replay_week.py` (신규)** — `python -m debate.jarvis --replay-week [--out DIR]`
  - 실제 `Daemon.tick()` 경로로 **2026-12-28(월) 00:00 → 2027-01-04(월) 00:00 KST, 168시간**을 15분 간격 **672틱**으로 돌린다. 3교대 주간: 월·화 데이 → 수 오프 → 목 나이트(로깅 08:00 → 실제 20:00~익일 08:00) → 금 오프 → 토 데이 → 일 오프 → (다음 주 월 나이트).
  - **포함 사건**: ① Slack 503 장애(화 07:00~07:30) → 통합 브리핑 폴백 보관 → 07:45 복구 시 같은 메시지 ID 로 1건 전달. ② 게시 응답 유실(수 10:00, ambiguous) → 재시작 → 채널 이력 대조로 재전송 0 · delivered. ③ 제공자 429 폭풍(수 13:00) → 회로 차단기(호출 2회) → 다음 틱 gemini-free 폴백 토론 완료. ④ `state/processed.json` 손상 → `.bak` 복구 → hold(게시 0) → 운영자 해제 → 정상 재개. ⑤ 같은 ts 중복 웹훅 → 한 번만 처리. ⑥ 예산 50%·80% 경고(월) → 능동 엔진 중복 0 · 자정 예산 초기화(화 00:00). ⑦ 카드 마감 D-3(월)·D-1(수) 능동 말걸기 — 07:00 조용한 시간 보류 → 07:30 발송(D-1 은 12h 쿨다운). ⑧ 일요일 21:00 주간 브리핑 1회(blocks 7개 · 평문). ⑨ 나이트 08:00 로깅 → 20:00 보정(목 19:00 브리핑, 07:00 에는 없음).
  - **엄격 판정 16항목**: 외부 요청 시도 0(모든 외부 접점 스텁 — Slack=WeekWeb · 제공자=FakeProvider/429 스텁 · 캘린더=WeekCalendar) · 메시지 ID 있는 글 중복 0 · 기대 알림 키 누락 0 · 예상 밖 예외 0 중 하나라도 있으면 FAIL. 리포트는 `replay-week-report.json` · `replay-week-report.md`.
  - **리플레이가 잡아낸 실제 결함 수정**: `[TOKEN-LOG]` 메시지 키가 같은 커서(`filter-logs:<cursor>`)·같은 작업(`<ts>:log`)에 다른 본문을 재사용해 메시지 ID 가 겹치던 문제 → **그 회차 호출들의 `call_id` 목록**(`job["log_ids"]` · `filter_logs` 행의 `call_id`) 해시를 키에 붙여 회차를 분리(`filter-logs:<cursor>:<hash8>` · `<ts>:log:<hash8>`). 본문이 우연히 같아도 다른 호출이면 다른 ID, 같은 호출 재시도는 같은 ID.
- **v16 리뷰 보강 — PASS 가 실제 성공을 증명하게**:
  - **실측 판정**: `httpx.AsyncClient.send` 차단 래퍼로 외부 HTTP 차단 횟수(0), 사용 로그(`logs/token_usage.jsonl`)의 유료 행 수(0)·USD 합계(0)·행 수를 실제로 세고, 원장은 `LedgerSpy`(카운터만 — 실제 시트 쓰기 0)로 바꿔 호출 수를 센다.
  - **가상 시계 기반 ts**: `WeekWeb.post` 의 ts 를 가상 시계 epoch 기반으로 바꿔 notifier 의 이력 대조(`oldest=실패 시각`)가 실제로 찾는다 — ambiguous 항목 **그 자체**가 `delivered`(delivered_at 기록)인지 확인한다.
  - **장애 검증 강화**: 429 폭풍 틱의 예상 예외는 그 작업 ts 의 `RuntimeError` 일 때만 인정하고, 회로 열림(`breaker.is_open`)·실패 2회·호출 2회·13:15 경로가 gemini-free(`groq-free 회로 열림 → gemini-free`)·13:30 `[DOPI-DONE]` 1건·완료 키를 확인한다.
  - **사용 로그 시각**: `Budget.reserve()` 가 적는 `at` 은 벽시계라서 → 리플레이가 새로 쓴 행의 `at` 을 가상 시계로 맞춰 주간 브리핑의 '지난 7일' 집계가 실제 리플레이 기간을 반영한다(주간 브리핑에 사용 로그 줄이 실제 숫자로 나오는지 판정).
  - **출력 경로 보호**: 기존 `state-root` 를 지우던 `_fresh()` 제거 — 실행마다 새 `state-root-<시각>-<hex>` 폴더를 만들고 기존 폴더·파일은 그대로 둔다. `--out` 이 Git 저장소 안이면 `archive.ensure_safe_out` 으로 무시된 경로만 허용한다(아니면 종료 코드 2, 아무것도 쓰지 않음).
- **`tests/test_jarvis_v16.py` (2건)** — `--replay-week` CLI 전체 통과(16항목 · 중복 0 · 예상 밖 예외 0 · 주간 브리핑 blocks) · 창 상수·마크다운 렌더러.
- **패키징**: 최종 ZIP 은 **허용 파일 목록 기반** — `git ls-files` 로 추적 중인 소스·문서만 담는다. 실데이터 HTML(`--render-status` 출력)·`.env`·`state/`·`logs/`·`archive/`·`reports/`·`data/` 는 구조적으로 제외된다. PII 스캔 0건은 보증이 아니라 보조 확인이다(스캔에 안 걸리는 개인정보는 여전히 가능 — 그래서 목록 기반으로 담는다).
- 기본값은 그대로: `PROACTIVE=0` · `WEEKLY_BRIEF=0` · `DIGEST_BRIEFING=0` — 실운영 활성화는 정렬님 승인 후에만.
- **v16 리뷰 보강 2** — ① **사용 로그 엄격 검증**: `_usage_summary()` 가 빈 객체·손상 JSON·필수 필드(`model`·`input`·`output`·`at`·`usd`) 누락·음수·비숫자 USD 행을 `corrupt_rows` 로 세고, 판정 14 는 `corrupt_rows == 0` 도 요구한다(손상 행이 하나라도 있으면 FAIL). ② **리포트 덮어쓰기 방지**: 실행마다 `--out/run-<시각>-<hex>/` 새 폴더를 만들어 그 안에 `replay-week-report.{json,md}` 와 `state-root/` 를 둔다 — 고정 경로 덮어쓰기 없음, 기존 폴더·파일·리포트 보존. 저장은 `archive._atomic_text`(O_EXCL 임시 파일 · 0600 · 원자적 교체). `--out` 검증(심볼릭 링크 거부 · Git 무시 경로 확인)은 **디렉터리 생성 전에** 한다. ③ **알림 유실 최종 판정**: 기대 알림 9종의 **실제 게시 메시지 ID**(`_key_id(key)`)가 게시 목록 또는 폴백 `delivered` 엔트리에 있는지 대조하고, 종료 시 폴백 큐에 `queued`·`ambiguous`·`dead` 잔존 0 · 남은 jobs 0 을 함께 확인한다.

## v17 — 캘린더 조회 창 48시간 → 7일(168시간) 확장

- **`src/debate/watchers/calendar.py`** — 조회 창을 설정 가능하게 바꿨다. 기본 **7일(168시간)** · 상한 14일(336) · 하한 1시간.
  - `CALENDAR_WINDOW_HOURS` 환경변수 (`.env`) · `calendar.parse_window_hours()` / `window_from_env(env)` / `WINDOW_HOURS` 상수. 빈 값은 168, 정수 아님·범위 밖은 `ValueError("CALENDAR_WINDOW_HOURS")`.
  - `calendar.coverage_range(now, window)` = **[지금-7일, 지금+창]** — 주간 근무시간·다음 주 합계를 숫자로 내도 되는지 판정하는 **검증 범위**(coverage)다.
  - `calendar.query_range(now, window)` = **요청 범위 [지금-7일-24시간, 지금+창+24시간]** — 나이트 08:00 로깅→20:00 보정처럼 원본 시각과 정규화된 근무 시각이 최대 하루 가까이 어긋나므로 양쪽에 하루 여유를 붙여 받는다. 계산은 정규화된 근무 범위로 `coverage_range` 안에서만 자른다(hours_in).
  - `poll(source, now, window_hours=168)` · `detect(entries, now, window_hours=168)` — 충돌·2시간 임박 알림도 같은 창을 본다. 경계는 열린 구간(종료 ≤ now · 시작 ≥ 지금+창 제외), 맞닿음(start == 근무 종료)은 충돌 아님. `CALENDAR_WINDOW_HOURS=48` 이면 v16 이전 동작 그대로.
- **`src/debate/jarvis.py` (데몬)** — `Daemon.calendar_window_hours` 를 `CALENDAR_WINDOW_HOURS` 에서 읽고(기본 168, 잘못된 값은 생성 시 `ValueError`), 매 틱 캘린더를 `query_range`(여유 포함) 로 요청하고 `coverage_range` 를 `state.last_calendar_coverage` 에 남기며 같은 틱의 주간 브리핑 · 능동 트리거에 `coverage` 로 넘긴다.
  - **일정 알림 보내기 직전 재검증(`revalidate_calendar_jobs`)** — 조회 창이 7일로 넓어진 만큼 오래된 충돌 알림이 남을 수 있어, 이번 틱 조회 결과로 발송 전에 다시 검증한다. ① 일정 알림(`calendar:<id>:<updated>`)은 이번 틱 `calendar.detect` 유효 키일 때만 보내고, 아니면 취소·변경(updated)·지나간 일정의 대기 작업과 폴백 큐 `queued` 항목을 버린다(`cancel_queued(reason="calendar_stale")`). ② **일시적 조건 해소와 영구 폐기를 구분** — 충돌 근무가 잠깐 바뀌어 이유가 없어진 일정은 `calendar_cancelled` 에만 남기고 `done` 에는 넣지 않는다(나중에 같은 일정이 2시간 이내로 임박하면 같은 키로 P0 임박 알림이 다시 나간다). 취소·updated 변경·종료·사라짐만 `done`(다시 안 온다). ③ **파생 대응안 토론(`debate:calendar:…`)은 부모 일정이 아직 살아있을 때(행에 있고 종료 전)** 만 유지한다. ④ **TOKEN-LOG(`…:log:<hash>`) 키는 일정 키가 아니다** — 재검증·취소 대상에서 뺀다. ⑤ 조회 실패 틱과 캘린더 감시를 꺼 둔 설치(`WATCH_CALENDAR=0`)는 `_calendar_checked=False` → 미검증 일정 알림은 **발송 보류(hold)**, 아무것도 취소하지 않는다. 폴백 큐 `ambiguous` 는 이력 대조 규칙에 맡겨 건드리지 않는다.
- **`src/debate/daily_digest.py`** — 앞으로의 근무 목록 기본 범위 `SHIFT_HORIZON_HOURS` 를 72시간 → 168시간(7일)으로 넓히고 `build_digest(window_hours=...)` 로 조절한다. 빈 목록 문구는 `앞으로 7일 안에 예정된 근무 없음` 처럼 읽기 쉽게. CLI `--digest-window-hours`.
- **`src/debate/weekly_brief.py`** — 데몬 `coverage` 가 앞으로 7일을 덮으면 '다음 주 3교대'를 **전체 합계**(`합계 N교대 · X시간`, 겹침 합집합 · 나이트 08:00→20:00 보정 포함)로 렌더링하고, **다음 주 3교대와 겹치는 일반 일정은 '다음 주 챙길 것'에 `⚠ 근무 충돌`** 로 붙인다(`shifts.conflicts`). 조회 창이 짧으면(예: 48시간 설정) 예전처럼 '일부만 보일 수 있음'을 밝히고 합계를 내지 않는다.
- **`src/debate/shifts.py`** — `conflicts(rows, now, days=7)` 추가: 정규화된 근무와 겹치는 비(非)근무 일정 목록(맞닿음 제외 · 종일 일정은 KST 자정 기준 · 과거 제외).
- **`src/debate/status_page.py`** — `collect_status(..., calendar_coverage=...)` 로 **그 행들을 실제로 조회한 범위를 함께 넘겼을 때만** `shifts.plan(coverage=...)` 에 써서 '최근 7일 근무시간'을 숫자로 표시한다(CLI `--status-coverage-start/--status-coverage-end`, v18 파이프라인은 같은 조회에서 나온 스냅샷과 범위를 함께 넘김). 데몬 state 의 실시간 `last_calendar_coverage` 를 별도 `calendar.json` 에 적용하지 않는다 — 오래된 스냅샷이 검증된 데이터인 척하지 않게. 없으면 예전처럼 '계산 불가'.
- **`src/debate/snapshots.py`** — `sanitize_calendar` 기본 창을 과거 24시간 → **과거 7일**로 넓혔다(과거 7일을 남겨야 주간 브리핑의 지난 7일 근무시간이 조회 범위와 같은 데이터로 계산된다). 미래 8일은 그대로.
- **`src/debate/connectors.py`** — 커넥터 상태 문구의 '앞으로 72시간 근무'는 `shift_plan(horizon_hours=72)` 로 그대로 72시간 기준을 유지한다(표시 문구와 실제 범위가 어긋나지 않게).
- **`src/debate/proactive.py`** — 조회 범위가 검증된 이제 `weekly_high`(최근 7일 48시간 이상) 트리거가 실제로 발동한다. 다른 피로도 힌트와 달리 **ISO 주 단위 id**(`fatigue:weekly_high:2026-W53`)와 **168시간(7일) 쿨다운**을 써서 같은 ISO 주에는 한 번만 말을 건다(144시간이면 월요일 발송 뒤 같은 주 일요일에 다시 나가서 7일로 정했다).
- **`src/debate/briefing.py`** — `schedule()` 이 종일(날짜만) 근무 기록도 나이트처럼 **최대 12시간**으로 묶는다(데이·오피스 08:00~20:00, 나이트 20:00~익일 08:00). 종일 데이 일정이 24시간 교대로 계산되던 것을 막는다.
- **`src/debate/weekly_brief.py` 보강** — 근무 충돌 줄의 일반 일정 제목은 **기본 익명화('일정')** 하고 `show_titles=True`(CLI `--weekly-show-titles`, 데몬 `.env` `WEEKLY_SHOW_TITLES=1`)일 때만 원문을 보인다. 데몬은 실제 캘린더 원본을 넘기므로 기본값으로는 제목이 Slack·Markdown 으로 나가지 않는다.
- **`tests/test_jarvis_v17.py` (23건)** — 창 상수·환경변수·범위 검증 · poll/detect 창과 경계(종료==now · 시작==horizon · 맞닿음 · 2시간 임박 경계) · 데몬이 여유 포함 `[지금-7일-24h, 지금+168h+24h]`를 요청하고 `last_calendar_coverage`(검증 범위)를 남기며 주간 브리핑이 전체 합계로 나오는지 · `CALENDAR_WINDOW_HOURS=48` 이면 48시간 부분 표시로 돌아가고 잘못된 값은 `ValueError` · 주간 브리핑 7일 전체 렌더(나이트 보정·합계·근무 충돌) · 경계(now+7일 정각 제외·now 종료 제외) · 중복 근무 1회 · KST 변환(UTC 행) · 조회 범위 경계(정확히 7일=전체, 1분 모자라면 부분) · 종일 일정은 근무로 안 세고 충돌로만 · 과거 7일 스냅샷 유지 · 주간 과로 트리거 주 1회 · 대시보드가 실시간 coverage 를 별도 스냅샷에 섞지 않고 명시적 `calendar_coverage` 일 때만 근무시간을 표시 · 통합 브리핑 7일 목록.
- **v17 리뷰 보강 5** — 회차 키(`#r2`) 재검증 정규화: `_calendar_parent_key()` 가 `#r<숫자>` 접미사를 떼어 **논리적 부모 키**(`calendar:<id>:<updated>`)를 돌려주고(메시지 ID 에는 회차 접미사 유지), `_calendar_job_allowed()` 도 부모 키로 비교한다 — 정상 일정의 `#r2` 폴백 알림이 재검증에서 잘못 cancelled 되거나 `debate:calendar:…#r2` 가 부모 확인을 못 받던 문제. 회귀 테스트: 회차 2 P0 가 Slack 503 으로 실패 → 다음 틱 정상 복구·1회 전달 · `#r2` 부모 정규화.
- **v17 리뷰 보강 4** — 재활성화 회차의 메시지 ID 충돌 수정: 일시적 해소로 취소된 일정이 다시 알려질 때는 같은 논리 키(`calendar:<id>:<updated>`)를 유지하되 `state.calendar_rounds` 로 회차를 세어 **첫 게시 시도 전에 회차별 메시지 키**(`calendar:<id>:<updated>#r2` · 파생 토론은 `debate:` 접두사)를 정하고, Slack 메시지 ID·폴백 큐 항목 ID 를 모두 그 키로 만든다(취소된 회차 ID 와 `-2` 로 어긋나 이력 대조가 unknown 이 되던 문제). 취소된 회차의 `pending_ledger` 도 정리한다. 회귀 테스트: Slack 503 → 큐 보관 → 충돌 해소 → 일정 임박 → P0 게시(응답까지 유실·폴백 ambiguous) → 새 회차 ID 로 이력 대조 → delivered · 재전송 0.
- **v17 리뷰 보강 3** — 폴백 큐 경로의 임박 알림 유실 수정: Slack 장애로 P1 일정 알림이 폴백 큐에 보관되면 `process()` 가 이미 그 키를 `done` 에 넣는다. 일시적 충돌 해소로 큐 항목을 취소할 때 그 키를 `done` 에서도 빼서(`queued` 항목만 — 이미 전달·ambiguous 는 `cancel_queued` 가 건드리지 않아 재활성화하지 않음) 나중에 같은 일정이 임박하면 같은 키로 P0 임박 알림이 다시 나가게 했다. 회귀 테스트: Slack 503 → 큐 보관 → 충돌 해소 → 일정 임박 → P0 전달 1회.
- **v17 리뷰 보강 2** — ① 일시적 조건 해소로 폐기한 일정 키를 `done` 에 넣어 이후 임박 P0 알림이 막히던 회귀 수정: 영구 폐기(취소·updated 변경·종료·사라짐)만 `done`, 일시적 해소는 `calendar_cancelled(permanent=false)` 만.
  ② 파생 작업 재검증: `debate:calendar:…` 는 부모 일정이 살아있을 때만 유지, TOKEN-LOG `…:log:<hash>` 는 재검증 제외, `WATCH_CALENDAR=0`(감시 OFF)은 미검증 일정 알림을 보류(hold). 회귀 테스트 3건 추가(임박 재알림·파생 토론·TOKEN-LOG/감시 OFF).
- **v17 리뷰 보강 1** — ① 나이트 보정과 조회 경계: 요청 범위에 ±24시간 여유(`query_range`)를 붙이고 검증 범위(`coverage_range`)는 그대로 두어, 원본 08:00 로깅 나이트처럼 정규화가 원본과 어긋나 경계에 걸친 근무가 빠지지 않게 했다(최근 7일 근무시간 11시간 누락 재현 케이스 회귀 테스트). ② 대시보드 coverage 와 별도 스냅샷을 섞지 않는다(`collect_status(calendar_coverage=...)` 명시 시에만). ③ `weekly_high` 쿨다운 144h→168h. ④ 일정 알림 보내기 직전 재검증(취소·변경 폐기, 조회 실패 hold, ambiguous 유지). ⑤ 주간 브리핑 충돌 제목 기본 익명화.
- **v16 리플레이 보강** — 7일 창으로 데이 브리핑 본문에도 '예정 나이트'가 실려 나이트 글을 본문 단어로 고르면 오탐이 생기던 판정을 **나이트 브리핑 메시지 키** 기준으로 바꿨고, 주간 브리핑 판정에 `합계 1교대 · 12.0시간`(다음 주 전체 합계) 확인을 더했다. `tests/test_jarvis_v16.py` 의 `_run_cli` 는 같은 초에 두 번 돌면 이름 정렬로 새 폴더를 못 고를 수 있던 것을 실행 전후 차이로 찾게 고쳤다.
- 기본값은 그대로: `PROACTIVE=0` · `WEEKLY_BRIEF=0` · `DIGEST_BRIEFING=0`. `CALENDAR_WINDOW_HOURS` 를 넣지 않아도 기본 창이 7일이며, 48시간으로 되돌리려면 `.env` 에 `CALENDAR_WINDOW_HOURS=48` 한 줄을 넣는다.

## v18 — 읽기 전용 실연결 드라이런 파이프라인 (`--pipeline-dry-run`) · 교대 근무 최대 12시간 규칙

- **`src/debate/pipeline.py`** — raw 입력(또는 `gog --readonly` 캘린더 export) → 스냅샷 → (입력 커넥터 점검) → 주간 브리핑 → 통합 출근 브리핑 → 능동 트리거 평가 → 상태 대시보드 → 보고서를 **한 번에** 이어 돌린다. 외부 게시 0 · 시트 쓰기 0 · 유료 API 호출 0 · 클라우드 배포 0.
  - `export_calendar(src, now=, window_hours=)` — `gog --readonly --json --no-input calendar events primary --from … --to … --all` 로 `query_range`(±24h 여유 포함)만큼만 읽는다. 쓰기 전에 `archive.ensure_safe_out(src)` 로 경로 안전을 확인(공개 저장소 안이면 무시된 경로만)하고, `raw-calendar.json` 과 함께 `export-meta.json`(읽은 범위 from·to · **조회 시각 fetched_at** · 원본 **SHA-256** · 명령)을 저장한다.
  - `run_pipeline(src_dir=, out_dir=, now=, env=, window_hours=, coverage=, show_titles=False, signals_path=, export=False, paid_allowed=None, usage_rows=None, write=True)` — 단계별 오류 격리(한 단계 실패해도 나머지 계속). 실행마다 `out_dir/run-<시각>-<hex>/` **독립 폴더**에 쓰므로 이전 스냅샷·리포트가 섞이지 않는다. `write=False` 면 임시 폴더에서 돌리고 아무것도 저장하지 않는다.
  - **결과 구분** — `outcome` = `ok`(모든 단계 통과 + 입력 3종 모두 사용) · `partial`(단계는 통과했지만 입력 일부 제외/오래됨/검증 실패) · `failed`(실패한 단계 있음). `ok` 는 outcome=="ok" 일 때만. CLI 종료 코드: ok 0 · partial 3 · failed 2.
  - **캘린더 최신성·coverage 검증** — 파일 mtime 이 아니라 `export-meta.json` 이 `raw-calendar.json` 의 SHA-256 과 맞고 그 조회 시각이 168시간 이내일 때만 캘린더를 쓴다. 해시 불일치·메타 없음·조회 시각 오래됨·미래 시각 → 캘린더 제외 + coverage 없음. coverage 는 명시값(또는 `coverage_range(now, window)`)이 **메타의 실제 조회 범위 [from, to] 안**에 들어올 때만 쓰고, 밖이면 버리고 '부분 표시'. export 가 실패하면 그 실행에서는 이전 `raw-calendar.json` 을 쓰지 않는다(입력 단계 건너뜀).
  - **입력은 커넥터 캐시로** — `ConnectorSet.from_dir(snap_dir, now, env)` 가 읽고 검증한 데이터(`cs.calendar.rows()` · `cs.cards.snapshot()` · `cs.budget.snapshot()`)를 최신성 판정과 같은 소스로 쓴다(판정 후 파일을 다시 읽지 않는다). 오래된 카드(as_of 48h 초과) · 예산(day≠오늘)은 제외하고 비고에 사유.
  - 산출물: `snapshots/` · `weekly/` · `digest/` · `proactive/` · `status.html` · `pipeline-report.json/.md` (로컬 전용 · 0600 원자적 쓰기 · `archive.ensure_safe_out`).
- **교대 근무 최대 12시간 규칙 (v18, `briefing.schedule`)** — 교대 이름과 무관하게 **출근 시각 + 최대 12시간**으로 정규화한다(오피스·데이 08:00~20:00, 나이트 20:00~08:00, 종일 기록 포함). 실제 캘린더의 '데이' 기록이 08:00~익일 09:00(25시간)·여러 날에 걸친 블록(49시간)이어도 그대로 합산하지 않는다. 12시간을 넘는 기록은 `shifts.normalize`/`daily_digest.shift_plan` 에서 `capped=True`·`logged_end` 로 표시하고(주간·통합 브리핑·상태 대시보드에 `로그 종료 12/29 09:00 → 최대 12시간 보정`), 나이트 20:00 보정(`corrected`)은 그대로다.
- **`snapshots.sanitize_calendar` 경계 여유** — 원본 시각 필터에 ±24시간 여유(`CALENDAR_QUERY_MARGIN_HOURS`)를 둔다. 원본 시각으로만 자르면 v17 의 나이트 보정 여유가 스냅샷 단계에서 다시 사라져 경계에 걸친 나이트(예: 12/20 20:00~12/21 04:00)가 빠진다. 실제 근무 구간 자르기는 정규화 뒤 coverage 로 한다.
- **CLI** — `python -m debate.jarvis --pipeline-dry-run --pipeline-src <raw폴더> --pipeline-out <출력폴더> [--pipeline-now ISO] [--pipeline-window-hours N] [--pipeline-coverage-start/end ISO] [--pipeline-show-titles] [--pipeline-signals FILE] [--pipeline-export]`.
- **`tests/test_jarvis_v18.py` (16건)** — e2e·실행별 독립 폴더·개인정보 비노출·오류 격리·오래된 카드/예산 partial·export-meta 해시/조회 시각/부재 시 캘린더·coverage 제외·12시간 규칙+보정 표시·스냅샷 여유(경계 나이트 7.0시간)·Git 경로 거부·보고서 원자적 쓰기·write=False 무저장·export 읽기전용/해시/자동 coverage/실패 시 이전 원본 미사용·export 범위 밖 coverage 폐기·CLI e2e.
- **v18 리뷰 보강 3** — 명시적 coverage 와 스냅샷 보존 범위 일치: `_coverage_for` 는 coverage 가 ① 스냅샷 보존 범위(과거 7일 ~ 지금+설정 창) 안이고 ② export 범위가 ±24시간 여유까지 덮을 때만 승인한다 — 창 48시간인데 7일 coverage 를 주는 조합은 coverage 없음(부분 표시). 회귀 테스트 추가.
- **v18 리뷰 보강 2** — ① export-meta 신뢰성: `export_calendar(..., fetched_at=)` 의 조회 시각은 기준 시각 `now` 와 별개다(기본 지금 = `datetime.now(KST)`, 테스트·재현은 `clock` 주입) — 리허설용 now 가 미래여도 실제 조회 시각이 남는다. gog 응답이 `null`·목록 아님 → 오류(정상 빈 일정으로 받지 않음). 메타 시각이 null·형식 오류면 지금 시각으로 대신하지 않고 거부. 해시 검증과 스냅샷 생성은 **원본을 한 번 읽은 바이트**를 임시 스테이징 폴더에 고정해 같은 바이트로 한다(`_export_meta_check` → `build_snapshots`). ② Windows 해시 불일치: `archive._atomic_text` 를 `newline="\n"` 로 고정하고 `archive._atomic_bytes` 추가 — 원본은 해시를 계산한 그 바이트로 바이트 쓰기(줄바꿈 변환 없음). ③ 조회 창 전달: `build_snapshots(..., calendar_window_hours=)` → `sanitize_calendar(window_hours=)` 로 설정 창을 정제 단계에 넘긴다(`--pipeline-window-hours 336` 이면 미래 14일+24h 보존). coverage 검증은 export 범위가 **양쪽 24시간 보정 여유까지** 덮을 때만 통과(아니면 부분 표시).
- **v18 리뷰 보강 1** — 아스트라 리뷰 5건 반영: ① `export_calendar`·산출물 경로 쓰기 전 `ensure_safe_out` 검증(무시되지 않은 Git 경로 거부). ② export-meta 에 원본 SHA-256·조회 시각 연결, 최신성은 mtime 아니라 fetched_at 으로 판정, export 실패 시 이전 원본 미사용. ③ `sanitize_calendar` ±24h 여유·교대 12시간 규칙+이상 표시. ④ 커넥터 캐시 데이터 사용·실행별 `run-<시각>-<hex>/` 폴더. ⑤ `outcome`(ok/partial/failed) 구분·`write=False` 무저장.

## v19 — Slack 무료 플랜 전환 최종 점검 · 실운영 1단계 전환 패키지

- **`--free-plan-prep`** (`free_plan_prep_cli`, `--free-plan-now ISO` 로 시계 고정 가능) — 무료 플랜 전환 전 마무리 점검 한 번에: `archive.verify_archive(ARCHIVE_DIR)` 전체 재검증 → `_checklist_from_env` → **`archive.backup_status`** (채널 ID 별 **최신** run 하나만 보고 created_at 경과 ≤ 24시간 · complete · missing_ranges 없음 · 개별 무결성 · 조회 범위가 90일 경계를 덮는지) → 통과한 경우에만 점검표 저장(`ARCHIVE_DIR/free-plan-checklist.md`, `write_checklist` 가 저장 전 경로 검증: Git 루트·무시 안 된 경로·심볼릭 링크 거부) → 요약. Slack 을 부르지 않는다(외부 호출 0). **종료 코드: 2 무결성/채널별 최신 백업 실패(이때는 점검표를 쓰지 않고 즉시 종료) · 3 확인되지 않은 항목(전환일·채널 수·앱 수 미지정 포함 `ok is not True`) · 0 모두 확인.** `--dry-run` 이면 저장하지 않는다. 증분 백업은 `--archive` 가 새 run 을 index 에 더한다(전환 전날 한 번 더 — 과거의 완전한 백업은 최신으로 세지 않는다).
- **`SLACK_APP_COUNT` 안내** (`archive.free_plan_report`) — 미지정 시 "읽기 전용 Slack API 로는 설치된 앱 목록을 조회할 수 없습니다. Slack 데스크톱 → 도구 및 설정 → 앱 관리(slack.com/apps/manage)에서 세어 `SLACK_APP_COUNT` 로 적으세요(한도 10개)" 로 세는 곳을 정확히 안내(점검표 체크리스트 줄도 같게). 값을 적으면 그 값으로 판정(한도 초과 ✗ · 8개 이상 주의).
- **`scripts/free-plan-prep.ps1`** — Windows 용: `--archive`(새 스냅샷) → `--free-plan-prep`(재검증+점검표). `-SkipArchive` 로 재검증만. UTF-8 BOM·CRLF(`#Requires -Version 5.1`).
- **`GO-LIVE.md`** — 실운영 1단계 전환 체크리스트: 0 공통 준비(`--check-deploy` · `--doctor --online` · `--pipeline-dry-run`) → **1단계 읽기 전용 + `DIGEST_BRIEFING=1` 1주** → **2단계 `PROACTIVE=1` 1주** → **3단계 `WEEKLY_BRIEF=1`**, 단계별로 볼 것, **롤백 한 줄**(`(Get-Content .env) -replace … | Set-Content .env; Stop-ScheduledTask …; Start-ScheduledTask …`), 안전 규칙.
- **`tests/test_jarvis_v19.py` (12건)** — 앱 수 안내 문구 · `--free-plan-prep` e2e(0/3 · 미지정→3 · 한도 초과→3) · fail-closed(변조·오래된 최신 백업·불완전 최신→2, 점검표 미저장 · 과거 run 미집계 · 폴더 없음) · dry-run 미저장·점검표 경로 검증(심볼릭 링크·Git 루트 거부) · `backup_status` 최신 run·age·조회 범위 · 스크립트·deploy 정합성 · GO-LIVE 세 단계·`--once` 범위·quiet hours 기본 OFF·UTF-8 원자적 롤백 순서·기본값 OFF.
- **v19 리뷰 보강 5** — 롤백에서 **자동 재시작 제거**: GO-LIVE 한 줄은 `Stop-ScheduledTask → --rollback-switches → [Environment]::GetEnvironmentVariable(...)` 로 시스템(사용자·컴퓨터) 환경변수를 보여 주기만 하고 데몬을 켜지 않는다 — `load_dotenv()` 는 이미 있는 시스템 환경변수를 덮어쓰지 않아 `.env` 가 0 이어도 `PROACTIVE=true` 환경변수가 있으면 켜질 수 있기 때문. 운영자가 확인 후 직접 `Start-ScheduledTask`. `--rollback-switches` 도 현재 프로세스 환경변수에 켜짐으로 읽히는 스위치가 있으면 '주의: 환경변수에 … 켜짐 — 덮어쓰지 않으므로 지우세요' 경고를 출력한다. Python 경로 `& .\.venv\Scripts\python.exe`.
- **v19 리뷰 보강 4** — ① 사슬 중첩에서 `applied_ts-1` 허용 오차 제거: `newest_ts >= applied_ts` 정확한 중첩만 사슬 고리(0.5초 공백도 거부). ② `--archive`: **실제 `auth.test` 팀 ID 를 확인하지 못하면 중단** — `_resolve_archive_team` 은 `actual` 이 비면 ValueError(SLACK_TEAM_ID 만으로 통과하지 않음). ③ 롤백을 문자열 치환·검색에서 **dotenv 파싱 기반**으로: `src/debate/switches.py`(`active_switches` · `all_zero` · `rollback_env_text` · `rollback_file`)와 CLI `--rollback-switches [--rollback-env PATH]` — 세 스위치의 모든 줄(공백·따옴표·중복 포함, `PROACTIVE=0` 뒤 `PROACTIVE = "true"` 같은 경우도)을 지우고 `KEY=0` 한 줄로 다시 써 UTF-8(무BOM) 원자적 저장 후 dotenv 파싱 결과로 세 키가 각각 정확히 0 인지 확인(아니면 exit 1). GO-LIVE 롤백 한 줄은 `Stop-ScheduledTask → --rollback-switches → $LASTEXITCODE -eq 0 일 때만 Start-ScheduledTask`.
- **v19 리뷰 보강 3** — ① 백업 사슬 고리 강화(`_range_chain_ok(…, team)`): 이전 백업은 **수집 범위(newest_ts)가 있어**(빈 목록 거부) 지금 백업의 조회 시작까지 이어지고, **같은 워크스페이스(manifest.team)** 이며 무결성·완전성·누락 없음일 때만 고리로 쓴다. ② 채널 수 대조: `--free-plan-prep` 는 전체 아카이브(verified_channels)가 아니라 **대상 채널 중 검증 성공한 수**를 `SLACK_CHANNEL_COUNT` 와 대조(`_checklist_from_env(archived_channels=…)`) — 다른 채널 아카이브로 채울 수 없다. `--archive` 는 `auth.test` 의 실제 팀 ID 와 `SLACK_TEAM_ID` 가 다르면 중단(`_resolve_archive_team`). ③ 롤백 한 줄: `=(1|true|yes|on)` → `$1=0` 로 바꾸고(데몬이 true 도 켜짐으로 읽음) 세 스위치가 **각각 정확히 `=0`** 인지(줄이 없어도 실패) 확인한 뒤에만 재시작 — 아니면 중지 상태 유지·exit 1.
- **v19 리뷰 보강 2** — ① 최신 백업 선정·경과시간은 index.json 이 아니라 **해시 검증된 manifest.json 의 created_at** 기준(index 의 manifest_sha256 ≠ manifest 해시면 검증 실패 · index created_at/channel 을 고쳐도 통하지 않음). ② `SLACK_TEAM_ID`(워크스페이스) · `SLACK_TARGET_CHANNELS`(쉼표 구분 대상 채널 ID 목록)과 manifest 의 team·channel 을 대조 — 미지정은 확인되지 않은 항목(3), 다른 채널·다른 워크스페이스는 실패(2). ③ 조회 범위: 제한 조회(oldest)면 그 이전 구간을 덮는 **연속 백업 사슬**이 전체 조회까지 이어질 때만 승인(경계 하루 전에서 시작한 제한 조회도 불승인 · 사슬 사이 구멍은 실패). ④ GO-LIVE 롤백 한 줄: 세 스위치 중 `=1` 인 줄이 남아 있거나 오류가 나면 **재시작을 막고 중지 상태 유지(exit 1)** — 모두 0 일 때만 `Start-ScheduledTask`.
- **v19 리뷰 보강 1** — ① 미확인 항목(전환일·채널 수·앱 수 미지정 · `ok is not True`)은 종료 코드 3(정상 0 아님). ② 채널별 **최신** 백업만 점검(`backup_status`: 시각 age ≤ 24h · complete · 누락 없음 · 무결성 · 조회 범위가 90일 경계를 덮는지). ③ 무결성/백업 실패 시 즉시 종료 2 · 점검표 미저장 · `write_checklist` 저장 전 경로 검증. ④ GO-LIVE: 1단계의 '읽기 전용'은 입력만 뜻함 — `--once` 는 게시·원장 쓰기 가능, 운영자 승인 조건 명시, quiet hours 기본 OFF 안내. ⑤ 롤백을 데몬 중지 → UTF-8 `[IO.File]::WriteAllText`+`Replace` 원자적 저장 → 확인 → 재시작 한 줄로 변경. ＋ `--free-plan-now` 로 테스트 시계 고정.

## v20 — 반도체·환율·뉴스 시그널 자동 수집기 (`src/debate/signals.py`)

- **무엇을 하나** — 읽기 전용·유료 호출 0 시그널 수집·정규화 모듈. ① **환율(FX)**: `USD/KRW` · `JPY/100KRW` 의 값·단계 구간(staging zone)·델타. 기본 예시 기준은 JPY/100KRW `850 · 875 · 900`(위로 돌파), USD/KRW `1400 · 1450 · 1500` — `.env` `SIGNALS_FX_RULES` JSON 으로 바꾼다(1~6개 기준, `above`/`below`, 중복·비숫자 거부). ② **반도체·정책/뉴스**: 공개 RSS/Atom/JSON 피드에서 제목·링크·발행 시각만 꺼내 키워드로 주제를 고른다(기본 alert: 수출통제·제재·관세 등 / watch: ASML·삼성전자·SK하이닉스·HBM·SOX·반도체 등 — `SIGNALS_ALERT_KEYWORDS`·`SIGNALS_WATCH_KEYWORDS`). ③ **자산/지수(선택)**: `SOX`·`GOLD`(`SIGNALS_ASSET_SYMBOLS` · `SIGNALS_ASSET_RULES`).
- **정직성 규칙** — 레코드마다 `source · observed_at · published_at · url · freshness · stale · verified` 를 **항상** 담는다. 없는 숫자·시각·출처를 지어내지 않는다: 항목에 `observed_at` 도 없고 피드 봉투(envelope) 관측 시각도 없으면 `missing_timestamp` 로 격리. 오래됨(FX·자산 24h · 뉴스 72h 초과, `SIGNALS_*_MAX_AGE_HOURS` 로 조정) · 미래 시각(5분 초과) · 공개 https URL 아님 · 숫자 아님 · 모르는 통화쌍(모호한 `JPY/KRW` 포함, `per=100` 만 허용) · 같은 시각(5분 이내) 같은 통화쌍의 **모순(0.5% 초과 차이)** 은 `signals` 가 아니라 `quarantined`(사유 코드만)로 보내고 경고를 남긴다. 신선·검증 레코드만 `signals` 에 들어가며 `validate_signals` 가 이를 강제한다(`verified=false`·`stale=true`·`freshness≠fresh`·화이트리스트 밖 필드 거부).
- **델타** — 같은 묶음의 직전 관측 또는 이전 `signals.json` 의 같은 id 값(168시간 안)으로만 계산하고, 없으면 `null`.
- **live-safe 공개 피드 가져오기 (`PublicFetcher`)** — https 공개 호스트만(사설·루프백·링크로컬·userinfo·443 외 포트·단일 라벨 호스트 거부) · 타임아웃 · 응답 크기 상한 512KB · 호스트별 최소 간격 1초 · 429(`Retry-After` 0~60초)·5xx 지수 백오프 재시도(최대 3회) · 리다이렉트 최대 3회(매 홉 URL 재검증, 비 https·사설 호스트로 튀면 `unsafe_redirect`) · **회로 차단기 재사용**(`breaker.Breaker`, 3회 실패 → 600초 열림) · XML `DOCTYPE/ENTITY` 거부 · Content-Type 화이트리스트(rss/atom/xml/json). **live 수집은 `.env` `SIGNALS_ENABLED=1` + CLI `--signals-live` 를 둘 다 명시할 때만** 실행한다(기본 OFF, 픽스처는 오프라인).
- **스냅샷 연동** — `raw-signals.json` → `signals.json` (`snapshots.sanitize_signals`/`validate_signals_snapshot`). `--build-snapshots` 가 다른 스냅샷과 함께 **전부 아니면 전무**로 쓰고(오류 하나라도 있으면 기존 파일 유지), `--validate-snapshots` 는 `signals.json` 이 있으면 함께 검증한다(없어도 `missing` 으로 세지 않음 — 선택 스냅샷). 오래된 항목은 경고로 남긴다.
- **CLI** — `--collect-signals --signals-fixture FILE [--signals-dry-run] [--signals-out DIR] [--signals-now ISO]` · `--collect-signals --signals-url URL --signals-live` · `--validate-signals PATH`.
- **`tests/test_jarvis_v20.py` (63건)** — FX 단계 구간/방향/커스텀 규칙 · 단위 충돌·범위 밖 값 격리 · 델타(이전 스냅샷·같은 묶음·168시간 초과 시 null) · 모순 격리 · 뉴스 키워드/중복 URL 정규화 · 발행일 없는 뉴스 격리 · 격리 사유 · 자산 임계치·단위 고정 · 잘못된 설정 fail-closed · 스냅샷 화이트리스트/정직성 검증 · 시간 경과 후 stale 경고·usable 필터 · 원자적 0600 쓰기 · 스냅샷 빌드/검증 연동(전부 아니면 전무 포함) · RSS/Atom 파서·DOCTYPE 거부 · PublicFetcher(안전 URL·DNS 사설 IP 차단·핀 고정 IP 연결·429 백오프·회로 열림·타임아웃·5xx·리다이렉트·Content-Type·크기·호스트 간격) · fetch_log 마스킹·검증 · live 수집 플래그·부분 실패 계속·전체 실패 시 기존 스냅샷 보존 · CLI.
- **v20 리뷰 보강 (아스트라 5건 + CLI 2건)** —
  ① **SSRF/DNS 재바인딩**: `resolve_public_ips` 가 매 요청·리다이렉트마다 호스트를 풀어 **공인 IP 만** 통과시키고(사설·루프백·링크로컬·멀티캐스트·`::1`·`fe80::`·예약 대역, 하나라도 섞이면 거부), `_PinnedHTTPSConnection` 으로 **그 IP 에 직접 연결**(TLS SNI·인증서 검증은 호스트 이름) — 연결 직전 DNS 가 바뀌어도 사설 IP 로 못 간다. 환경 프록시(`http_proxy` 등) 무시(httpx 제거, 표준 라이브러리 소켓).
  ② **민감정보**: `redact_url` 로 `fetch_log` 에서 userinfo·쿼리·조각을 지운 `https://host/path` 만 저장, 검증도 그 모양만 허용(`?token=` 같은 민감 쿼리 URL 은 `validate_public_url` 에서 `unsafe_url`).
  ③ **환율·자산 단위**: `JPY/100KRW` 는 **100엔당 원**(unit `원/100엔`)으로 명확히 정의 — `per=1`·`unit="원"` 같은 충돌은 `unit_conflict`, 단위가 틀린 모양의 값(8.8 등)은 규칙별 `min/max`(기본 USD 500~5000 · JPY/100 300~2000)로 `out_of_range` 격리. GOLD 는 `USD/oz`, SOX 는 `pt` 고정(다른 단위 `unit_conflict`).
  ④ **뉴스 신선도**: 뉴스는 `published_at` 필수 — 없거나 깨진 발행일은 `missing_published` 로 격리하고 수집 시각으로 신선한 척하지 않는다. **`verification: "format"`** 필드를 더해 `verified=true` 가 형식·신선도 검증 통과라는 뜻임을 명시(출처 내용의 사실 검증 아님).
  ⑤ **기존 스냅샷 빌드 회귀**: `build_snapshots` 의 기존 파일 검증 `validators` 에 `signals` 추가 — 기존 `signals.json` 이 있고 예산만 갱신해도 빌드가 통과한다(회귀 테스트).
  ⑥ **CLI 안전**: `--signals-dry-run` + `--signals-url` 조합 금지(픽스처 전용) · 결과 요약에 실제 공개 피드 GET 시도 횟수 표시 · **모든 피드 수집 실패 시 기존 정상 `signals.json` 을 덮어쓰지 않고** 종료 코드 2.

- **v20 리뷰 보강 2 (아스트라 재검토 5건)** —
  ① **IP 판정**: `_ip_is_public` 가 `ip.is_global` 로 판정(CGNAT `100.64/10` 등 비공인 대역 차단)하고 IPv4 매핑 IPv6(`::ffff:127.0.0.1`)는 원래 IPv4 를 꺼내 검사.
  ② **민감 쿼리 인코딩 우회**: `_sensitive_query` 가 파라미터 이름을 URL 디코딩(반복 포함)한 뒤 정규화해 차단(`%74oken=`, `to%256ben=`, `api%5Fkey=` 등) — `fetch_log` 는 쿼리·userinfo 를 아예 지운 주소만 저장, 원문 URL 에도 저장하지 않는다.
  ③ **금융 데이터 재검증**: 단위 허용 목록(`UNIT_ALLOWED`: USD/KRW 는 원·KRW 계열만, JPY/100KRW 는 `원/100엔`·`KRW/100JPY` 만 — `USD/100JPY` 거부) · 자산 기본 범위는 단계 기준을 설정하지 않아도 항상 적용(GOLD `USD/oz` 100~20000 · SOX `pt` 100~50000) · `validate_signals` 가 저장된 fx·자산 레코드의 값·단위·라벨·기준·단계·심각도를 수집 때와 **같은 규칙으로 다시 계산해** 다르면 거부(뉴스는 키워드 기준보다 낮은 심각도 거부). 설정 규칙을 바꾸면 옛 스냅샷은 통과하지 못한다(다시 수집).
  ④ **뉴스 발행 시각**: Atom 의 `updated`(수정 시각)는 발행 시각으로 쓰지 않는다 — `published`/`pubDate`/`dc:date` 만 `published_at`. `updated` 만 있는 항목은 `missing_published` 로 격리.
  ⑤ **공통 `--dry-run`**: `--collect-signals` 는 `--dry-run` 과 `--signals-dry-run` 둘 다 저장·live 수집을 막는다(`--dry-run` + live 는 종료 코드 2).

- **v20 리뷰 보강 3 (아스트라 재검토 4건)** —
  ① **단위 설정 우회 금지**: `_sanitize_fx_rule` 이 알려진 지표의 `unit` 설정을 허용 목록(`UNIT_ALLOWED`/`ASSET_SPECS`) 밖이면 로딩 단계에서 거부(예: `USD/100JPY`)하고 저장 단위는 정본(`원`, `원/100엔`, `USD/oz`, `pt`)으로 고정.
  ② **델타 정직성**: 이전 스냅샷은 `_valid_previous` 로 구조·단위·범위·단계를 지금 규칙으로 온전히 검증한 것만 쓴다(같은 id·분류만) — 잘못된 이전 값(1 같은 값)·다른 단위면 델타 `null` + 경고.
  ③ **미래 시각 재검증**: `validate_signals`·`usable_signals` 가 `observed_at` 과 `published_at` **둘 다** 미래(5분 초과)인지 본다 — 발행 시각이 정상이어도 관측 시각이 미래면 제외.
  ④ **피드 구조 검증**: RSS/Atom(`rss`/`feed`/`rdf`) 이 아닌 XML(예: `<error>not a feed</error>`)은 파싱 실패로 분류해 `fetch_log` 실패·`_all_failed` 로 처리. 구조가 맞는 빈 피드는 정상(항목 0).

- **v20 리뷰 보강 4 (아스트라 경계 조건 2건)** —
  ① **델타 시각 경계**: 델타는 **엄격하게 이전 시각**(`observed_at` < 최신)의 관측만 쓴다 — 같은 시각의 중복 관측(880·882)은 변동률을 만들지 않는다(이전 스냅샷도 같은/뒤 시각이면 무시).
  ② **XML 필수 구조**: RSS 는 `channel` 이 있어야(`<rss><error>…</error></rss>` 거부), Atom 은 `id`/`title` 이 있어야(RDF 는 `channel`), 그 밖의 루트는 파싱 실패. 구조가 맞는 빈 피드만 정상(항목 0)으로 본다.

## v21 — 대화형 봇 명령 라우터 (`src/debate/bot_commands.py`)

- **명령 8종(결정론적 · 읽기 전용 · 유료 호출 0)** — `상태`(임대·hold·대기/보류·회로 차단기·예산·아카이브·무료 플랜·시그널 요약) · `근무`(7일 3교대 — 나이트 20:00 보정·최대 12시간·겹침 합집합·최근 7일) · `카드`(신선한 스냅샷일 때만 실적·마감, 48시간 초과면 오래됐다고만 답하고 숫자를 보여 주지 않음) · `시그널`(최신 검증 환율·반도체·정책 — 출처·시각·링크, 오래된 항목 제외) · `브리핑`(지금 스냅샷으로 조립한 통합 브리핑 미리보기) · `주간`(주간 브리핑 미리보기) · `무료전환`(D-day·90일 경계·아카이브 manifest·점검표) · `도움말`. 별칭·`<@봇>` 멘션·대괄호·존댓말 꼬리(`상태요`)를 받아 준다.
- **안전 규칙** — ① 읽기 전용(셸·파일 쓰기·LLM·HTTP 없음). ② `BOT_ALLOWED_USERS` · `BOT_ALLOWED_CHANNELS` 가 **설정돼 있으면 fail-closed**(목록 밖 차단, 설정했는데 빈 값이면 전부 차단). ③ 이벤트 ID 중복 제거(최근 512개 — `event_id` 없으면 `team:channel:ts`). ④ 사용자별 쿨다운(기본 3초)·속도 제한(기본 60초에 5회) — `BOT_COOLDOWN_SECONDS` · `BOT_RATE_MAX` · `BOT_RATE_WINDOW_SECONDS`, 잘못된 값은 ValueError. ⑤ 응답 2800자 절단 · HTML 이스케이프·멘션 무력화 · 내보내기 전 `pii_guard.scan_text` 검사에서 걸리면 응답 자체를 보내지 않고 안전 문구로 대체(값 비노출).
- **기본 OFF** — `.env` `BOT_COMMANDS_ENABLED=1` 이어야 Slack 이벤트(`--bot-dry-run`)에 답한다. 로컬 CLI `--ask` 는 명시 실행이라 기본값과 무관하게 동작하며, 허용 목록이 설정돼 있으면 CLI 도 똑같이 대조한다(`--ask-user` · `--ask-channel` 기본 `local-cli`).
- **CLI** — `--ask "<문장>" [--ask-user ID] [--ask-channel ID] [--ask-now ISO] [--ask-json]` · `--bot-dry-run event.json`(Slack Events API 페이로드 한 건 드라이런 — 게시 0) · 무시 대상: `bot_id`·`bot_message`·`message_changed`·`USLACKBOT`·지원하지 않는 이벤트·`missing_event_id`(차단).
- **`tests/test_jarvis_v21.py` (44건)** — 명령 정규화 19종 · 8개 명령 응답(상태/보류/임대 만료/회로 열림/근무 보정·12시간/카드 신선·오래됨·없음/시그널 신선·오래됨·없음·손상/브리핑·주간/무료전환/도움말·모름) · 손상 스냅샷 생존 · 읽기 전용(파일 무변경) · 허용 목록 fail-closed · 이벤트 필터·enabled 게이트 · 중복 이벤트 · 쿨다운·속도 제한 · 잘못된 env · 절단 · XSS/멘션/PII 차단 · dry-run 어댑터 · CLI(--ask/JSON/허용 목록/--bot-dry-run).

- **v21 리뷰 보강 (아스트라 재검토 5건)** —
  ① **P0 Slack 접근 권한**: Slack 이벤트(`handle_event`·`--bot-dry-run`)는 `BOT_ALLOWED_TEAMS`·`BOT_ALLOWED_USERS`·`BOT_ALLOWED_CHANNELS` 가 **모두** 설정·비어 있지 않을 때만 응답한다(하나라도 미설정·빈 값 → `allowlist_unset`, 팀 없음 → `missing_team`, 다른 팀 → `unauthorized_team`). 로컬 `--ask` 는 명시 실행이라 목록이 설정된 경우에만 대조.
  ② **이벤트 멱등·일반 대화**: 같은 `team:channel:ts` 키도 중복 제거(같은 메시지가 `app_mention`·`message` 두 갈래로 와도 1회). 명시적 명령이 아닌 일반 대화는 무응답(`not_a_command`).
  ③ **최신성·투명성**: 카드 최신성 검사(`_cards_freshness`)를 `카드`·`브리핑`·`주간` 이 공통으로 적용(오래됨·미래·as_of 없음 → 금액 빼고 경고). 조회 범위(coverage)가 없는 7일 합계는 `부분 합계(조회 범위 미확인)`. `ALLOW_PAID_API=1` 이면 상태·브리핑·주간 응답에 경고.
  ④ **개인정보 검사 순서**: 원문 검사 → HTML 이스케이프·멘션 무력화 → 이스케이프 후 기준 2800자 절단 → 최종 검사 (`_sanitize_and_clip`). `&` 3000자가 이스케이프로 14,000자가 되지 않는다.
  ⑤ **아카이브 거짓 '완전' 차단**: 최신 manifest 는 `archive.verify_archive()` 로 재검증 — `complete` 는 `is True` + 검증 통과일 때만 '완전', 변조(`"false"` 문자열 등)는 `미검증`/`불완전`.
  `tests/test_jarvis_v21.py` 54건(기존 44 + 보강 10).

- **v21 리뷰 보강 2 (아스트라 경계 조건 3건)** —
  ① **명령 판별·쿨다운**: 명시적 명령 판별을 `_gate()`(쿨다운·중복 기록) **전에** 수행 — 일반 대화는 쿨다운을 소모하지 않는다. `normalize_command` 는 꼬리말 허용 목록(`_TAIL_RE`)을 지켜 `카드 분실했어` 같은 문장은 명령이 아니고, 맨 앞 멘션 **하나만**(app_mention) 벗긴 뒤 다른 멘션이 남으면 명령이 아니다(`message` 이벤트는 멘션이 있으면 명령 아님). 중복(`event_id`·`team:channel:ts`)은 명령 판정 전에 거른다.
  ② **아카이브 루트 무결성**: `archive.verify_archive(ARCHIVE_DIR)` 로 루트(`index.json`·모든 run 대조)까지 검증 — `index.json` 이 손상되면 manifest 가 멀쩡해도 `미검증/불완전`(완전은 루트 검증 `ok`+`complete is True`+manifest `is True` 일 때만).
  ③ **캘린더 완전성**: coverage 없는 빈 스냅샷은 `스냅샷 내 근무 없음 — 전체 조회 범위 미확인` · `현재 근무 확인 불가 — 조회 범위 미확인` (단정적 '예정된 근무 없음'/'근무 중 아님' 금지).
  ④ **꼬리말 허용 목록 통일**: 붙은 꼬리말(`카드해지했어`·`카드확인했어` 등)도 `_TAIL_RE.fullmatch()` 로만 — 우회 없음(`카드해줘`는 허용).
  `tests/test_jarvis_v21.py` 54건.

tests/test_jarvis_v21.py` 51건(기존 44 + 보강 7).

## v22 — 지능형 투자·생활 브리핑 연계 + 통합 E2E 리플레이

- **`daily_digest`** — `build_digest(..., signals=None)`: 넘길 때만 `signals` 절이 붙는다(기존 호출·출력 불변). 신선·검증(`signals.usable_signals`) 항목만 출처·시각·링크와 함께, 오래됨·격리·미수집·검증 실패는 숨기지 않고 그대로 안내 + "형식·신선도 검증만 통과 — 출처 내용의 사실 검증은 아님".
- **`weekly_brief`** — `build_weekly(..., signals=None, free_plan=None)`: 일요일 21:00 투자 브리핑에 시그널 절(최대 8건 + 사실 확인 주의)과 Slack 무료 플랜 D-day·90일 경계 줄이 붙는다(둘 다 넘길 때만).
- **`proactive`** — `signal_feed_triggers(signal_feed, now)`: FX·자산 단계 돌파(레벨≥1 · 12시간 쿨다운 · 날짜 얹제 키)와 뉴스 alert(168시간 쿨다운 · 같은 기사 영구 1회). 심각도 alert → **P0**, watch → **P1**. 스냅샷 검증 실패·미수집·오래됨이면 트리거 0(fail-closed). `evaluate(..., signal_feed=)` 에 배선, `queue_triggers` 가 `priority` 를 작업에 저장.
- **`notify.priority`** — `notice="proactive"` 작업의 `priority`(P0/P1)를 따름(없으면 P1). 조용한 시간(23:00~07:00 기본 · 나이트 20:00~08:00 · 나이트 후 수면)에서 P0 는 통과·P1 은 보류.
- **`status_page`** — `collect_status(..., signals=AUTO, bot_checks=AUTO)`: 시그널 패널(신선·검증만, 격리/미래/오래됨 건수, 오류·미수집 안내) + 봇 명령 준비 상태(켜짐/기본 꺼짐 · 허용 목록 설정 여부 · 명령 목록). 모든 문자열 `_esc` 이스케이프(XSS-safe).
- **`pipeline`** — `STAGE_ORDER` 에 `signals` 단계 추가(선택 · 실패해도 다른 단계 계속). `src/raw-signals.json → snapshots/signals.json` 또는 `--pipeline-signals`(스냅샷·원본 피드·기존 임계치 리스트 자동 구분)으로 시그널을 받아 주간·통합 브리핑·능동 트리거·대시보드에 연결. `render_report` 산출물에 `signals_json` 추가.
- **Daemon 배선** — `DIGEST_SNAPSHOT_DIR/signals.json` 을 검증해 통합 브리핑·주간 브리핑·능동 평가(`signal_feed`)에 넘긴다. 검증 실패·없음이면 시그널 절 없음 · 시그널 트리거 0(fail-closed). `SLACK_FREE_PLAN_DATE` 로 무료 플랜 상태 줄 계산.
- **봇 (v21 보강)** — `브리핑`/`주간` 응답이 시그널·무료 플랜 절을 포함하고, `시그널` 응답 끝에 "형식·신선도 검증만 통과 — 사실 검증은 아님" 문구를 붙인다.
- **`replay_v22.py` (`--replay-v22`)** — 78개 단언: 신선/오래됨/형식오류/모순 피드 · 중복 시그널·중복 Slack 이벤트 · 허용목록(팀·사용자·채널) 밖 차단·일반 대화 무응답 · 429/타임아웃 회로 차단기(기존 스냅샷 보존) · 조용한 시간 P0 통과/P1 보류 · 쿨다운·멱등·발송 전 재검증 · `ALLOW_PAID_API=0`·실제 외부 HTTP 0 · 파이프라인 통합 · HTML·응답 XSS/PII 검사. 실행 중 `signals._default_http_get`/`_default_resolver` 를 차단 함수로 바꿔 실제 외부 호출 시도를 실측(0회)한다.
- **기본 OFF** — `SIGNALS_ENABLED=0` · `BOT_COMMANDS_ENABLED=0` 유지. GO-LIVE.md·START-HERE.md 에 선택 스위치·롤백 안내 추가. `tests/test_jarvis_v22.py` 30건.

- **v22 리뷰 보강 (아스트라 5건)** —
  ① **외부 시그널 P0 승인제**: `PROACTIVE_SIGNAL_P0`(기본 0) — 켜지 않으면 피드가 `severity="alert"` 라 적어도 시그널 트리거는 전부 P1(조용한 시간 보류). 켜면 alert 만 P0. 트리거 본문에 "자동 형식·신선도 검증만 통과(사실 미검증)" 문구. 외부 피드 텍스트에 개인정보(전화번호 등)가 있으면 수집 단계에서 `pii` 로 격리 + 표시 직전 `safe_signal_line`·트리거 생성 시 PII 검사(방어 이중화).
  ② **발송 직전 내용 재검증**: `proactive.trigger_digest(trigger)`(ID·본문·우선순위·만료 지문)를 작업에 저장(`proactive_digest`), `_proactive_job_state(pid, digest, body)` 가 ID 뿐 아니라 지문·본문을 대조. 같은 ID 라도 관측값이 바뀌면 옛 작업을 취소하고(쿨다운 기록 지움) 같은 틱에서 새 회차로 다시 큐에 넣는다. `ambiguous` 폴백 항목은 기존 규칙 유지.
  ③ **날짜별 얹제 키 실제 기록**: 전달(게시 또는 폴백 보관) 시 작업의 `dedupe_keys` 를 `state.alert_keys` 에 기록 — 같은 날 같은 FX 단계·같은 뉴스 기사 재발화 0. 리플레이는 실제 `Daemon.tick` 경로로 보류→내용 변경→낮 전달→같은 날 재틱→재시작→다음 날 폴백→복구까지 검증.
  ④ **파이프라인 스냅샷 재해석 금지**: `signals.is_snapshot_shaped`(schema·generated_at·quarantined·stats 중 하나 + signals 목록)면 스키마가 틀려도 스냅샷으로만 검증 — 원본 피드로 다시 읽어 통과시키지 않는다.
  ⑤ **설정·오류 일관성**: `build_digest`·`build_weekly` 가 `env`·`signals_error` 를 받아 같은 설정(커스텀 FX 규칙)으로 재검증하고, Daemon·pipeline·봇 모두 같은 env 를 넘긴다(pipeline `build_snapshots(env=env)` 포함). 손상된 시그널 스냅샷은 None 으로 뭉개지 않고 `_digest_signals_state` 가 사유를 돌려줘 브리핑에 "검증을 통과하지 못했어요" 절이 남는다(파일 없음=미수집과 구분).
  `replay_v22` 76개 단언 · `tests/test_jarvis_v22.py` 24건 · `tests/test_jarvis_v14.py` 2건은 v22 변경-내용 시맨틱(옛 작업 취소+새 회차)에 맞춰 조정.

- **v22 리뷰 보강 2 (아스트라 폴백·재검증 경계 5건)** —
  ① **폴백 우선순위 우회 차단**: 폴백 큐 항목에 `proactive_digest` 를 저장(`fallback._queue`·`jarvis.post`), `_proactive_meta`(지문·본문·우선순위·만료)와 함께 `_proactive_job_state(pid, digest, body, priority, expires)` 가 대조 — `PROACTIVE_SIGNAL_P0=0` 으로 우선순위가 P0→P1 로 바뀌면 기존 P0 폴백 항목은 전달하지 않는다. 시그널 트리거 만료는 `now+24h` 가 아니라 **원본 관측/발행 시각 기준**(FX 관측+24h · 뉴스 발행+72h)으로 고정 — 같은 데이터면 매 틱 지문이 같다.
  ② **취소 후 알림 유실 방지**: 확정 미전송(대기·폴백 queued) 작업이 내용 변경으로 취소될 때만 그 트리거의 `alert_keys` 얹제 키를 해제하고 쿨다운 기록을 지운 뒤 같은 틱에서 새 회차를 다시 큐에 넣는다(delivered·ambiguous 는 유지). `cancel_queued` 가 돌려주는 엔트리 id 를 키로 변환해 tick 이 능동 취소를 인식.
  ③ **개인정보 금지어**: `JARVIS_PII_DENYLIST` 를 시그널 수집(`load_config.denylist`)·표시(`safe_signal_line(env)`)·능동 트리거(`signal_feed_triggers` denylist) 모두에 전달.
  ④ **입력 유형 재해석 금지 강화**: `is_snapshot_shaped` 는 `schema`·`generated_at`·`quarantined`·`stats` 키가 하나라도 있으면 구조가 망가졌어도(예: `signals` 가 객체) 스냅샷으로만 판정.
  ⑤ **리플레이 정직성**: 리플레이 동안 `httpx.AsyncClient.send`·`httpx.Client.send` 도 차단·계측하고, 유료 호출은 `and True`/고정 0 대신 실제 `token_usage.jsonl`·`*.jsonl` 사용 로그, 데몬 예산 잔량(tokens 0·usd 0), 파이프라인 보고서(`paid_allowed=False`·`paid_api_calls=0`)로 확인. 폴백 보관 중 값 변경→취소·얹제 해제·새 회차→복구 전달 시나리오 추가.
  `replay_v22` 78개 단언 · `tests/test_jarvis_v22.py` 30건.

- **v22 리뷰 보강 3 (아스트라 회차 키·임계치 만료 2건)** —
  ① **같은 분 취소·재등록 회차 키 충돌 방지**: `queue_triggers` 가 새 작업 키가 이미 jobs·done·alert_keys 에 있으면 `#r<n>` 회차 접미사로 고유 키를 확정하고 `msg_key` 를 그 키로 고정한다(Slack 메시지 ID 와 폴백 큐 ID 불일치·`-2` 접미사 방지).
  ② **기존 임계치 트리거 만료 고정**: `threshold_triggers` 의 `expires` 를 `now+24h` → `as_of+24h` 로 — 같은 신호면 매 틱 지문이 같아 불필요한 취소·재등록이 없다.
  `tests/test_jarvis_v22.py` 30건 · `replay_v22` 78 단언.

## v23 — 실전 라이브 시그널 어댑터 레지스트리 & 브리핑 직전 자동 재수집

- **`signals_live.py` + `config/signals.yaml`** — 공개 https 피드만 읽는 **어댑터 레지스트리**. `allowed_domains`(전역 + 어댑터별)와 그 하위 도메인만 허용하고, 리다이렉트도 매 홉 같은 허용 목록으로 다시 검사(`PublicFetcher.url_guard` → `domain_not_allowed`). https·공인 IP·민감 쿼리 금지(`signals.validate_public_url`), 최대 10개 어댑터, 키 화이트리스트(모르는 키·중복 id·잘못된 limits 거부), 응답 크기 상한·타임아웃·429/5xx 백오프·회로 차단기(`state/breaker.json`) 재사용.
- **템플릿 4종** — `fx_json`(단일 환율 JSON · `rate_field`/`time_field`/`time_format=iso|unix`/중첩 경로) · `rss`(RSS 2.0/Atom 뉴스) · `bill_status`(공개 정책·법안 상태 JSON → "제목 — 상태" 뉴스, 상태 날짜가 발행 시각) · `json_feed`(기존 원본 피드 + `defaults`).
- **조건부 요청(ETag / Last-Modified)** — `PublicFetcher.fetch(etag=…, last_modified=…)` 가 `If-None-Match`/`If-Modified-Since` 를 보내고 304 면 캐시(`signals-cache.json`, 0600·512KB 상한·구조 검증)의 항목으로 스냅샷을 만든다. 캐시 없이 304 → `not_modified_no_cache` 실패. 캐시된 관측이 오래됐으면 스냅샷을 덮어쓰지 않는다.
- **오프라인 픽스처 모드** — `--refresh-before-brief --signals-fixture-dir DIR` 은 네트워크 없이 `<adapter id>.json|xml` 로 같은 경로를 검증한다.
- **다중 출처 스프레드** — 같은 지표를 여러 출처가 줄 때 레코드에 `spread`(`min`·`max`·`spread_pct`=최저 대비 %·`sources`·`min_source`·`max_source`·`threshold_pct`·`conflict`)를 기록. 기준 `SIGNALS_FX_SPREAD_WARN_PCT`(기본 0.3%) 초과면 `conflict=true` + 경고(수집 경고 · `validate_signals` · `daily_digest` 시그널 절 · 한 줄 요약). 같은 시각(5분 창) 0.5% 초과 모순은 기존대로 격리. `spread` 는 **선택** 필드라 v22 스냅샷도 그대로 유효.
- **브리핑 직전 재수집 훅** — `--refresh-before-brief` · 데몬 `AUTO_REFRESH_SIGNALS=1`(기본 OFF). `refresh_before_brief()` 는 **어떤 실패에도 예외를 던지지 않는다**: 갱신 성공 → 원자적 교체 / 타임아웃·429·회로 열림·레지스트리 오류 → 기존 `signals.json` 유지, 신선하면 그걸 쓰고 오래됐거나 없으면 "오래됨/미수집" 안내만 남긴다. 실네트워크는 `SIGNALS_ENABLED=1` 필요(픽스처 모드는 불필요).
- **CLI** — `--refresh-before-brief [--signals-registry PATH] [--signals-fixture-dir DIR] [--signals-out DIR] [--signals-now ISO]` (실패해도 종료 코드 0 · 솔직한 요약).
- **`tests/test_jarvis_v23.py` (42건)** — 스프레드 기록·기준 초과 경고·임계치 env·변조 거부·같은 시각 모순 유지 · 레지스트리 검증 20종 · 템플릿 4종 · 픽스처 모드 · ETag/304 캐시·오래된 304 · 리다이렉트 가드 · 429 백오프·타임아웃·회로 차단기 · refresh 훅(성공/실패/오래됨/미수집/CLI) · 데몬 기본 OFF·고장 레지스트리에도 틱 생존.

- **v23 리뷰 보강 (아스트라 5건)** —
  ① **실전 기본 fetcher 생성 경로 수정**: `SIGNALS_BREAKER_PATH` 처리에서 `Path(...).strip()` 이 `AttributeError` 를 내던 문제(문자열을 먼저 strip 한 뒤 `Path(...)`) 수정, fetcher 미주입 경로 테스트 추가.
  ② **드라이런·픽스처 분리**: `--refresh-before-brief --dry-run|--signals-dry-run` 은 실네트워크·저장 0(픽스처만 수집, `signals.json`·캐시 불변). 픽스처 모드는 `--signals-out` 이 없으면 운영 `state/snapshots/signals.json` 에 쓰지 않는다(임시 폴더에서만 검증).
  ③ **캐시 PII·재사용**: 캐시에는 개인정보 검사(`pii_guard.scan_text`)를 통과한 항목만 저장. 어댑터 **설정 지문**(`adapter_fingerprint` — 템플릿·URL·통화쌍·필드·단위·기본값)을 캐시에 저장하고 URL·지문이 모두 같을 때만 ETag/Last-Modified·304 캐시를 재사용. 지문 없는 옛 캐시는 무시.
  ④ **부분 갱신 보존**: 일부 출처만 실패하면 실패한 출처의 **기존 검증·신선 레코드**를 새 스냅샷에 유지하고 "부분 갱신 — 실패한 출처 N곳은 기존 신선 데이터 M건 유지" 안내.
  ⑤ **스프레드는 신선한 출처만**: 출처별 최신 관측 중 신선도 기준 이내 값만 min/max/spread_pct 비교에 쓰고, 오래된 출처는 `spread.stale_sources` 로 따로 표시(경고·한 줄 요약에 "오래된 출처 N곳 제외"). 신선한 출처가 1곳이면 차이 0으로 기록·검증.
  `tests/test_jarvis_v23.py` 49건.
- **v23 리뷰 2 보강 (아스트라 3건)** —
  ① **같은 값 허용**: 신선한 출처 2곳 이상이 같은 값(차이 0%)이어도 검증기가 거부하지 않는다(차이 0·value=그 값이 아니면 거부).
  ② **부분 갱신 정교화**: ① fx_json 은 200 이어도 환율 필드가 없으면 실패(`rate_missing`), 항목 0개(`no_items`)·정규화 통과 레코드 0개(`no_accepted:…`)도 어댑터 실패로 판정. ② 실패한 어댑터는 **직전 성공 항목**(캐시 → 없으면 어댑터 설정과 같은 종류·통화쌍의 이전 레코드)을 원본 항목으로 되돌려 다시 `collect_payloads` — 같은 통화쌍의 다른 출처 값과 스프레드가 그대로 재계산된다. ③ 스냅샷에 선택 필드 `partial`(`sources`·`fallback_items`, 검증기 화이트리스트)을 남기고 `validate_signals` 경고·`daily_digest.signal_lines`·`weekly_brief` 가 "⚠ 부분 갱신 — 실패한 출처 N곳은 직전 신선 데이터 M건으로 유지" 를 표시.
  ③ **개인정보 보호**: ① 304 재사용 때도 지금 `JARVIS_PII_DENYLIST` 로 캐시 항목을 다시 걸러 저장하고, 모두 걸리면 캐시에서 지운다. ② `spread_warning()` 은 오래된 출처 이름을 PII 검사한 것만 보여 주고 걸리면 `(이름 숨김)` 으로 대체(모든 호출부가 denylist 전달).
  `tests/test_jarvis_v23.py` 54건.
- **v23 리뷰 3 보강 (아스트라 2건)** —
  ① **오래된 캐시는 복구로 세지 않는다**: 장애 복구는 어댑터 캐시에서 `collect_payloads` 신선도·검증을 통과한 항목만 건수에 넣는다. 304 응답도 지금 신선도 검증을 못 넘으면 어댑터 실패(`not_modified_stale`)로 처리하고 그 캐시는 버린다. 복구 불가능한 실패 출처는 스냅샷 `partial.dropped_sources` 와 "실패한 출처 N곳은 … 이번 브리핑에서 빠졌습니다" 로 명시.
  ② **설정 변경 뒤 이전 출처 복구 금지**: 어댑터 지문(`adapter_fingerprint`)이 URL·허용 도메인까지 포함하도록 넓히고, 직전 스냅샷 레코드를 무조건 되살리던 `_previous_items` 경로를 없앴다(같은 지문의 캐시가 있을 때만 복구). URL·도메인을 바꾼 뒤 수집이 실패하면 이전 도메인 데이터를 다시 저장하지 않고 `dropped_sources` 로 남긴다.
  `tests/test_jarvis_v23.py` 56건.
- **v23 리뷰 4 보강 (아스트라 2건)** —
  ① **설정 변경 뒤 옛 스냅샷 사용 금지**: 스냅샷에 선택 필드 `adapters`(어댑터 id → 설정 지문, 검증기 화이트리스트)를 남기고, `config_mismatch(snapshot, registry)` 로 현재 레지스트리와 비교한다. 어댑터 URL·허용 도메인·파싱 설정이 하나라도 바뀌면 기존 `signals.json` 은 **파일만 보존**하고 `refresh_before_brief`(existing_used=False · usable 0 · "어댑터 설정이 바뀌어 … 쓰지 않습니다") · `briefing_signals` · 데몬 `_digest_signals_state`(브리핑·능동 알림 `signal_feed`)가 쓰지 않는다.
  ② **복구 건수 = 최종 통합 결과 기준**: `_attribute_recovery` 가 최종 스냅샷에서 살아남은 레코드(레코드 `source` 또는 `spread.min/max_source`)만 복구로 세고, 개별 검증을 통과했어도 최종 모순 격리로 사라지면 `fallback_items=0` · `dropped_sources` 로 정직하게 기록한다.
  `tests/test_jarvis_v23.py` 59건.
- **v23 리뷰 5 보강 (아스트라 2건)** —
  ① **레지스트리 확인 불가도 차단**: `config_mismatch(…, registry_ok=False)` — 어댑터 지문(`adapters`)이 있는 스냅샷은 레지스트리가 없거나 비었거나 손상돼 확인 자체가 안 되면 `refresh_before_brief`(existing_used=False · usable 0) · `briefing_signals` · 데몬 `_digest_signals_state` 모두 사용 금지(파일은 보존). 지문 없는 v20 `collect_live` 스냅샷은 영향 없음.
  ② **복구 판정은 어댑터 ID·최종 통합 참여로**: 출처 이름·min/max_source 추정을 없애고, 어댑터 i 의 직전 항목을 빼고 최종 통합을 다시 했을 때 **최종 레코드 지문 집합에서 새로 남는 레코드**가 있을 때만 그 어댑터를 복구로 센다. `fallback_items` = 최종 통합 레코드 중 fallback 없이는 없던 레코드 수. 중간값 출처도 복구로 세고, 출처 이름이 같은 다른 어댑터를 복구 성공으로 오인하지 않으며, 최종 모순 격리로 사라지면 0·dropped.
  `tests/test_jarvis_v23.py` 61건.





## v24 — 다채널 `--archive-all` 자동화 & 무료 전환 점검 요약 연동

- **배경** — `--archive` 는 `SLACK_CHANNEL` 한 곳만 갱신해서, 대상 채널 5곳(`SLACK_TARGET_CHANNELS`) 중 나머지 4곳은 `--free-plan-prep` 의 24시간 신선도 문턱에서 걸렸다.
- **`archive.py` — `export_all()`** — `SLACK_TARGET_CHANNELS` 전 채널을 차례로 아카이브(읽기 전용 · conversations.history/replies 만 호출, 메시지 변경 0 · PII-safe 로그: 채널 ID·건수·오류 종류만).
  - **이어서 하기(resume)**: 채널마다 24시간 안 최신 검증 백업(무결성·complete·조회 범위)이 이미 있으면 건너뛴다(API 호출 0). `force=True`(`--archive-all-force`)면 건너뛰지 않고 다시 받는다.
  - **증분/전체 chaining**(`next_archive_plan`): 그 채널의 검증·완전·누락 없는 백업 중 전체 조회까지 이어지는 조사 범위 사슬이 있을 때만 마지막 수집 지점(`collected_range.newest_ts`) 이후만 증분, 아니면 전체 재수집.
  - **부분 실패 처리**: 한 채널이 실패·미완료여도 다음 채널로 계속 가고, 실패 뒤 다음 채널 전에는 지수 백오프(`backoff_s` → 2배, `max_backoff_s` 상한). `auth.test` 의 실제 워크스페이스 ID 검증을 시작 전에 통과해야 한다(CLI). 끝에 루트 `verify_archive` 로 index·모든 run 무결성 확인.
  - **보고**: 완료/건너뜀/실패/미완료 채널을 정확히 나열(`render_archive_all`), 실패·미완료 또는 루트 검증 실패면 종료 코드 2.
- **`--archive-all` CLI** — `ARCHIVE_ALL_ENABLED=1` 때만 실운영(기본 OFF). `--dry-run` 은 모의 Slack 2채널로 완료 → 루트 검증 → 재실행 건너뜀(resume)까지 검증(네트워크 0). `--archive-all-force` 는 신선 백업도 다시 받음. 끝나면 무료 플랜 점검표를 갱신.
- **`free_plan_summary()`** — 무료 플랜 요약 한 벌: **D-day + 아카이브 검증 X/Y 채널**(`backup_status` 와 같은 기준 — 최신 24h·무결성·complete·조회 범위) + 연동 앱 수(미지정이면 `SLACK_APP_COUNT` 를 세서 적으라는 안내). weekly_brief `Slack 무료 플랜` 절 · 봇 `무료전환` 응답 · Daemon `_free_plan_status` 가 같은 요약(`lines`)을 쓴다.
- **CLI/봇** — `bot_commands.load_context` 가 `_archive_base` 기준으로 `free_plan_summary` 를 만들고 `무료전환` 이 D-day·아카이브 검증 X/Y·앱 수 안내·manifest·점검표를 함께 보여준다.
- **`tests/test_jarvis_v24.py` (10건)** — 채널 목록 검증 · 다채널 완료·resume·증분(force) · 부분 실패(레이트리밋 → 미완료 + 백오프 + 이어서) · 하드 실패 백오프 상한 · 루트 변조 탐지 · 팀 불일치 전체 재수집 · free_plan_summary X/Y·앱 안내·오래됨 · weekly·봇·Daemon 연동 · `--archive-all --dry-run` 및 기본 OFF 게이트.

### v24 리뷰 1 보강 (아스트라 4건)
- **P0 스레드 답글 유실 방지** — `next_archive_plan(allow_incremental=False)` 기본은 **전체 재수집**. 증분(`oldest=newest_ts`)은 이전 백업 메시지에 새로 달린 스레드 답글을 놓쳐도 complete=True 가 되므로 `export_all(incremental=True)` 를 명시할 때만(그리고 전체까지 이어지는 조회 범위 사슬 검증을 통과할 때만) 고른다.
- **비동기 백오프** — `sleep` 결과가 awaitable 이면 `await`(기본 `asyncio.sleep` 포함). 비동기 sleep 호출 횟수·기본 대기의 실제 경과 시간을 테스트로 확인.
- **무료 전환 요약이 `--free-plan-prep` 과 같은 기준** — `free_plan_summary` 는 대상 채널(`SLACK_TARGET_CHANNELS`)·워크스페이스(`SLACK_TEAM_ID`)·채널 수(`SLACK_CHANNEL_COUNT`)가 지정돼 있고, 루트 무결성(`verify_archive`)과 채널별 최신 24h `backup_status`·채널 수 대조까지 통과해야 `archive.ok`/`gate_ok`=True. 미지정·불일치·루트 실패는 `archive.problems` 와 "확인 필요: …" / "무료 전환 준비 미완료 — 남은 항목: …" 줄로 표시.
- **제한 조회(OLDEST) 거짓 성공 차단** — 채널 백업이 끝나면 `backup_status` 게이트(전체 조회 또는 전체까지 연속 사슬)까지 통과해야 `ok`. 이전 전체 백업 없는 제한 조회는 `incomplete`(종료 코드 2)로 기록.
- `tests/test_jarvis_v24.py` 13건.
- **리뷰 2 보강(제한·증분 백업 분리)** — `--archive-all` 은 `OLDEST` 환경변수를 적용하지 않는다(전체 재수집 기본). `export_all(incremental=True)`/`oldest=` 제한 조회는 수집 자체는 허용하되(`entry.limited=True`) `backup_status(require_full=True)` 기본이 "제한·증분 백업(전체 스레드 재검증 아님)" 사유로 걸러 **resume 건너뜀·무료 전환 준비(prep·free_plan_summary)** 에서 제외한다. 그 뒤 `--archive-all` 을 다시 돌리면 전체 재수집으로 채우며, 그 다음부터 건너뛴다. `tests/test_jarvis_v24.py` 15건.



## v25 — PC 3분 온보딩(.env 점검·템플릿) & 카드·예산 간편 갱신

- **배경** — 실전 테스트에서 남은 마찰 두 가지: ① `.env` 를 손으로 쓰는 마지막 5분 ② 카드(`12/21`)·예산(`12/28`) 스냅샷이 오래돼 빠지는데 원본 JSON 수정이 번거로움.
- **`--init-env-check [--env-file PATH]`** (`onboarding.check_env`) — `.env` 의 모든 키를 스펙 표대로 점검: `SLACK_BOT_TOKEN`(`xoxb-` 접두·길이), `SLACK_CHANNEL`/`SLACK_TEAM_ID` 형식, `SHEET_ID`, 무료 API 키 접두(`AIza`·`sk-or-`·`gsk_`), `ALLOW_PAID_API=0`, `DAILY_TOKENS`·`DAILY_USD`·`RATES`·`INTERVAL`, `SLACK_TARGET_CHANNELS` 목록, `SLACK_FREE_PLAN_DATE`, 앱·채널 수(미지정이면 `SLACK_APP_COUNT` 를 세어 적으라는 안내), 모든 `*_ENABLED` 스위치 0/1, `.env` BOM·권한(0600)·git 추적 여부. 자리표시자(`your_…`) 거부. **비밀값은 결과·출력에 절대 넣지 않는다**(설정 여부·형식만). 실패 항목마다 평문 한국어 "지금 할 일"을 번호로 제시, 실패가 있으면 종료 코드 1.
- **`--write-env-template [--env-file PATH]`** — BOM 없는 UTF-8 · 0600 · 비밀값 빈칸인 최소 `.env` 템플릿 생성. 이미 있으면 **절대 덮어쓰지 않는다**(`--force` 도 거부).
- **`deploy/first-run.ps1`** — PowerShell 첫 실행 마법사: `.env` 없으면 템플릿 생성 → 메모장으로 열기 → `--init-env-check` → 통과/할 일 안내(외부 호출 0).
- **`--update-card --card-alias NAME --spent N [--target N] [--rate 0~1] [--cap N] [--cashback-so-far N] [--deadline YYYY-MM-DD] [--quick-out DIR] [--quick-raw-dir DIR] [--quick-now ISO]`** (`onboarding.update_card`) — 별칭으로 카드 실적을 갱신(없으면 추가). 별칭은 `pii_guard`·별칭 규칙으로 검사해 **카드번호(Luhn 통과 숫자 13~19자리)·전화번호·이메일·4자리 이상 숫자가 섞인 값은 거부**(쓰지 않음). 기존 `cards.json` 은 먼저 엄격 검증을 통과해야 고치고, 원자적 0600 쓰기(`as_of=now` 정확 기록) 뒤 곧바로 `validate_snapshots` 로 확인(실패 시 종료 코드 3). `--quick-raw-dir` 를 주면 그 폴더의 `raw-cards.json` 도 함께 갱신(정제 규칙 통과 후). 예: `python -m debate.jarvis --update-card --card-alias "신한 B.Big" --spent 247990 --target 270000`.
- **`--update-budget [--tokens N] [--usd D] [--limit-tokens N] [--limit-usd D] [--paused 0|1] [--day YYYY-MM-DD] [--budget-from-state PATH] [--quick-out DIR] ...`** (`onboarding.update_budget`) — 예산 스냅샷을 오늘(KST) 기준으로 갱신. `state/budget.json` 이 있으면 데몬의 현재 사용량·한도·중지 상태를 읽어 채우고, 명시 인자가 우선. 검증 → 0600 원자 쓰기 → `validate_snapshots`.
- **CLI 출력** — 비밀값·원문 없이 결과만(사용액·목표·남은 실적·as_of·검증 통과 여부).
- **`tests/test_jarvis_v25.py` (16건)** — `.env` 점검(빈 환경·정상·형식 오류·자리표시자·주의 항목·BOM/권한)·비밀값 미노출 · 템플릿 0600·덮어쓰기 거부 · `first-run.ps1` BOM/CRLF · 카드 갱신(기존·신규·보존·브리핑 반영·raw 동반) · 카드번호/PII 별칭 거부 · 손상 스냅샷 불변 · 예산 갱신·state 연동·거부 · CLI 종료 코드·`--validate-snapshots` 연계.

### v25 리뷰 1 보강 (아스트라 5건)
- **P0 카드 최신성 왜곡** — 카드·고정비 항목별 `observed_at` 추가(화이트리스트 키). `update_card` 는 갱신한 카드만 `observed_at=now`, 나머지 카드·고정비는 관측 시각이 없으면 옛 `as_of` 로 고정한다. `daily_digest.card_summary` 가 항목별 관측 시각(없으면 as_of)으로 48시간 초과를 `observed_stale` 경고·줄 표시로 내고, 데몬 `_proactive_cards` 는 관측 오래된 카드·고정비를 빼고 최신 항목만 능동 알림에 쓴다.
- **P0 예산 거짓 정상 판정** — `update_budget` 은 tokens·usd·limit_tokens·limit_usd·paused 를 모두 명시값(인자 또는 **같은 날짜**의 state/budget.json)으로 받는다. state 날짜가 다르면 사용량을 옮기지 않고(`state_note`), 빠진 값이 있으면 오류로 멈춘다(0·중지 해제로 지어내지 않음). paused 는 bool 만.
- **P0 민감정보 보호** — `parse_target_channels` 오류 메시지에서 입력 값 echo 제거. `validate_card_alias(env=…)` 가 `JARVIS_PII_DENYLIST` 를 적용하고 CLI 가 env 를 넘긴다.
- **P1 부분 저장 방지·드라이런** — 모든 대상(raw 포함) 검증을 쓰기 전에 마치고, 쓰기 실패 시 이미 저장된 파일을 밝힌 오류. `update_card/update_budget(dry_run=True)`·CLI `--dry-run` 은 아무 파일도 쓰지 않는다.
- **P1 온보딩 정확성** — `RATES` 숫자 검증(비숫자 거부), `JARVIS_ROLE=pc|cloud` 필수 점검(템플릿에 `JARVIS_ROLE=pc`), `deploy/first-run.ps1` 는 `--replay-v22`·`START-HERE.md` 만 안내하고 자동 시작 등록(register.ps1)은 운영자 승인 뒤로 분리.
- v24 리뷰 정책에 맞춰 v19 테스트의 제한·증분 사슬 기대값 갱신(사슬 유효는 `backup_status(require_full=False)` 로 확인, 무료 전환 준비는 exit 2 + "제한·증분 백업" 사유). `tests/test_jarvis_v25.py` 22건.

### v25 리뷰 2 보강 (아스트라 4건)
- **P0 sanitize_cards observed_at 보존** — `sanitize_cards` 가 카드·고정비의 `observed_at` 을 검증 후 그대로 남긴다(raw → 스냅샷 재빌드에도 관측 시각 유지).
- **P0 공통 최신성 검증기** — `daily_digest.item_freshness(observed_at, as_of, now)` 하나로 판정: 관측 시각(항목 → 없으면 스냅샷 as_of)이 없거나·형식 오류·미래(5분 초과)·48시간 초과면 신선하지 않음. `card_summary` 는 오래된 항목을 `observed_stale`·`stale_reason` 으로 표시하고 **합계에서 제외**(`totals.stale_excluded`). `fresh_cards_snapshot` 을 데몬 `_proactive_cards` 와 `proactive.evaluate` 직접 호출 모두에 적용해 오래된 카드·고정비 트리거를 막는다. as_of 가 없으면 더 이상 now 로 채워 신선 취급하지 않는다.
- **P1 쓰기 전 다른 스냅샷 검증** — `update_card`·`update_budget` 은 고치지 않는 다른 스냅샷(budget·calendar·signals)이 깨져 있으면 쓰기 전에 멈춘다(아무 파일도 변경하지 않음).
- **P1 RATES 유한수** — `Infinity`·`NaN` 거부(`math.isfinite`), 빈 객체 `{}` 는 정상 허용.
- v10 합계 테스트에 `stale_excluded: 0` 반영·납부일 경계 픽스처를 신선한 as_of 로 정리. `tests/test_jarvis_v25.py` 26건.

### v25 리뷰 3 보강 (아스트라 2건)
- **P0 관측 시각 없는 기존 항목** — `update_card` 는 갱신하지 않는 카드·고정비에서 `observed_at` 도 옛 `as_of` 도 없어 관측 시각을 확인할 수 없으면 갱신을 거부한다(다른 항목을 '지금' 관측으로 둔갑시키지 않음). 갱신 대상 카드 자신만 있는 스냅샷은 그대로 갱신 가능(그 카드는 `observed_at=now`).
- **P1 최신성 표시** — `_card_lines`: 전부 관측 오래됨이면 "합계 — 확인 불가 (관측 오래된 카드 N개 제외)" 로, 일부만 신선하면 "부분 합계(신선한 항목만) … 관측 오래된 카드 N개 제외(확인 불가)" 로 표시. 오래된 미납 항목은 "관측 오래됨(확인 필요)". `status_page` 대시보드도 오래된 카드에 "⚠ 관측 오래됨(확인 불가)" 표시·경고 색, 고정비 목록·스냅샷 각주에 관측 오래된 카드 수 안내.
- `tests/test_jarvis_v25.py` 28건.

### v25 리뷰 4 보강 (아스트라 2건 · 경계)
- **P0 관측 시각 검증 우회** — ⓐ 갱신 대상 제외는 **카드 한 장에만** 적용(같은 별칭의 고정비는 제외하지 않고 옛 시각으로 고정). ⓑ 기존 cards.json(·raw-cards.json)에 같은 이름의 카드가 여러 개면 모호하므로 갱신 거부. ⓒ raw-cards.json 은 **자기 스냅샷의 as_of** 만 관측 시각으로 인정(cards.json 의 as_of 를 빌리지 않음) — 없고 다른 항목이 있으면 거부.
- **P1 고정비만 오래된 합계** — `totals.stale_fixed_excluded` 추가. 합계 줄은 카드·고정비 제외 건수를 함께 세어 "부분 합계(신선한 항목만) … 관측 오래된 항목 제외(카드 N개 · 고정비 M개, 확인 불가)", 전부 오래됐으면 "합계 — 확인 불가 …". 대시보드 각주도 "관측 오래된 항목(카드 N · 고정비 M)은 '확인 불가'로 표시".
- `tests/test_jarvis_v25.py` 31건.

## v26 — 귀가 즉시 퀵스타트(`TONIGHT-START.md`) & 통합 스트레스 리플레이(`--replay-v26`)

- **`TONIGHT-START.md`** — 집에 오자마자 3분 안에 켜는 1페이지 한국어 체크리스트: ① pull·설치·`--init-env-check` 3명령(없으면 `deploy/first-run.ps1` 마법사) ② `.env` 10개 키 표(`SLACK_TEAM_ID`·`SLACK_CHANNEL_COUNT` 포함) ③ 카드 실적 10초 갱신(`--update-card --card-alias "신한 B.Big" --spent 247990 --target 270000`)·`--update-budget` ④ `--archive-all` 다채널 아카이브(Slack 읽기만) ⑤ 1단계 스위치 `DIGEST_BRIEFING=1`(+`WATCH_CALENDAR=1`)와 미리보기 ⑥ `--rollback-switches` 롤백 절차·데몬 중지. 머리에 무엇이 밖으로 나가는지 명시: 로컬·드라이런은 외부 게시 0·유료 0, `git pull`·`pip install` 은 내려받기만, 실제 `--archive-all` 은 Slack 읽기만, **데몬을 켜면 `DIGEST_BRIEFING=0` 이어도 기존 출근 브리핑 Slack 게시·원장(시트) 동기화가 일어나므로** 데몬 시작과 ⑤ 는 운영자 승인 뒤에만 켜고 ①~④ 는 데몬을 켜지 않음을 명시.
- **`src/debate/replay_v26.py` (`--replay-v26 [--out DIR]`)** — 오프라인 통합 스트레스 리플레이 38단언(POSIX 기준 · Windows 는 파일 권한 3단언이 `skipped` 로 표시되어 35통과 + 3확인 필요): ① 다중 출처 FX 스프레드 경고(0.497% conflict · 같은 값 0% 통과 · 100일 전 출처 제외) ② 브리핑 직전 재수집 성공 vs 타임아웃·429·회로 열림 폴백(signals.json 바이트 동일·기존 신선 스냅샷 사용) · 드라이런 실네트워크 0 ③ `--archive-all` 부분 실패(미완료 1 · 백오프 2.0 · exit 2) → resume(완료 2곳 건너뜀·B만 수집·exit 0) + 무료 플랜 게이트(2/3 확인 필요 → 3/3 통과 · D-7 · 앱 수 안내 · 주간 브리핑 반영) ④ `--update-card` 카드번호(Luhn) 거부 → 별칭 수용 → `daily_digest`·`weekly_brief` 반영, `--update-budget` ⑤ `--init-env-check` 비밀값 미노출·템플릿 덮어쓰기 거부 ⑥ 기본 OFF 스위치·`ALLOW_PAID_API=0`·실제 외부 HTTP·DNS·httpx 호출 0(차단·계측)·유료 흔적 0.
- **`deploy/first-run.ps1`** — 마지막 안내를 `--replay-v26`·`TONIGHT-START.md` 로 연결.
- **`tests/test_jarvis_v26.py` (5건)** — 리플레이 통과·외부/유료 0 · CLI 종료 코드 0 · TONIGHT-START 체크리스트 구성·분량 · first-run.ps1 인코딩·연결 · 기본 OFF 스위치.

### v26 리뷰 1 보강 (아스트라 5건)
- **P0 롤백 안전성** — `TONIGHT-START.md` ⑥을 v19 방식(`Stop-ScheduledTask → --rollback-switches → 환경변수 확인 → 직접 Start-ScheduledTask`, 자동 재시작 없음)으로 교체. `Get-Content`/`Set-Content` 문자 치환 제거.
- **P0 실운영 vs 모의 구분** — 문서 머리에 무엇이 밖으로 나가는지 명시: 로컬/드라이런은 외부 게시 0·유료 0, `git pull`·`pip install` 은 내려받기만, 실제 `--archive-all` 은 Slack 읽기만, **데몬을 켜면 `DIGEST_BRIEFING=0` 이어도 기존 출근 브리핑 Slack 게시·원장(시트) 동기화가 일어나므로** 데몬 시작과 `DIGEST_BRIEFING=1` 은 **운영자 승인 뒤**에만 켠다고 표시. 카드·예산 예시는 `--dry-run` 먼저.
- **P1 무료 전환 준비 판정** — `.env` 표에 `SLACK_TEAM_ID`·`SLACK_CHANNEL_COUNT` 추가(10키). `--replay-v26` 이 `gate_ok` 를 검증: 앱 수 미지정이면 `gate_ok False` + "무료 전환 준비 미완료" 안내, `SLACK_APP_COUNT=3` 이면 `gate_ok True`·"연동 앱 3/10 — 한도 내" 확인.
- **P1 리플레이 출력 경로 보호** — `run_replay_v26` 이 `archive.ensure_safe_out` 로 출력 경로 검증(공개 저장소 안이면 무시된 경로만), 리포트 JSON·MD 는 `archive._atomic_text` 로 0600 원자적 저장.
- **P1 리플레이 증거 정확성** — 카드·예산·.env 템플릿 파일의 0600 권한을 `stat.S_IMODE` 로 실측, Slack 호출은 읽기/쓰기 횟수를 실제 계측(읽기 N회 · 게시 0회), 유료 호출은 `token_usage.jsonl` 개수·사용 흔적으로 실측. 시트 쓰기·클라우드 배포는 경로 미실행(`not_exercised`)으로 구분해 리포트에 적음. `--replay-v26` **35단언**(리뷰 2 에서 38단언·Windows 3확인 필요로 확장).

### v26 리뷰 2 보강 (아스트라 2건)
- **P0 Windows 권한 검사 호환성** — `replay_v26.py` 의 0600 단언 3건(cards.json·budget.json·.env)을 `_report_permission` 으로 분리했다. POSIX 는 `stat.S_IMODE(...) == 0o600` 실측으로 PASS/FAIL, Windows(`os.name == "nt"`)는 `chmod()` 가 NTFS ACL 을 POSIX 권한 방식으로 설정하지 못하므로 자동 검사하지 않고 **`skipped`(⚠ 확인 필요 — NTFS ACL 별도 확인 필요)** 로 기록한다(거짓 PASS 금지). 리포트 `result` 에 `skipped`·`failed`, `permissions.posix_0600_checked` 를 추가하고 Markdown 은 `✓ 통과(확인 필요 N건)`·`[⚠ 확인 필요]` 로 표시. `tests/test_jarvis_v26.py` 에 Windows 분기(monkeypatch `_is_windows`) 테스트를 추가해 35통과 + 3확인 필요·거짓 PASS 없음을 잠근다.
- **P1 문서 안전성 일치** — JARVIS.md 에 남아 있던 수정 전 설명(`.env` 8개 키·모든 단계 오프라인·실제 게시는 ⑤ 뿐)을 10키·온라인/오프라인 구분으로 고치고, `TONIGHT-START.md` 머리·⑤ 와 함께 **`DIGEST_BRIEFING=0` 이어도 데몬이 돌면 기존 출근 브리핑 Slack 게시·원장(시트) 동기화가 일어난다**는 점을 명시했다(①~④ 는 데몬을 켜지 않음).
