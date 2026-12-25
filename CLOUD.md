# Jarvis v4 클라우드 운영

집 PC를 꺼도 계속 감지하려면 상시 VM 한 대에서 Docker를 실행한다. 30분 간격으로 충분하면 Actions를 선택한다. 같은 채널에 두 배포를 동시에 켜면 중복 게시될 수 있다.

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
- 최초 한 번만 기본 브랜치에서 Run workflow의 initialize를 켠다. Slack은 최초 실행 이후부터 수집한다. 매번 state/processed.json·logs/token_usage.jsonl과 있는 state/budget.json·state/breaker.json·`state/*.bak`을 함께 암호화하여 새 캐시에 저장하고 7일간 아티팩트로 남긴다. 캐시 누락 시 자동 초기화를 막는다. 실행 실패나 강제 종료 후 마지막 저장 시점과 Slack 게시 내역을 먼저 대조한다. 예산 상태는 호출마다 토큰 사용 로그와 call_id로 맞춰지므로 로그를 함께 보관해야 중복 정산이 없다. `.bak`에서 복구되면 `hold`가 서서 외부 게시·원장 쓰기가 멈추므로, Slack을 대조한 뒤 hold를 지워야 재개된다.
- 복구 시 예약을 중지하고 최신 아티팩트에서 state.gpg를 꺼내 신뢰하는 PC에서 `gpg -o saved.tar -d state.gpg` 후 빈 폴더에서 `tar xf saved.tar`로 검토한다. VM의 state에 복원하거나, Actions의 Restore checkpoint 직전에 일시적으로 이전 실행의 아티팩트를 actions/download-artifact@v4로 받아 덮어쓴다. 이때 name과 run-id, github-token 및 actions 읽기 권한이 필요하다. 새 캐시 저장 확인 후 임시 단계를 제거한다. 원문과 비밀번호는 커밋하지 않는다.
