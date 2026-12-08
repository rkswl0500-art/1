"""합의 수렴 엔진의 부속품 — 판단 블록 파서, 정족수 판정, 합의문 작성자.

합의 모드는 **참가자 자신의 판단**을 근거로 삼습니다. 라운드가 끝나면 각
참가자가 발언 끝에 붙인 판단 블록

    [합의 판단] AGREE 또는 COUNTER
    [합의안] ...
    [잔여 이견] ...

을 읽어 동의 수를 세고, 정족수를 넘으면 그 라운드에서 조기 종료합니다.
별도의 순찰용 LLM 호출이 없으므로 무료 티어에서도 라운드당 비용이 늘지 않고,
`누가 동의했다고 했는가`가 프롬프트 원문과 파서 하나로 검증됩니다.

그 위에 **최종문 작성자**(ConsensusWriter)가 한 번 붙습니다. 미합의로 끝나면
"최종 절충안"을 써야 하는데, 이건 표를 세는 일이 아니라 문장을 쓰는 일이라
LLM 이 필요합니다. 호출은 토론 전체에 한 번입니다.

실패한 경로는 표만으로 글을 만드는 `synthesize_from_votes` 로 덮습니다 —
합의문이 매끄럽지 않을지는 몰라도, 토론 전체가 합의문 작성 실패로 날아가지는
않게 하기 위해서입니다.
"""

from __future__ import annotations

import json
import re
from typing import Callable, Sequence

from .models import (
    CONSENSUS_DISSENT,
    CONSENSUS_MARKER,
    CONSENSUS_PROPOSAL,
    ChatRequest,
    Consensus,
    ConsensusStance,
    ConsensusTally,
    ConsensusVote,
    Message,
    RoundResult,
)

#: 판단 블록의 판단 어휘. `[합의 판단]` **뒤의 낱말 하나**만 봅니다 —
#: 본문 어디에 '동의'가 나오는지와 무관하게 만듭니다.
_AGREE_WORDS = ("AGREE", "동의", "찬성", "수용")
_COUNTER_WORDS = ("COUNTER", "미동의", "비동의", "불동의", "이견", "반대", "거부")

#: 마지막 판단 블록을 씁니다. 모델이 초안을 고쳐 다시 쓰는 경우가 있고,
#: 그때 최종 입장은 뒤엣것입니다.
_STANCE_RE = re.compile(r"\[\s*합의\s*판단\s*\]\s*[:：]?\s*([^\n]*)")

#: `없음`/`없습니다` 로 남긴 칸은 이견 목록에 넣지 않습니다. 빈칸을 그대로
#: 모으면 합의에 도달했는데 '잔여 이견 3건' 처럼 보입니다.
_EMPTY_DISSENTS = {"", "없음", "없습니다", "해당 없음", "해당없음", "n/a", "none", "-"}


def _section(text: str, *names: str) -> str:
    """`[이름]` 다음부터 다음 `[` 앞까지. 문구는 모델이 조금 흘려도 받습니다."""
    pattern = "|".join(re.escape(n.strip("[]")) for n in names)
    match = re.search(
        rf"\[\s*(?:{pattern})\s*\]\s*[:：]?\s*(.*?)(?=\n\s*\[|\Z)",
        text, re.S,
    )
    return " ".join(match.group(1).split()) if match else ""


def _stance(raw: str) -> ConsensusStance:
    """판단 낱말 → agree/counter/unknown.

    '미동의'는 '동의'를 포함하므로 **반대 어휘를 먼저** 봅니다. 순서를 뒤집으면
    반대가 동의로 집계되고, 그건 합의를 거짓으로 만드는 버그입니다.
    """
    upper = raw.strip().upper()
    if not upper:
        return "unknown"
    if any(word.upper() in upper for word in _COUNTER_WORDS):
        return "counter"
    if any(word.upper() in upper for word in _AGREE_WORDS):
        return "agree"
    return "unknown"


def parse_consensus_block(text: str) -> tuple[ConsensusStance, str, str]:
    """발언 하나에서 (판단, 합의안, 잔여 이견) 을 꺼냅니다.

    블록이 없으면 `("unknown", "", "")` 입니다. 예외를 던지지 않는 이유는
    모델이 형식을 지키지 않은 것이 토론을 중단시킬 이유는 아니기 때문입니다 —
    대신 그 표를 동의로 세지 않고, 왜 합의가 안 됐는지 화면에 남깁니다.
    """
    last = None
    for last in _STANCE_RE.finditer(text or ""):
        pass
    if last is None:
        return "unknown", "", ""
    # 섹션은 **마지막 판단 블록 뒤에서만** 찾습니다. 모델이 초안을 고쳐 다시 쓸 때
    # 앞 블록의 합의안을 집어 오면, 판단과 제안이 서로 다른 판본에서 섞입니다.
    tail = text[last.start():]
    return (
        _stance(last.group(1)),
        _section(tail, CONSENSUS_PROPOSAL, "[절충안]", "[제안]"),
        _section(tail, CONSENSUS_DISSENT, "[남은 이견]", "[잔여이견]"),
    )


def collect_votes(
    result: RoundResult,
    label_of: Callable[[str], str],
    *,
    scrub: Callable[[str], str] | None = None,
) -> tuple[ConsensusVote, ...]:
    """한 라운드의 성공 발언에서 판단을 모읍니다.

    실패한 발언은 표가 없습니다 — 드롭된 참가자를 '이견'으로 세면 남은 사람이
    만장일치여도 합의가 막힙니다. 엔진이 생존자만 넘기는 것이 1차 방어선이고,
    여기서 `status == "ok"` 를 한 번 더 확인합니다.

    `scrub` 은 합의문 작성자에게 보낼 텍스트를 익명화합니다. 참가자 발언이
    그대로 판정 프롬프트로 흘러가는 경로를 하나 더 만들지 않기 위해서입니다.
    """
    votes: list[ConsensusVote] = []
    for utterance in result.utterances:
        if utterance.status != "ok":
            continue
        stance, proposal, dissent = parse_consensus_block(utterance.content)
        if scrub is not None:
            proposal = " ".join(scrub(proposal).split())
            dissent = " ".join(scrub(dissent).split())
        votes.append(ConsensusVote(
            agent_id=utterance.agent_id,
            label=label_of(utterance.agent_id),
            stance=stance,
            proposal=proposal,
            dissent=dissent,
        ))
    return tuple(votes)


def tally_votes(round_no: int, votes: Sequence[ConsensusVote],
                threshold: float = 1.0) -> ConsensusTally:
    """동의 수를 세어 조기 종료 여부를 냅니다.

    `unknown`(블록 없음/형식 위반)을 동의로 세지 않습니다. 형식을 무시한 모델이
    합의를 만들어 내는 것이 이 기능의 가장 나쁜 실패이기 때문입니다.
    """
    return ConsensusTally(round_no=round_no, votes=tuple(votes),
                          threshold=max(0.0, min(1.0, threshold)))


def _clean(items: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for item in items:
        flat = " ".join(str(item or "").split())
        if flat and flat.lower() not in _EMPTY_DISSENTS and flat not in out:
            out.append(flat)
    return tuple(out)


def synthesize_from_votes(
    *, topic: str, votes: Sequence[ConsensusVote], reached: bool,
    round_no: int, finisher: str = "votes",
) -> Consensus:
    """표만으로 최종문을 만듭니다. LLM 호출이 실패했을 때의 안전망입니다.

    문장은 투박하지만 **내용은 참가자가 쓴 것 그대로**입니다 — 없는 합의를
    만들어 내지 않는 쪽이 문체보다 중요합니다.
    """
    agrees = [v for v in votes if v.stance == "agree"]
    counters = [v for v in votes if v.stance == "counter"]
    proposals = _clean([v.proposal for v in agrees] or [v.proposal for v in votes])
    dissents = _clean([v.dissent for v in counters] + [v.proposal for v in counters])

    if reached:
        summary = (
            f"참가자 {len(agrees)}/{len(votes)}명이 제{round_no}라운드에서 합의했습니다. "
            + (proposals[0] if proposals else "합의안 문구가 비어 있습니다.")
        )
    else:
        summary = (
            f"제{round_no}라운드까지 전원 합의에 이르지 못했습니다. "
            f"동의 {len(agrees)}명 · 이견 {len(counters)}명."
            + (f" 남은 쟁점: {dissents[0]}" if dissents else "")
        )
    return Consensus(
        reached=reached, round_no=round_no, summary=summary,
        agreed_points=proposals, remaining_dissents=dissents,
        finisher=finisher, votes=tuple(votes),
    )


_COVER_PROMPT = """당신은 토론의 합의 정리자입니다. 참가자가 아니며 어느 편도 들지 않습니다.

«{topic}» 토론에서 참가자들이 아래와 같이 합의 판단을 냈습니다.

[쟁점]
{issues}

[라운드별 판단]
{history}

[최종 상태] {state}

[지시]
{instruction}

- summary: 2~3문장의 한국어.
- agreed_points: 합의된 항목. 각 1문장, 최대 5개.
- remaining_dissents: 남은 이견. 각 1문장, 최대 5개. 없으면 빈 배열.
- 새로운 주장을 보태지 마십시오. 참가자가 실제로 쓴 내용만 정리하십시오.
- 다른 말 없이 아래 JSON 만 출력하십시오.

{{"summary": "...", "agreed_points": ["..."], "remaining_dissents": ["..."]}}"""

_REACHED_INSTRUCTION = (
    "참가자들이 동의한 합의안을 하나의 문장 묶음으로 정리하십시오. "
    "동의하지 않은 참가자가 있으면 그 이견을 remaining_dissents 에 남기십시오."
)
_COMPROMISE_INSTRUCTION = (
    "합의에 이르지 못했습니다. 양측이 받아들일 수 있는 **최종 절충안**을 "
    "summary 에 쓰고, 양보할 수 있는 지점과 끝내 해결되지 않은 이견을 "
    "agreed_points / remaining_dissents 에 나눠 쓰십시오. 어느 한쪽 편을 들지 마십시오."
)


class ConsensusWriter:
    """토론 전체에 한 번 부르는 합의문/절충안 작성자.

    `finisher` 는 이 작성자가 누구인지를 결과에 남깁니다. 심판이 설정돼 있으면
    심판 모델이 절충안을 쓰고(finisher="judge"), 없으면 사회자 모델이 씁니다
    (finisher="moderator"). 화면과 기록에서 이 둘을 구분해야 "심판이 정리한
    절충안"과 "사회자가 정리한 절충안"을 같은 신뢰도로 읽지 않습니다.
    """

    def __init__(
        self,
        provider,
        model: str,
        *,
        finisher: str = "moderator",
        max_tokens: int = 1400,
        timeout_s: float = 120.0,
    ) -> None:
        self._provider = provider
        self._model = model
        self._finisher = finisher
        self._max_tokens = max_tokens
        self._timeout_s = timeout_s

    async def finish(
        self,
        *,
        topic: str,
        issues: Sequence,
        history: Sequence[ConsensusTally],
        reached: bool,
        round_no: int,
    ) -> Consensus:
        last = history[-1] if history else None
        votes = last.votes if last else ()
        issue_text = "\n".join(f"  {i.id}) {i.title}" for i in issues) or "  (없음)"
        lines: list[str] = []
        for tally in history:
            said = " | ".join(
                f"{v.label} {v.stance.upper()}"
                + (f" — 합의안: {v.proposal}" if v.proposal else "")
                + (f" / 잔여 이견: {v.dissent}" if v.dissent else "")
                for v in tally.votes
            )
            lines.append(f"R{tally.round_no}: {said}")
        state = (f"참가자 동의로 합의 도달 (R{round_no})" if reached
                 else f"최대 R{round_no} 라운드까지 미합의 — 절충안이 필요함")
        prompt = _COVER_PROMPT.format(
            topic=topic, issues=issue_text,
            history="\n".join(lines) or "  (없음)",
            state=state,
            instruction=_REACHED_INSTRUCTION if reached else _COMPROMISE_INSTRUCTION,
        )
        resp = await self._provider.chat(ChatRequest(
            model=self._model,
            messages=(Message("system", prompt),),
            temperature=0.2,
            max_tokens=self._max_tokens,
            timeout_s=self._timeout_s,
            purpose="consensus",
            round_no=round_no,
        ))
        summary, agreed, dissents = _parse_cover(resp.text)
        return Consensus(
            reached=reached, round_no=round_no, summary=summary,
            agreed_points=_clean(agreed), remaining_dissents=_clean(dissents),
            finisher=self._finisher, finisher_model=resp.model, votes=tuple(votes),
        )


def _parse_cover(raw: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """JSON 우선, 실패하면 본문 전체를 summary 로. 예외를 던지지 않습니다.

    실패 시 예외를 던지면 엔진이 표 기반 폴백으로 가는데, 그 폴백은 모델이
    이미 쓴 좋은 문장을 버립니다. 여기서는 **무엇이든 살리는 쪽**을 골라
    호출자가 문장 하나를 잃지 않게 하고, 파싱 실패 여부는 호출자가 판단합니다.
    """
    text = (raw or "").strip()
    if "```" in text:
        text = re.sub(r"^```[a-z]*\n?|```$", "", text, flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            data = None
        if isinstance(data, dict):
            summary = " ".join(str(data.get("summary") or "").split())
            agreed = _as_list(data.get("agreed_points"))
            dissents = _as_list(data.get("remaining_dissents"))
            if summary:
                return summary, agreed, dissents
            return " ".join(_as_list(data.get("agreed_points"))), agreed, dissents
    return " ".join(text.split()), (), ()


def _as_list(value) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value if str(v).strip())
    return ()


def outcome_for(
    *, topic: str, history: Sequence[ConsensusTally], reached: bool,
) -> Consensus:
    """작성자가 실패했을 때 엔진이 부르는 결정론적 마지막 수단."""
    last = history[-1] if history else None
    votes = last.votes if last else ()
    return synthesize_from_votes(
        topic=topic, votes=votes, reached=reached,
        round_no=last.round_no if last else 0,
        finisher="votes",
    )


#: 외부에서 자주 쓰는 이름들. `ConsensusStance` 는 models 에 있지만,
#: 이 모듈을 통해 들어오는 쪽이 자연스럽습니다.
__all__ = [
    "ConsensusStance",
    "ConsensusWriter",
    "collect_votes",
    "outcome_for",
    "parse_consensus_block",
    "synthesize_from_votes",
    "tally_votes",
]

#: 파서가 인식하는 표식. 테스트·문서가 같은 값을 보게 합니다.
MARKERS: tuple[str, str, str] = (CONSENSUS_MARKER, CONSENSUS_PROPOSAL, CONSENSUS_DISSENT)
