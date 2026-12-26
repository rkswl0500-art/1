# 자정 데모 — 자비스 v30, 집에 오면 이 5개만 (3분)

> **밖으로 나가는 것**: 아래 ①~⑤ 는 모두 **로컬 · 외부 호출 0 · 유료 0 · Slack 게시 0 · 시트 쓰기 0**. `--chat` 의 "브리핑 미리 보내"·"알림 잠시 꺼줘" 는 **제안만** 만들고 실행하지 않습니다. 실제 데몬 시작·Slack 게시·시트 동기화는 운영자 승인 뒤에만(기존 `TONIGHT-START.md` 참고). `.env`·기억·세션·제안 파일은 git 무시 경로(state/)에만 남습니다.

```powershell
cd <저장소>
git pull origin claude/ai-debate-room-architecture-749t6v
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"     # 처음이면: .\deploy\setup-windows.ps1
```

## ① 24시간 전체 리허설 — 35개 단언 (30초, 외부 0)

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --replay-v30
```

- 한 번의 연속된 24시간 안(월 21:00 → 화 18:30)을 걸어 봅니다: 21:00 근무 중 P0 만 → 03:00 나이트 조용한 시간 → 09:30 퇴근 후 → 10:00 자연어 질문+후속 질문 → 11:00 기억 저장·검색·삭제+PII 거부 → 12:00 확인 게이트 제안(실행 0) → 18:30 출근 준비.
- `✓ 통과` 나오면 준비 완료. Windows 권한 3건은 `[⚠ 확인 필요]`(NTFS ACL 별도 확인, PASS 로 안 셈).

## ② 지금 내 모드 브리핑 — 출근·마감·시그널 한 장

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --situational-brief
.\.venv\Scripts\python.exe -m debate.jarvis --render-status   # reports\status-날짜.html 열어 보기 (자비스 모드 배지)
```

- 지금이 출근 전인지·근무 중인지·퇴근 후인지 스스로 판단해 알림을 골라 보여 줍니다 — **출근 전에는 P0·P1**, **근무 중·깊은 밤·퇴근 후에는 P0 만** 보여 주고 나머지는 "보류 N건"으로 접어 둡니다(밤/근무 중에는 보류 본문을 보여 주지 않음).
- 이 브리핑은 **미리보기**예요 — 알림 발송을 제어하지 않습니다(외부 호출 0). 대시보드에는 기억 원문이 아닌 **건수·분류만** 표시됩니다(원문은 `--situational-brief` 로 확인).
- 카드·고정비 관측이 오래됐으면 금액을 급한 알림으로 승격하지 않고 "갱신 필요"만 알려 줍니다.

## ③ 자연어로 물어보기 — 멀티턴 기억

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --chat "이번 주 출근 언제야?"
.\.venv\Scripts\python.exe -m debate.jarvis --chat "신한카드 얼마나 더 써야 해?" --chat-session me
.\.venv\Scripts\python.exe -m debate.jarvis --chat "그거 자세히 보여줘" --chat-session me
.\.venv\Scripts\python.exe -m debate.jarvis --chat "반도체 뉴스 있어?"
```

- "그거" 같은 후속 질문은 `--chat-session` 으로 직전 화제를 이어서 답합니다.
- "내일 브리핑 미리 보내" → **확인 필요 제안**만(실행 안 함 · 상태 pending_approval).
- "신한카드 실적 갱신해 260000원" → **확인용 제안(preview)**만 — 명령은 만들지 않습니다(승인 큐 단계에서 다시 검증 예정).
- "알림 잠시 꺼줘" → 기억 저장소에 `알림 일시중지 N분` TTL 메모를 넣는 제안만 — 실제 Slack 발송을 끄지 않습니다(브리핑이 이 메모를 읽어 P0 만 보여 줌).

## ④ 기억 저장소 — 기억하고 잊기

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --remember "일요일 저녁에는 장을 미리 본다" --tag pref
.\.venv\Scripts\python.exe -m debate.jarvis --recall "장"
.\.venv\Scripts\python.exe -m debate.jarvis --context-summary
```

- 태그: `pref`(선호) · `fact`(사실) · `decision`(결정) · `shift`(근무 리듬). `--ttl-hours 24` 를 주면 임시 기억(만료되면 자동 제외).
- 카드번호·주민번호·전화·이메일·토큰·비밀번호 모양은 **저장 거부**(값이 아닌 종류만 표시). 줄바꿈으로 끊어도 정규화 후 검사합니다.
- 지우기: `--forget mem-xxxxxxxx` (결과에 원문은 다시 출력하지 않음).

## ⑤ 되돌리기·안전 확인

```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --init-env-check
.\.venv\Scripts\python.exe -m debate.jarvis --pii-scan
```

- `--init-env-check` 가 지금 할 일을 번호로 알려 줍니다(비밀값 미출력). `--pii-scan` 은 추적 파일 0건 확인.
- 새 스위치는 전부 기본 OFF · `ALLOW_PAID_API=0`. 스위치 되돌리기는 `--rollback-switches`(TONIGHT-START.md ⑥).

### 이번 v27~v30 이 뭘 해 줬나 (한 줄씩)

- **v27 기억** — 좋아하는 것·결정·근무 리듬을 로컬(0600)에 기억하고, 검색·삭제·요약. 개인정보·비밀값은 거부.
- **v28 대화** — "이번 주 출근 언제야?" 같은 자연어를 알아듣고, 행동 요청은 **제안만** 만들고 실행하지 않음.
- **v29 상황 인지** — 지금 출근 전/근무 중/밤/퇴근 후/주말인지 판단해 꼭 필요한 알림만 보여 주고 나머지는 모아 둠.
- **v30 리플레이** — 하루 전체를 오프라인으로 걸어 보며 위 기능과 안전(외부 0·유료 0·0600)을 증명.
