"""Provider 레이어. 인터페이스는 ChatProvider 하나뿐입니다.

구현체:
  OpenAICompatProvider  OpenAI 호환 엔드포인트면 무엇이든. base_url 로 결정.
  FakeProvider          결정론적 가짜. 지연/실패를 심을 수 있음.

데코레이터(역시 ChatProvider):
  RetryingProvider      재시도 + 백오프. 429 는 Retry-After 존중.
  MeteredProvider       토큰/비용/지연을 원장에 기록.

재시도와 계측을 구현체가 아니라 데코레이터로 둔 덕분에, 프로바이더를 추가해도
그 두 정책을 다시 짤 필요가 없습니다. 조립은 build_pool() 이 합니다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import random
import time
from dataclasses import dataclass, replace
from typing import (
    Callable, Collection, Literal, Mapping, Protocol, Sequence, runtime_checkable,
)

import httpx

from .config import FAKE_PROVIDER, ProviderRegistry, ProviderSlot, Settings
from .cost import CostMeter, estimate_tokens
from .models import (
    CONSENSUS_MARKER, RUBRIC_KEYS, AgentSpec, ChatRequest, ChatResponse, ConfigError, Usage,
)

# ── 모델 용도 추정 ───────────────────────────────────────────────────────────

#: 채팅이 아닌 것이 거의 확실한 모델 패턴. (패턴, 사람이 읽을 용도)
#:
#: 프로바이더의 /models 는 용도를 알려주지 않습니다. Groq 만 해도 음성인식·음성합성·
#: 프롬프트 필터·안전성 분류를 채팅 모델과 한 목록에 섞어 돌려줍니다. 실제로
#: whisper 를 심판으로 골라 400 "does not support chat completions" 를 받았습니다.
#:
#: **숨기지 않고 분류만 합니다.** 목록에서 빼버리면 이 표에 없는 새 모델이 나왔을
#: 때 쓸 수 없게 되고, 프로바이더는 새 모델을 계속 냅니다. 모르는 모델은 채팅으로
#: 간주하는 쪽이 안전한 기본값입니다 — 틀려도 400 한 번이면 드러납니다.
NON_CHAT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("whisper", "음성 인식"),
    ("transcrib", "음성 인식"),
    ("orpheus", "음성 합성"),
    ("playai", "음성 합성"),
    ("-tts", "음성 합성"),
    ("tts-", "음성 합성"),
    ("embed", "임베딩"),
    ("rerank", "재순위"),
    ("guard", "안전성 분류·프롬프트 필터"),
    ("moderat", "안전성 분류"),
)


def looks_non_chat(model_id: str) -> str | None:
    """채팅 불가로 **보이는** 이유. 확신이 아니라 힌트입니다."""
    name = model_id.lower()
    for pattern, purpose in NON_CHAT_PATTERNS:
        if pattern in name:
            return purpose
    return None


#: `reasoning_effort` 를 받는다고 문서로 확인한 모델 계열.
#:
#:   gemini-2.5 / gemini-3  OpenAI 호환 엔드포인트가 thinking_budget/level 로 매핑
#:   gpt-oss                Groq: low/medium/high, 범위 밖이면 400
#:
#: 슬롯 정책이 auto 일 때만 이 표를 봅니다. 표에 없는 모델은 **보내지 않습니다**
#: — Groq 는 미지원 값에 400 을 내므로, 모르는 모델에 보내면 판정 단계에서
#: 토론 전체를 날릴 수 있습니다. 새 모델은 슬롯을 on 으로 두면 됩니다.
#: (Qwen 은 none/default 라는 다른 값 체계를 써서 일부러 넣지 않았습니다.)
REASONING_EFFORT_PATTERNS: tuple[str, ...] = ("gemini-2.5", "gemini-3", "gpt-oss")

#: 보낼 수 있는 값. 'none' 은 뺐습니다 — Gemini 3 는 사고를 끌 수 없고
#: gpt-oss 는 그 값을 받지 않습니다.
REASONING_EFFORTS: tuple[str, ...] = ("minimal", "low", "medium", "high")

#: 서버가 거부했을 때 물러설 값. Gemini(2.5/3)와 gpt-oss 가 공통으로 받습니다.
_SAFE_EFFORT = "low"


def supports_reasoning_effort(model_id: str) -> bool:
    name = model_id.lower()
    return any(p in name for p in REASONING_EFFORT_PATTERNS)


def _rejects_reasoning(resp: httpx.Response) -> bool:
    """400 이 사고 수준 때문인지.

    Gemini: "Thinking level MEDIUM is not supported", Groq: reasoning_effort 범위
    오류. 문구가 바뀔 수 있어 단어로만 봅니다 — 놓치면 원래대로 FatalError 가
    나므로, 오탐보다 미탐이 안전한 쪽입니다.
    """
    if resp.status_code != 400:
        return False
    text = resp.text.lower()
    return any(w in text for w in ("reasoning", "thinking", "effort"))


# ── 에러 ─────────────────────────────────────────────────────────────────────


class ProviderError(Exception):
    """프로바이더 호출 실패의 최상위."""


class RetryableError(ProviderError):
    """일시적 실패. 재시도 가치가 있음 (5xx, 타임아웃, 커넥션 끊김)."""


class RateLimitError(RetryableError):
    """429. 재시도하되 더 오래 기다립니다."""

    def __init__(self, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class FatalError(ProviderError):
    """재시도해도 소용없음 (401, 400, 모델 없음). 즉시 포기."""


# ── 인터페이스 ───────────────────────────────────────────────────────────────


@runtime_checkable
class ChatProvider(Protocol):
    name: str

    async def chat(self, req: ChatRequest) -> ChatResponse: ...

    async def list_models(self) -> list[str]: ...

    async def aclose(self) -> None: ...


# ── 실제 구현체 ──────────────────────────────────────────────────────────────


class OpenAICompatProvider:
    """OpenAI 호환(`/chat/completions`) 엔드포인트 클라이언트.

    base_url 하나만 다르면 OpenAI, Groq, OpenRouter, 로컬 vLLM/Ollama 어디든
    같은 코드로 붙습니다. api_key 가 없으면 Authorization 헤더를 아예 안 붙여
    인증 없는 로컬 엔드포인트도 그대로 지원합니다.
    """

    def __init__(self, slot: ProviderSlot, *, timeout_s: float = 120.0,
                 max_connections: int = 10,
                 transport: httpx.AsyncBaseTransport | None = None,
                 dump: Callable[[ChatRequest, dict], None] | None = None) -> None:
        self.name = slot.name
        self._reasoning_policy = slot.reasoning
        #: 원본 응답을 그대로 넘겨받는 훅. 잘림 원인 규명용(--dump-raw).
        self._dump = dump
        self._base_url = slot.base_url
        headers = {"content-type": "application/json"}
        if slot.has_key:
            assert slot.api_key is not None
            headers["authorization"] = f"Bearer {slot.api_key.get_secret_value()}"
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=timeout_s,
            limits=httpx.Limits(max_connections=max_connections),
            transport=transport,  # 테스트에서 MockTransport 주입용
        )

    def effort_for(self, req: ChatRequest) -> str | None:
        """이 요청에 실제로 실어 보낼 사고 수준."""
        effort = req.reasoning_effort
        if not effort or self._reasoning_policy == "off":
            return None
        if self._reasoning_policy == "auto" and not supports_reasoning_effort(req.model):
            return None
        return effort

    async def _post(self, payload: dict, timeout_s: float) -> httpx.Response:
        try:
            return await self._client.post(
                "/chat/completions", json=payload, timeout=timeout_s
            )
        except httpx.TimeoutException as e:
            raise RetryableError(f"{self.name}: timeout ({e})") from e
        except httpx.TransportError as e:
            raise RetryableError(f"{self.name}: transport error ({e})") from e

    async def chat(self, req: ChatRequest) -> ChatResponse:
        payload: dict = {
            "model": req.model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            "temperature": req.temperature,
        }
        if req.max_tokens is not None:
            payload["max_tokens"] = req.max_tokens
        effort = self.effort_for(req)
        if effort:
            payload["reasoning_effort"] = effort

        started = time.perf_counter()
        resp = await self._post(payload, req.timeout_s)

        # 서버가 그 사고 수준을 거부하면 한 번 물러섭니다: 요청값 → low → (안 보냄).
        # 문서상 Gemini 3 일부 버전이 minimal/medium 을, gpt-oss 가 범위 밖 값을
        # 400 으로 거부합니다. 판정 단계에서 400 으로 죽으면 토론 전체가 날아가므로
        # 여기서 흡수하고, 무엇을 바꿨는지는 응답에 남깁니다.
        note = None
        while effort and _rejects_reasoning(resp):
            fallback = _SAFE_EFFORT if effort != _SAFE_EFFORT else None
            note = (f"{effort} 거부 → {fallback}" if fallback
                    else f"{effort} 거부 → 보내지 않음(모델 기본값)")
            effort = fallback
            if effort:
                payload["reasoning_effort"] = effort
            else:
                payload.pop("reasoning_effort", None)
            resp = await self._post(payload, req.timeout_s)
        latency_ms = int((time.perf_counter() - started) * 1000)

        self._raise_for_status(resp)

        try:
            body = resp.json()
            choice = body["choices"][0]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise RetryableError(f"{self.name}: 응답 형식이 예상과 다름 ({e})") from e

        if self._dump is not None:
            self._dump(req, body)

        message = choice.get("message") or {}
        text = _extract_text(message)
        finish_reason = choice.get("finish_reason")

        if not text.strip():
            # 조용히 빈 발언을 반환하면 토론에 빈 턴이 생기고 Judge 는 그걸
            # "논거 없음"으로 채점합니다. 실패로 올려 재시도/dropout 을 태웁니다.
            hint = ""
            if message.get("reasoning_content") or message.get("reasoning"):
                hint = " (reasoning 필드에는 내용이 있음 — 이 엔드포인트는 본문을 " \
                       "별도 필드로 반환하는 것으로 보입니다)"
            raise RetryableError(
                f"{self.name}: 본문이 비어 있습니다 "
                f"(finish_reason={finish_reason!r}){hint}"
            )

        raw_usage = body.get("usage") or {}
        return ChatResponse(
            text=text,
            model=body.get("model") or req.model,
            usage=Usage(
                prompt_tokens=int(raw_usage.get("prompt_tokens", 0)),
                completion_tokens=int(raw_usage.get("completion_tokens", 0)),
            ),
            latency_ms=latency_ms,
            finish_reason=finish_reason,
            reasoning_effort=effort,
            reasoning_note=note,
        )

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.status_code < 400:
            return
        snippet = resp.text[:300]
        if resp.status_code == 429:
            raw = resp.headers.get("retry-after")
            retry_after: float | None = None
            if raw:
                try:
                    retry_after = float(raw)
                except ValueError:
                    retry_after = None
            raise RateLimitError(f"{self.name}: 429 rate limited — {snippet}", retry_after)
        if resp.status_code >= 500:
            raise RetryableError(f"{self.name}: {resp.status_code} — {snippet}")
        raise FatalError(f"{self.name}: {resp.status_code} — {snippet}")

    async def list_models(self) -> list[str]:
        try:
            resp = await self._client.get("/models")
        except httpx.HTTPError as e:
            raise RetryableError(f"{self.name}: /models 실패 ({e})") from e
        self._raise_for_status(resp)
        body = resp.json()
        return [str(m.get("id")) for m in body.get("data", []) if m.get("id")]

    async def aclose(self) -> None:
        await self._client.aclose()



def _extract_text(message: Mapping) -> str:
    """message.content 를 문자열로 정규화합니다.

    OpenAI 호환을 표방해도 content 의 모양이 갈립니다. 문자열인 곳도 있고,
    `[{"type": "text", "text": ...}, ...]` 처럼 파트 리스트인 곳도 있습니다.
    리스트를 그대로 두면 ChatResponse.text 에 str 이 아닌 값이 들어가고
    Agent 의 .strip() 에서 터집니다 — 실험으로 확인한 실제 동작입니다.
    """
    content = message.get("content")
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping):
                value = part.get("text") or part.get("content") or ""
                if isinstance(value, str):
                    parts.append(value)
        return "".join(parts)
    return str(content)


# ── Fake ─────────────────────────────────────────────────────────────────────

FailMode = Literal["500", "429", "timeout", "fatal"]


@dataclass(frozen=True, slots=True)
class FakeBehavior:
    latency_ms: int = 800
    #: 앞의 N 번 호출을 실패시킵니다. 재시도 경로 검증용.
    fail_first_n: int = 0
    fail_mode: FailMode = "500"
    fail_always: bool = False
    #: 이 라운드들에서만 실패시킵니다. dropout 이 이후 라운드에 미치는 영향을
    #: 검증하려면 "R2 에서만 죽는" 참가자가 필요합니다.
    fail_rounds: frozenset[int] = frozenset()
    #: 합의 모드에서 낼 판단.
    #:
    #:   late     R1 COUNTER → R2 부터 AGREE (기본). 합의는 보통 R2 에 생깁니다.
    #:   agree    항상 AGREE
    #:   counter  항상 COUNTER (미합의 → 절충안 경로)
    #:   unknown  판단 블록을 아예 쓰지 않음 (형식 위반이 합의를 만들지 않는지)
    #:
    #: 대립 모드에서는 쓰이지 않습니다 — 합의 지시가 프롬프트에 있을 때만 붙습니다.
    consensus: str = "late"


_FAKE_OPENERS = (
    "이 주제에서 결정적인 변수는 측정 방식입니다.",
    "반대편이 전제로 삼는 인과관계부터 의심해야 합니다.",
    "통계보다 먼저 정의를 합의해야 논쟁이 성립합니다.",
    "단기 효과와 장기 효과를 섞어 말하면 결론이 왜곡됩니다.",
    "비용을 누가 부담하는지를 빼놓으면 절반만 본 것입니다.",
)
_FAKE_BODIES = (
    "관측된 지표가 실제 성과를 대리한다는 보장이 없고, 대리변수가 어긋나면 결론 전체가 흔들립니다.",
    "제도를 도입한 조직과 도입하지 않은 조직은 애초에 특성이 다르므로 선택편향을 통제해야 합니다.",
    "전환 비용은 초기에 집중되고 편익은 뒤늦게 나타나므로 관측 구간에 따라 부호가 뒤집힙니다.",
    "평균값 뒤에 분산이 숨어 있어, 특정 직군에서만 성립하는 효과가 전체 효과로 포장됩니다.",
    "반대 사례가 존재한다는 사실만으로는 일반화를 무너뜨리지 못하며 빈도를 따져야 합니다.",
)
#: 사회자(쟁점 추출) 호출에 대한 fake 응답. 실제 모델은 JSON 을 돌려줍니다.
_FAKE_ISSUES_JSON = """{"issues": [
  "생산성 측정 지표가 실제 성과를 대리하는가",
  "전환 비용과 장기 편익 중 어느 구간을 기준으로 볼 것인가",
  "직군별 편차를 전체 효과로 일반화할 수 있는가",
  "신입 온보딩과 암묵지 전수에 미치는 영향"
]}"""

def _fake_verdict(prompt_text: str) -> str:
    """fake 판정. 프롬프트에 등장하는 라벨을 그대로 채점 대상으로 씁니다 —
    라벨을 지어내면 Judge 파서의 라벨 검증이 의미를 잃습니다."""
    labels = sorted(set(re.findall(r"참가자 [A-Z]", prompt_text)))
    if not labels:
        labels = ["참가자 A", "참가자 B"]
    digest = hashlib.sha256(prompt_text.encode()).digest()
    score = lambda i, k: 4 + (digest[(i * 4 + k) % len(digest)] % 7)  # noqa: E731
    issues = sorted(set(re.findall(r"\b(i\d+)\)", prompt_text))) or ["i1"]
    totals = {L: sum(score(i, k) for k in range(4)) for i, L in enumerate(labels)}
    best = max(totals, key=lambda L: totals[L])
    return json.dumps({
        "per_issue": [
            {"issue_id": iid,
             "scores": {L: score(i, n) for i, L in enumerate(labels)},
             "reasoning": "측정 방법의 타당성에서 갈렸다."}
            for n, iid in enumerate(issues)
        ],
        # 축을 여기서 또 적지 않습니다. UI 표·CLI 출력·fake 판정 세 곳이 각자
        # 하드코딩하고 있었고, '일관성' 을 추가했을 때 전부 어긋날 뻔했습니다.
        "rubric": {L: {k: score(i, n) for n, k in enumerate(RUBRIC_KEYS)}
                   for i, L in enumerate(labels)},
        "winner": best,
        "margin": "narrow",
        "conclusion": f"{best} 가 근거의 구체성에서 앞섰다.",
        "dissent": f"{best} 는 온보딩 비용 논점에 끝까지 답하지 않았다.",
    }, ensure_ascii=False)


_FAKE_CLOSERS = (
    "따라서 저는 조건부로만 이 주장에 동의합니다.",
    "그러므로 입증 책임은 여전히 반대편에 있습니다.",
    "이 지점이 해소되기 전까지 결론을 유보해야 합니다.",
)

#: fake 합의안·잔여 이견. 지시 블록의 **문구**를 그대로 씁니다 — 파서가 읽는
#: 형식과 fake 가 내는 형식이 갈라지면 fake 검증이 의미를 잃습니다.
_FAKE_PROPOSALS = (
    "측정 지표를 도입하되 직군별로 분리해 발표하는 조건으로 받아들일 수 있습니다.",
    "전환 비용은 6개월 시범 기간으로 한정하고, 그 뒤 성과로 재검토하는 선에서 합의합니다.",
    "정의를 먼저 합의하고 수치 해석은 그 정의에 묶는 조건이면 동의합니다.",
)
_FAKE_DISSENTS = (
    "온보딩 비용을 누가 부담하는지는 아직 정해지지 않았습니다.",
    "표본이 특정 직군에 치우친 문제는 해소되지 않았습니다.",
)


def _fake_stance(behavior: FakeBehavior, round_no: int | None) -> str:
    mode = (behavior.consensus or "late").lower()
    if mode == "agree":
        return "AGREE"
    if mode == "counter":
        return "COUNTER"
    if mode == "unknown":
        return ""
    return "AGREE" if (round_no or 1) >= 2 else "COUNTER"


def _fake_consensus_block(behavior: FakeBehavior, req: ChatRequest, text: str) -> str:
    """합의 지시가 있을 때만 판단 블록을 붙입니다.

    대립 모드 프롬프트에도 붙이면 기존 테스트·출력이 전부 달라집니다. 모드를
    프롬프트로 판별하는 것이 fake 의 책임 범위입니다.
    """
    stance = _fake_stance(behavior, req.round_no)
    if not stance:
        return text
    digest = hashlib.sha256(f"{req.model}|{stance}|{req.round_no}".encode()).digest()
    proposal = _FAKE_PROPOSALS[digest[0] % len(_FAKE_PROPOSALS)]
    dissent = ("없음" if stance == "AGREE"
               else _FAKE_DISSENTS[digest[1] % len(_FAKE_DISSENTS)])
    return (f"{text}\n\n"
            f"[합의 판단] {stance}\n"
            f"[합의안] {proposal}\n"
            f"[잔여 이견] {dissent}")


def _fake_consensus(prompt_text: str) -> str:
    """fake 합의문/절충안. 프롬프트의 라벨과 상태를 그대로 반영합니다."""
    digest = hashlib.sha256(prompt_text.encode()).digest()
    labels = sorted(set(re.findall(r"참가자 [A-Z]", prompt_text)))
    reached = "합의 도달" in prompt_text
    agreed = _FAKE_PROPOSALS[digest[0] % len(_FAKE_PROPOSALS)]
    dissent = _FAKE_DISSENTS[digest[1] % len(_FAKE_DISSENTS)]
    if reached:
        summary = (f"{', '.join(labels) or '참가자 A, 참가자 B'} 가 "
                   f"측정 지표를 분리해 발표하는 조건에 합의했습니다.")
        return json.dumps({"summary": summary, "agreed_points": [agreed],
                           "remaining_dissents": []}, ensure_ascii=False)
    summary = ("전원 합의에는 이르지 못했지만, 시범 기간을 두고 성과로 재검토하는 "
               "절충안으로 마감합니다.")
    return json.dumps({"summary": summary, "agreed_points": [agreed],
                       "remaining_dissents": [dissent]}, ensure_ascii=False)


class FakeProvider:
    """결정론적 가짜 프로바이더.

    테스트 픽스처가 아니라 1급 실행 모드입니다. 병렬성/재시도/dropout/컨텍스트
    구성 같은 항목은 실제 모델보다 여기서 **더 정확하게** 검증됩니다 — 재현이
    되니까요. 같은 입력이면 항상 같은 출력이 나옵니다.
    """

    def __init__(
        self,
        behaviors: Mapping[str, FakeBehavior] | None = None,
        default: FakeBehavior | None = None,
    ) -> None:
        self.name = FAKE_PROVIDER
        self._behaviors = dict(behaviors or {})
        self._default = default or FakeBehavior()
        self._calls: dict[str, int] = {}

    def behavior_for(self, model: str) -> FakeBehavior:
        return self._behaviors.get(model, self._default)

    async def chat(self, req: ChatRequest) -> ChatResponse:
        b = self.behavior_for(req.model)
        seen = self._calls.get(req.model, 0)
        self._calls[req.model] = seen + 1

        in_failing_round = req.round_no is not None and req.round_no in b.fail_rounds
        if b.fail_always or seen < b.fail_first_n or in_failing_round:
            await asyncio.sleep(min(b.latency_ms, 50) / 1000)
            raise _fake_failure(self.name, req.model, b.fail_mode)

        await asyncio.sleep(b.latency_ms / 1000)

        prompt_text = "\n".join(m.content for m in req.messages)
        text = self._compose(req, prompt_text)
        if req.purpose == "issues":
            text = _FAKE_ISSUES_JSON
        elif req.purpose == "summary":
            text = self._compose_summary(req, prompt_text)
        elif req.purpose == "judge":
            text = _fake_verdict(prompt_text)
        elif req.purpose == "consensus":
            text = _fake_consensus(prompt_text)
        elif CONSENSUS_MARKER in prompt_text:
            text = _fake_consensus_block(b, req, text)
        return ChatResponse(
            text=text,
            model=req.model,
            usage=Usage(
                prompt_tokens=estimate_tokens(prompt_text),
                completion_tokens=estimate_tokens(text),
            ),
            latency_ms=b.latency_ms,
            finish_reason="stop",
        )

    def _compose(self, req: ChatRequest, prompt_text: str) -> str:
        digest = hashlib.sha256(f"{req.model}|{prompt_text}".encode()).digest()
        pick = lambda seq, i: seq[digest[i] % len(seq)]  # noqa: E731
        return (
            f"{pick(_FAKE_OPENERS, 0)} "
            f"{pick(_FAKE_BODIES, 1)} "
            f"{pick(_FAKE_BODIES, 2)} "
            f"{pick(_FAKE_CLOSERS, 3)}"
        )

    def _compose_summary(self, req: ChatRequest, prompt_text: str) -> str:
        digest = hashlib.sha256(prompt_text.encode()).digest()
        return (
            f"양측은 측정 방법의 타당성을 두고 갈렸고, "
            f"{_FAKE_BODIES[digest[0] % len(_FAKE_BODIES)]} "
            f"쟁점 중 정의 합의 문제는 아직 해소되지 않았다."
        )

    async def list_models(self) -> list[str]:
        return sorted({*self._behaviors, "fake-a", "fake-b"})

    async def aclose(self) -> None:
        return None


def _fake_failure(provider: str, model: str, mode: FailMode) -> ProviderError:
    if mode == "429":
        return RateLimitError(f"{provider}/{model}: 주입된 429", retry_after_s=0.01)
    if mode == "timeout":
        return RetryableError(f"{provider}/{model}: 주입된 timeout")
    if mode == "fatal":
        return FatalError(f"{provider}/{model}: 주입된 401")
    return RetryableError(f"{provider}/{model}: 주입된 500")


# ── 데코레이터 ───────────────────────────────────────────────────────────────


class RetryingProvider:
    """재시도 + 지수 백오프. 감싼 대상도 ChatProvider 이므로 무엇이든 감쌉니다.

    429 는 일반 5xx 와 다르게 취급합니다. 무료 프로바이더는 레이트리밋이 빡빡해
    1s/2s/4s 로는 부족하고, Retry-After 를 주면 그 값을 그대로 따릅니다.
    FatalError 는 재시도하지 않고 즉시 올려보냅니다.
    """

    def __init__(
        self,
        inner: ChatProvider,
        *,
        attempts: int = 3,
        base_delay_s: float = 1.0,
        rate_limit_base_delay_s: float = 4.0,
        max_delay_s: float = 30.0,
        sleep=asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._inner = inner
        self.name = inner.name
        self._attempts = max(1, attempts)
        self._base = base_delay_s
        self._rl_base = rate_limit_base_delay_s
        self._max = max_delay_s
        self._sleep = sleep
        self._rng = rng or random.Random(0)

    async def chat(self, req: ChatRequest) -> ChatResponse:
        started = time.perf_counter()
        last: ProviderError | None = None

        for attempt in range(1, self._attempts + 1):
            try:
                resp = await self._inner.chat(req)
            except FatalError:
                raise  # 재시도 무의미
            except RetryableError as e:
                last = e
                if attempt == self._attempts:
                    break
                await self._sleep(self._delay_for(e, attempt))
                continue
            return replace(
                resp,
                latency_ms=int((time.perf_counter() - started) * 1000),
                attempts=attempt,
            )

        assert last is not None
        raise RetryableError(
            f"{self.name}: {self._attempts}회 시도 모두 실패 — {last}"
        ) from last

    def _delay_for(self, err: RetryableError, attempt: int) -> float:
        if isinstance(err, RateLimitError) and err.retry_after_s is not None:
            return min(err.retry_after_s, self._max)
        base = self._rl_base if isinstance(err, RateLimitError) else self._base
        backoff = min(base * (2 ** (attempt - 1)), self._max)
        return backoff * (0.8 + 0.4 * self._rng.random())  # 지터

    async def list_models(self) -> list[str]:
        return await self._inner.list_models()

    async def aclose(self) -> None:
        await self._inner.aclose()


class MeteredProvider:
    """모든 호출의 토큰/비용/지연을 원장에 남깁니다."""

    def __init__(self, inner: ChatProvider, meter: CostMeter, purpose: str = "debate") -> None:
        self._inner = inner
        self._meter = meter
        self._purpose = purpose
        self.name = inner.name

    async def chat(self, req: ChatRequest) -> ChatResponse:
        resp = await self._inner.chat(req)
        self._meter.record(
            # 생성 시점이 아니라 요청에 실린 용도를 씁니다. 같은 인스턴스를
            # 토론/쟁점/요약이 공유하므로 고정하면 전부 'debate' 가 됩니다.
            purpose=req.purpose or self._purpose,
            agent_id=req.tag,
            provider=self.name,
            model=resp.model,
            usage=resp.usage,
            latency_ms=resp.latency_ms,
            attempts=resp.attempts,
            finish_reason=resp.finish_reason,
            round_no=req.round_no,
            reasoning_effort=resp.reasoning_effort,
        )
        return resp

    async def list_models(self) -> list[str]:
        return await self._inner.list_models()

    async def aclose(self) -> None:
        await self._inner.aclose()


# ── 조립 ─────────────────────────────────────────────────────────────────────


class ProviderPool:
    """프로바이더 이름 -> 조립된 ChatProvider."""

    def __init__(self, providers: Mapping[str, ChatProvider]) -> None:
        self._providers = dict(providers)

    def get(self, name: str) -> ChatProvider:
        try:
            return self._providers[name]
        except KeyError:
            available = ", ".join(sorted(self._providers)) or "<없음>"
            raise ConfigError(
                f"프로바이더 {name!r} 가 설정되어 있지 않습니다. "
                f"사용 가능: {available}. .env 의 DEBATE_PROVIDER_*_NAME 을 확인하세요."
            ) from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    async def aclose(self) -> None:
        for p in self._providers.values():
            await p.aclose()


def build_pool(
    specs: Sequence[AgentSpec],
    registry: ProviderRegistry | None,
    meter: CostMeter,
    settings: Settings,
    *,
    fake: FakeProvider | None = None,
    dump: Callable[[ChatRequest, dict], None] | None = None,
    real_for: Collection[str] = (),
) -> ProviderPool:
    """참가자들이 실제로 참조하는 프로바이더만 조립합니다.

    fake 가 주어지면 참가자의 provider 필드와 무관하게 전부 fake 로 흘립니다
    (슬라이스 1 검증 모드). 그 외에는 이름별로 슬롯을 찾아 조립하고, 없는
    이름을 참조하면 LLM 을 한 번도 부르기 전에 ConfigError 로 죽습니다.

    `real_for` 는 fake 모드에서도 **실제 슬롯을 쓸 프로바이더 이름**입니다.
    "토론자는 fake, 심판만 진짜" 구성을 위해 있습니다 — 벤더별 판정 길이를
    재려면 발언이 매번 동일해야 하고(fake 는 결정론적입니다), 그래야 길이
    차이에 주제·발언 변동이 안 섞입니다. 이게 없으면 fake 모드는 심판까지
    fake 로 끌고 가서 그 측정 자체가 불가능합니다.
    """
    wanted = {s.provider for s in specs}
    real = {n for n in real_for if n and n != FAKE_PROVIDER}

    if fake is not None:
        wrapped = MeteredProvider(
            RetryingProvider(fake, attempts=settings.retry_attempts), meter
        )
        pool = {name: wrapped for name in (wanted | {FAKE_PROVIDER}) - real}
        if real:
            if registry is None:
                raise ConfigError(
                    f"{', '.join(sorted(real))} 를 실제로 쓰려면 레지스트리가 "
                    "필요합니다 (fake 모드라도 이 프로바이더만은 진짜 슬롯을 씁니다)")
            pool.update(_build_real(sorted(real), registry, meter, settings, dump))
        return ProviderPool(pool)

    if registry is None:
        raise ConfigError("실제 프로바이더로 돌리려면 레지스트리가 필요합니다")

    missing = sorted(wanted - set(registry.names()))
    if missing:
        raise ConfigError(
            f"참가자가 참조하는 프로바이더를 찾을 수 없습니다: {', '.join(missing)}\n"
            f"  {registry.source_hint()}"
        )

    return ProviderPool(_build_real(sorted(wanted), registry, meter, settings, dump))


def _build_real(names, registry, meter, settings, dump) -> dict[str, ChatProvider]:
    missing = sorted(set(names) - set(registry.names()))
    if missing:
        raise ConfigError(
            f"프로바이더를 찾을 수 없습니다: {', '.join(missing)}\n"
            f"  {registry.source_hint()}"
        )
    built: dict[str, ChatProvider] = {}
    for name in names:
        raw = OpenAICompatProvider(
            registry.get(name),
            timeout_s=settings.request_timeout_s,
            max_connections=max(settings.max_concurrency, 1),
            dump=dump,
        )
        built[name] = MeteredProvider(
            RetryingProvider(raw, attempts=settings.retry_attempts), meter
        )
    return built
