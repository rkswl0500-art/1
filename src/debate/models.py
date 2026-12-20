"""전 레이어 공용 타입.

여기에는 동작이 거의 없습니다. 각 레이어가 서로를 import 하지 않고도 같은
어휘를 쓰게 하려고 존재합니다. 의존 방향은 한쪽입니다:

    models <- config <- cost <- provider <- agent <- engine <- cli
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Union

# ── Provider 어휘 ────────────────────────────────────────────────────────────

Role = Literal["system", "user", "assistant"]

#: LLM 호출의 용도. 비용 원장에서 토론/쟁점추출/요약/합의정리/판정을 구분합니다.
CallPurpose = Literal["debate", "issues", "summary", "consensus", "judge", "gmail_filter"]


@dataclass(frozen=True, slots=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True, slots=True)
class ChatRequest:
    model: str
    messages: tuple[Message, ...]
    temperature: float = 0.7
    max_tokens: int | None = None
    timeout_s: float = 120.0
    #: 원장 귀속용 자유 태그(보통 agent_id). 프로바이더는 무시합니다.
    tag: str | None = None
    #: 이 호출의 용도. 같은 프로바이더 인스턴스를 토론/쟁점/요약이 공유하므로
    #: 용도는 호출마다 실려야 합니다 — 생성 시점에 고정하면 사회자 호출이
    #: 전부 'debate' 로 기록됩니다.
    purpose: CallPurpose = "debate"
    #: 몇 번째 라운드의 호출인지. 원장 조회와 fake 장애 주입에 씁니다.
    round_no: int | None = None
    #: 요청하는 사고 수준(low 등). None 이면 보내지 않습니다. 실제로 보낼지는
    #: 슬롯 정책과 모델이 정합니다(provider.OpenAICompatProvider).
    reasoning_effort: str | None = None


@dataclass(frozen=True, slots=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True, slots=True)
class ChatResponse:
    text: str
    #: 실제로 서빙된 모델. 요청한 모델과 다를 수 있어 따로 기록합니다.
    model: str
    usage: Usage
    #: 재시도를 포함한 총 소요 시간(RetryingProvider 가 덮어씁니다).
    latency_ms: int
    finish_reason: str | None = None
    #: 성공까지 걸린 시도 횟수. 1 이면 첫 시도에 성공.
    attempts: int = 1
    #: **실제로 적용된** 사고 수준. 요청과 다를 수 있습니다 — 슬롯 정책이 막았거나
    #: (None), 서버가 그 값을 거부해 낮춰 보냈거나. 원장에 이 값을 남겨야
    #: low 로 돈 판정과 모델 기본값으로 돈 판정이 한 평균에 섞이지 않습니다.
    reasoning_effort: str | None = None
    #: 요청한 값이 거부돼 바꿔 보냈다면 그 사실(예: "medium 거부 → low").
    reasoning_note: str | None = None


# ── Agent 어휘 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AgentSpec:
    id: str
    #: 외부/Judge 노출용 익명 라벨. 모델명은 여기 절대 안 들어갑니다.
    label: str
    #: .env 프로바이더 슬롯의 NAME. 참가자마다 다른 엔드포인트를 쓸 수 있습니다.
    provider: str
    model: str
    persona: str
    temperature: float = 0.7
    stance: str | None = None


@dataclass(frozen=True, slots=True)
class Utterance:
    agent_id: str
    round_no: int
    content: str
    usage: Usage
    latency_ms: int
    cost_usd: Decimal
    status: Literal["ok", "failed"] = "ok"
    error: str | None = None
    #: 'length' 면 모델이 예산을 다 써 잘렸다는 뜻입니다. 토론에서는 치명적이라
    #: 기록만 하지 말고 반드시 사용자에게 보여야 합니다.
    finish_reason: str | None = None

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


@dataclass(frozen=True, slots=True)
class AnonUtterance:
    """익명화된 발언. Judge 와 타 참가자에게는 이 형태로만 전달됩니다."""

    label: str
    round_no: int
    content: str


@dataclass(frozen=True, slots=True)
class Issue:
    id: str
    title: str


@dataclass(frozen=True, slots=True)
class Directive:
    """토론 중간에 사람이 넣는 지시.

    **1회용입니다.** 지정된 라운드의 컨텍스트에만 들어가고, 그 다음부터는
    요약본에 "사회자가 X를 지시함" 한 줄로만 남습니다. 누적하면 라운드가
    갈수록 지시문이 헤더처럼 쌓여 컨텍스트 예산을 먹습니다.

    v1 은 전체 브로드캐스트만 지원합니다 — 참가자별 개별 지시는 컨텍스트를
    참가자마다 갈라놓아서, Judge 가 "왜 이 참가자만 이 얘길 하지"를 판단할
    근거를 잃습니다.

    투입은 슬라이스 4 입니다. 지금은 항상 비어 있습니다.
    """

    text: str
    round_no: int
    source: str = "human"


# ── Context ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ContextPack:
    """참가자 한 명에게 보낼 컨텍스트.

    구조가 곧 규칙입니다. 진행 중인 라운드를 담을 필드가 아예 없으므로
    "같은 라운드 참가자는 서로 못 본다"가 프롬프트 훈계가 아니라 타입으로
    보장됩니다. 이 팩을 만드는 ContextBuilder 는 슬라이스 2에서 붙습니다.
    """

    header: str
    round_no: int
    issues: tuple[Issue, ...] = ()
    prior_digest: str = ""
    last_round: tuple[AnonUtterance, ...] = ()
    #: 이번 라운드에 한해 적용되는 사람의 지시. 슬라이스 4 에서 채워집니다.
    directives: tuple[Directive, ...] = ()
    #: 합의 수렴 모드면 차례 지시가 '반박'이 아니라 '합의 판단'이 됩니다.
    #: 같은 프롬프트로 두 모드를 돌리면 합의 모드에서도 반박만 하다 끝납니다.
    consensus: bool = False

    def render(self) -> tuple[Message, ...]:
        parts: list[str] = []

        if self.issues:
            listed = "\n".join(f"  {i + 1}) {x.title}" for i, x in enumerate(self.issues))
            parts.append(f"[확정된 쟁점] 아래 범위 안에서만 논쟁하십시오.\n{listed}")

        if self.prior_digest:
            parts.append(f"[이전 라운드 요약]\n{self.prior_digest}")

        if self.last_round:
            said = "\n\n".join(f"{u.label}:\n{u.content}" for u in self.last_round)
            parts.append(f"[직전 라운드 발언 전문]\n{said}")

        if self.directives:
            listed = "\n".join(f"  - {d.text}" for d in self.directives)
            # 쟁점 뒤, 차례 지시 앞. 쟁점보다 앞에 두면 배경으로 읽히고,
            # 차례 지시 뒤에 두면 무시됩니다.
            parts.append(
                f"[사회자 지시] 이번 라운드에 한해 아래를 반드시 반영하십시오.\n{listed}"
            )

        if self.consensus:
            if self.round_no == 1:
                parts.append(
                    "[당신의 차례] 제1라운드입니다. 이 토론의 목적은 승자가 아니라 "
                    "**합의안**입니다.\n"
                    "- 당신의 입장과 가장 강한 근거를 제시하십시오.\n"
                    "- 반대편이 제기할 가장 유력한 반론 하나를 스스로 짚고 답하십시오.\n"
                    "- 발언 끝에 아래 판단 블록을 **형식 그대로** 붙이십시오. "
                    "이 블록이 합의 판정의 유일한 근거입니다.\n"
                    "  [합의 판단] AGREE 또는 COUNTER\n"
                    "  [합의안] 당신이 받아들일 수 있는 절충안 (한두 문장)\n"
                    "  [잔여 이견] 아직 남는 쟁점 (없으면 \"없음\")\n"
                    "- 지금 동의할 수 없으면 COUNTER 로 쓰고, [합의안] 에 "
                    "**무엇이 바뀌면 동의하는지** 쓰십시오."
                )
            else:
                parts.append(
                    f"[당신의 차례] 제{self.round_no}라운드입니다. "
                    "이 라운드의 목적은 **합의**입니다.\n"
                    "- 직전 라운드에서 당신과 생각이 다른 주장 하나를 지목하고, "
                    "어디가 왜 약한지 반박하십시오.\n"
                    "- 상대의 합의안 문구를 인용해 **받아들일 부분과 못 받아들일 부분**을 "
                    "갈라 쓰십시오.\n"
                    "- 양보할 수 있는 지점을 스스로 밝히십시오. 같은 주장의 반복은 "
                    "합의를 막습니다.\n"
                    "- 발언 끝에 아래 판단 블록을 형식 그대로 붙이십시오:\n"
                    "  [합의 판단] AGREE 또는 COUNTER\n"
                    "  [합의안] 당신이 받아들일 수 있는 절충안\n"
                    "  [잔여 이견] 아직 남는 쟁점 (없으면 \"없음\")\n"
                    "- 실제로 동의한다면 AGREE 로 명확히 쓰십시오. "
                    "동의를 숨기고 같은 말을 반복하지 마십시오."
                )
        elif self.round_no == 1:
            parts.append(
                "[당신의 차례] 제1라운드 입론을 작성하십시오.\n"
                "- 당신의 입장을 분명히 밝히고, 가장 강한 근거부터 제시하십시오.\n"
                "- 반대편이 제기할 가장 유력한 반론 하나를 스스로 짚고 답하십시오."
            )
        else:
            # R2 이후가 "발언을 작성하십시오"뿐이면, 직전 라운드 전문은 반박
            # 대상이 아니라 **재료**로 읽힙니다. 같은 모델·같은 페르소나면
            # 상대 근거를 그대로 이어받아 강화하는 게 자연스러운 이어쓰기이고,
            # 실제로 그렇게 수렴했습니다. 라운드의 목적을 명시해야 합니다.
            parts.append(
                f"[당신의 차례] 제{self.round_no}라운드입니다. "
                "이 라운드의 목적은 **반박**입니다.\n"
                "- 직전 라운드에서 **당신과 생각이 다른 주장 하나를 골라 지목**하고, "
                "어디가 왜 약한지 구체적으로 반박하십시오. "
                "(무엇을 주장했는지 → 어디가 문제인지 → 근거)\n"
                "- 상대가 든 근거·사례·인용을 **그대로 가져다 자기 주장을 강화하지 "
                "마십시오.** 같은 근거를 쓰려면 상대의 해석이 왜 틀렸는지 먼저 "
                "밝히십시오.\n"
                "- 반박 없이 새 주장만 덧붙이는 발언은 이 라운드의 목적에 맞지 "
                "않습니다.\n"
                "- 정말로 동의한다면 동의한다고 **명시**하고, 그래도 남는 쟁점이 "
                "무엇인지 드러내십시오. 동의를 숨기고 같은 말을 반복하지 마십시오.\n"
                "- **제1라운드에서 취한 입장을 유지하십시오.** 생각이 바뀌었다면 "
                "무엇이 당신을 설득했는지 명시하고 바꾸십시오. 말없이 반대편으로 "
                "넘어가면 토론이 아니라 독백 교대가 됩니다. 상대를 반박하는 "
                "형식만 갖추고 자기 주장을 뒤집는 것도 같습니다."
            )

        return (Message("system", self.header), Message("user", "\n\n".join(parts)))


# ── Consensus ────────────────────────────────────────────────────────────────

ConsensusStance = Literal["agree", "counter", "unknown"]


@dataclass(frozen=True, slots=True)
class ConsensusVote:
    """한 참가자가 한 라운드 끝에 낸 합의 판단.

    stance 가 `unknown` 이면 판단 블록을 쓰지 않았거나 읽을 수 없었다는 뜻입니다.
    이것을 동의로 세면 형식을 무시한 모델이 합의를 만들어 버리므로, 동의로
    세지 않고 따로 표시합니다.
    """

    agent_id: str
    label: str
    stance: ConsensusStance
    proposal: str = ""
    dissent: str = ""


@dataclass(frozen=True, slots=True)
class ConsensusTally:
    """한 라운드의 합의 판정. 왜 멈췄는지/안 멈췄는지가 이 숫자에 있습니다."""

    round_no: int
    votes: tuple[ConsensusVote, ...]
    #: 합의로 인정하는 동의 비율(1.0 = 만장일치).
    threshold: float = 1.0

    @property
    def total(self) -> int:
        return len(self.votes)

    @property
    def agree(self) -> int:
        return sum(1 for v in self.votes if v.stance == "agree")

    @property
    def counter(self) -> int:
        return sum(1 for v in self.votes if v.stance == "counter")

    @property
    def unknown(self) -> int:
        return sum(1 for v in self.votes if v.stance == "unknown")

    @property
    def needed(self) -> int:
        """필요 동의 수. 정족수 1.0이면 전원. 0 이면 아무도 동의하지 않아도 '도달'. """
        return max(1, math.ceil(self.threshold * self.total))

    @property
    def reached(self) -> bool:
        return self.total > 0 and self.agree >= self.needed

    @property
    def unanimous(self) -> bool:
        return self.total > 0 and self.agree == self.total

    def labels_for(self, stance: ConsensusStance) -> tuple[str, ...]:
        return tuple(v.label for v in self.votes if v.stance == stance)


@dataclass(frozen=True, slots=True)
class Consensus:
    """합의 모드의 최종 산출물. 대립 모드의 verdict 에 해당합니다.

    reached=False 이면 최대 라운드까지 미합의로 끝나고, summary 는 합의안이
    아니라 **최종 절충안**입니다(finisher 가 누가 썼는지 말합니다).
    """

    reached: bool
    #: 합의한 라운드. 미합의면 마지막으로 진행한 라운드.
    round_no: int
    summary: str
    agreed_points: tuple[str, ...] = ()
    remaining_dissents: tuple[str, ...] = ()
    #: 누가 최종문을 정리했는가 — participants(참가자 합의), judge(심판 절충),
    #: moderator(심판이 없어 사회자 모델이 대신), votes(LLM 없이 표만으로).
    finisher: str = "votes"
    finisher_model: str = ""
    votes: tuple[ConsensusVote, ...] = ()

    @property
    def consensus_summary(self) -> str:
        """합의안/절충안 본문. DOBBY 인계 문구에서 쓰는 이름.

        속성 이름은 `summary` 하나로 유지하고, 인계 지원용 이름만 더 둡니다 —
        화면 이벤트(`consensus_check`)와 같은 단어를 쓰면서도 원장 쪽 스키마와
        맞출 수 있게 합니다.
        """
        return self.summary


# ── Engine ───────────────────────────────────────────────────────────────────


#: 토론 방식.
#:
#:   adversarial  승자를 가리는 토론. 라운드마다 반박하고, 끝나면 Judge 가 채점합니다.
#:   consensus    합의 수렴. 매 라운드 끝에 참가자가 동의/이견을 명시하고,
#:                전원(또는 정족수) 동의면 조기 종료합니다.
DebateMode = Literal["adversarial", "consensus"]


@dataclass(frozen=True, slots=True)
class DebateConfig:
    topic: str
    #: 토론 식별자. **한 번만 만들어 원장·저장·API 가 같은 값을 씁니다.**
    #: 엔진이 따로 만들면 debates 행과 llm_calls 행이 서로 다른 id 를 갖게 되어
    #: 원장이 토론에서 떨어져 나갑니다.
    debate_id: str
    participants: tuple[AgentSpec, ...]
    rounds: int = 3
    max_concurrency: int = 3
    round_timeout_s: float = 180.0
    mode: DebateMode = "adversarial"
    #: 합의로 인정할 동의 비율. 1.0 이면 전원 합의(unanimous).
    #:
    #: 정족수를 낮추면 소수 이견을 남긴 채로 마감할 수 있습니다. 그때는
    #: remaining_dissents 가 비어 있지 않은 것이 정상이고, '만장일치'가 아닙니다.
    consensus_quorum: float = 1.0


@dataclass(frozen=True, slots=True)
class RoundResult:
    round_no: int
    utterances: tuple[Utterance, ...]
    #: 라운드 전체 벽시계 시간.
    wall_ms: int
    #: **성공한** 발언들의 지연 합. wall_ms 와 비교하면 병렬 여부가 보입니다.
    #:
    #: 실패한 발언은 latency 가 0 이라 합계에 넣으면 지표가 거꾸로 읽힙니다 —
    #: 재시도로 3초를 태우고 죽은 참가자가 있으면 wall 은 크고 sum 은 작아져서,
    #: 병렬로 잘 돌았는데도 직렬처럼 보입니다. 그래서 성공분만 세고, 실패 건수는
    #: failed_count 로 따로 읽습니다. 둘을 같이 봐야 해석이 됩니다.
    sum_latency_ms: int
    #: ceil(참가자수 / 동시성). 세마포어 때문에 wall 이 max 보다 큰 이유.
    waves: int

    @property
    def ok_utterances(self) -> tuple[Utterance, ...]:
        return tuple(u for u in self.utterances if u.status == "ok")

    @property
    def ok_count(self) -> int:
        return len(self.ok_utterances)

    @property
    def failed_count(self) -> int:
        return len(self.utterances) - self.ok_count

    @property
    def max_latency_ms(self) -> int:
        """성공한 발언 중 가장 느린 것. 웨이브가 1이면 wall 의 하한입니다."""
        return max((u.latency_ms for u in self.ok_utterances), default=0)


@dataclass(slots=True)
class DebateState:
    """토론의 확정된 상태.

    **진행 중인 라운드를 담을 필드가 없습니다.** 이게 "같은 라운드 참가자는
    서로 못 본다"를 보장하는 방식입니다 — ContextBuilder 는 이 객체만 읽으므로,
    아직 커밋되지 않은 발언에 접근할 경로가 타입 상 존재하지 않습니다.
    """

    topic: str
    round_no: int = 1
    completed_rounds: list[RoundResult] = field(default_factory=list)
    issues: tuple[Issue, ...] = ()
    #: 직전 라운드를 뺀 그 이전 라운드들의 압축본.
    prior_digest: str = ""
    #: 이번 라운드에만 적용되는 지시. 라운드가 끝나면 비워집니다.
    directives: tuple[Directive, ...] = ()
    #: 요약본에 흔적으로 남길 지시 이력 (라운드번호, 요지).
    directive_trace: list[tuple[int, str]] = field(default_factory=list)
    #: 합의 수렴 모드. ContextPack 이 차례 지시를 고르는 근거입니다.
    mode: str = "adversarial"
    #: 라운드별 합의 판정 기록. 왜 멈췄는지 사후에 읽을 수 있어야 합니다.
    consensus_checks: list["ConsensusTally"] = field(default_factory=list)

    @property
    def last_round(self) -> RoundResult | None:
        return self.completed_rounds[-1] if self.completed_rounds else None


DebateStatus = Literal["completed", "aborted_insufficient_participants"]


@dataclass(frozen=True, slots=True)
class DebateResult:
    debate_id: str
    topic: str
    participants: tuple[AgentSpec, ...]
    rounds: tuple[RoundResult, ...]
    status: DebateStatus = "completed"
    dropped: tuple[str, ...] = ()
    issues: tuple[Issue, ...] = ()
    #: 치명적이지 않은 문제들(쟁점 추출 실패 등). 토론은 계속되지만 조용히
    #: 넘어가면 안 되는 것들입니다.
    warnings: tuple[str, ...] = ()
    #: 합의 모드의 결과. 대립 모드에서는 None 입니다.
    consensus: "Consensus | None" = None


# ── 이벤트 ───────────────────────────────────────────────────────────────────
# Storage(슬라이스 3)와 SSE(슬라이스 4)가 각각 구독합니다. 엔진은 구독자를
# 모릅니다. 슬라이스 2/3 에서 IssuesExtracted 등이 이 union 에 추가됩니다.


@dataclass(frozen=True, slots=True)
class DebateStarted:
    debate_id: str
    topic: str
    participants: tuple[AgentSpec, ...]
    rounds: int


@dataclass(frozen=True, slots=True)
class RoundStarted:
    round_no: int
    active: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UtteranceStarted:
    """세마포어를 얻어 실제로 호출이 나간 시점.

    RoundStarted 의 active 목록과 구분됩니다 — 동시성 3 에 참가자 5명이면
    라운드가 시작돼도 2명은 아직 대기 중입니다. UI 가 "말하는 중"과
    "차례 기다리는 중"을 구분하려면 이 이벤트가 필요합니다.
    """

    agent_id: str
    label: str
    round_no: int


@dataclass(frozen=True, slots=True)
class UtteranceCompleted:
    utterance: Utterance
    label: str


@dataclass(frozen=True, slots=True)
class ConsensusCheck:
    """한 라운드가 끝난 뒤의 합의 판정(SSE `consensus_check`)."""

    tally: "ConsensusTally"


@dataclass(frozen=True, slots=True)
class ConsensusReached:
    """전원/정족수 합의로 조기 종료했음을 알립니다(SSE `consensus_reached`).

    최대 라운드까지 미합의로 끝난 경우에는 나가지 않습니다 — 이름이 '도달'인데
    미도달 결과를 실으면 화면이 거짓말을 합니다. 그 결과는 DebateCompleted 와
    저장 기록에 담깁니다.
    """

    consensus: "Consensus"


@dataclass(frozen=True, slots=True)
class AgentDropped:
    agent_id: str
    round_no: int
    reason: str


@dataclass(frozen=True, slots=True)
class IssuesExtracted:
    issues: tuple[Issue, ...]


@dataclass(frozen=True, slots=True)
class RoundSummarized:
    round_no: int
    digest: str


@dataclass(frozen=True, slots=True)
class RoundCompleted:
    result: RoundResult


@dataclass(frozen=True, slots=True)
class DebateCompleted:
    result: DebateResult


DebateEvent = Union[
    DebateStarted,
    RoundStarted,
    UtteranceStarted,
    UtteranceCompleted,
    AgentDropped,
    IssuesExtracted,
    RoundSummarized,
    ConsensusCheck,
    ConsensusReached,
    RoundCompleted,
    DebateCompleted,
]


@dataclass(frozen=True, slots=True)
class CallRecord:
    """비용 원장 1행. 모든 LLM 호출이 용도 불문 여기에 남습니다."""

    call_id: str
    debate_id: str
    purpose: CallPurpose
    agent_id: str | None
    provider: str
    model: str
    usage: Usage
    latency_ms: int
    cost_usd: Decimal
    priced: bool
    attempts: int = 1
    finish_reason: str | None = None
    #: 어느 라운드의 호출인지. 슬라이스 3 의 원장 조회가 라운드별 비용을
    #: 뽑으려면 필요합니다.
    round_no: int | None = None
    #: 실제로 적용된 사고 수준. None 이면 보내지 않았습니다(모델 기본값).
    reasoning_effort: str | None = None


#: 채점 축.
#:
#: '일관성' 은 나중에 추가했습니다. 4축(근거·논리·반박·명료성)만으로는 라운드마다
#: 입장을 갈아타는 참가자를 못 잡습니다 — 실제로 R1 주장을 R2 에서 스스로
#: 반박한 참가자들이 반박 9/8점을 받았습니다. 형식적으로는 반박 구조를
#: 갖췄으니 맞는 점수인데, 토론으로는 성립하지 않습니다.
RUBRIC_KEYS = ("근거", "논리", "반박", "명료성", "일관성")


# ── 프롬프트 조립 ────────────────────────────────────────────────────────────
# ContextPack.render() 와 같은 층에 둡니다. 비용 견적기가 헤더 길이를 실제로
# 재려면 이걸 읽어야 하는데, agent.py 에 두면 cost -> agent -> provider -> cost
# 순환이 생깁니다. 의존 방향은 한쪽이어야 합니다.

DEBATE_RULES = """[규칙]
- 한국어로 답하십시오.
- 근거를 먼저 제시하고 주장을 뒤에 두십시오.
- 상대를 인신공격하지 말고 주장만 다투십시오.
- 600자 이내로 쓰십시오.
- 당신이 어떤 모델인지, 어느 회사가 만들었는지 절대 언급하지 마십시오.
  자기소개, 서명, "AI로서" 같은 표현도 쓰지 마십시오."""

#: 합의 수렴 모드의 판단 블록. 파서(consensus.parse_consensus_block)가 이
#: 문구를 찾습니다. 프롬프트와 파서가 **같은 상수**를 보게 해서, 문구를 고칠 때
#: 한쪽만 고쳐 합의가 조용히 집계되지 않는 일을 막습니다.
CONSENSUS_MARKER = "[합의 판단]"
CONSENSUS_PROPOSAL = "[합의안]"
CONSENSUS_DISSENT = "[잔여 이견]"

CONSENSUS_RULES = f"""[규칙]
- 한국어로 답하십시오.
- 근거를 먼저 제시하고 주장을 뒤에 두십시오.
- 상대를 인신공격하지 말고 주장만 다투십시오.
- 판단 블록을 포함해 900자 이내로 쓰십시오.
- 발언 끝에 판단 블록을 붙이십시오. 문구를 바꾸면 합의로 집계되지 않습니다:
  {CONSENSUS_MARKER} AGREE 또는 COUNTER
  {CONSENSUS_PROPOSAL} ...
  {CONSENSUS_DISSENT} ... (없으면 "없음")
- 당신이 어떤 모델인지, 어느 회사가 만들었는지 절대 언급하지 마십시오.
  자기소개, 서명, "AI로서" 같은 표현도 쓰지 마십시오."""


def build_header(spec: AgentSpec, topic: str, mode: str = "adversarial") -> str:
    """참가자별 고정 헤더. 라운드가 바뀌어도 이 부분은 안 바뀝니다."""
    lines = [
        f"당신은 토론 참가자 «{spec.label}» 입니다.",
        f"[주제] {topic}",
        f"[당신의 역할] {spec.persona}",
    ]
    if spec.stance:
        lines.append(f"[당신의 입장] {spec.stance}")
    if mode == "consensus":
        lines.append(
            "[토론 방식] 이 토론은 승자를 가리지 않습니다. "
            "참가자 전원이 받아들일 수 있는 합의안을 만드는 것이 목적입니다."
        )
        lines.append(CONSENSUS_RULES)
    else:
        lines.append(DEBATE_RULES)
    return "\n\n".join(lines)


class ConfigError(Exception):
    """설정이 잘못됨. LLM 을 한 번도 부르기 전에 던집니다."""
