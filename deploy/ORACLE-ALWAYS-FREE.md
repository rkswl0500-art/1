# Oracle Cloud Always Free — Jarvis 24시간 클라우드 준비 체크리스트

집 PC 없이 `jarvis-daemon` 을 24시간 돌리기 위한 Oracle Cloud **Always Free(평생 무료)** 준비 순서입니다.
원칙은 하나입니다 — **Always Free 만 쓴다 · Pay As You Go 로 업그레이드하지 않는다 · 유료 결제·유료 플랜 0.**
(가입 때 본인 확인용 카드 인증은 통상 약 $1 임시 승인 후 취소되는 카드 확인이며 과금이 아닙니다.)

함께 보는 문서: [CLOUD.md](../CLOUD.md)(Docker·compose·환경값) · [JARVIS.md](../JARVIS.md)(Slack 권한·원장) · [RECOVERY.md](../RECOVERY.md)(복구)

## 1. 가입·홈 리전 — 한 번 고르면 변경 불가

- 홈 리전은 **South Korea Central (Seoul) 권장**.
  - Always Free 컴퓨트는 홈 리전에서만 만들 수 있고, 홈 리전은 테넌시를 만든 뒤 바꿀 수 없습니다.
  - South Korea North (Chuncheon)를 고르면 Ampere A1(Arm) 무료 인스턴스는 만들 수 없고 AMD Micro 만 남습니다.
- 카드 인증은 본인 확인용만 진행합니다. **"Upgrade to Pay As You Go"·유료 플랜 유도는 거부**합니다.

## 2. VM 생성 — `Always Free-eligible` 배지가 붙은 사양만

- 콘솔 Compute → Instances → Create instance.
- Shape 는 `Always Free-eligible` 배지가 붙은 것만 고릅니다.
  - `VM.Standard.A1.Flex`(Arm Ampere A1) — 2026-11 공식 문서(Always Free Resources) 기준 무료 한도는 월 1,500 OCPU시간·9,000 GB시간(≈ 2 OCPU · 12 GB 상당)입니다. 오래된 안내의 4 OCPU·24 GB 는 지금 Always Free 한도가 아닐 수 있으니 **콘솔의 한도·배지를 먼저 확인하고 그 안에서만** 맞춥니다.
  - `VM.Standard.E2.1.Micro`(AMD, 최대 2대) — 1 GB 메모리의 아주 가벼운 인스턴스.
  - "out of host capacity" 는 무료 셰이프 재고 부족입니다 — 다른 가용성 도메인을 시도하거나 시간을 두고 다시 만들면 됩니다(유료 전환 금지).
- 부팅 볼륨: 무료 블록 볼륨(200 GB) 안에서 최소 47 GB 이상. 이미지는 Ubuntu 24.04 LTS(또는 Oracle Linux).
- SSH 공개키를 등록합니다. **공인 인바운드 포트는 필요 없습니다** — 데몬은 Slack·Google·무료 API 로 나가는 연결만 씁니다. 22번 SSH 만 열고 가능하면 내 IP 로 제한합니다.
- `.env`·SSH 키·gog 키링·`state/`·`logs/`·`archive/` 는 절대 Git 에 올리지 않습니다(`.gitignore` 에 이미 있고, preflight 가 추적 시 실패로 냅니다).

> 주의 — 유휴 인스턴스 회수: Oracle 은 7일간 CPU p95 < 20% · 네트워크 < 20% (A1 은 메모리 < 20% 도) 인 유휴 Always Free 인스턴스를 회수할 수 있습니다. 조용한 개인 비서 데몬은 이 조건에 걸릴 수 있으니 무료 VM 을 유일한 보관소로 두지 말고 `state/`·`logs/`·아카이브의 비공개 백업을 따로 남깁니다.

## 3. VM 기본 설정 — `tzdata` 포함

```sh
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2 tzdata
sudo timedatectl set-timezone Asia/Seoul
python3 -c "from zoneinfo import ZoneInfo; print(ZoneInfo('Asia/Seoul'))"   # ZoneInfoNotFoundError 면 tzdata 설치 확인
```

- Windows PC 에서 `--replay-v30` 이 `Asia/Seoul` 을 못 찾아 실패했던 것과 같은 원인입니다(`zoneinfo` 는 시스템 tzdata 가 없으면 `ZoneInfoNotFoundError`). 공식 `python:3.12-slim` 이미지에는 tzdata 가 들어 있어 compose 컨테이너 안에서는 그대로 동작합니다.
- Docker 없이 직접 돌릴 때만 Python 3.12 · Node 22 · `pip install .` 을 준비합니다(compose 는 이미지에 포함).

## 4. PC 데몬 OFF → `state/` + `.env` 를 SSH/SCP 로 이전 (Git 금지)

1. **PC 의 jarvis-daemon 과 자동 시작 작업을 먼저 끕니다.** PowerShell: `Stop-ScheduledTask -TaskName jarvis-daemon` → `Disable-ScheduledTask -TaskName jarvis-daemon`(작업 스케줄러에서 `jarvis-daemon` 작업을 꺼 둡니다). PC 와 클라우드는 서로 다른 state 를 쓰므로 둘 다 켜면 같은 Slack 글에 두 번 답합니다(6절).
2. PC 에서 VM 으로 한 번에 옮깁니다(경로는 예시, Windows 는 Git Bash·PowerShell 의 `ssh`/`scp` 사용):
   ```sh
   tar czf - state logs archive .env | ssh ubuntu@<VM_IP> 'mkdir -p ~/jarvis && tar xzf - -C ~/jarvis'
   ```
   또는 `scp -r state logs archive ubuntu@<VM_IP>:~/jarvis/` 와 `scp .env ubuntu@<VM_IP>:~/jarvis/.env`.
   **Git 으로는 절대 옮기지 않습니다.**
3. VM 에서 권한을 조입니다(compose 컨테이너는 uid 10001 로 씁니다):
   ```sh
   cd ~/jarvis && chmod 600 .env && chmod -R go-rwx state logs archive
   sudo chown -R 10001:10001 state logs archive
   ```
4. PC 에서 복사된 `state/lease.json` 의 heartbeat 가 아직 ttl(INTERVAL×3초) 안이면 운영 주체 전환이 "실행 중인 데몬" 으로 거부됩니다 — PC 데몬이 꺼졌는지 확인하고 `state/lease.json` 을 지우거나 ttl 이 지나길 기다립니다.
5. VM 의 `.env` 에 클라우드 값이 있어야 합니다([CLOUD.md](../CLOUD.md) 참고): `EXECUTION_MODE=cloud`, `JARVIS_ROLE=cloud`, `SLACK_BOT_TOKEN`, `SLACK_CHANNEL`, `SHEET_ID`, 무료 키 최소 하나(`GEMINI_API_KEY`/`OPENROUTER_API_KEY`/`GROQ_API_KEY`), `ALLOW_PAID_API=0`. Google 감시를 켤 때만 `WATCH_CALENDAR=1`/`WATCH_GMAIL=1` 과 `GOG_*` 를 채웁니다.

## 5. `JARVIS_ROLE=cloud` 로 전환하고 켜기 (compose 기준)

```sh
cd ~/jarvis
docker compose build
docker compose run --rm jarvis --set-owner-mode cloud   # PC 가 'pc' 로 고정해 둔 state/owner-mode.json 을 명시 전환
cat state/owner-mode.json                               # {"mode": "cloud", ...} 확인
docker compose run --rm jarvis --dry-run --cloud        # 실제 게시 0 — 설정만 확인
docker compose up -d
docker compose logs --tail 50 jarvis
docker compose ps                                       # healthy
```

- `JARVIS_ROLE=cloud` 는 compose 의 `environment` 와 `.env` 양쪽에 둡니다. `state/owner-mode.json` 이 `pc` 로 남아 있으면 데몬이 종료 코드 2 로 거부합니다 — 그게 정상 가드입니다.
- Google Calendar/Gmail 감시로 `gog` 를 쓸 때만: [docker-compose.yml](../docker-compose.yml) 의 선택 마운트 두 줄 주석을 풀고 `gog` 실행 파일과 전용 파일 키링 폴더를 준비합니다(기본 compose 는 gog 없이 그대로 동작).

## 6. PC 와 클라우드 중복 실행 금지 (split-brain)

- `state/lease.json` 임대와 `state/owner-mode.json` 은 **같은 state 폴더를 쓰는 실행끼리만** 서로 보입니다. PC 와 VM 이 각자의 state 를 쓰면 상대가 보이지 않아 중복 게시를 막지 못합니다.
- 그래서 **클라우드 단독이 기본**입니다: VM(compose·Actions)만 `JARVIS_ROLE=cloud` 로 켜고, PC 데몬·자동 시작 작업·작업 스케줄러는 꺼 둡니다.
- PC 로 되돌릴 때: `docker compose down` → `jarvis-daemon --set-owner-mode pc` → `state/` 를 PC 로 복사 → PC 데몬 시작.

## 7. 무료 한도·유료 차단 — 앱 밖에서도 막기

- **`ALLOW_PAID_API=0` 은 앱 안쪽(우리 코드) 가드입니다.** RATES 에 0 이 아닌 단가가 있는 모델(단가 미확인 모델 포함)의 cloud/hybrid 호출을 시작 단계에서 막아 줄 뿐, 제공자 쪽 과금·한도·결제수단은 전혀 보지 못합니다.
- 그래서 각 제공자 콘솔에서 **무료 등급 한도·예산 상한·청구 알림**을 직접 걸어 둡니다 — Google AI Studio(Gemini) · OpenRouter · Groq. 유료 크레딧은 충전하지 않습니다.
- jarvis 도 API 한도·청구 경고 메일을 감시하지만 그건 사후 알림입니다. 선제 차단은 제공자 콘솔 설정이 담당합니다.
- Oracle 콘솔에서 비용이 0 인지 주기적으로 확인하고, **Pay As You Go 업그레이드는 누르지 않습니다.**

## 8. 확인·되돌리기

- 확인: Slack `#dobi-briefing` 에 `[상태]` 를 보내 선택 경로(cloud)와 폴백 사유·오늘 토큰 잔여·`processed.json` 누적이 보이면 정상입니다. `jarvis-daemon --doctor`(compose 헬스체크)도 통과해야 합니다.
- 되돌리기: `docker compose down` → PC 자동 시작을 다시 켜고 `--set-owner-mode pc`. 복구 절차는 [RECOVERY.md](../RECOVERY.md), 체크포인트 복원은 [CLOUD.md](../CLOUD.md).
