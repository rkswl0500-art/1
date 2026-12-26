# Jarvis v4 클라우드 운영

집 PC를 꺼도 계속 감지하려면 상시 VM 한 대에서 Docker를 실행한다. 30분 간격으로 충분하면 Actions를 선택한다. 같은 채널에 두 배포를 동시에 켜면 중복 게시될 수 있다.

> Oracle Cloud Always Free 로 24시간 운영할 때의 VM 생성·리전·이전(state/·.env)·tzdata·`JARVIS_ROLE=cloud` 전환·무료 한도 체크리스트는 [deploy/ORACLE-ALWAYS-FREE.md](deploy/ORACLE-ALWAYS-FREE.md) 에 따로 정리했다.

## 모드와 개인정보

- 기본값 `EXECUTION_MODE=local`은 v3 설정을 유지한다. 기본 팀은 Ollama이며 MODELS에 직접 지정한 외부 모델도 사용한다.
- `hybrid`는 매 주기 Ollama의 모델 목록을 2초 제한으로 확인한다. 응답 실패 또는 빈 목록이면 클라우드로 전환하고 다음 점검에서 정상화되면 로컬로 복귀한다. 모델별 생성 성공까지 확인하지는 않는다.
- `cloud` 또는 최우선 옵션 `--cloud`는 Ollama를 조회하지 않는다. 키가 있는 MODELS의 외부 프리셋을 사용하며 해당 항목이 없으면 GEMINI_API_KEY, OPENROUTER_API_KEY, GROQ_API_KEY 중 설정된 제공자마다 첫 무료 프리셋을 사용한다. 모델 하나면 역할 둘로 토론한다. 사용할 키만 등록한다.
- 외부 경로에서는 안건과 토론 내용이 제공자에게 전달된다. Gmail은 광고를 먼저 제외하고 예약·결제·API 경고·중요 라벨 등을 규칙으로 선별한다. 모호한 메일은 첫 제공자에 제목과 라벨만 보내며 키가 없으면 제외 처리한다. 선별된 제목은 Slack과 원장에도 노출될 수 있다. 키가 없으면 토론은 대기하고 상태와 브리핑은 유지한다. API 호출 실패 시 일일 예산 범위에서 이후 주기에 다시 시도한다.
- [상태]는 선택된 경로와 폴백 사유를 보여준다. 키 유효성이나 잔여 무료 할당량을 검증하지 않는다. 무료 계정과 결제 차단 설정을 확인한다. RATES 미지정 시 자동 팀의 예상 USD는 0이다. 실제 요금은 제공자가 결정한다.

## 무료 VM에서 Docker 실행

무료 한도 내 Linux VM에 Docker를 설치하고 부팅 시 자동 시작을 켠다. 공인 인바운드 포트는 필요 없다. 유휴 회수, 디스크·트래픽 과금, 재시작 여부를 공급자 콘솔에서 확인한다.

1. [JARVIS.md](JARVIS.md)의 Slack 권한과 원장 준비 절차를 따른다. VM CPU에 맞는 **기존 러너 호환 gog**를 /opt/jarvis/gog 에 설치한다. 일반 배포판은 옵션과 JSON 구조가 다를 수 있다. 복제 시트로 읽기와 batch-update를 확인한다. 전용 Google 계정의 파일 키링을 인증하고 설정 디렉터리를 /opt/jarvis/google 에 둔다.
2. 프로젝트 루트에서 다음을 실행한다. UID 10001이 키링과 상태 폴더를 읽고 쓸 수 있어야 한다.

```sh
docker build -t jarvis:v4 .
docker run --rm jarvis:v4 --dry-run --cloud
sudo install -d -o 10001 -g 10001 -m 700 /opt/jarvis/state /opt/jarvis/logs
sudo chown -R 10001:10001 /opt/jarvis/google
sudo chmod 755 /opt/jarvis/gog
```

3. /opt/jarvis/runtime.env 파일을 권한 600으로 만들고 아래 값을 채운다. Docker env 파일은 따옴표 없이 작성한다. Gmail과 일정은 읽기 권한을 확인한 후 각각 1로 바꾼다.

```dotenv
SLACK_BOT_TOKEN=
SLACK_CHANNEL=
SHEET_ID=
GOG_ACCOUNT=
GOG_KEYRING_BACKEND=file
GOG_KEYRING_PASSWORD=
GROQ_API_KEY=
WATCH_GMAIL=0
WATCH_CALENDAR=0
INTERVAL=300
DAILY_TOKENS=100000
```

4. 아래 실행은 실제 Slack 게시와 시트 쓰기를 활성화한다. 기본 명령은 --cloud이며 재시작해도 상태와 예산을 유지한다.

```sh
docker run -d --name jarvis --restart unless-stopped \
  --env-file /opt/jarvis/runtime.env \
  -v /opt/jarvis/state:/app/state -v /opt/jarvis/logs:/app/logs \
  -v /opt/jarvis/google:/home/jarvis/.config/gogcli \
  -v /opt/jarvis/gog:/usr/local/bin/gog:ro jarvis:v4
docker logs --tail 50 jarvis
```

Slack에서 [상태]를 보낸다. 업데이트 전 컨테이너를 정지하고 state와 logs를 비공개 백업한다. 장애 시 JARVIS.md의 sending 및 예산 복구 절차를 확인한다.

## GitHub Actions 예약 실행

템플릿은 [deploy/jarvis-cloud.yml](deploy/jarvis-cloud.yml)에만 있다. 활성화하려면 권한이 있는 관리자가 기본 브랜치의 .github/workflows/에 복사한다. 매시 07분과 37분 UTC에 한 번 실행한다. 예약 지연과 누락이 가능하고 공개 저장소는 장기 비활동 시 예약이 중지될 수 있다. 월 약 1,440회 실행되므로 무료 실행 시간과 저장 공간 한도를 확인한다.

- Repository Secrets에 위의 Slack 두 값, SHEET_ID, GOG_ACCOUNT, GOG_KEYRING_PASSWORD, 사용할 무료 API 키와 충분히 긴 무작위 STATE_PASSWORD를 등록한다. WATCH_GMAIL과 WATCH_CALENDAR는 Actions Variables로 설정한다.
- GOG_URL은 신뢰하는 Linux x86_64 호환 gog 단일 실행 파일의 HTTPS 주소다. GOG_SHA256에는 별도로 검증한 64자리 해시를 넣는다. GOG_CONFIG_B64에는 전용 파일 키링과 인증 설정만 담은 `tar czf - -C ~/.config/gogcli . | base64 -w0` 결과를 넣는다. Secret 크기 제한을 넘으면 VM 방식을 사용한다.
- 최초 한 번만 기본 브랜치에서 Run workflow의 initialize를 켠다. Slack은 최초 실행 이후부터 수집한다. 매번 state/processed.json·logs/token_usage.jsonl과 있는 state/budget.json·state/breaker.json·state/fallback.json·state/lease.json·state/owner-mode.json·state/memory.jsonl·state/proposals.jsonl·state/decisions.jsonl·state/chat_sessions·state/snapshots·`state/*.bak`·logs/fallback/*을 함께 암호화(state.gpg)하여 새 캐시에 저장하고 7일간 아티팩트로 남긴다. 없는 항목은 건너뛰고, state 는 평문으로 커밋·업로드하지 않는다. 캐시 누락 시 자동 초기화를 막는다. 실행 실패나 강제 종료 후 마지막 저장 시점과 Slack 게시 내역을 먼저 대조한다. 예산 상태는 호출마다 토큰 사용 로그와 call_id로 맞춰지므로 로그를 함께 보관해야 중복 정산이 없다. `.bak`에서 복구되면 `hold`가 서서 외부 게시·원장 쓰기가 멈추므로, Slack을 대조한 뒤 hold를 지워야 재개된다.
- 복구 시 예약을 중지하고 최신 아티팩트에서 state.gpg를 꺼내 신뢰하는 PC에서 `gpg -o saved.tar -d state.gpg` 후 빈 폴더에서 `tar xf saved.tar`로 검토한다. VM의 state에 복원하거나, Actions의 Restore checkpoint 직전에 일시적으로 이전 실행의 아티팩트를 actions/download-artifact@v4로 받아 덮어쓴다. 이때 name과 run-id, github-token 및 actions 읽기 권한이 필요하다. 새 캐시 저장 확인 후 임시 단계를 제거한다. 원문과 비밀번호는 커밋하지 않는다.

## v9 패키징 — compose · preflight · 폴백 · 중복 실행 방지

- **docker-compose.yml** — `docker compose up -d --build` 한 번으로 `EXECUTION_MODE=cloud` 데몬을 `restart: unless-stopped`로 띄운다. `state/`·`logs/`·`archive/`를 호스트에 마운트하고(컨테이너 uid 10001 소유 필요), `read_only: true`·`no-new-privileges`·`mem_limit 512m`, `jarvis-daemon --doctor` 헬스체크(5분)가 붙는다. `JARVIS_OWNER=compose` 로 임대 이름을 남긴다.
- **Dockerfile** — `deploy/` 를 이미지에 넣어 컨테이너 안에서도 `--check-deploy`/`preflight` 가 배포 파일을 확인할 수 있게 했고, 기본 `HEALTHCHECK` 는 `jarvis-daemon --doctor` 다. 기본 명령은 그대로 `--cloud`.
- **배포 전 점검(preflight)** — `deploy/preflight.sh` (Linux·VM·WSL), `deploy/preflight.ps1` (Windows PowerShell), `deploy/check-env.py`, `jarvis-daemon --check-deploy [--deploy-mode cloud]`. 외부 호출 0회로 ① `.env` 필수 키(`SLACK_BOT_TOKEN`·`SLACK_CHANNEL`, cloud/hybrid 면 무료 API 키 ≥1)와 선택 키, ② 값 형식(채널 ID, INTERVAL 300~600, 브리퍼·예산·차단기·폴백 숫자, QUIET, RATES JSON, 무료 플랜 날짜), ③ 예시·자리표시자 값, ④ `state`/`logs`/`archive`/`.env` 가 `.gitignore` 에 있는지, ⑤ 배포 파일 존재, ⑥ **하드코딩 시크릿 스캔**(Slack 토큰·OpenAI/OpenRouter/Groq/Gemini 키·GitHub 토큰·개인키·주민번호/카드번호 모양; `.env`·`state`·`logs`·`archive`·`.git` 는 제외, 찾은 값은 출력하지 않고 파일:줄·종류만)을 본다. 실패가 하나라도 있으면 종료 코드 1. GitHub Actions 템플릿(`deploy/jarvis-cloud.yml`)의 Poll 전 단계에도 넣었다.
- **알림 폴백(fallback_notifier)** — Slack 게시가 실패하면 알림을 버리지 않고 `logs/fallback/fallback-YYYY-MM-DD.md` 요약, 실제로 보내지 않는 이메일 초안(`email-*.eml` + 페이로드 `email-*.json`, 0600), 큐(`logs/fallback/queue.jsonl`), 상태(`state/fallback.json`)로 보관한다. 게시 연속 실패 `FALLBACK_AFTER`(기본 2)회면 폴백 모드로 들어가 `FALLBACK_COOLDOWN_S`(기본 300초) 동안 Slack 을 부르지 않고, 시간이 지나면 probe 한 번 → 성공하면 대기 큐를 순서대로 다시 전달하고 `🛠 Slack 연결 복구` 안내를 남긴 뒤 평소 게시로 돌아간다. 큐 항목은 재시도 횟수를 세어 `FALLBACK_MAX_RETRIES`(기본 5)를 넘으면 `dead` 로 표시하고, 연속 실패가 이어지면 `FALLBACK_ALERT_EVERY`(기본 10)회마다 경보를 남긴다. Slack 조회 실패도 따로 세어 `FALLBACK_AFTER`회 연속이면 경보한다. 폴백으로 보관된 글은 게시 ts 가 없어 원장 동기화는 건너뛴다. 상태 리포트([상태]) 끝줄과 `--doctor` 에 폴백 상태가 나온다.
- **중복 실행 방지(lease)** — 실행을 시작할 때 `state/lease.json` 에 주인(`JARVIS_OWNER` 또는 호스트:pid)과 heartbeat 를 남긴다(ttl = INTERVAL×3). 다른 주인이 살아 있는 임대를 쥐고 있으면 이번 실행은 건너뛴다. Actions 는 `JARVIS_OWNER=cloud-<run_id>`, compose 는 `compose`. 파일 잠금(`state/daemon.lock`)과 Actions `concurrency` 도 그대로라 같은 state 를 쓰는 두 프로세스는 동시에 게시하지 않는다.
- **한계** — 임대와 `processed.json` 은 state 폴더를 공유할 때만 서로 보인다. 로컬 PC 와 클라우드가 서로 다른 state 를 쓰면 같은 Slack 글을 두 번 처리할 수 있으니, **둘 중 하나만 켠다** — 24시간 클라우드 단독이면 VM·compose 만 `JARVIS_ROLE=cloud` 로 돌리고 PC 데몬·자동 시작 작업은 끈다. PC→클라우드로 옮길 때는 PC 데몬을 먼저 멈추고 `state/`·`logs/` 를 통째로 복사해 처리 기록을 이어 가며, `--set-owner-mode cloud` 로 운영 주체를 명시 전환한다([deploy/ORACLE-ALWAYS-FREE.md](deploy/ORACLE-ALWAYS-FREE.md) 4~6절). Actions 체크포인트 암호화에는 `state/fallback.json`·`state/lease.json`·`logs/fallback/*` 도 들어간다.

### v9 리뷰 보강 (중복 게시·원장 인계·임대·스캔)

- **중복 게시 0건**: 게시마다 본문 해시 고유 ID를 `client_msg_id`(UUID5)·`metadata.event_payload.id` 로 함께 보낸다. 시간 초과처럼 게시 여부가 불명한 실패는 `ambiguous` 로 큐에 남기고, 복구 시 채널 이력에서 같은 ID를 찾으면 재게시하지 않는다(찾지 못할 때만 같은 `client_msg_id` 로 다시 보냄). 원래 스레드로 회신하고 부모가 없으면 채널로 내려보낸다.
- **보관 알림 유실 0건**: Daemon 이 매 틱 끝에 `flush_pending()` 을 불러 새 알림이 없어도 대기 알림을 전달한다(쿨다운 전에는 건너뜀). 게시 성공 때도 대기 항목이 있으면 바로 flush. 폴백으로 보관됐던 원장 대상 글은 전달된 ts 로 원장 동기화를 마저 한다(`state.pending_ledger`).
- **운영 주체 전환**: `state/owner-mode.json` 이 pc 또는 cloud 를 고정한다. 반대 주체로 실행하면 종료 코드 2 로 거부되므로, 전환은 `jarvis-daemon --set-owner-mode cloud`(또는 `pc`)로 명시한 뒤 다른 쪽 스케줄을 끈다. Actions 는 `JARVIS_ROLE=cloud`, compose 는 `JARVIS_ROLE: cloud`.
- **임대**: `state/lease.json` 의 `token`(실행별 uuid)으로 내 임대만 갱신·해제한다. FileLock(`state/lease.lock`)으로 감싸 같은 owner 이름의 두 실행이 서로의 임대를 지우지 못한다.
- **비용 안전**: `ALLOW_PAID_API=0`(기본) 이면 `RATES` 에 0 이 아닌 단가가 있는 모델이 있는 cloud/hybrid 실행은 Daemon 이 시작하지 않는다(`ValueError('ALLOW_PAID_API')`). 단 이 스위치는 **앱 안쪽 가드일 뿐** 제공자(Google AI Studio·OpenRouter·Groq) 쪽 청구·한도·결제수단은 보지 못하므로, 각 제공자 콘솔에서 청구 알림·예산 상한을 함께 걸어 둔다([deploy/ORACLE-ALWAYS-FREE.md](deploy/ORACLE-ALWAYS-FREE.md) 7절). `SHEET_ID` 는 필수(Ledger 가 요구). preflight 는 git 추적 파일을 우선 검사하고 `.env.*`·`.eml` 도 스캔하며, 스캔 한도 초과·읽기 실패도 실패로 낸다. `.dockerignore` 에 `!deploy/` 가 있어야 `COPY deploy` 가 성공한다.

### v9 리뷰 보강 2

- **불명 게시는 확인될 때만 다시 보낸다**: 이력 대조 결과가 found / absent / unknown 이고, unknown(이력 없음·조회 실패·스레드 답글)이면 재전송하지 않고 ambiguous 로 둔다. 메시지 ID는 업무별 키(잡 ts·digest·daily-cap 등)의 해시, 키가 없으면 uuid. 대기 중 같은 알림이 이번 게시로 성공하면 그 항목도 delivered 로 정리한다.
- **원장 재시도**: `pending_ledger` 를 매 틱 폴백 큐의 delivered 항목과 대조해 실패·재시작 후에도 다시 시도한다.
- **전환 절차**: `--set-owner-mode` 는 실행 중 데몬(살아 있는 임대)이 있으면 거부한다. 운영 주체 모드는 `JARVIS_ROLE` 또는 `--set-owner-mode` 로만 정해지고, 실행 루프가 매 주기 모드를 재확인한다. PC state 와 클라우드 state 가 서로 다른 저장소면 서로 보지 못하므로 — **한쪽만 켠다**는 규칙은 그대로다.
- **단가 미확인 모델 보류**: RATES·단가표 어디에도 0 으로 확인되지 않은 원격 모델은 호출하지 않는다(held). `ALLOW_PAID_API=1` 로만 허용.
- **민감 파일 추적 차단**: preflight 가 git 추적 중인 `.env`·`.env.*`·`state/`·`logs/`·`archive/`·`*.eml` 을 패턴과 무관하게 실패로 낸다.
- **v9 리뷰 보강 3**: 같은 키 재호출도 ambiguous 기존 항목이면 이력 대조를 먼저 한다. 이력 대조의 `absent` 는 `oldest=실패시각` 으로 그 구간을 전부 봤을 때(len < 200, metadata 반환 확인, 비스레드)만 인정하고, 그 외는 unknown → 재전송 금지.
- **v9 리뷰 보강 4 (최종 원칙)**: 불명 게시는 이력에서 확인된 경우에만 delivered, 확인 못 하면 ambiguous 유지·자동 재전송 금지. 재전송은 `jarvis-daemon --fallback-approve <id>` 승인 후에만.
