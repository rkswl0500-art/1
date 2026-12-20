"""FastAPI + SSE.

라우팅만 있습니다. 조립·이벤트 버퍼·개입 게이트는 session.py 에 있어서 HTTP
없이도 테스트됩니다.

**응답에 키·base_url 이 절대 나가지 않습니다.** 프론트는 /debates/* 만 부르고
프로바이더가 어디 있는지 모릅니다.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
from typing import Literal, Sequence
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .agent import DEFAULT_PERSONA_FALLBACK, split_provider_model
from .config import (
    OLLAMA, FAKE_PROVIDER, FREE_TEAM_NAME, FREE_TIER_PRESETS, REASONING_POLICIES, PricingTable,
    Settings, env_value, provider_registry,
)
from .config import _NAME_RE as _NAME_OK
from .cost import CostMeter, Estimator
from .judge import family_note, vendor_family
from .envfile import SlotInput, mask_key, save_slots
from .models import AgentSpec, ConfigError
from .provider import FakeProvider, build_pool, looks_non_chat
from .session import (
    DebateSession, HttpGate, consensus_to_dict, new_debate_id,
)

app = FastAPI(title="AI Debate Room")
_SESSIONS: dict[str, DebateSession] = {}
_STATIC = Path(__file__).parent / "static"


# ── Host / Origin 가드 ──────────────────────────────────────────────────────
# DNS 리바인딩 대비. 이 서버는 127.0.0.1 에 바인드되지만 **.env 를 쓰는**
# 엔드포인트(/_config/providers)를 열어 둡니다. 공격자 페이지가 evil.example 을
# 127.0.0.1 로 풀리게 하면, 브라우저는 그 요청을 **same-origin** 으로 취급해
# JSON PUT 을 보내고, 서버 쪽에서는 클라이언트 주소가 127.0.0.1 로 보입니다 —
# _require_local 이 통과하는 경로입니다(실측: `Host: evil.example` 로
# /config/providers 가 200 으로 응답). 그 뒤 base_url 만 공격자 서버로 바꿔 두면
# 저장된 API 키가 다음 토론에서 그쪽으로 나갑니다.
#
# 그래서 요청의 **이름**을 봅니다. IP 리터럴은 리바인딩에 쓸 수 없으므로 그대로
# 통과시킵니다 — LAN 에서 IP 로 붙는 구성이 죽지 않습니다.

#: 기본 허용 이름. `*.` 접두사는 접미사 일치(**뒤 점 포함**).
#:
#: `*.ts.net` 는 `tailscale serve` 로 붙는 실사용 경로입니다. 그걸 막으면
#: 다기기 구성이 통째로 막히므로 기본값에 둡니다 — 임의 도메인 리바인딩과는
#: 다른, 경계가 분명한 이름입니다.
_DEFAULT_ALLOWED_HOSTS = ("localhost", "*.ts.net")


def _host_name(value: str) -> str:
    """`Host`/`Origin` 에서 호스트 이름만. `127.0.0.1:8000`, `[::1]:8000` 둘 다."""
    v = (value or "").strip().lower()
    if not v:
        return ""
    if v.startswith("["):                      # [::1]:8000
        return v[1:].split("]", 1)[0]
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _allowed_host_names(settings: Settings) -> tuple[str, ...]:
    """허용 이름 목록 = 기본값 + DEBATE_ALLOWED_HOSTS + 바인드 호스트(이름일 때)."""
    raw = os.environ.get("DEBATE_ALLOWED_HOSTS", "")
    names = [*_DEFAULT_ALLOWED_HOSTS]
    names += [h.strip().lower() for h in raw.replace(" ", ",").split(",") if h.strip()]
    host = (settings.host or "").strip().lower()
    if host and not _is_ip(host):
        names.append(host)
    return tuple(dict.fromkeys(names))


def _host_allowed(value: str, names: Sequence[str]) -> bool:
    name = _host_name(value)
    if not name:
        return False          # HTTP/1.0 처럼 Host 가 없는 요청은 받지 않습니다
    if _is_ip(name):
        return True           # 리바인딩은 도메인으로만 됩니다
    for pattern in names:
        if pattern.startswith("*."):
            suffix = pattern[1:]                    # '.ts.net'
            if name == pattern[2:] or name.endswith(suffix):
                return True
        elif name == pattern:
            return True
    return False


def _blocked_host_detail(value: str) -> dict:
    return {"detail": (
        f"Host {value!r} 는 허용되지 않습니다. 이 서버는 이름으로 오는 외부 "
        "요청을 받지 않습니다(DNS 리바인딩 차단). 다른 이름으로 붙어야 하면 "
        "DEBATE_ALLOWED_HOSTS 에 추가하십시오.")}


@app.middleware("http")
async def _host_origin_guard(request: Request, call_next):
    """이름이 허용목록에 없으면 400, 다른 출처의 쓰기 요청은 403.

    읽기(GET/HEAD)는 Origin 을 보지 않습니다 — CORS 가 없으므로 남의 페이지가
    응답을 읽을 수 없고, 막을 이유도 없습니다.
    """
    names = _allowed_host_names(Settings())
    host = request.headers.get("host", "")
    if not _host_allowed(host, names):
        return JSONResponse(status_code=400, content=_blocked_host_detail(host))

    origin = request.headers.get("origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        if not _host_allowed(urlsplit(origin).netloc, names):
            return JSONResponse(status_code=403, content={"detail": (
                f"다른 출처({origin})에서 온 쓰기 요청은 받지 않습니다.")})
    return await call_next(request)


class Participant(BaseModel):
    provider: str
    model: str
    persona: str = DEFAULT_PERSONA_FALLBACK
    stance: str | None = None


class CreateDebate(BaseModel):
    topic: str = Field(min_length=1)
    participants: list[Participant] = Field(min_length=2, max_length=5)
    rounds: int = Field(default=3, ge=1, le=10)
    judge: str | None = None                    # "provider/model"
    allow_judge_overlap: bool = False
    use_fake: bool = False
    #: 대립(승자 판정) / 합의(합의안 도출). 합의 모드는 전원 동의 시 조기 종료하고,
    #: 미합의면 ROUNDS 안에서 절충안으로 마감합니다.
    mode: Literal["adversarial", "consensus"] = "adversarial"
    #: 합의로 인정할 동의 비율. 1.0 전원, 0.66 이면 3명 중 2명.
    consensus_quorum: float = Field(default=1.0, ge=0.5, le=1.0)
    #: fake 모드 전용. {모델: 지연ms}. 느린 참가자를 기다리는 화면을 재현하려면
    #: 실제 지연 편차가 필요합니다 (관측: 54.3s vs 1.8s).
    fake_latency_ms: dict[str, int] | None = None
    #: 라운드 사이에 사람 지시를 기다리는 시간. **0 이면 아예 기다리지 않습니다**
    #: (무한 대기가 아닙니다 — `HttpGate.collect` 는 `timeout_s <= 0` 이면 즉시
    #: 반환하고, 그 외에는 `asyncio.wait_for` 로 끊습니다. 무한 대기 경로는 없습니다).
    #:
    #: 한 번 300 으로 올렸다가 되돌렸습니다. 올린 근거가 "기본값 0 은 무한 대기"
    #: 였는데 그게 틀렸고, 전제가 틀렸으니 결론도 틀렸습니다. 웹 UI 는 `gatesec`
    #: 값을 항상 실어 보내므로 API 기본값은 폰 사용자에게 닿지 않습니다. 남는 건
    #: 비대화형 호출자가 라운드 경계마다 최대 300s 를 기다리는 비용뿐입니다.
    #:
    #: 사람이 끼어들 시간은 **UI 기본값**(`gatesec`, 300)에서 조정합니다. 거기가
    #: 실제로 사람이 보는 값입니다.
    gate_timeout_s: float = Field(default=0.0, ge=0, le=1800)


class DirectiveIn(BaseModel):
    text: str = ""


def _label(i: int) -> str:
    return f"참가자 {chr(65 + i)}"


def _make_fake(body: CreateDebate) -> FakeProvider:
    from .provider import FakeBehavior

    lat = body.fake_latency_ms or {}
    return FakeProvider({m: FakeBehavior(latency_ms=ms) for m, ms in lat.items()})


def _session(debate_id: str) -> DebateSession:
    try:
        return _SESSIONS[debate_id]
    except KeyError:
        raise HTTPException(404, f"debate {debate_id} 를 찾을 수 없습니다") from None


# ── 프로바이더 설정 ──────────────────────────────────────────────────────────

#: 루프백으로 인정하는 주소.
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}

#: 프록시를 거쳤다는 표시. 설정 편집은 직접 로컬 접속만 받습니다.
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")

PROVIDER_PRESETS = [
    # 무료 팀 — 이 세 개가 키 없이 시작하는 기본 경로입니다. 세 슬롯의 키는
    # 비워 두고 이미 쓰던 환경변수를 가리킵니다(GEMINI_API_KEY 등).
    *[{"name": p.name, "base_url": p.base_url, "api_key_env": p.api_key_env,
       "models": list(p.models),
       "키 발급": f"{p.key_url} — {p.note}"} for p in (*FREE_TIER_PRESETS, OLLAMA)],
    {"name": "openai", "base_url": "https://api.openai.com/v1",
     "api_key_env": "OPENAI_API_KEY",
     "키 발급": "https://platform.openai.com/api-keys (유료)"},
    # 웹 UI 가 한 번에 세 슬롯을 넣는 묶음. `bundle` 이면 `slots` 를 펼칩니다.
    {"name": "free-team", "bundle": True, "label": FREE_TEAM_NAME,
     "slots": [{"name": p.name, "base_url": p.base_url,
                "api_key_env": p.api_key_env, "models": list(p.models),
                "키 발급": f"{p.key_url} — {p.note}"} for p in FREE_TIER_PRESETS]},
]


def _require_local(request: Request) -> None:
    """설정 편집은 직접 로컬 접속에서만.

    **바인드 주소로는 판별할 수 없습니다.** `scope["server"]` 는 그 연결의 로컬
    소켓 주소라서, 0.0.0.0 으로 띄우고 localhost 로 접속하면 127.0.0.1 로
    보입니다(실측). 그래서 "외부에서 닿을 수 있는가"가 아니라 "이 요청이 외부에서
    왔는가"를 막습니다 — 실제로 지켜야 할 성질은 그쪽입니다.

    클라이언트 주소는 밖에서 위조할 수 없습니다. 외부 IP 에서
    `X-Forwarded-For: 127.0.0.1` 을 붙여도 uvicorn 이 무시합니다(실측).
    """
    settings = Settings()
    if settings.config_ui.lower() != "local":
        raise HTTPException(404, "설정 UI 가 꺼져 있습니다 (DEBATE_CONFIG_UI)")

    present = [h for h in _PROXY_HEADERS if h in request.headers]
    if present:
        raise HTTPException(403, (
            f"프록시를 거친 요청은 설정을 편집할 수 없습니다 ({', '.join(present)}). "
            "서버가 있는 컴퓨터에서 직접 열어 주십시오."))

    client = request.client.host if request.client else None
    if client not in _LOOPBACK:
        raise HTTPException(403, (
            f"설정 편집은 로컬에서만 가능합니다 (요청 출처: {client}). "
            "이 화면은 .env 를 쓰고 API 키를 다룹니다."))


class SlotIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    base_url: str = Field(min_length=1)
    #: 비우면 **기존 키를 유지**합니다. 화면에는 마스킹만 내려가므로, 수정하지
    #: 않은 슬롯의 키를 브라우저가 되돌려 보낼 방법이 아예 없습니다.
    api_key: str = ""
    #: auto/on/off. 비우면(None) **기존 값을 유지**합니다 — 키와 같은 규칙입니다.
    #: 이게 없으면 화면에서 저장할 때마다 .env 에 손으로 적어둔 정책이 지워집니다.
    reasoning: str | None = None
    #: 키를 담지 않고 환경변수 이름만 가리킵니다. None 이면 기존 값 유지.
    api_key_env: str | None = None


class SaveSlots(BaseModel):
    slots: list[SlotIn] = Field(max_length=9)


class TestSlot(BaseModel):
    name: str = ""
    base_url: str = Field(min_length=1)
    api_key: str = ""
    #: 키를 환경변수에서 읽는 슬롯의 연결 테스트. 저장 전 프리셋이 이걸 씁니다.
    api_key_env: str = ""


def _stored_keys() -> dict[str, str]:
    registry = provider_registry()
    out: dict[str, str] = {}
    for name in registry.names():
        slot = registry.get(name)
        out[name] = slot.api_key.get_secret_value() if slot.api_key else ""
    return out


@app.get("/config/providers")
async def config_list(request: Request) -> dict:
    """슬롯 목록. **키는 마스킹만 내려갑니다.**"""
    _require_local(request)
    settings = Settings()
    registry = provider_registry()
    return {
        "env_path": str(settings.env_path.resolve()),
        "env_exists": settings.env_path.is_file(),
        "slots": [
            {"name": name,
             "base_url": registry.get(name).base_url,
             "key_masked": mask_key(
                 registry.get(name).api_key.get_secret_value()
                 if registry.get(name).api_key else None),
             "has_key": registry.get(name).has_key,
             "api_key_env": registry.get(name).key_env or "",
             "reasoning": registry.get(name).reasoning}
            for name in registry.names()
        ],
        "presets": PROVIDER_PRESETS,
        "reasoning_policies": list(REASONING_POLICIES),
    }


@app.post("/config/providers/test")
async def config_test(request: Request, body: TestSlot) -> dict:
    """저장 전 연결 확인. 모델 목록을 가져와 보여줍니다."""
    _require_local(request)
    from pydantic import SecretStr

    from .config import ProviderSlot
    from .provider import OpenAICompatProvider

    key = body.api_key or _stored_keys().get(body.name.strip().lower(), "")
    if not key:
        key = env_value(body.api_key_env, Settings().env_path)
    slot = ProviderSlot(name=body.name or "test",
                        base_url=body.base_url.strip().rstrip("/"),
                        api_key=SecretStr(key) if key else None)
    provider = OpenAICompatProvider(slot, timeout_s=20.0)
    try:
        models = await provider.list_models()
        return {"ok": True, "models": models[:50], "count": len(models),
                "used_stored_key": not body.api_key and bool(key)}
    except Exception as e:                                  # noqa: BLE001
        # 예외 문자열에 키가 섞이지 않게: 프로바이더 에러는 본문 앞부분만 담습니다.
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    finally:
        await provider.aclose()


@app.put("/config/providers")
async def config_save(request: Request, body: SaveSlots) -> dict:
    """.env 를 갱신합니다. BOM 없는 UTF-8, 원자적 교체, 권한 0600."""
    _require_local(request)
    settings = Settings()
    stored = _stored_keys()
    try:
        registry = provider_registry()
        stored_policy = {n: registry.get(n).reasoning for n in registry.names()}
        stored_env = {n: (registry.get(n).key_env or "") for n in registry.names()}
    except ConfigError:
        stored_policy, stored_env = {}, {}

    seen: set[str] = set()
    slots: list[SlotInput] = []
    for entry in body.slots:
        name = entry.name.strip().lower()
        if not _NAME_OK.match(name):
            raise HTTPException(400, f"프로바이더 이름 {name!r}: 소문자/숫자/_/- 만 됩니다")
        if name == FAKE_PROVIDER:
            raise HTTPException(400, f"{FAKE_PROVIDER!r} 는 예약어입니다")
        if name in seen:
            raise HTTPException(400, f"프로바이더 이름 중복: {name!r}")
        base_url = entry.base_url.strip().rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise HTTPException(400, f"{name}: BASE_URL 은 http(s):// 로 시작해야 합니다")
        seen.add(name)
        policy = (entry.reasoning or stored_policy.get(name, "auto")).strip().lower()
        if policy not in REASONING_POLICIES:
            raise HTTPException(400, f"{name}: reasoning 은 "
                                     f"{'/'.join(REASONING_POLICIES)} 중 하나입니다")
        # 빈 키 = 기존 유지. 이름이 바뀌었으면 기존 키가 없으므로 빈 값이 됩니다.
        # 키를 환경변수에서 읽는 슬롯은 .env 의 API_KEY 를 **빈 채로** 둡니다 —
        # 해석된 값을 파일에 적으면 비밀번호가 .env 로 복사되고, 사용자가 키를
        # 일부러 환경변수에만 둔 뜻이 사라집니다.
        stored_key = "" if stored_env.get(name) else stored.get(name, "")
        key_env = (entry.api_key_env if entry.api_key_env is not None
                   else stored_env.get(name, "")).strip()
        if key_env and not key_env.isidentifier():
            raise HTTPException(400, f"{name}: API 키 환경변수 이름이 아닙니다: {key_env!r}")
        slots.append(SlotInput(name, base_url, entry.api_key or stored_key,
                               reasoning=policy, api_key_env=key_env))

    save_slots(settings.env_path, slots)
    registry = provider_registry()      # 바로 다시 읽어 반영 확인
    return {"saved": True, "path": str(settings.env_path.resolve()),
            "names": list(registry.names())}


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(_STATIC / "index.html")


@app.get("/models")
async def models(provider: str = FAKE_PROVIDER) -> dict:
    """모델 ID 목록. base_url·키는 응답에 넣지 않습니다."""
    def annotate(models: list[str]) -> dict:
        # 숨기지 않고 표시만 합니다. 목록에서 빼면 표에 없는 새 모델을 못 씁니다.
        return {"provider": provider, "models": models,
                "non_chat": {m: r for m in models if (r := looks_non_chat(m))}}

    if provider == FAKE_PROVIDER:
        return annotate(await FakeProvider().list_models())
    registry = provider_registry()
    if provider not in registry:
        raise HTTPException(400, f"프로바이더 {provider!r} 없음. "
                                 f"사용 가능: {', '.join(registry.names()) or '<없음>'}")
    from .provider import OpenAICompatProvider

    p = OpenAICompatProvider(registry.get(provider),
                             timeout_s=Settings().request_timeout_s)
    try:
        return annotate(await p.list_models())
    finally:
        await p.aclose()


@app.get("/providers")
async def providers() -> dict:
    """설정된 프로바이더 **이름만**. base_url 도 키도 내보내지 않습니다."""
    return {"providers": list(provider_registry().names()), "fake": FAKE_PROVIDER}


@app.post("/debates")
async def create(body: CreateDebate) -> dict:
    """생성 = 견적. **LLM 을 한 번도 부르지 않습니다.**

    시작과 나뉘어 있는 이유는 비용을 보고 결정할 수 있어야 하기 때문입니다.
    """
    settings = Settings()
    specs = [
        AgentSpec(id=f"p{i+1}", label=_label(i),
                  provider=FAKE_PROVIDER if body.use_fake else p.provider,
                  model=p.model, persona=p.persona, stance=p.stance)
        for i, p in enumerate(body.participants)
    ]

    judge_spec = None
    if body.judge:
        provider, model = split_provider_model(body.judge, specs[0].provider)
        if not model:
            raise HTTPException(400, "judge 는 'provider/model' 형식이어야 합니다")
        if any(s.model == model for s in specs) and not body.allow_judge_overlap:
            raise HTTPException(400, (
                f"judge 모델 {model!r} 이 참가자 풀에 있습니다. LLM 은 자기 출력을 "
                "편애해서 점수가 오염됩니다. allow_judge_overlap 으로 명시 허용 가능."))
        judge_spec = (FAKE_PROVIDER if body.use_fake else provider, model)

    pricing = PricingTable.load(settings.pricing_path)
    debate_id = new_debate_id()
    meter = CostMeter(pricing, debate_id)

    pool_specs = list(specs)
    if judge_spec:
        pool_specs.append(AgentSpec("__judge__", "__judge__", judge_spec[0],
                                    judge_spec[1], ""))
    try:
        pool = build_pool(
            pool_specs, None if body.use_fake else provider_registry(settings),
            meter, settings,
            fake=_make_fake(body) if body.use_fake else None,
        )
    except ConfigError as e:
        raise HTTPException(400, str(e)) from None

    estimate = Estimator(pricing, settings.ko_tokens_per_char).estimate(
        participants=specs, rounds=body.rounds,
        judge_model=judge_spec[1] if judge_spec else None, topic=body.topic)

    from .models import DebateConfig

    session = DebateSession(
        debate_id=debate_id, topic=body.topic, specs=specs,
        config=DebateConfig(debate_id=debate_id, topic=body.topic,
                            participants=tuple(specs),
                            rounds=body.rounds,
                            max_concurrency=settings.max_concurrency,
                            round_timeout_s=settings.round_timeout_s,
                            mode=body.mode,
                            consensus_quorum=body.consensus_quorum),
        estimate=estimate, meter=meter, pool=pool, pricing=pricing,
        settings=settings, judge_spec=judge_spec,
        gate=HttpGate(body.gate_timeout_s, lambda e: _SESSIONS[debate_id].emit(e)),
    )
    _SESSIONS[debate_id] = session

    note = family_note(judge_spec[1], [s.model for s in specs]) if judge_spec else None
    return {
        "debate_id": debate_id,
        "estimate": {
            "calls": estimate.calls,
            "tokens_low": estimate.tokens_low, "tokens_high": estimate.tokens_high,
            "low_usd": str(estimate.low_usd), "high_usd": str(estimate.high_usd),
            "unpriced": list(estimate.unpriced_models),
            "ko_tokens_per_char": estimate.ko_tokens_per_char,
            "judge_repair_tokens": estimate.judge_repair_tokens,
        },
        "participants": [{"id": s.id, "label": s.label, "model": s.model,
                          "stance": s.stance, "persona": s.persona} for s in specs],
        "judge": {"model": judge_spec[1], "family": vendor_family(judge_spec[1]),
                  "shares_family_with_participants": note.shares_family,
                  "note": note.line()} if judge_spec and note else None,
        "gate_timeout_s": body.gate_timeout_s,
        "mode": body.mode,
        "consensus_quorum": body.consensus_quorum,
        "llm_calls_made": 0,
    }


@app.post("/debates/{debate_id}/start", status_code=202)
async def start(debate_id: str) -> dict:
    session = _session(debate_id)
    if session.task is not None:
        raise HTTPException(409, "이미 시작되었습니다")
    # 백그라운드 태스크입니다. 브라우저를 닫아도 서버에서 계속 돕니다.
    session.task = asyncio.create_task(session.run())
    return {"status": "started", "debate_id": debate_id}


@app.get("/debates/{debate_id}/stream")
async def stream(debate_id: str, request: Request) -> StreamingResponse:
    """SSE. 밀린 이벤트를 재생하고 이후 실시간으로 흘립니다.

    각 이벤트에 `id: <seq>` 를 붙입니다. 브라우저는 재연결 시 마지막 id 를
    Last-Event-ID 헤더로 돌려주므로, 자동 재연결에서는 그 이후만 보냅니다.
    이게 없으면 재연결마다 전체 버퍼가 다시 흘러가 화면이 중복 누적됩니다.
    """
    session = _session(debate_id)
    raw_id = request.headers.get("last-event-id")
    after = int(raw_id) if raw_id and raw_id.lstrip("-").isdigit() else None

    async def gen():
        queue = session.subscribe(after_seq=after)
        try:
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"      # 프록시가 끊지 않게
                    continue
                yield (f"id: {payload.get('seq', 0)}\n"
                       f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")
                if payload.get("type") == "finished":
                    # 스트림을 닫으면 EventSource 는 그걸 '끊김'으로 보고 다시
                    # 붙습니다(정상 종료여도). 클라이언트가 close() 하도록
                    # 알린 뒤, 재접속해도 커서 이후에는 보낼 게 없습니다.
                    break
        finally:
            session.unsubscribe(queue)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"cache-control": "no-cache",
                                      "x-accel-buffering": "no"})


@app.post("/debates/{debate_id}/directive")
async def directive(debate_id: str, body: DirectiveIn) -> dict:
    """라운드 사이에 지시를 넣습니다. 1회용이고 전체에게 브로드캐스트됩니다."""
    session = _session(debate_id)
    if not session.gate.submit(body.text):
        raise HTTPException(409, "지금은 지시를 받는 시점이 아닙니다")
    return {"accepted": True, "round_no": session.gate.waiting_round}


@app.post("/debates/{debate_id}/proceed")
async def proceed(debate_id: str) -> dict:
    """기다리지 않고 바로 다음 라운드로."""
    session = _session(debate_id)
    if not session.gate.proceed():
        raise HTTPException(409, "지금은 대기 중이 아닙니다")
    return {"accepted": True}


@app.get("/debates/{debate_id}")
async def get_debate(debate_id: str) -> dict:
    session = _session(debate_id)
    return {
        "debate_id": debate_id, "topic": session.topic, "status": session.status,
        "error": session.error,
        "rounds": session.config.rounds,
        "mode": session.config.mode,
        "consensus_quorum": session.config.consensus_quorum,
        "participants": [{"id": s.id, "label": s.label, "model": s.model}
                         for s in session.specs],
        "running": session.running_totals(),
        "consensus": (consensus_to_dict(session.result.consensus)
                      if session.result and session.result.consensus else None),
        "events": session.events,
        "waited_s": round(session.gate.total_waited_s, 1),
    }
