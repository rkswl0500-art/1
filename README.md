# AI Debate Room

여러 AI가 하나의 주제로 다라운드 토론하고, 별도 Judge AI가 전체를 평가해 결론을 내리는
멀티 에이전트 시스템.

> **현재 상태: v1 완료.** 네 슬라이스 모두 끝났고 Gemini 라이브에서 완주를
> 확인했습니다. 아래 [실측 기준값](#실측-기준값-v1-2026-09)이 다음 세팅의 기준입니다. 라이브 스모크는 슬라이스 1 시점에 통과했습니다.
> 골격과 검증만 있습니다. Judge · 다라운드 · 쟁점 추출 · 저장 · API · UI 는 아직 없습니다.
> 실제 모델 호출 경로(`OpenAICompatProvider`)는 구현·테스트돼 있지만 **진짜 프로바이더로는
> 아직 한 번도 안 돌려봤습니다.** 아래 [라이브 스모크 3단계](#라이브-스모크-3단계)를
> 먼저 통과시킨 뒤 슬라이스 2 로 갑니다.

## 실측 기준값 (v1, 2026-09)

새 환경에서 세팅할 때 "제대로 돌고 있는지" 판단하는 기준입니다. 모두 Gemini
(`gemini-3.5-flash-lite` 참가자 / `gemini-3-flash-preview` 심판) 라이브 측정치입니다.

### 규모와 비용 — 참가자 2명 · 2라운드 · judge 포함

| 항목 | 값 |
|---|---|
| 요청 수 | **6회** (발언 4 + 쟁점 추출 1 + 판정 1) |
| 총 토큰 | **약 7,000** (실측 6,777 / 7,067) |
| 판정 복구가 붙으면 | **약 9,300** (실측 9,239 / 9,312, 판정 2회) |
| 심판이 Groq (`openai/gpt-oss-120b`) | **8,747** (복구 없음 — 견적 상한 초과, 원인 미확인) |
| 견적 범위 | 5,7xx ~ 7,1xx + 복구 시 +2,520 |

복구 몫을 본 범위에 섞지 않고 따로 내는 이유가 여기 있습니다. 복구 있는 실행
두 건(9,239 / 9,312)이 모두 `범위 상한 + 2,520` 안에 들어오고, 복구 없는 실행
두 건(6,777 / 7,067)은 범위 안에 들어옵니다. 하나로 합쳤다면 5,7xx~9,6xx 라는
1.7배짜리 범위가 되어 "보통 얼마"인지를 잃습니다.

요청 수가 6이 아니면 뭔가 어긋난 겁니다. 7이면 판정이 한 번에 파싱되지 않아
복구가 붙은 것이고(`verdicts.parse_attempts = 2`), 5면 판정이 아예 안 돈 것입니다.

한국어 발언 1건은 **172~319 토큰 / 250~450자**, 토큰 계수 **0.71 토큰/자**.
다른 벤더를 붙이면 토크나이저가 달라지므로 다시 재야 합니다.

#### 견적 모델 보정하기

```
python -m debate.cli calibrate
```

기록된 실사용량을 견적 모델과 비교합니다. 판정 출력은 **모델별로** 실측/모델
비율을 내므로, "어느 벤더 심판이 더 길게 쓰는가" 를 추측이 아니라 데이터로
답할 수 있습니다. 발언 쪽은 토큰/자 비율을 내므로
`DEBATE_KO_TOKENS_PER_CHAR` 보정에 씁니다.

판정 출력 모델(`verdict_content_tokens`)은 **체계적으로 낮습니다** — 실측 한
건에서 모델 1,110 대 실제 1,504(1.35배)였습니다. 중앙값을 그 배수로 옮기지
않고 **상한에만 여유를 두었습니다.** 한 건으로 배수를 확정하는 건 보정이 아니라
과적합이고, 모델이 낮다는 사실 자체는 확실하기 때문입니다.

**프로바이더별 계수는 넣지 않았습니다.** 벤더당 측정이 한 건씩이라 그 차이가
벤더 때문인지 모델·주제·프롬프트 때문인지 가를 수 없습니다. `calibrate` 로
숫자가 쌓이면 그때 판단할 문제입니다.

##### calibrate 가 거르는 것 — 그리고 왜 한때 안 걸렀는지

`calibrate` 는 **fake 실행을 뺍니다**(`provider='fake'`). 뺀 건수는 항상 찍습니다.

fake 모드로 돌려도 **모델명은 사용자가 고른 실제 이름이 그대로 남습니다.** 이건
버그가 아니라 의도입니다 — "이 설정을 리허설했다"는 기록이 남는 편이 낫고,
`provider` 가 `fake` 라 구분은 명확합니다. 버그는 집계 쪽에 있었습니다: 예전
쿼리가 모델명으로만 묶고 `provider` 를 한 번도 보지 않아서, fake 출력(130토큰
/161자)이 `openai/gpt-oss-120b` 와 `models/gemini-3.8-live` 의 **실측치로
보고됐습니다.** 실제 모델이 fake 와 토큰·글자 수까지 일치할 확률이 사실상 0인데,
표만 보면 그게 실측으로 보입니다.

```
fake 실행 2건을 뺐습니다 (provider='fake').
```

**잘린 판정은 평균에서 뺍니다.** `finish_reason` 이 `stop` 계열이 아닌 건을 따로
세어 `잘림` 열에 보여주고, 평균은 정상 종료한 건으로만 냅니다. 잘린 판정의 길이는
그 모델이 그만큼 쓴다는 뜻이 아니라 **예산이 거기서 끝났다**는 뜻이라, 섞으면
간결한 모델로 오독됩니다. 1,150·1,190·408(length) 세 건을 섞으면 916 — 실제보다
22% 낮고, 그 숫자로 "이 벤더는 간결하다"고 결론 내면 버그를 성향으로 착각합니다.

**접두사만 다른 표기를 합칩니다.** `models/gemini-3.5-flash-lite` 와
`gemini-3.5-flash-lite` 는 같은 모델인데 요청/응답에서 다르게 옵니다. 따로 묶이면
건수가 반으로 보이고 평균도 갈립니다. 합친 사실은 출력에 명시합니다.

##### 판정 잘림 — 호출 기준과 판정 기준은 다릅니다

`llm_calls` 에 `finish_reason='length'` 행이 있다고 **사용자가 잘린 판정을 본 건
아닙니다.** 복구 경로가 떴다는 뜻입니다. 스텁으로 재현한 결과:

```
llm_calls (judge):  out=408 finish=length   ← 1차 시도
                    out=520 finish=stop     ← 복구
verdicts:           status=ok  finish=stop  parse_attempts=2   ← 사용자가 본 것
```

그래서 `calibrate` 는 둘을 나눠 보여줍니다. **호출** 기준 표에는 `1차 / 잘림 /
복구` 열이 있고, 그 아래 `사용자가 실제로 본 판정` 에서 `정상 / 복구 후 정상 /
실패` 를 따로 셉니다. "판정 N% 가 잘려 보였다" 는 결론은 아래쪽 숫자로만 낼 수
있습니다.

세 가지가 각각 다릅니다:

| | 사용자가 보는 것 | 비용 | 길이 측정에 쓸 수 있나 |
|---|---|---|---|
| 1차에 성공 | 완결된 판정 | 호출 1회 | **예** |
| 잘림 → 복구 성공 | 완결된 판정 | 호출 2회 | 아니오 — 짧게 쓰라고 지시받음 |
| 잘림 → 복구 실패 | 실패 메시지 | 호출 2회 | 아니오 |

복구된 판정에는 UI·CLI 모두 **표시가 붙습니다**:

```
⚠ 1차 판정이 잘려 더 짧게 다시 받았습니다. 점수는 유효하지만 이 심판이
  평소 쓰는 길이는 아닙니다.
  1차: 본문 408tok / 예산 7,125tok — 차액 6,717tok 은 응답에 안 보이는
  사고 토큰으로 보입니다.
```

이 두 숫자(본문/예산)가 **원인을 가릅니다.** 본문이 예산에 가까우면 진짜로 길이가
모자란 것이고(예산을 올리면 해결), 본문이 예산보다 한참 적으면 차액은 사고 토큰
입니다(예산만 올리면 사고가 그만큼 더 먹습니다).

###### 실측 결론: 원인은 사고 토큰

사용자 히스토리로 `calibrate` 를 돌린 결과(gemini-3-flash-preview 심판, 사고 수준
미지정 = 모델 기본값):

| | |
|---|---|
| 1차 호출 | 8건 중 **4건 잘림 (50%)** |
| 잘린 1차의 본문 / 예산 | 평균 **271 / 7,710 tok** — 예산의 96% 를 응답에 안 보이는 사고 토큰이 씀 |
| 복구 호출 | 4건 중 1건도 잘림 → **판정 실패 1건** (사용자가 실제로 실패를 봄) |
| 사용자가 본 판정 | 정상 4 · 복구 3 · 실패 1 |

복구 호출은 예산을 **2배로** 늘리고 "짧게 쓰라"고 지시했는데도 잘렸습니다. 예산을
올리는 방안은 이걸로 기각입니다 — 사고가 늘어난 만큼 또 먹습니다.

###### 대처: 심판 호출에 `reasoning_effort`

| 설정 | 기본값 | 뜻 |
|---|---|---|
| `DEBATE_JUDGE_REASONING_EFFORT` | `low` | 심판이 요청할 사고 수준. 빈 값이면 보내지 않음(모델 기본값) |
| `DEBATE_PROVIDER_N_REASONING` | `auto` | 슬롯별 전송 정책 — 설정 화면에서도 고를 수 있습니다 |

슬롯 정책:

- **auto** — 문서로 확인한 계열(`gemini-2.5`, `gemini-3`, `gpt-oss`)에만 보냅니다.
  모르는 모델에는 보내지 않습니다. Groq 는 미지원 값에 400 을 내서, 판정 단계에서
  토론 전체를 날릴 수 있기 때문입니다.
- **on** — 항상 보냅니다. 표에 없는 새 모델용.
- **off** — 보내지 않습니다.

`low` 를 기본으로 고른 건 **Gemini 2.5/3 와 Groq gpt-oss 가 공통으로 받는 값**이라서
입니다. 문서 기준([Gemini OpenAI 호환](https://ai.google.dev/gemini-api/docs/openai),
[Groq reasoning](https://console.groq.com/docs/reasoning)):

- Gemini: `reasoning_effort` → `thinking_level` 매핑. 안 보내면 모델 기본값이고,
  gemini-3-flash-preview 의 기본은 **high** 로 문서화돼 있습니다. Gemini 3 는 사고를
  끌 수 없습니다. `minimal`·`medium` 은 일부 버전에서 거부됐다는 보고가 있고, 문서
  사본끼리도 표가 다릅니다.
- Groq gpt-oss: `low`/`medium`/`high` 만, 기본 `medium`, 범위 밖이면 400.

**서버가 값을 거부하면 한 번 물러섭니다** — 요청값 → `low` → 안 보냄. 400 이 사고
수준 때문일 때만이고(본문에 reasoning/thinking/effort), 그 외 400 은 원래대로
실패합니다. 바꿔 보낸 사실은 판정에 남고 UI 에 표시됩니다.

**복구 호출은 사고 수준을 한 단계 낮춥니다** — 1차가 잘렸고 본문이 예산의 절반도 안
될 때만. `high → medium → low → minimal`, 바닥은 gpt-oss 가 `low`, Gemini 는
`minimal` 입니다. minimal 을 거부하는 Gemini 버전이면 위 규칙으로 low 로 물러섭니다.
본문이 예산 대부분을 썼다면 사고 탓이 아니므로 사고 수준을 건드리지 않습니다.

**사고 몫(자동 예산)은 high 에서만 올렸습니다** (6,000 → 16,000). 예산은 상한이지
비용이 아닙니다 — low 에서 줄여도 아끼는 토큰은 0 이고 잘릴 위험만 늘어납니다. high
의 16,000 은 실측 하한(사고가 최소 7,439 를 쓰고도 잘림)의 약 2배라는 **추정**입니다.

원장(`llm_calls.reasoning_effort`)에는 **실제로 적용된** 값이 남고, `calibrate` 는
`모델 [사고 수준]` 단위로 묶습니다. low 로 돈 판정이 옛 기본값 기록과 한 평균에
섞이지 않습니다. 옛 DB 는 처음 열 때 컬럼이 붙고, 옛 행은 `기본값` 으로 분류됩니다
(그때는 보낸 적이 없으므로 맞습니다).

스텁(Gemini 거동 흉내)으로 HTTP 경로를 끝까지 확인했습니다 — **서버가 받은 값** 기준:

| `DEBATE_JUDGE_REASONING_EFFORT` | 서버가 받은 순서 | 결과 |
|---|---|---|
| `low` | `low` | 1회에 성공 |
| `medium` | `medium`(400) → `low` | 성공, "medium 거부 → low" 표시 |
| `high` | `high`(잘림) → `medium`(400) → `low` | 복구 성공, "high → low 로 낮춤" 표시 |
| 빈 값 | 없음(잘림) → 없음(잘림) | **판정 실패** — 사용자 히스토리 재현 |

> 스텁은 거동을 흉내 낼 뿐입니다. **실제 Gemini 가 low 에서 잘리지 않는지는 아직 모릅니다.**
> 같은 주제로 Gemini 심판 low 3회 → `calibrate` 에서 `[low]` 행의 `잘림` 이 0 인지,
> 본문 길이가 얼마인지 확인해야 합니다. 그 숫자가 Gemini 의 **잘리지 않은 판정 길이의
> 첫 실측**이고, Groq 와의 3배 격차가 진짜인지도 그걸로 판단합니다.

##### 벤더 차이만 보고 싶다면 — 통제 실험

위 표에서 모델 간 비율 차이가 보여도, 주제가 다르면 길이도 다릅니다. 벤더 효과만
분리하려면 **토론자를 fake 로 고정하고 심판만 바꿉니다.**

```bash
# 같은 주제로 심판만 바꿔 3~5회씩. fake 발언은 매번 같으므로
# 판정 길이 차이는 순수하게 심판 벤더 차이입니다.
for i in 1 2 3; do
  python -m debate.cli run --provider-override fake \
    --topic "원격근무는 팀 생산성을 높이는가" \
    --agent "fake-a|찬성" --agent "fake-b|반대" --rounds 2 \
    --judge gemini/<모델>
done
# 심판만 groq/<모델> 로 바꿔 같은 횟수 반복
python -m debate.cli calibrate
```

`--provider-override fake` 는 **참가자만** fake 로 돌립니다. `--judge` 에 프로바이더를
명시하면 그 슬롯은 실제 키로 붙습니다(`.env` 에 있어야 합니다). 프로바이더를 생략하면
심판도 fake 가 됩니다.

- 비용은 **판정 호출만** 듭니다 (토론 발언은 fake 라 0).
- fake 발언이 결정론적이라 입력 프롬프트가 매번 동일합니다 — 길이 차이에 주제·
  발언 변동이 섞이지 않습니다.
- 심판 행은 `provider` 가 실제 벤더로 남으므로 위 fake 필터에 걸리지 않습니다.
  참가자 행만 빠집니다. 스텁 심판으로 실측한 한 실행에서 `llm_calls` 6행 중
  5행(fake 발언·쟁점)이 빠지고 심판 1행만 집계에 들어갔습니다.
- 3~5회를 권하는 이유는 같은 프롬프트에도 출력 길이가 흔들리기 때문입니다. 한
  번씩 재고 배수를 정하면 그건 보정이 아니라 과적합입니다.

> 이 절차는 **원래 동작하지 않았습니다.** `--provider-override fake` 가 풀을 fake
> 하나로만 만들어서, 참가자와 다른 벤더의 심판을 붙이면 라운드를 **다 돌린 뒤**
> `ConfigError` 로 죽었습니다. 같은 이유로 fake 가 아닌 실행에서도 참가자와 다른
> 벤더를 심판으로 쓰면 CLI 가 죽었습니다(API 경로는 처음부터 심판을 풀에 넣고
> 있어서 이 버그가 없었습니다). 절차를 문서에 적기 전에 돌려봐서 찾았습니다.

#### 견적이 실제로 맞는지 — 측정 4건

| 실행 | 견적 | 실제 | 판정 |
|---|---|---|---|
| 입장 지정 | 5,810 ~ 7,140 | 6,777 | 범위 안 |
| 입장 지정 | 5,774 ~ 7,176 | 7,067 | 범위 안 |
| 입장 미지정 + 복구 | 5,702 ~ 7,104 **+ 2,520** | 9,239 | 범위 안 |
| 입장 미지정 + 복구 | 5,714 ~ 7,116 **+ 2,520** | 9,312 | 범위 안 |

견적이 크게 빗나가면 대개 **판정 복구를 세지 않은 것**입니다. `llm_calls` 에서
`purpose='judge'` 행이 2개면 복구가 붙은 것이고, 그때는 `+2,520` 을 더한 값과
비교해야 합니다.

### 지연

| 대상 | 실측 |
|---|---|
| 참가자 (`gemini-3.5-flash-lite`) | 2초 내외 |
| 참가자 (느린 경우) | 최대 54초 — 30배 편차를 봤습니다 |
| **심판 (`gemini-3-flash-preview`)** | **3~4분** |
| 심판 (`groq/openai/gpt-oss-120b`) | 즉시 — 체감 지연 없음 |

참가자를 서로 다른 체급으로 붙이면 점수에 나타납니다. `gemini-3.5-flash-lite` 대
`gemini-3.8-flash` 로 돌렸을 때 후자가 더 촘촘하게 반박했고 심판이 8점대로 고르게
줬습니다.

심판이 참가자보다 두 자릿수 느립니다. 사고 과정을 출력 예산에서 함께 쓰는
모델로 보입니다. `DEBATE_JUDGE_TIMEOUT_S` 기본 300초는 이 실측 때문입니다 —
180초면 정상 판정을 중간에 끊습니다.

### 토론 품질 — 입장 지정 여부가 가릅니다

같은 주제·같은 모델로 입장만 다르게 해서 돌린 두 실행입니다.

| | **입장 지정** | **입장 미지정** |
|---|---|---|
| R1 | 각자 자기 입장에서 입론 | 둘 다 찬성으로 **수렴** (근거까지 거의 동일) |
| R2 | 서로 다른 근거로 같은 쟁점에서 충돌 | 둘 다 반대로 **번복** — 자기 R1 주장을 스스로 반박 |
| **일관성** | **10 / 10** | **2 / 2** |
| 논리 | — | 4 / 5 로 하락 |
| 반박 | — | 5 / 7 로 하락 |
| 루브릭 합계 | **44 / 40** | **25 / 30** |
| Judge 결론 | `dissent` 가 실제 일어난 일을 요약 | "양측 모두 입장을 번복했으나" 를 명시 |

**`일관성` 이 이 시스템의 상태 표시등입니다.** 10 근처면 토론이 성립한 것이고,
한 자릿수 초반이면 참가자들이 라운드마다 입장을 갈아타고 있습니다. 입장을
뒤집으면 논리·반박 점수까지 함께 떨어지므로 합계 격차가 크게 벌어집니다
(44/40 대 25/30).

축이 깨지면 이 차이가 먼저 사라집니다 — 입장 없이 돌렸는데 일관성이 높게
나오면 채점이 아니라 코드를 의심하십시오.

### 정상 실행의 모양

**입장을 지정하고 돌렸을 때:**

```
요청 6회 · 토큰 ~7,000 · 판정 1회(parse_attempts=1) · dropout 0
쟁점 3~5개 추출 · 발언마다 finish_reason='stop'
일관성 8~10 · 루브릭 합계 40 안팎
```

**입장 없이 돌렸을 때 (이것도 정상 동작입니다):**

```
일관성 2~4 · 루브릭 합계 25~30
Judge 결론에 입장 번복이 언급됨
UI 에 "입장 미지정 N명" 안내 표시
```

두 모양이 **갈리지 않으면** 무언가 고장 난 것입니다. 입장 유무와 무관하게
일관성이 비슷하게 나온다면 축이 채점에 반영되지 않고 있습니다 —
`verdicts.judge_prompt` 에 `일관성` 채점 기준이 들어 있는지부터 보십시오.

## 레이어

```
Provider  →  Agent  →  DebateEngine  →  Judge  →  Storage  →  API
```

의존은 한 방향입니다: `models ← config ← cost ← provider ← agent ← engine ← cli`

핵심 규칙 세 가지:

- **인터페이스는 `ChatProvider` 하나.** 모델을 추가한다 = 설정에 한 줄 추가한다.
  토론 로직은 안 바뀝니다.
- **재시도와 계측은 데코레이터**(`RetryingProvider`, `MeteredProvider`)입니다.
  프로바이더 구현체마다 다시 짜지 않습니다.
- **라운드 내부는 병렬, 라운드 간은 순차.** 같은 라운드 참가자는 서로 못 봅니다 —
  프롬프트 훈계가 아니라 `ContextPack` 에 진행 중 라운드를 담을 필드가 아예 없어서
  구조적으로 불가능합니다.

## 설치

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
```

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

`Activate.ps1` 이 실행 정책 때문에 막히면 아래를 한 번 치고 다시 하세요.
현재 창에만 적용되고 시스템 설정은 안 건드립니다.

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

**이 아래의 모든 명령은 venv 가 활성화된 상태를 가정합니다.** 활성화 없이 쓰려면
`python` 자리에 macOS/Linux 는 `.venv/bin/python`, Windows 는
`.venv\Scripts\python` 을 넣으세요.

## fake 모드로 돌려보기 (키 불필요)

```bash
python -m debate.cli models --provider fake

python -m debate.cli run --provider-override fake --topic "원격근무는 팀 생산성을 높이는가" --agent fake-a --agent fake-b --rounds 1 --fake-latency 1800,2100
```

`FakeProvider` 는 테스트 픽스처가 아니라 1급 실행 모드입니다. 병렬성 · 재시도 ·
dropout · 컨텍스트 구성은 실제 모델보다 여기서 **더 정확하게** 검증됩니다 —
재현이 되니까요.

### 병렬성 읽는 법

```
wall 2,101ms | sum(ok=2) 3,903ms | max 2,101ms | failed=0 | waves 1
```

- `sum(ok=N)` 은 **성공한 발언만** 합산합니다. 실패한 발언은 latency 가 0 이라
  합계에 섞으면 `wall > sum` 이 되어 병렬로 잘 돈 라운드가 직렬처럼 보입니다.
- `failed=0` 인 라운드에서만 다음이 성립합니다:
  `max ≤ wall < sum(ok)` → 병렬. `wall ≈ sum(ok)` → 직렬.
- `waves` = `ceil(참가자수 / 동시성)`. 동시성 3 에 참가자 5명이면 `waves 2` 가 되고
  `wall ≈ 2 × max` 입니다. **`wall ≈ max` 는 웨이브가 1일 때만 성립하는 기준입니다.**

`failed` 가 0 이 아니면 `wall` 을 병렬성 지표로 쓰지 마세요. 죽은 참가자가 재시도
백오프로 태운 시간(3회면 대략 3초)이 벽시계를 지배해서, 나머지가 아무리 잘 병렬로
돌아도 `wall > sum(ok)` 로 나옵니다:

```
wall 3,501ms | sum(ok=2) 3,302ms | max 1,801ms | failed=1 | waves 1
```

이 줄은 "직렬이었다"가 아니라 "한 명이 재시도에 3.5초를 태웠다"로 읽습니다.

## 실제 프로바이더 붙이기

```bash
cp .env.example .env      # 슬롯 3개가 **무료 팀 프리셋**으로 채워져 있습니다
```

### 무료 팀 프리셋 (Gemini + OpenRouter + Groq)

`.env.example` 의 기본값이 무료 팀입니다. 키를 `.env` 에 붙이지 않아도 됩니다 —
슬롯이 `DEBATE_PROVIDER_n_API_KEY_ENV` 로 **이미 쓰던 환경변수**를 가리킵니다.
`GEMINI_API_KEY` 를 셸에 export 했든 `.env` 에 적어 두었든 그대로 읽습니다.

```dotenv
DEBATE_PROVIDER_1_NAME=gemini-free
DEBATE_PROVIDER_1_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
DEBATE_PROVIDER_1_API_KEY=
DEBATE_PROVIDER_1_API_KEY_ENV=GEMINI_API_KEY

DEBATE_PROVIDER_2_NAME=openrouter-free
DEBATE_PROVIDER_2_BASE_URL=https://openrouter.ai/api/v1
DEBATE_PROVIDER_2_API_KEY_ENV=OPENROUTER_API_KEY

DEBATE_PROVIDER_3_NAME=groq-free
DEBATE_PROVIDER_3_BASE_URL=https://api.groq.com/openai/v1
DEBATE_PROVIDER_3_API_KEY_ENV=GROQ_API_KEY
```

| 슬롯 | base_url | 키 발급 | 무료 모델 예 |
|---|---|---|---|
| `gemini-free` | `.../v1beta/openai` | https://aistudio.google.com/apikey | `gemini-3.6-flash`, `gemini-3.5-flash-lite` |
| `openrouter-free` | `https://openrouter.ai/api/v1` | https://openrouter.ai/keys | `meta-llama/llama-3.3-70b:free` |
| `groq-free` | `https://api.groq.com/openai/v1` | https://console.groq.com/keys | `openai/gpt-oss-120b` |

`DEBATE_PROVIDER_n_API_KEY` 에 값을 직접 넣으면 환경변수보다 **우선**합니다.
가리킨 변수가 없으면 키 없는 슬롯이 될 뿐 실행 전에 죽지 않고, 그 키가 필요한
호출에서 401 로 드러납니다.

웹 UI 의 프로바이더 설정 패널에 **"무료 팀 프리셋 (Gemini + OpenRouter + Groq)"**
칩이 있습니다. 한 번 누르면 세 슬롯이 한꺼번에 들어가고, 각 슬롯의 *키 환경변수*
칸이 `GEMINI_API_KEY` 등으로 채워집니다. 저장해도 키 값은 파일에 복사되지 않고
이름만 남습니다 — 서버가 읽을 때 해석합니다.

게이트웨이 하나를 경유하지 않고 **참가자마다 다른 엔드포인트를 직접 호출**합니다.
`.env` 의 슬롯에 이름을 붙이고, 참가자가 그 이름을 참조합니다:

```yaml
# config/participants.example.yaml (무료 팀)
participants:
  - id: p1
    provider: gemini-free        # → DEBATE_PROVIDER_1_*
    model: gemini-3.6-flash
  - id: p2
    provider: openrouter-free    # → DEBATE_PROVIDER_2_*
    model: meta-llama/llama-3.3-70b:free
  - id: p3
    provider: groq-free          # → DEBATE_PROVIDER_3_*
    model: openai/gpt-oss-120b
```

```bash
python -m debate.cli models --provider gemini-free   # 모델 ID 확인
python -m debate.cli run --config config/participants.example.yaml --rounds 1
```

슬롯은 1..9 까지 스캔합니다. `.env.example` 이 3개를 보여줄 뿐 코드가 3개로
제한하지 않습니다. `API_KEY` 가 비면 `Authorization` 헤더를 아예 안 붙이므로
인증 없는 로컬 엔드포인트(vLLM · Ollama · LM Studio)도 그대로 붙습니다.

## 라이브 스모크 3단계

fake 모드는 **내 가정이 일관되는지**만 검증합니다. 실제 서버가 그 가정대로
응답하는지는 검증하지 못합니다. 어긋난다면 슬라이스 2~3 을 쌓기 **전에** 알아야
하므로, 키를 채우는 즉시 아래를 순서대로 돌리세요. 슬롯 하나만 있으면 됩니다.

### 준비 — 브라우저에서 하는 쪽이 쉽습니다

```
pip install -e ".[api]"
python -m uvicorn debate.api:app --host 127.0.0.1 --port 8000
```

http://localhost:8000 → **프로바이더 설정** 패널에서 프리셋 — 기본값인
**무료 팀 (gemini-free / openrouter-free / groq-free)** 또는 유료 `openai` — 을
고르고 키를 붙여넣으면 `.env` 가 만들어집니다. 무료 팀 칩은 세 슬롯을 한 번에
넣고 키는 환경변수 이름으로 연결합니다. 저장 전에
**연결 테스트**로 모델 목록이 실제로 오는지 확인할 수 있습니다.

PowerShell 로 `.env` 를 손으로 만들다 BOM·따옴표·한글 인코딩으로 실패하던 단계를
없애려고 만든 화면입니다. 쓰기는 **BOM 없는 UTF-8 / LF / 권한 600 / 원자적 교체**
이고, 프로바이더 슬롯 외의 줄(다른 설정·주석)은 그대로 보존합니다.

**이 화면은 로컬에서만 열립니다.** `.env` 를 쓰고 API 키를 다루므로:

- 루프백이 아닌 주소에서 온 요청은 거부합니다 (외부 IP 에서 403, 확인함).
- `X-Forwarded-For` 같은 프록시 헤더가 붙어 있으면 거부합니다. 외부에서 그 헤더로
  로컬인 척할 수는 없지만(uvicorn 이 무시합니다, 확인함), 프록시를 거친 경로는
  외부 노출 여부를 알 수 없으므로 아예 받지 않습니다.
- `DEBATE_CONFIG_UI=off` 로 완전히 끌 수 있습니다. 여러 기기에서 붙는 구성으로
  옮긴다면 반드시 끄십시오.

> 참고: "서버가 외부에 바인드됐는가"는 요청에서 알 수 없습니다. `scope["server"]`
> 는 그 연결의 로컬 소켓 주소라, `0.0.0.0` 으로 띄우고 localhost 로 접속하면
> `127.0.0.1` 로 보입니다. 그래서 바인드가 아니라 **요청 출처**를 막습니다 —
> 실제로 지켜야 할 성질은 그쪽입니다.

### 손으로 만들려면

`.env` 에 **슬롯 1개만** 채웁니다. 나머지 두 슬롯은 비워두세요 (NAME 과 BASE_URL 이
모두 비면 그냥 무시됩니다).

```bash
cp .env.example .env          # PowerShell: copy .env.example .env
```

```dotenv
DEBATE_PROVIDER_1_NAME=openai                    # 아무 이름이나. --agent 에서 이 이름을 씁니다
DEBATE_PROVIDER_1_BASE_URL=https://api.openai.com/v1
DEBATE_PROVIDER_1_API_KEY=sk-...                 # 실제 키
```

`BASE_URL` 은 **`/v1` 까지만** 씁니다. 끝 슬래시는 있어도 없어도 같습니다
(`/v1` 과 `/v1/` 모두 정상). `/chat/completions` 는 코드가 붙이므로 쓰지 마세요.

**`.env` 는 명령을 실행하는 디렉터리에서 찾습니다.** 프로젝트 루트에서 돌리세요.
못 찾으면 에러가 어느 절대 경로를 봤는지 알려줍니다.

BOM 은 신경 쓰지 않아도 됩니다. PowerShell 의 `Out-File -Encoding utf8` 은 기본으로
BOM 을 붙이는데, `.env` 를 utf-8-sig 로 읽으므로 있든 없든 동작합니다.

### 1단계 — 연결과 인증

```bash
python -m debate.cli models --provider openai
```

**통과 조건**: 모델 ID 가 한 줄에 하나씩 출력되고 종료 코드 0.

```
gpt-4o-mini
gpt-4o
...
```

여기서 나온 ID 를 그대로 2단계에 씁니다. **눈으로 본 ID 만 쓰세요** — 기억이나
문서에서 가져온 이름은 대개 틀립니다. 이 단계는 BASE_URL · 키 · 네트워크를 한 번에
확인합니다.

### 2단계 — 실제 토론 1라운드

1단계에서 확인한 ID 로 2명을 세웁니다. 같은 프로바이더를 두 번 써도 됩니다.

```
python -m debate.cli run --topic "원격근무는 팀 생산성을 높이는가" --agent openai/gpt-4o-mini --agent openai/gpt-4o --rounds 1
```

한 줄이 길어서 쪼개고 싶다면 이어쓰기 문자가 셸마다 다릅니다 — bash 는 `\`,
PowerShell 은 백틱입니다. 헷갈리면 그냥 한 줄로 쓰세요.

**통과 조건** — 네 가지가 모두 맞아야 합니다:

1. 참가자 A · B 의 **한국어** 발언이 출력됨
2. `failed=0`
3. `sum(ok=2) > wall` (병렬로 돌았다는 뜻)
4. 종료 코드 0

```
[R1] 참가자 A  (1,842ms, openai/gpt-4o-mini)
  원격근무의 생산성 효과를 측정하려면 먼저 ...

wall 2,118ms | sum(ok=2) 3,946ms | max 2,104ms | failed=0 | waves 1
[cost] calls=2  in=1,240  out=812  $0.0000  (가격 미상: ... — 0 으로 계상)
```

발언 안에 모델명·벤더명이 새어 나오는지도 같이 봐주세요. 있으면 그대로 알려주시면
슬라이스 2 의 스크럽 규칙에 반영합니다.

### 3단계 — 토큰 집계가 진짜인지

2단계 출력의 `[cost]` 줄만 다시 봅니다.

**통과 조건**: `in=` 과 `out=` 이 **둘 다 0 이 아님**.

일부 엔드포인트는 응답에 `usage` 를 담지 않습니다. 그러면 호출은 성공하고 종료 코드도
0 인데 토큰만 0 으로 집계됩니다 — **비용 추적이 조용히 죽는 유일한 경로**라서 따로
확인합니다. 0 이면 CLI 가 이렇게 경고합니다:

```
힌트: 호출은 성공했는데 토큰이 0 입니다. ...
```

이게 뜨면 슬라이스 3 의 견적·원장 설계를 바꿔야 하니 **반드시 알려주세요.**

`가격 미상` 경고는 정상입니다 — `config/pricing.yaml` 이 아직 비어 있어서 그렇습니다.
3단계에서 확인한 실제 모델 ID 로 채우면 사라집니다.

### 발언이 잘리거나 이상할 때 — 원본 응답 받기

응답 파싱이 의심되면 원본 JSON 을 파일로 남겨서 보세요. 잘림이 모델 쪽인지
파싱 쪽인지는 원본을 봐야만 갈립니다.

```
python -m debate.cli run --topic "..." --agent gemini/<ID> --agent gemini/<ID> --rounds 1 --dump-raw ./raw
```

`./raw/01-*.json` 에 보낸 메시지와 받은 JSON 본문이 그대로 들어갑니다.
**요청 헤더는 저장하지 않습니다** — `Authorization` 이 파일에 남지 않게 하려는
것이라, 덤프를 그대로 공유해도 키는 새지 않습니다.

각 발언 아래에 `└ N자 / finish_reason=...` 이 항상 찍힙니다. 읽는 법:

| finish_reason | 뜻 |
|---|---|
| `'stop'` | 모델이 스스로 끝냈습니다. 짧다면 그건 모델의 선택입니다 |
| `'length'` | **예산에서 잘렸습니다.** `DEBATE_MAX_OUTPUT_TOKENS` 를 올리세요 |
| `None` | 엔드포인트가 이 필드를 안 줍니다. 잘림 여부를 알 수 없습니다 |

본문이 비어 있으면 성공으로 통과시키지 않고 실패로 처리합니다. 빈 발언을
그냥 두면 Judge 가 그걸 "논거 없음"으로 채점해서 결과가 조용히 망가집니다.

### 실패했을 때

`FatalError` 는 **재시도로 해결되지 않는 설정 문제**입니다. 참가자 단위로 격리되기
때문에 헤드라인이 `aborted_insufficient_participants` (종료 코드 1) 로 나오지만,
진짜 원인은 각 참가자 줄의 `── 실패:` 뒤에 있습니다. CLI 도 힌트를 같이 띄웁니다.

| 증상 | 원인 | 조치 |
|---|---|---|
| `FatalError: 401` | `API_KEY` 가 틀렸거나 비었음 | 키 재발급/재확인. 앞뒤 공백·따옴표 주의 |
| `FatalError: 403` | 키는 맞지만 해당 모델 권한 없음 | 콘솔에서 모델 접근 권한 확인 |
| `FatalError: 404` + `model ... does not exist` | 모델 ID 오타 | 1단계 출력에서 그대로 복사 |
| `FatalError: 404` + 그 외 | `BASE_URL` 에 `/v1` 누락 | `https://host/v1` 형태로 수정 |
| 요청이 `/v1/chat/completions/chat/completions` 로 감 | `BASE_URL` 에 `/chat/completions` 를 포함시킴 | `/v1` 까지만 남기기 |
| `프로바이더를 찾을 수 없습니다` + `사용 가능: <없음>` + `이 경로에 파일이 없습니다` | 프로젝트 루트가 아닌 곳에서 실행 | 에러가 찍은 경로에 `.env` 를 두거나 루트에서 실행 |
| `프로바이더를 찾을 수 없습니다` + `사용 가능: gemini` | `--agent` 의 이름 ≠ `DEBATE_PROVIDER_*_NAME` | 두 값을 일치시키기 (에러가 인식된 이름을 보여줍니다) |
| `RetryableError: 3회 시도 모두 실패` + `429` | 레이트리밋 | `--max-concurrency 1` 로 재시도 |
| `in=0 out=0` 인데 성공 | 엔드포인트가 `usage` 미제공 | 보고 필요 (위 3단계 참조) |

`ConfigError`(종료 코드 2) 는 **LLM 을 한 번도 부르기 전에** 납니다. 과금되지 않습니다.

## 키 취급

- `.env` 는 `.gitignore` 에 있습니다. 커밋되지 않습니다.
- 키는 `SecretStr` 이고 `ProviderSlot.__repr__` 이 재정의돼 있어 로그·트레이스백에
  찍히지 않습니다 (`test_api_key_never_appears_in_repr`).
- 슬라이스 4의 API 응답에도 키·`base_url` 이 나가지 않습니다.

## 비용

- 단가는 `config/pricing.yaml`. **가격 미상 모델은 0 으로 계상하고 경고만 냅니다 —
  절대 죽지 않습니다.**
- 가격표에 `0` 이라고 적힌 것(= 무료임을 앎)과 표에 없는 것(= 모름)은 구분됩니다.
  후자만 `가격 미상` 으로 경고합니다.
- 한국어 토큰 추정 계수 `DEBATE_KO_TOKENS_PER_CHAR` 는 **견적 전용**입니다.
  원장에 남는 실사용량은 언제나 API 응답의 `usage` 라서 계수가 틀려도 기록은 정확합니다.
  2026-09 Gemini 라이브 실측으로 보정했습니다(172~319 토큰 / 250~450자 → 0.71).
  다른 벤더를 붙이면 토크나이저가 달라지므로 다시 재야 합니다.

## 참가자에게 입장을 주십시오 — 안 주면 수렴합니다

웹 UI 에서는 드롭다운으로 고릅니다 — 프로바이더를 고르면 그 슬롯의 `/models` 를
불러와 모델 목록을 채우고, 입장은 찬성/반대/중립/직접입력, 페르소나는 자유 입력입니다.
목록을 못 불러오면 그 자리에서 직접 입력으로 떨어집니다.

**채팅 불가로 보이는 모델은 숨기지 않고 아래 그룹으로 내립니다.** 프로바이더의
`/models` 는 용도를 알려주지 않아서, Groq 만 해도 음성인식·음성합성·프롬프트
필터·안전성 분류를 채팅 모델과 한 목록에 섞어 돌려줍니다(실제로 `whisper` 를
심판으로 골라 400 `does not support chat completions` 를 받았습니다).

숨기지 않는 이유는 **완벽한 필터가 불가능**하기 때문입니다. 패턴 표에 없는 새
모델이 계속 나오는데 목록에서 빼버리면 그걸 쓸 수 없게 됩니다. 모르는 모델은
채팅으로 간주하는 쪽이 안전한 기본값입니다 — 틀려도 400 한 번이면 드러나고,
그 실패는 판정 실패로 표시되며 토론 기록은 보존됩니다.

**Judge 를 고르는 시점에 계열이 표시됩니다.** 참가자와 같은 모델이면 "실행이
거부됩니다", 같은 계열이면 "자기편애가 점수에 남을 수 있습니다", 다르면 계열
이름을 보여줍니다. 실행이 끝난 뒤에 알면 이미 그 점수로 채점이 끝난 뒤입니다.

CLI 와 "직접 입력" 모드는 한 줄에 한 명, `provider/model | 입장 | 페르소나`.
뒤 두 칸은 선택입니다.

```
gemini/gemini-3.5-flash-lite | 찬성 | 데이터와 측정 방법을 중시하는 실증주의자
gemini/gemini-3.5-flash-lite | 반대 | 조직 문화와 암묵지 전수를 중시하는 현장주의자
openrouter/meta-llama/llama-3.3-70b:free | 중립 | 비용을 따지는 회의주의자
```

CLI 도 같은 형식입니다:

```
python -m debate.cli run --topic "..."   --agent 'gemini/x | 찬성 | 실증주의자' --agent 'gemini/y | 반대 | 현장주의자'
```

구분자가 `:` 가 아니라 **`|`** 인 이유는 모델 ID 에 콜론이 들어가기 때문입니다 —
OpenRouter 무료 모델이 `...:free` 로 끝납니다.

입장은 **각자의 헤더에만** 들어갑니다. 남의 입장이 보이면 그걸 겨냥해 말하게 되고
라운드 내 블라인드가 무의미해집니다.

### 왜 입장이 필요한가

같은 모델 2명을 입장 없이 돌리면 **둘 다 같은 편이 됩니다.** 라이브에서 R2 에
반박 대신 상대의 인용과 사례를 그대로 가져다 자기 주장을 강화했습니다.

모델 탓이 아니라 프롬프트 탓이었습니다. 예전 R2 지시는 "제2라운드 발언을
작성하십시오"가 전부였습니다. 반박을 요구하는 문장이 어디에도 없었으니, 직전
라운드 전문은 반박 대상이 아니라 **재료**로 읽힙니다. 같은 모델·같은 페르소나·
입장 없음이면 이어쓰기가 가장 자연스러운 완성입니다.

지금은 라운드마다 목적이 명시됩니다:

- **R1** — 입장을 밝히고, 반대편의 가장 유력한 반론을 스스로 짚고 답하기
- **R2+** — 생각이 다른 주장 하나를 지목해 반박. 상대 근거를 그대로 재사용 금지.
  정말 동의하면 동의한다고 **명시**하고 남는 쟁점을 드러내기

동의 자체를 막지는 않습니다. 막으면 억지 반대를 만들 뿐입니다.

### 입장 없이 돌리면 — 실측 두 가지

입장을 지정하지 않으면 둘 다 일어납니다:

1. **수렴** — R1 에서 같은 편이 되고 근거까지 거의 같아집니다.
2. **입장 교대** — R2 에서 반박은 하는데, 자기 R1 주장을 스스로 반박하며
   반대편으로 넘어갑니다. 토론이 아니라 독백 교대입니다.

반박 지시만으로 2번은 안 잡힙니다. 그래서 R2+ 에 입장 유지를 넣었습니다:

> 제1라운드에서 취한 입장을 유지하십시오. 생각이 바뀌었다면 **무엇이 당신을
> 설득했는지 명시하고** 바꾸십시오. 말없이 반대편으로 넘어가면 토론이 아니라
> 독백 교대가 됩니다.

입장 변경을 금지하지 않고 **숨기지 못하게** 합니다 — 동의를 다루는 방식과 같습니다.

**입장 자동 배정은 넣지 않았습니다.** 모델이 지지하지 않는 입장을 강제하면
역할극이 되고, 결과를 판단 근거로 쓸 수 없게 됩니다.

**반박이 없으면 Judge 도 망가집니다.** 루브릭에 `반박` 항목이 있고 `dissent` 를
반드시 채우게 되어 있어서, 실제 반박이 하나도 없으면 심판이 아무도 제기하지 않은
반론을 지어냅니다. 라이브에서 그렇게 나왔습니다.

## 판정과 비용

```
python -m debate.cli estimate --config config/participants.yaml --judge gemini/<ID>
python -m debate.cli run --config config/participants.yaml --judge gemini/<ID>
```

`estimate` 는 **LLM 을 한 번도 부르지 않습니다** (`llm_calls_made = 0`). 비용을
보고 시작 여부를 정하라고 생성과 실행이 나뉘어 있습니다. 견적은 **범위**로
나옵니다 — 출력 길이를 모르는데 단일 숫자를 내면 그건 거짓말입니다.

Judge 는 **참가자와 같은 모델이면 실행 전에 거부합니다**(`ConfigError`, 과금 0).
모델이 부족하면 `--allow-judge-overlap` 으로 명시적으로 허용할 수 있습니다.

루브릭은 5축입니다: **근거 · 논리 · 반박 · 명료성 · 일관성**.

`일관성` 은 나중에 추가했습니다. 4축만으로는 라운드마다 입장을 갈아타는 참가자를
못 잡습니다 — 실측에서 자기 R1 주장을 R2 에서 반박한 참가자들이 반박 9/8점을
받았습니다. 형식적으로는 반박 구조를 갖췄으니 그 점수가 맞고, 그래서 축이 더
필요했습니다. 설득당해 입장을 바꾼 것은 감점하지 않습니다.

편향 대응 두 가지가 들어가 있습니다:

- **자기편애** — Judge 모델을 참가자 풀에서 배제. 발언은 익명 라벨로만 전달.
- **위치 편향** — LLM 심판은 먼저/나중에 제시된 쪽을 우대하므로, 라운드마다
  제시 순서를 섞습니다.

### 산문의 점수는 믿지 마십시오 — 표가 정답입니다

심판이 결론 산문에서 합계를 **다시 계산하다 틀립니다.** 실측에서 합계 40 인
참가자를 "23점으로 소폭 앞섰다"고 썼습니다. 점수 필드 자체는 정확했고, 산문만
틀렸습니다.

두 겹으로 다룹니다:

- 프롬프트가 **conclusion·dissent 에 합계를 쓰지 말라**고 지시합니다. 점수는
  rubric 에 이미 있고 표로 제시되므로, 산문은 "무엇으로 앞섰는지"를 말로만
  씁니다.
- 그래도 쓰면 **검증이 잡습니다.** 산문의 `N점` 이 실제 합계 어느 것과도 다르면
  표시합니다. 축 점수 범위(0~10) 안의 숫자("8점대로 고르게")는 합계 주장이
  아니므로 넘어가고, `점` 이 붙지 않은 숫자(백분율 13%, 연도 2020년)도
  건드리지 않습니다 — 오탐이 나면 경고가 노이즈가 되고, 노이즈가 되면 진짜
  경고도 같이 무시됩니다.

금지만으로는 부족합니다. 지켰는지 알려면 결국 검사해야 하고, 검사만 하면 원인이
줄지 않습니다.

Judge 는 참가자 수와 무관하게 **단일 패스**입니다. 대신 `prompt_tokens` 와
`finish_reason` 을 기록해서 실제로 잘리는 시점을 관측만 합니다 — 5명에서 잘리는
게 확인되면 그때 map-reduce 로 가릅니다.

## 합의 수렴 모드 — `--consensus`

기본값은 **대립**(adversarial, 승자를 가림)입니다. `--consensus` 를 주면 토론의
목적이 승자가 아니라 **받아들일 수 있는 합의안**이 됩니다.

매 라운드가 끝나면 각 참가자가 발언 끝에 붙인 판단 블록을 읽습니다.

```
[합의 판단] AGREE 또는 COUNTER
[합의안] ...
[잔여 이견] ... (없으면 "없음")
```

- 전원 동의(또는 `--consensus-quorum` 정족수)에 닿으면 **그 라운드에서 끝냅니다.**
  이미 합의한 안을 다음 라운드에서 서로 공격하게 만들지 않습니다.
- 판단 블록을 쓰지 않은 참가자는 `unknown` 으로 세고 **동의로 치지 않습니다.**
  형식을 무시한 모델이 합의를 만들어 내는 것이 이 기능의 가장 나쁜 실패입니다.
- 최대 라운드까지 미합의면 **최종 절충안**과 남은 이견으로 마감합니다. `--judge`
  를 주면 그 모델이 절충안을 쓰고(`finisher=judge`), 없으면 사회자 모델이
  씁니다(`finisher=moderator`).
- 합의문 작성 호출은 토론 전체에 **한 번**입니다. 라운드마다 부르지 않으므로 무료
  티어에서 호출 수가 거의 늘지 않습니다. 그 한 번이 429 로 실패하면 표에서
  기계적으로 정리하고(`finisher=votes`) 경고를 남깁니다 — 토론 기록은 잃지
  않습니다.

```bash
python -m debate.cli run --consensus --rounds 4 \
  --topic "원격근무는 팀 생산성을 높이는가" \
  --agent "gemini-free/gemini-3.6-flash | 찬성" \
  --agent "openrouter-free/meta-llama/llama-3.3-70b:free | 반대"

# 3명 중 2명이면 마감 (소수 이견은 남깁니다)
python -m debate.cli run --consensus --consensus-quorum 0.66 ...
```

API 는 `POST /debates` 에 `"mode": "consensus"`, `"consensus_quorum": 1.0` 을
실어 보냅니다. 웹 UI 에는 `방식` 선택과 `합의 정족수` 칸이 있고, 합의 결과는
`합의 결과` 패널에 그려집니다.

SSE 이벤트:

| type | 내용 |
|---|---|
| `consensus_check` | 라운드별 판정 — `agree / counter / unknown / total / needed / threshold / reached` 와 참가자별 표 |
| `consensus_reached` | 합의로 조기 종료. `summary`, `agreed_points`, `remaining_dissents`, `finisher` |
| `debate_completed` | 미합의로 끝난 경우 `consensus` 에 절충안이 함께 실립니다 |

`consensus_reached` 는 **도달했을 때만** 나갑니다. 이름이 '도달'인데 미도달
결과를 실으면 화면이 거짓말을 하므로, 절충안은 `debate_completed` 로 갑니다.

합의 모드에서는 **승자 채점을 하지 않습니다.** 결과가 판정이 아니라 합의안이기
때문입니다(`--judge` 는 절충안 작성자로 쓰입니다). 저장은 `consensus` 표에
`reached · round_no · summary · agreed_points · remaining_dissents ·
finisher · finisher_model · votes` 로 들어가고, `debate export` 세 형식 모두
이 표를 읽습니다.

## 저장된 기록 보기

`data/debates.db` (sqlite). `sqlite3` CLI 가 없으면 파이썬으로 보면 됩니다:

```python
import sqlite3
c = sqlite3.connect("data/debates.db"); c.row_factory = sqlite3.Row

# 익명화 검증 — Judge 에게 실제로 보낸 프롬프트를 그대로 검사
prompt = c.execute("select judge_prompt from verdicts").fetchone()[0]
models = [r[0] for r in c.execute("select distinct model from participants")]
print([m for m in models if m in prompt])      # [] 여야 정상

# 라벨 -> 모델 매핑 (DB 에만 있고 프롬프트에는 없음)
print(dict(c.execute("select anon_label, model from participants")))

# 용도별 · 라운드별 비용
for r in c.execute("select purpose, count(*), sum(in_tok), sum(out_tok)"
                   " from llm_calls group by purpose"):
    print(tuple(r))
```

재개(resume)는 지원하지 않습니다. 사후 기록만 필요하다는 결정에 따라 체크포인트
없이 완료 시점에 한 번 씁니다.

합의 모드로 돌린 토론은 `verdict` 대신 `consensus` 표에 결과가 들어갑니다:

```python
for r in c.execute("select reached, round_no, summary, finisher from consensus"):
    print(tuple(r))
print(c.execute("select agreed_points, remaining_dissents from consensus").fetchall())
```

### 내보내기 — `debate export`

끝난 토론을 다시 읽거나 다른 도구로 넘기려면 `export` 를 씁니다. **LLM 호출도,
DB 쓰기도 없습니다**(`mode=ro` 로 엽니다).

```bash
python -m debate.cli export d_8ca5f6                     # md (기본)
python -m debate.cli export d_8ca5f6 --out report.md     # 파일로
python -m debate.cli export d_8ca5f6 --format json       # 구조화 (발언 전문 포함)
python -m debate.cli export d_8ca5f6 --format dopi-done --task-id DEBATE-20261209-01
```

| 형식 | 내용 |
|---|---|
| `md` | 승자·차이·결론(또는 **합의 결과**), 쟁점별 점수, 루브릭 합계, 참가자별 R1 입론과 마지막 라운드, 라운드 지표, 경고 |
| `dopi-done` | DOBBY OS `dopi-bridge.cjs` 가 파싱하는 `[DOPI-DONE]` 블록. Slack 발송은 하지 않습니다 — 게시까지 하려면 `debate slack-run --post` |
| `json` | 위 전부 + 발언 전문·비용. 다른 도구가 읽는 형식 |

합의 모드 기록은 `verdict` 대신 `consensus` 표에서 읽습니다. md 는 "합의 결과"
절에 합의문·합의된 항목·남은 이견·참가자별 표를 쓰고, `dopi-done` 은
`합의 도달 — …` 또는 `최대 R3 라운드까지 미합의 — 최종 절충안: …` 으로 한 줄을
만들며, json 은 `consensus` 키(인계 도구가 쓰는 `consensus_summary` 도 같은
값으로 함께)를 냅니다. 합의 표가 없는 예전 DB 도 그대로
열립니다(그때는 `consensus: null`).

`dopi-done` 은 **브리지의 실제 파서**를 기준으로 맞춰져 있습니다. 필드 이름이
`README` 규약 문구와 다른 부분이 하나 있습니다:

- 결과 줄은 `• 결과:` 입니다. 브리지의 별칭표(`FIELD_ALIASES`)가 `결과`·`산출물`·
  `완료내용`·`회신` 만 `result` 로 보기 때문에, `• 결과 요약:` 으로 쓰면
  `missing_result` 로 **무효**가 됩니다.
- `• 증거:` 는 별칭표에 없는 줄이라 브리지가 `extras` 로 담고 무시합니다.
  원장 패치에는 영향이 없고, 기록을 읽는 사람에게만 의미가 있습니다.
- `--task-id` 는 브리지의 업무 ID 정규식(`^[A-Za-z][A-Za-z0-9]*(-[A-Za-z0-9]+){1,6}$`)
  으로 **보내기 전에** 검증합니다. 기본값은 `DEBATE-<토론ID 꼬리>`.
- `--status` 기본값은 `잠정 산출물 · 증거 대조 대기`(브리지 기본값과 같음). 원장
  어휘가 아닌 값은 막지 않고 경고만 합니다 — 브리지도 경고만 하기 때문입니다.

## Slack 안건 자동 브리지 — `debate slack-run`

채널에 `[안건] …` 이라고 한 줄 쓰면, 그 안건으로 **합의 수렴 토론**을 돌려 결과를
그 메시지의 **스레드**에 답합니다. 사람이 읽는 요약과, DOBBY OS 업무 원장으로
넘길 `[DOPI-DONE]` 블록(옵션)이 한 메시지에 들어갑니다.

```bash
# 1) 파일 입력 · 토큰 없이 리허설 (가장 먼저 이걸로 확인)
python -m debate.cli slack-run \
  --input config/slack_agendas.example.json --fake --fake-latency 1 \
  --emit-dopi-done --db data/debates.db

# 2) 실모델로, 게시는 하지 않고 회신문만 확인
python -m debate.cli slack-run --channel C0CPX0X7BAL --limit 50

# 3) 실제로 스레드에 게시 + 원장 블록
python -m debate.cli slack-run --channel C0CPX0X7BAL --post --emit-dopi-done
```

| 옵션 | 뜻 |
|---|---|
| `--input JSON` | Slack 메시지 JSON 파일(`-` 는 표준입력). 배열, `{"messages": [...]}`, `conversations.history` 응답 셋 다 받습니다. 토큰 불필요 |
| `--channel ID` | `SLACK_BOT_TOKEN` 으로 그 채널의 최근 메시지를 읽습니다 (`--limit`, `--oldest`) |
| `--post` | `chat.postMessage` 로 안건 메시지의 스레드에 게시. **없으면 dry-run** |
| `--fake` / `--fake-latency` | 실호출 없이 결정론적 fake 로 리허설. 로스터가 없으면 무료 프리셋 모델 이름 셋을 씁니다 |
| `--rounds` / `--quorum` | 라운드 상한(기본 3) / 합의 정족수(기본 1.0 = 전원) |
| `--config` / `--agent` | 참가자 로스터. 기본은 `config/participants.yaml` |
| `--emit-dopi-done` | `[DOPI-DONE]` 블록을 회신문 끝에 붙입니다 (`--task-id`, `--status`) |
| `--retry-failed` | 이전에 실패로 기록된 안건만 다시 실행 |
| `--max-agendas` | 한 실행에서 처리할 안건 수 상한(기본 5). 남은 건 다음 실행 몫 |
| `--out JSON` | 만든 회신 페이로드를 파일로 저장 |

### 안건으로 인정하는 것

`[안건]` 또는 `[DEBATE]` 가 **문장 첫머리**에 와야 합니다. 본문 중간에 스친 단어는
안건이 아닙니다 — 대화가 통째로 토론 주제가 되면 안 되기 때문입니다. Slack 글쓰기에
흔한 앞 장식(`*[안건]*`, `> [안건]`, `<@U…> [안건]`, `[안건]:`)은 건너뜁니다.
표식만 있고 내용이 없으면 안건이 아닙니다.

### 두 번 돌지 않습니다

`slack_agendas` 표(`data/debates.db`)에 `(channel_id, message_ts)` 를 기본키로
두고, 토론을 **시작하기 전에** `running` 으로 선점합니다. 끝난 뒤에 기록하면 그
사이에 죽었을 때 같은 안건으로 또 돌고 스레드에 답이 두 번 달립니다.

| status | 다음 실행에서 |
|---|---|
| `running` | 건너뜁니다 (도중에 멈춘 흔적 — 장부를 보고 정리해야 합니다) |
| `dry_run` / `posted` | 건너뜁니다 |
| `failed` | 건너뜁니다. `--retry-failed` 를 주면 다시 잡습니다 |

```python
import sqlite3
c = sqlite3.connect("data/debates.db"); c.row_factory = sqlite3.Row
for r in c.execute("select message_ts, status, debate_id, note from slack_agendas"
                   " order by created_at"):
    print(dict(r))
```

### 회신문의 모양

```
*[AI 합의 토론] 2027 후쿠오카 료칸 캐리어 처리 방식 결정*
합의 도달 · R2 · 동의 3/3 · 정리 moderator (`gemini-3.6-flash`)
• 합의문 — …
• 합의된 항목
    ◦ …
*참가자별 표*
• 참가자 A (`gemini-free/gemini-3.6-flash`) — 동의
    ↳ 합의안 — …

[DOPI-DONE] AI Debate Room 판정 리포트 — …
• 업무 ID: DEBATE-9c602e
• 상태: 잠정 산출물 · 증거 대조 대기
• 결과: 「…」 합의 도달 — … · R2 · 동의 3/3 · 토론 ID d_9c602e
• 증거: 토론 ID d_9c602e · 라운드 2 · 발언 6건 · 합의 도달 R2
```

사람용 요약은 **콜론이 아니라 줄표(—)** 로 씁니다. `dopi-bridge.cjs` 의
`parseFields` 는 메시지의 **모든 줄**에서 `이름: 값` 을 읽으므로, 요약에
`• 상태: 합의 도달` 한 줄만 있어도 뒤의 `• 상태: 잠정 산출물 …` 과 합쳐져 원장에
`합의 도달 잠정 산출물 …` 이 들어갑니다. 그래서 요약을 이렇게 쓰고 테스트가
지킵니다(`test_human_lines_do_not_look_like_ledger_fields`,
`test_whole_message_parses_with_only_the_intended_fields`).

`[DOPI-DONE]` 블록은 `debate export --format dopi-done` 과 **같은 함수**가 만듭니다.
길이 제한에 걸리면 줄어드는 쪽은 요약이고, 블록은 절대 잘리지 않습니다 — 잘린
블록은 원장에서 무효이기 때문입니다. 업무 ID는 기본 `DEBATE-<토론 ID 꼬리>` 이고
(`d_9c602e` → `DEBATE-9c602e`), 브리지의 정규식으로 보내기 전에 검증합니다.

회신문은 `[AI 합의 토론]` 으로 시작합니다. `[안건]` 으로 시작하면 다음 실행이 자기
회신을 새 안건으로 읽습니다.

### Slack 봇 준비

1. Slack 앱에 **Bot Token Scopes** `channels:history`(공개 채널 읽기),
   `chat:write`(게시)를 넣습니다. 비공개 채널이면 `groups:history`.
2. 워크스페이스에 설치하고 `xoxb-…` 토큰을 `.env` 의 `SLACK_BOT_TOKEN` 에 넣습니다.
3. 봇을 채널에 초대합니다 — `/invite @봇` (`not_in_channel` 이 나면 이 단계입니다).

권한이 모자라면 `missing_scope`, 토큰이 틀리면 `invalid_auth` 로 **이유를 문장으로**
알려 줍니다. 토큰은 로그·예외 메시지에 찍지 않습니다.

### DOBBY OS 와 이어 붙이기

`--emit-dopi-done` 이 만드는 블록은 `dobby-os/dopi-bridge.cjs` 가 그대로 파싱합니다.
실제 파싱을 손으로 확인하려면 (Node 가 있는 쪽에서):

```bash
printf '%s' '{"messages":[{"channel":"C0CPX0X7BAL","ts":"1.1","text":"<회신문 붙여넣기>"}]}' \
  | node dopi-bridge.cjs
```

`"ok": true` 와 `patches` 안의 `업무 ID` 가 나오면 원장에 쓸 수 있는 회신입니다.

## 웹 UI

```
pip install -e ".[api]"
python -m debate.cli serve            # DEBATE_HOST/PORT 를 읽습니다 (기본 127.0.0.1:8000)
python -m uvicorn debate.api:app --port 8000   # 동등하지만 DEBATE_HOST 는 안 읽습니다
```

http://localhost:8000 — 단일 HTML, 빌드 도구 없음.

상단의 **방식**에서 `대립 — 승자 판정` / `합의 — 합의안 도출` 을 고릅니다. 합의
모드에서는 `합의 정족수`(1.0 = 전원)가 함께 보이고, 결과는 판정 패널 대신
**합의 결과** 패널(합의문·합의된 항목·남은 이견·참가자별 표)에 그려집니다.
대립 모드에서는 그 칸이 비활성됩니다 — 쓰이지 않는 값을 보여주지 않습니다.

다른 기기에서 열려면 [다른 기기에서 쓰기 (Tailscale)](#다른-기기에서-쓰기-tailscale) 을 보십시오.

| 엔드포인트 | 하는 일 |
|---|---|
| `POST /debates` | 생성 = 견적. **LLM 호출 0회** |
| `POST /debates/{id}/start` | 실행 시작 (백그라운드 태스크) |
| `GET /debates/{id}/stream` | SSE. 접속 시 지난 이벤트를 먼저 재생 |
| `POST /debates/{id}/directive` | 라운드 사이 지시 투입 |
| `POST /debates/{id}/proceed` | 기다리지 않고 바로 진행 |

키·`base_url` 은 어떤 응답에도 나가지 않습니다. `GET /providers` 는 이름만 줍니다.

### 느린 참가자를 기다리는 동안 화면에 보이는 것

참가자 카드는 네 상태를 구분합니다. `RoundStarted` 의 활성 목록과 별개로
`utterance_started` 가 **세마포어를 얻은 뒤에** 나가므로, 동시성 3에 참가자 5명이면
3명은 "말하는 중", 2명은 "차례 대기"로 갈립니다.

```
참가자 A  [말하는 중]  0.5초 경과      ← 0.1초마다 갱신되는 타이머
참가자 B  [완료]      0.2초 · 122tok
참가자 C  [말하는 중]  0.5초 경과
```

상단 지표는 **항상** 보입니다(sticky). 무료 티어에서는 금액이 0이라
**요청 수와 총 토큰을 주 지표로 크게** 놓고, 금액은 `$0 (무료)` 로 작게 씁니다.

## 사람의 개입

라운드 사이에 지시를 넣습니다. 게이트가 열리면 카운트다운과 함께 입력창이 뜨고,
`지시 보내고 진행` 또는 `지시 없이 바로 진행` 으로 즉시 재개할 수 있습니다.

- **1회용** — 지정된 라운드에만 들어가고, 이후에는 요약본에 흔적 한 줄로만 남습니다.
- **전체 브로드캐스트** — 모든 참가자가 같은 지시를 봅니다.
- **스크럽을 통과합니다** — 지시문에 모델명을 쓰면 그게 Judge 프롬프트까지 흘러갑니다.
- **타임아웃은 실패가 아니라 진행** — 아무도 안 들어오면 지시 없이 다음 라운드로.

`gate_timeout_s: 0` 이면 대기 자체를 하지 않습니다 — **무한 대기가 아닙니다.**
API 기본값은 0 이고, 사람이 끼어들 시간은 웹 UI 의 `개입 대기(초)` 에서 정합니다
(기본 300초). UI 는 이 값을 항상 실어 보내므로 API 기본값의 영향을 받지 않습니다.

기다리는 동안 할 일이 없으면 `지시 없이 바로 진행` 으로 즉시 끊을 수 있어서,
300초가 "매 라운드 5분 손해"가 되지는 않습니다. 버튼이 DOM 에 있다는 게 동작한다는
뜻은 아니라서 실제로 눌러서 쟀습니다: 390px 에서 게이트가 300초 카운트다운으로 열린
상태에서 누르니 **0.06초 만에** `round_started R2` 가 찍혔습니다(`POST /proceed`
→ `HttpGate.proceed`).

### 브라우저를 닫으면 — 실측 결과

**토론은 날아가지 않습니다.** 실행은 서버의 백그라운드 태스크라 SSE 연결과 수명이
분리돼 있습니다. 게이트가 열린 순간(가장 위험한 시점)에 연결을 끊고 측정한 결과:

```
 4.0초: 게이트 열림 → 연결 끊음
23.2초: 서버 상태 = completed (닫은 뒤 19.1초 더 진행)
        sqlite: status=completed rounds=3 발언=6 판정=1
        재접속 시 26개 이벤트 재생 (끊기 전 본 것 9개)
```

`?id=<debate_id>` 로 다시 열면 버퍼된 이벤트가 재생돼 화면이 복구됩니다.

### 재연결이 화면을 망가뜨리지 않는 이유

EventSource 는 **정상 종료를 포함해 연결이 닫히면 자동으로 다시 붙습니다.** 그래서
스트림을 그냥 닫아두면 3초마다 재접속이 일어나고, 서버가 버퍼를 처음부터 재생해
화면이 무한히 중복 누적됩니다. 실측에서 20회 재연결에 발언이 9개 → 36개로 불어났습니다.

두 겹으로 막습니다:

- **서버** — 이벤트마다 `id: <seq>` 를 붙입니다. 브라우저는 재연결 시 그 값을
  `Last-Event-ID` 헤더로 돌려주고, 서버는 **그 이후만** 보냅니다. 헤더가 없으면
  (새 탭·새로고침) 전체를 재생합니다 — DOM 이 비어 있으니 전부 필요합니다.
  EventSource 가 자동 재연결일 때만 헤더를 붙이므로 이 구분은 공짜로 얻어집니다.
- **클라이언트** — 마지막으로 그린 `seq` 를 기억하고 그 이하는 무시합니다.
  서버가 실수로 다시 보내도 화면은 멱등합니다. 그리고 `finished` 를 받으면
  `es.close()` 로 재연결 자체를 끊습니다.

게이트 대기(최대 120초) 중에는 15초마다 keepalive 주석을 보내 연결을 유지합니다 —
45초 무응답 구간에서 재연결 0회를 확인했습니다.

### 어떤 단계가 실패해도 스트림은 닫힙니다

`finished` 가 안 나가면 EventSource 는 끊긴 줄 알고 영원히 재연결합니다. 그래서
종료 절차(`DebateSession.finalize`)는 각 단계를 따로 감싸고, 저장이 터지든
판정이 터지든 **finished 는 반드시 방출합니다.**

| 실패 | 화면에 보이는 것 |
|---|---|
| 심판 무응답·오류 | `판정을 받지 못했습니다` + 사유, 상태줄에 `· 판정 실패` |
| 기록 저장 실패 | 상태줄에 `· 저장 실패`, 로그에 사유 |
| 참가자 전원 실패 | `종료 — 중단 — 생존 참가자 부족` |

`finished` 는 **토론의 실제 결과**를 싣습니다. 세션 상태(`run_status`)는 "run() 이
예외 없이 끝났다"는 뜻일 뿐이라, 그것만 쓰면 전원 죽어 중단된 토론도 `완료` 로
보입니다.

심판에는 별도 시한(`DEBATE_JUDGE_TIMEOUT_S`, 기본 300초)이 걸립니다. 재시도
예산은 기본값에서 6분인데, 그동안 아무 이벤트도 안 나가면 화면은 멈춘 것과
구분되지 않습니다. 기다리는 동안 화면에는 **판정 중 + 경과 시간**이 돕니다.

### 판정이 잘리는 문제

라이브에서 심판 출력이 JSON 중간에서 끊겼습니다. 형식 문제가 아니라 **출력 토큰
부족**이었습니다. 내용만 따지면 쟁점 4개·참가자 2명에 1,000 토큰 남짓인데 4,096 을
주고도 모자랐는데, 사고 과정을 출력 예산에서 함께 쓰는 모델로 보입니다 — 같은
실행에서 참가자는 2초, 심판은 3~4분 걸렸습니다.

- 예산은 `judge.required_output_tokens()` 가 계산합니다: **사고 몫(고정 6,000) +
  내용 몫(쟁점·참가자 수에 비례) × 1.5**. 사고 몫을 배수로 처리하면 쟁점이 적을
  때 모자라고 많을 때 과합니다. `DEBATE_JUDGE_MAX_TOKENS` 로 덮어쓸 수 있습니다.
- 프롬프트가 reasoning 을 **쟁점당 2~3문장(120자)** 으로 묶고, conclusion·dissent
  도 같게 제한합니다.
- 길이 때문에 잘렸으면 복구 시도가 **예산을 2배로 늘리면서 동시에 더 짧게 쓰라고**
  지시합니다. 예산만 올리면 장황한 모델은 늘어난 만큼 더 쓰고, 지시만 하면 이미
  모자란 예산이 그대로입니다. 잘린 본문은 되돌려 보내지 않습니다 — 예산만 먹습니다.
- **잘림과 형식 오류를 구분해서 표시합니다.** 둘을 "파싱 실패"로 묶으면 예산
  문제를 프롬프트 문제로 오해합니다.

**진짜 위험은 서버 프로세스가 죽는 경우입니다.** 체크포인트가 없어서 진행분이
전부 사라집니다. 노출 창은 관측된 지연(54.3초) 기준으로:

| 게이트 | 최악 진행시간 | 비고 |
|---|---|---|
| 0초 (기본) | 2.7분 | 개입 없음 |
| 60초 | 4.7분 | |
| **120초 (권장)** | **6.7분** | 라운드를 읽고 한 줄 치기에 충분 |
| 300초 | 12.7분 | 잊고 닫은 탭이 오래 붙잡음 |

**체크포인트는 넣지 않았습니다.** 6.7분 노출은 로컬에서 직접 띄우는 도구로는
감수할 만하고, 재개를 넣으면 엔진이 상태 기반으로 재작성됩니다. 서버를 오래
띄워두거나 여러 사람이 쓰기 시작하면 그때 다시 판단할 문제입니다.

토론 중간에 사람이 지시를 넣는 기능은 아직 **동작하지 않습니다.** 다만 나중에
끼울 자리는 이미 있고, 지금은 항상 비어 있습니다:

| 자리 | 위치 | 현재 |
|---|---|---|
| `ContextPack.directives` | 쟁점 뒤, 차례 지시 앞에 렌더 | 항상 빈 튜플 |
| `InterventionGate` | 매 라운드 시작 전 엔진이 호출 | `NoIntervention` (즉시 빈 튜플) |
| 지시문 스크럽 | `ContextBuilder._scrub_directives` | 참가자 발언과 동일 경로 |
| 지시 흔적 | `DebateState.directive_trace` → 요약 프롬프트 | 비어 있으면 규칙 자체가 빠짐 |

확정된 규칙:

- **1회용.** 지정된 라운드에만 들어가고, 이후에는 요약본에 "사회자가 X를
  지시함" 한 줄로만 남습니다. 누적하면 라운드가 갈수록 지시문이 헤더처럼 쌓입니다.
- **전체 브로드캐스트만.** 참가자별 개별 지시는 컨텍스트를 참가자마다 갈라놓아
  Judge 가 "왜 이 참가자만 이 얘길 하지"를 판단할 근거를 잃습니다.
- **지시문도 스크럽을 통과합니다.** 사용자는 어느 참가자가 어느 모델인지 알기
  때문에, 지시문이 모델명 누설의 가장 쉬운 경로입니다.

## 다른 기기에서 쓰기 (Tailscale)

폰에서 토론을 보고 라운드 사이에 지시를 넣는 구성입니다. **개인용 한정**이고,
여러 사용자를 받는 구성이 아닙니다.

### 왜 Tailscale 인가

Cloudflare Tunnel 같은 공개 URL 방식은 결국 인증을 따로 붙여야 합니다 — URL 을
아는 사람은 누구나 **당신의 키로** 토론을 시작할 수 있기 때문입니다. 유출되는 건
키가 아니라 쿼터입니다. Tailscale 은 tailnet 밖에서 접근 자체가 안 되므로 애플리케이션
쪽에 인증 코드를 넣지 않아도 됩니다.

### 방법 A — `tailscale serve` (권장)

**바인드 주소를 바꾸지 않습니다.** 프록시가 `127.0.0.1` 로 붙으므로 루프백 기본값이
그대로 맞는 구성입니다. HTTPS 가 붙고, 소켓이 LAN 에 노출되지 않습니다.

```powershell
tailscale serve --bg 8000           # tailnet:443 → 127.0.0.1:8000 (한 번만)
.\scripts\start-remote.ps1          # 서버
```

폰에서 `https://<머신>.<tailnet>.ts.net/`.

`start-remote.ps1` 이 대신해 주는 것:

- **`DEBATE_CONFIG_UI=off`** — 매번 손으로 치면 빠뜨립니다. 빠뜨려도 폰에서는
  `_require_local` 이 403 으로 막지만, 그건 두 번째 방어선이지 보장이 아닙니다.
- **리포 루트에서 실행** — `pricing_path` / `db_path` / `env_path` 가 전부 상대
  경로라, 다른 폴더에서 띄우면 빈 `.env` 와 새 DB 를 조용히 만듭니다. 키가 안
  읽히는 채로 서버가 떠서 원인을 찾기 어려운 쪽으로 실패합니다.
- **포트 선점 확인** — 이미 쓰이고 있으면 PID 와 프로세스 이름을 찍고 멈춥니다.
  uvicorn 은 `Application startup complete` 를 찍은 **뒤에** bind 오류를 내서
  성공한 것처럼 보입니다.
- **끝나면 환경변수 복구** — 호출한 창에 `off` 가 남으면, 나중에 로컬에서 설정
  화면을 열 때 404 가 나는 이유를 못 찾습니다.

```powershell
.\scripts\start-remote.ps1 -Port 8001   # 포트를 옮길 때 (serve 도 같이 옮기십시오)
```

`.ps1` 이 실행 정책에 막히면(`이 시스템에서 스크립트를 실행할 수 없으므로`):

```powershell
# 이 창에서만 허용 — 시스템 설정을 바꾸지 않습니다
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\scripts\start-remote.ps1

# 또는 한 번만 우회
powershell -ExecutionPolicy Bypass -File .\scripts\start-remote.ps1
```

`-Scope Process` 는 그 창이 닫히면 사라집니다. 영구로 바꾸는
`Set-ExecutionPolicy RemoteSigned`(CurrentUser) 도 되지만, 이 스크립트 하나
때문에 시스템 기본값을 바꿀 이유는 없습니다.

> 이 스크립트는 **실행 검증을 하지 못했습니다** — 개발 환경에 PowerShell 이 없습니다.
> 로직은 단순하지만 Windows 에서 처음 돌릴 때는 출력을 확인해 주십시오. 파일은
> UTF-8 **BOM 포함**으로 저장돼 있습니다. Windows PowerShell 5.1 은 BOM 이 없으면
> `.ps1` 을 시스템 ANSI 코드페이지로 읽어 한글 메시지가 깨집니다 (`.env` 는 반대로
> BOM 이 없어야 합니다 — 읽는 쪽이 다르면 요구도 반대가 됩니다).

### 방법 B — tailscale IP 에 직접 바인드

프록시를 쓰지 않을 때입니다.

```bash
export DEBATE_HOST=100.x.y.z     # tailscale ip -4
export DEBATE_CONFIG_UI=off
python -m debate.cli serve
```

폰에서 `http://100.x.y.z:8000`.

| 설정 | 기본값 | 방법 A | 방법 B |
|---|---|---|---|
| `DEBATE_HOST` | `127.0.0.1` | **그대로** | tailscale IP |
| `DEBATE_PORT` | `8000` | 그대로 | 그대로 |
| `DEBATE_CONFIG_UI` | `local` | **`off`** | **`off`** |
| 워커 수 | 1 | **1 고정** (아래) | **1 고정** |

### 포트가 이미 쓰이고 있으면

`tailscale serve --bg 8000` 은 8000 을 점유하지 않습니다 — tailnet 의 443 에서 듣고
`127.0.0.1:8000` 으로 넘길 뿐입니다. 그러니 bind 실패는 **다른 서버가 이미 떠
있다는 뜻**입니다(예전에 띄운 `uvicorn` 이 흔한 범인입니다).

uvicorn 은 `Application startup complete` 를 찍은 **뒤에** bind 오류를 내므로 성공한
것처럼 보입니다. 아래가 진짜 상태입니다:

```powershell
Get-NetTCPConnection -LocalPort 8000 -State Listen |
  ForEach-Object { Get-Process -Id $_.OwningProcess } |
  Select-Object Id, ProcessName, Path
```

```
ERROR: [Errno 10048] error while attempting to bind on address ('127.0.0.1', 8000)
→ 그 PID 를 Stop-Process 하거나, DEBATE_PORT 와 `tailscale serve` 를 같은 다른 포트로
```

### 주의 네 가지

**1. `python -m uvicorn` 은 `DEBATE_HOST` 를 모릅니다.** uvicorn 에게 그런 변수는
없습니다. 설정만 넣고 기존 명령으로 띄우면 조용히 루프백에 묶인 채 "폰에서 왜 안
붙지"가 됩니다. `python -m debate.cli serve` 를 쓰거나, uvicorn 에 `--host` 를
직접 주십시오.

**2. 워커는 1개여야 합니다.** 진행 중 토론은 `api._SESSIONS` (모듈 레벨 dict) 에만
있습니다. 워커가 2개 이상이면 토론을 시작한 워커가 아닌 쪽에 `/stream` 이 붙는
순간 404 가 납니다. `serve` 는 `workers=1` 로 고정하므로 이 구성을 만들 수 없습니다.

**3. `0.0.0.0` 은 tailnet 말고도 열립니다.** 방법 A 는 루프백이라 해당 없고, 방법 B
에서 tailscale IP 로 바인드하면 그 인터페이스에서만 듣습니다. `0.0.0.0` 은 같은 카페
와이파이에 있는 사람에게도 열립니다 — Tailscale 을 쓰는 이유가 거기서 사라집니다.
어느 쪽이든 설정 화면 차단을 보장하는 건 `DEBATE_CONFIG_UI=off` 입니다
(프록시 헤더 거부는 켜 뒀을 때의 부수적인 방어선이지, 기대야 할 장치가 아닙니다).

**4. 호스트가 꺼지면 끝입니다.** 노트북이 슬립에 들면 폰에서 안 붙습니다. 재시작하면
진행 중이던 토론도 사라집니다 — 저장은 `finalize()` 에서 끝에 한 번뿐이고 이어하기
경로가 없습니다. 밖에서 상시로 쓰려면 항상 켜진 머신이 필요합니다.

### 키는 여전히 서버에만 있습니다

**보장은 `DEBATE_CONFIG_UI=off` 가 합니다** — 설정 엔드포인트가 404 가 되고,
요청이 어디서 왔든, 프록시를 거쳤든 아니든 상관없어집니다. 다기기 구성에서
의지할 것은 이 하나입니다.

켜 둔 경우 `_require_local` 이 루프백이 아닌 클라이언트를 403 으로 막는 건 맞지만,
그건 끄는 걸 잊었을 때의 두 번째 방어선이지 설계상의 보장이 아닙니다. `0.0.0.0`
바인드 서버에 인터페이스 주소로 접속해 실측한 결과:

```
127.0.0.1:8112  /config/providers -> 200
192.0.2.2:8112  /config/providers -> 403 "설정 편집은 로컬에서만 가능합니다 (요청 출처: 192.0.2.2)"
192.0.2.2:8112  /                 -> 200   # 토론 화면은 열립니다
```

바인드 주소 자체도 실측했습니다(`lsof`): `DEBATE_HOST=127.0.0.1` 은
`127.0.0.1:8111 (LISTEN)`, `DEBATE_HOST=0.0.0.0` 은 `*:8112 (LISTEN)`. 인터페이스
주소로 접속하면 전자는 `ConnectionRefusedError`, 후자는 연결됩니다.

### 실연결 확인 (2026-10, Windows + tailscale serve)

```
tailscale serve --bg 8000        # tailnet:443 → 127.0.0.1:8000
$env:DEBATE_CONFIG_UI="off"
python -m debate.cli serve       # bind 127.0.0.1:8000 | workers=1 | config_ui=off
```

폰에서 `https://<머신>.<tailnet>.ts.net/` 접속:

| 확인 | 결과 |
|---|---|
| `/` | 200 — 토론 화면 |
| `/config/providers` | **404** (`설정 UI 가 꺼져 있습니다`) |
| HTTPS | `tailscale serve` 가 붙여줌 |
| 실기기 (LTE, 와이파이 아님) | 토론 실행 · `지시 없이 바로 진행` 모두 동작 |

**`tailscale serve` 를 거치면 클라이언트 주소는 폰의 tailnet IP 입니다** — 실측
`100.75.85.54:0` (포트 0). 루프백으로 둔갑하지 않습니다. 그래서 서버가
`127.0.0.1` 에 바인드돼 있어도 `_require_local` 은 이 요청을 **외부 출처로 보고
403** 합니다. 바인드 주소로 판정했다면 통과시켰을 요청입니다 — 요청 출처로
판정하기로 한 결정이 여기서 값을 합니다. 이 주소를 그대로 쓴 테스트가 있습니다
(`test_tailnet_client_is_refused_even_though_the_bind_is_loopback`).

이걸로 1단계는 끝입니다. 애플리케이션에 인증 코드를 넣지 않았고, 바인드 주소도
기본값 그대로입니다.

**이 확인이 증명하지 않는 것 하나:** `/config/providers` 가 404 인 건
`DEBATE_CONFIG_UI=off` 가 프록시 헤더 검사보다 **먼저** 걸리기 때문입니다
(`_require_local` 의 첫 줄). 그래서 `tailscale serve` 가 프록시 헤더를 붙이는지는
여전히 확인되지 않았습니다 — 다만 보장은 `off` 가 하므로 답을 몰라도 됩니다.

### 폰 화면 (390px 실측)

fake 토론을 판정까지 끝낸 상태에서 측정했습니다. **가로 오버플로는 없습니다** —
`document.scrollWidth` 390 = 뷰포트, 넘치는 요소 0개, 잘린 요소 0개, 콘솔 에러 0건.
루브릭 표(5축 + 합계)도 324px 로 들어갑니다.

| | 수정 전 | 수정 후 |
|---|---|---|
| 비용 바 (진행 중, 390px) | 150px — 화면의 17.8% | **70px — 8.3%** |
| 비용 바 (1440px) | 80px | 80px (그대로) |
| `.chip` 높이 | 27px | **44px** (폰·터치에서만) |
| `지시 보내고/바로 진행` | 27~38px | **44px** |

비용 바는 sticky 를 푸는 대신 **진행 중에만 `견적:` 줄을 접습니다.** 비용·토큰·
요청 수는 항상 보여야 하므로 sticky 자체는 유지해야 하고, 바를 150px 로 만드는 건
그 줄 하나입니다(390px 에서 지표들과 같은 줄에 못 들어가 아래로 내려갑니다).
견적은 시작 전에 보는 숫자고 토론이 시작되면 바로 옆에 실제 수치가 있어 의미가
없어지므로, 시작 전에는 그대로 두고 시작하는 순간 접습니다. 데스크톱은 건드리지
않았습니다(측정: 1440px 에서 80px 유지, `.chip` 27px 유지).

터치 타겟은 **토론 중 실제로 누르는 것만** 44px 로 올렸습니다 — `.chip`,
`지시 보내고 진행`, `지시 없이 바로 진행`, 지시 입력창. `fake 모드` 체크박스 같은
설정 요소까지 키우면 폰에서 설정 패널이 한 화면을 넘어갑니다.

## 로컬 서버 보안 — Host/Origin 가드

이 서버는 `127.0.0.1` 에 바인드되지만 **`.env` 를 쓰는** 엔드포인트
(`PUT /config/providers`)를 열어 둡니다. 그런데 루프백 바인드와 클라이언트 주소
검사(`_require_local`)만으로는 **DNS 리바인딩**을 막지 못합니다.

1. 공격자 페이지가 `evil.example` 을 `127.0.0.1` 로 풀리게 합니다.
2. 브라우저는 `http://evil.example:8000` 을 **자기 출처**로 보고 JSON PUT 을 보냅니다.
3. 서버가 보는 클라이언트 주소는 `127.0.0.1` 이므로 `_require_local` 이 통과합니다.
4. `base_url` 만 공격자 주소로 바꿔 저장하면, **키는 비워 보내므로 기존 키가
   유지되고**, 다음 토론부터 그 키가 공격자 서버로 나갑니다.

실측(수정 전): `Host: evil.example` 로 `GET /config/providers` 가 **200** 으로
응답했습니다.

그래서 요청의 **이름**을 봅니다(`api._host_origin_guard`).

| 요청 | 결과 |
|---|---|
| `Host` 가 IP 리터럴 (`127.0.0.1:8000`, `192.168.0.10`, `[::1]`) | 통과 — 리바인딩은 도메인으로만 됩니다 |
| `Host` 가 `localhost`, `*.ts.net`, 바인드 호스트, `DEBATE_ALLOWED_HOSTS` | 통과 |
| 그 밖의 이름 | **400** (읽기·쓰기 모두) |
| 쓰기(POST/PUT) 인데 `Origin` 이 허용 이름이 아님 (`null` 포함) | **403** |
| 읽기(GET/HEAD) 인데 `Origin` 이 다름 | 통과 — CORS 가 없으니 남의 페이지가 응답을 못 읽습니다 |

```bash
# tailscale serve 로 폰에서 붙는 구성은 기본값으로 그대로 됩니다
# 다른 이름(예: 공유기 DDNS)으로 붙으려면
DEBATE_ALLOWED_HOSTS=debate.home.lan,*.example.test python -m debate.cli serve
```

이 가드는 **이름으로 오는 접근**만 끊습니다. `DEBATE_HOST=0.0.0.0` 으로 띄우면
같은 네트워크의 누구든 `/debates` 로 당신의 쿼터를 태울 수 있고, 그건 여전히
바인드 주소를 고른 사람의 책임입니다(기동 시 경고가 나옵니다).

## 테스트

```bash
python -m pytest tests/ -q          # 355건, 약 10초, 키 불필요
ruff check src tests                # E9/F 만 (문법·미정의 이름·미사용 import)
```

CI 는 `.github/workflows/ci.yml` 이 담당합니다 — Python 3.11/3.12/3.13 에서
테스트, `fake` 모드 CLI 스모크(토론 → 쟁점 → 판정, 저장 생략), 린트. **비밀값이
필요 없습니다.** fake 모드가 1급 실행 모드라 판정까지 결정론적으로 돌기 때문에
API 키 없이 실제 코드 경로가 검증됩니다.

## 종료 코드

| 코드 | 의미 |
|---|---|
| 0 | 정상 종료 |
| 1 | 생존 참가자가 2명 미만이라 토론 중단 |
| 2 | `ConfigError` — LLM 호출 0회, 과금 없음 |
| 3 | `ProviderError` — 토론 시작 전 단계(`models` 등)에서 터짐 |
| 4 | 미구현 경로 (예: 슬라이스 1 에서 다라운드 요청) |

**주의**: 토론 중의 인증 실패(401)는 3 이 아니라 **1** 로 나옵니다. 참가자 실패는
요구사항대로 개별 격리되기 때문에, 전원이 401 로 죽으면 결과적으로 "참가자 부족"이
됩니다. 진짜 원인은 각 참가자 줄과 CLI 힌트에 있습니다.

## 남은 슬라이스

| # | 범위 | 파일 |
|---|---|---|
| ~~2~~ | ~~다라운드 · 쟁점 추출 · 컨텍스트 압축 · 익명화 스크럽~~ (완료) | `context.py`, `agent.py` |
| ~~3~~ | ~~Judge(단일 패스) · 사전 견적 · sqlite 저장~~ (완료) | `judge.py`, `cost.py`, `storage.py` |
| ~~4~~ | ~~FastAPI · SSE · 단일 HTML UI · 사람 개입~~ (완료) | `api.py`, `session.py`, `static/index.html` |

v1 범위에서 **뺀 것**: 조기 종료(합의 시 라운드 중단), Judge 의 참가자 수별 분기,
토론 재개. Judge 는 단일 패스로 고정하되 `prompt_tokens` 와 `finish_reason` 을
기록해서 실제로 잘리는 시점을 관측할 수 있게만 해둡니다.

### 알려진 한계 — Judge 격리는 계열 내 자기편애를 막지 못합니다

`allow_judge_model_overlap=False` 검사는 **모델 ID 만 비교**합니다. 그래서

    참가자: gemini-2.x-flash   +   Judge: gemini-2.x-pro

같은 조합은 **검사를 통과합니다.** 그런데 이 규칙이 애초에 막으려던 것은
자기편애이고, 그건 같은 벤더·같은 계열 모델 사이에서도 상당 부분 남습니다.
즉 **검사는 통과하는데 목적은 달성 못 하는 상태**입니다.

프로바이더 키가 하나뿐이면 참가자도 Judge 도 전부 한 계열이 되므로 실제로 자주
걸립니다. 슬라이스 3 에서 두 갈래 중 하나를 골라야 합니다:

1. 계열(vendor/family) 단위 경고를 추가 — 계열 판정을 무엇으로 할지가 문제
   (모델 ID 접두사? 프로바이더 이름? 수동 매핑표?). 오탐이 나면 정상 설정이
   막힙니다.
2. 문서에 한계로만 명시하고 검사는 ID 단위로 유지 — 구현은 안 늘지만 사용자가
   구멍을 모르고 지나갈 수 있습니다.

**막지 않기로 했습니다.** 이유 둘:

1. 프로바이더 키가 하나뿐이면 계열 경고가 **매 실행마다** 뜹니다. 기본 설정에서
   뜨는 경고는 노이즈이고, 노이즈가 되면 진짜 경고도 같이 무시됩니다.
2. 계열 판정 기준 자체가 애매합니다. 접두사로 자를지 벤더로 자를지, OpenRouter
   경유는 어떻게 볼지. 오탐이 나면 정상 설정이 막힙니다.

**대신 관측 가능하게 두었습니다.** 실행 끝에 사실 한 줄이 찍히고(경고 아님),
`debates` 테이블에 `judge_family` · `participant_families` ·
`judge_shares_family` 가 기록됩니다:

```
judge: gpt 계열 (참가자와 다름; 참가자 계열: gemini)
```

### 벤더를 바꾸면 점수가 얼마나 달라지는가 — 실측

두 번째 프로바이더(Groq)를 붙여 **같은 토론 구조**에 심판만 바꿔 봤습니다.
참가자는 Gemini 2명(찬성/반대 지정), 심판만 Gemini → Groq 로 교체했습니다.

| | Gemini 심판 | Groq 심판 (`openai/gpt-oss-120b`) |
|---|---|---|
| 루브릭 합계 | 44 / 40 | **39 / 33** |
| 최고점 | 10점 다수 | **9점 하나** |
| 참가자 간 격차 | 4점 | **6점** |
| 일관성 (둘 다 유지) | 10 / 10 | **8 / 8** |

**같은 토론인데 채점자 벤더가 바뀌면 이만큼 달라집니다.** 절대 점수는 심판
모델의 성향에 크게 좌우되므로, 서로 다른 실행의 점수를 비교하려면 **심판을
고정해야 합니다.**

이게 자기편애 차단이 필요한 이유의 실증이기도 합니다. 채점자가 바뀌는 것만으로
합계가 11%~18% 움직이는데, 그 채점자가 참가자 중 하나와 같은 모델이라면 그
편향이 어느 방향인지 알 수 없습니다.

계열이 다른 심판을 쓰면 이 항목은 해소됩니다. Groq 무료 키로 충분합니다.
