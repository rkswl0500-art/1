# Jarvis 처음 설치·실행 안내 (초보자용)

> 한 장짜리 빠른 시작(PC 3줄 · 클라우드)은 `START-HERE.md` 를 보세요.

이 문서는 Windows PC에서 `jarvis-daemon`을 처음 켜 보는 사람을 위한 순서입니다.
명령은 모두 **PowerShell**에서 프로젝트 폴더 안에서 실행합니다.

## 준비물
| 항목 | 필요한가 | 메모 |
| --- | --- | --- |
| Windows 10/11 + PowerShell 5.1 이상 | 필수 | 시작 메뉴에서 "PowerShell" 검색 |
| Python 3.12 | 필수 | https://www.python.org/downloads/ 설치 시 "Add python.exe to PATH" 체크 |
| Slack 봇 토큰(`SLACK_BOT_TOKEN`)·채널 ID(`SLACK_CHANNEL`) | 필수 | 봇을 채널에 초대해야 글을 씁니다 |
| 무료 API 키 1개 이상 (Gemini / OpenRouter / Groq) | 필수(클라우드 모드) | 무료 한도만 쓰도록 설계되어 있습니다. 유료 키는 넣지 않아도 됩니다 |
| Ollama (로컬 모델) | 선택 | 없으면 클라우드 무료 키로 돕니다 |
| Google 시트(`SHEET_ID`)·`gog` | 선택 | 없어도 동작합니다(원장 동기화만 건너뜀) |

## 1단계 — 코드 받기
ZIP을 풀거나 `git clone` 으로 받은 뒤 폴더로 이동합니다.

```powershell
cd C:\경로\1            # 프로젝트 폴더 (JARVIS.md, deploy 폴더가 있는 곳)
```

## 2단계 — 한 번에 설치·점검 (모의 실행까지만)
```powershell
.\deploy\setup-windows.ps1
```
이 스크립트가 차례로 하는 일:
1. Python 3.12 확인
2. `.venv` 가상환경 만들기(이미 있으면 재사용하고 3.12인지 확인)
3. `pip install -e ".[dev,api]"`
4. `.env` 가 없을 때만 `.env.example` 복사 (이미 있으면 그대로 둠)
5. `pytest` (503개 통과 확인)
6. `--dry-run` — 모의 실행, **외부에 아무것도 보내지 않음**
7. `--doctor` — 한국어 체크리스트로 진단

옵션: `-Cloud` (클라우드 모드 모의 실행도), `-Online` (Slack·Ollama 연결 확인), `-SkipTests` (pytest 건너뜀)
종료 코드: `0` 성공 · `1` 설치/검증 실패 · `2` 진단(`--doctor`) 실패

## 3단계 — `.env` 채우기
`.env` 를 메모장으로 열어 아래 값을 채웁니다. **비밀값은 절대 git에 올리지 마세요**(`.gitignore` 에 이미 들어 있음).

```dotenv
SLACK_BOT_TOKEN=xoxb-...
SLACK_CHANNEL=C...
EXECUTION_MODE=cloud
GEMINI_API_KEY=...
# DAILY_TOKENS=19167      # 처음엔 작게! 하루 토큰 상한 (넘으면 자정까지 멈춤)
# DAILY_USD=0.50          # 유료 키를 넣었을 때만 의미
# EXEC_USERS=U...        # [실행] 명령을 허용할 사용자 ID
```

## 4단계 — 진단
```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --doctor --online
```
`[✓]` 가 아닌 항목만 고치면 됩니다. 이 단계는 유료 모델을 부르지 않습니다(무료 auth.test 만).

## 5단계 — 하루 시뮬레이션 (안전)
```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --replay
```
`reports\replay-2026-12-27\replay-report.md` 가 생깁니다. **통과 24 / 24** 가 나오면 준비 완료입니다.
외부 요청 0회·유료 호출 0회로 돌아갑니다.

## 6단계 — 정말 한 번 실행 (⚠ 실제 게시·원장 쓰기)
먼저 `.env` 에 운영 주체를 정합니다 — `JARVIS_ROLE=pc` 를 넣거나 `--set-owner-mode pc` 를 한 번 실행합니다(없으면 데몬이 안내하며 멈춥니다).
```powershell
.\.venv\Scripts\python.exe -m debate.jarvis --once
```
> ⚠ 이 명령은 **실제로 Slack 채널에 글을 쓰고, 설정돼 있으면 Google 시트(원장)에도 씁니다.** 그 틱에 처리할 알림이 여러 건이면 여러 건이 나가고, 원장 쓰기도 일어날 수 있습니다.
> 처음에는 테스트용 Slack 채널과 `DAILY_TOKENS` 를 작게 잡고 실행하세요.

## 7단계 — 자동 시작 등록 / 끄기
```powershell
.\scripts\register.ps1 -Mode Task        # 로그인할 때 자동 시작 등록 (PM2: -Mode PM2)
Disable-ScheduledTask -TaskName jarvis-daemon                     # 자동 시작 멈추기
Stop-ScheduledTask -TaskName jarvis-daemon                        # 지금 실행 중인 데몬 멈추기
Unregister-ScheduledTask -TaskName jarvis-daemon -Confirm:$false  # 자동 시작 해제
```
시작·종료를 직접 하려면 Windows 작업 스케줄러에서 `jarvis-daemon` 작업을 찾아 사용/사용 안 함을 바꿉니다.

## 자주 있는 문제
| 증상 | 해결 |
| --- | --- |
| `Python 3.12 를 찾을 수 없습니다` | python.org 에서 3.12 설치, 새 PowerShell 창에서 다시 실행 |
| `.venv 의 Python 이 3.11 입니다` | `.venv` 폴더를 지우고 다시 실행 |
| `--doctor` 에 `[✗] SLACK_BOT_TOKEN` | `.env` 값 확인. 토큰 앞뒤 공백·따옴표 확인 |
| `--doctor` 에 `[✗] Slack 연결` | 봇을 채널에 초대했는지, 토큰 권한(chat:write, channels:history) 확인 |
| `hold: state recovered from .bak` | 복구 보류 상태입니다. `RECOVERY.md` 1번 절차대로 Slack과 대조 후 `hold` 를 지웁니다 |
| 오늘 호출이 멈춤 (`Daily Cap`) | `DAILY_TOKENS`·`DAILY_USD` 상한에 닿음 → KST 자정에 자동 해제 |

## 명령어 한눈에 보기
| 하고 싶은 것 | 명령 |
| --- | --- |
| 진단 | `python -m debate.jarvis --doctor --online` |
| 모의 실행(로컬) | `python -m debate.jarvis --dry-run` |
| 모의 실행(클라우드) | `python -m debate.jarvis --dry-run --cloud` |
| 하루 시뮬레이션 | `python -m debate.jarvis --replay` |
| 통합 리허설(v11) | `python -m debate.jarvis --replay-v11` |
| 7일 3교대 카오스 리플레이(v16) | `python -m debate.jarvis --replay-week` |
| 로컬 상태 대시보드 HTML | `python -m debate.jarvis --render-status [--status-out 경로]` |
| 개인정보(PII) 스캔 | `python -m debate.jarvis --pii-scan [경로...] [--pii-history]` |
| 능동 알림 후보 미리보기 | `python -m debate.jarvis --proactive [--connectors-dir state/snapshots]` |
| 주간 브리핑 미리보기 | `python -m debate.jarvis --weekly --dry-run --weekly-now 2026-12-27T21:00:00+09:00` |
| 3교대 계획 계산 | `python -m debate.jarvis --shift-plan --shift-calendar state/snapshots/calendar.json` |
| 입력 커넥터 상태 | `python -m debate.jarvis --connectors [--connectors-dir state/snapshots]` |
| 통합 브리핑 미리보기 | `python -m debate.jarvis --digest --dry-run` |
| 스냅샷 만들기·검증 | `python -m debate.jarvis --build-snapshots SRC_DIR` · `--validate-snapshots DIR` |
| Slack 아카이브(모의) | `python -m debate.jarvis --archive --dry-run` |
| 정말 실행 | `python -m debate.jarvis --once` |
| 무한 실행 | `python -m debate.jarvis` |
| 테스트 | `python -m pytest -q` |

(위 `python` 은 `.\.venv\Scripts\python.exe` 를 뜻합니다.)

## v13~v16 기능은 기본 OFF 입니다
`.env` 에 `PROACTIVE=1`(카드 마감 D-7/D-3/D-1 · 고정비 · 예산 50%/80% · 로컬 신호 임계치 · 교대 피로도 · 출근 준비 능동 말걸기) · `WEEKLY_BRIEF=1`(일요일 21:00 주간 브리핑)을 넣기 전에는 이전과 똑같이 동작합니다.
대시보드(`--render-status`)와 리플레이·스캔은 외부 호출 0 으로 언제든 돌려 볼 수 있습니다. 대시보드 HTML 에는 실데이터가 들어가니 `reports/`(무시된 경로)나 저장소 밖에만 저장하고 공개 Git 에 커밋하지 마세요.
