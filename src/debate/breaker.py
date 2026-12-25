"""제공자 회로 차단기 — 무료 API 429·타임아웃·401 반복을 견디는 상태.

상태는 state/breaker.json 에만 둔다(업무 상태 processed.json, 예산 budget.json 과 분리).
호출 순서: 회로 검사 → 예산 예약 → API 호출 → 예산 정산 → 회로 갱신.

- 연속 실패가 threshold 에 닿으면 open_until = now + cooldown 동안 차단한다.
- open_until 이 지나면 반열림(half-open): 한 번 시험해 보고 성공하면 닫고(기록 삭제),
  실패하면 cooldown 을 두 배(최대 max_cooldown)로 늘려 다시 연다.
- 401/403 같은 FatalError 는 같은 키로 반복 호출하지 않도록 바로 길게 연다
  (최소 3600초).
- 토론은 시작 전에 고정한 참가자로만 돌린다. 도중 실패는 그 토론의 실패이며,
  폴백 제공자는 다음 주기의 새 토론으로 처음부터 시작한다.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

from .budget import atomic, load_json
from .provider import FatalError

KST = timezone(timedelta(hours=9))
FATAL_OPEN_MIN_S = 3600

#: 비밀값이 섞일 수 있는 예외 메시지에서 키 모양 문자열을 지운다.
_SECRET_RE = re.compile(
    r"(?:sk-(?:proj-|or-)?|xoxb-|xoxp-|xoxa-|gsk_|AIza)[A-Za-z0-9_\-]{6,}"
)


def redact(text: str) -> str:
    return _SECRET_RE.sub("***", str(text))


class CircuitOpenError(Exception):
    """회로가 열려 있어 호출 자체를 하지 않았다. 예산 차감·실패 횟수 증가 없음."""


def _parse(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=KST)


class Breaker:
    def __init__(self, path, threshold=3, cooldown_s=600, max_cooldown_s=3600):
        if threshold < 1 or cooldown_s < 1 or max_cooldown_s < cooldown_s:
            raise ValueError("breaker config")
        self.path = path
        self.threshold = int(threshold)
        self.cooldown_s = int(cooldown_s)
        self.max_cooldown_s = int(max_cooldown_s)
        data, self.recovered = load_json(path, {"schema": 1, "providers": {}})
        if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
            data = {"schema": 1, "providers": {}}
        self.data = data

    def _entry(self, provider: str) -> dict:
        entry = self.data["providers"].get(provider)
        return entry if isinstance(entry, dict) else {}

    def is_open(self, provider: str, now: datetime) -> bool:
        """지금 이 제공자를 건너뛰어야 하는가."""
        until = _parse(self._entry(provider).get("open_until"))
        return bool(until and now < until)

    def open_providers(self, now: datetime) -> set[str]:
        return {name for name in self.data["providers"] if self.is_open(name, now)}

    def record_failure(self, provider: str, now: datetime, error: str = "", fatal: bool = False) -> bool:
        """실패 1건 기록. 이번 호출로 회로가 새로 열렸으면(닫힘→열림) True."""
        now = now.astimezone(KST)
        entry = dict(self._entry(provider))
        until = _parse(entry.get("open_until"))
        currently_open = bool(until and now < until)
        was_opened = bool(entry.get("open_until"))
        half_open = was_opened and not currently_open
        entry["failures"] = int(entry.get("failures") or 0) + 1
        entry["last_error"] = redact(error)[:160]
        entry["last_failure"] = now.isoformat()
        tripped = False
        if currently_open:
            # 이미 차단 중인데 다른 호출이 또 실패 — 문을 다시 연장하지 않는다.
            entry["late_failures"] = int(entry.get("late_failures") or 0) + 1
        elif fatal or entry["failures"] >= self.threshold:
            base = int(entry.get("cooldown_s") or self.cooldown_s)
            cooldown = min(base * 2, self.max_cooldown_s) if half_open else self.cooldown_s
            if fatal:
                cooldown = max(cooldown, min(FATAL_OPEN_MIN_S, self.max_cooldown_s))
            entry["cooldown_s"] = cooldown
            entry["open_until"] = (now + timedelta(seconds=cooldown)).isoformat()
            entry["tripped_at"] = now.isoformat()
            entry["open_count"] = int(entry.get("open_count") or 0) + 1
            tripped = not half_open
        self.data["providers"][provider] = entry
        atomic(self.path, self.data)
        return tripped

    def record_success(self, provider: str) -> bool:
        """성공하면 실패 기록을 지운다. 지워진 기록이 있었으면 True."""
        if provider in self.data["providers"]:
            self.data["providers"].pop(provider, None)
            atomic(self.path, self.data)
            return True
        return False

    def summary(self, now: datetime) -> dict:
        return {
            name: {"open": self.is_open(name, now), "failures": int(entry.get("failures") or 0),
                   "open_until": entry.get("open_until")}
            for name, entry in self.data["providers"].items()
        }


class BreakerGate:
    """예산 예약 **전에** 회로를 검사한다. 열려 있으면 호출·예약·실패 집계 없이 거부.

    반열림 시험은 직렬 호출에서 한 번만 일어난다 — 시험이 실패하면 BreakerGuard 가
    바로 회로를 다시 열기 때문이다.
    """

    def __init__(self, inner, breaker: Breaker, provider: str, now_fn):
        self._inner = inner
        self.name = getattr(inner, "name", provider)
        self.breaker = breaker
        self.provider = provider
        self._now = now_fn

    async def chat(self, req):
        if self.breaker.is_open(self.provider, self._now()):
            raise CircuitOpenError(self.provider)
        return await self._inner.chat(req)

    async def aclose(self) -> None:
        await self._inner.aclose()


class BreakerGuard:
    """제공자 호출 결과를 회로 차단기에 기록하는 데코레이터(ChatProvider)."""

    def __init__(self, inner, breaker: Breaker, provider: str, now_fn, on_trip=None):
        self._inner = inner
        self.name = getattr(inner, "name", provider)
        self.breaker = breaker
        self.provider = provider
        self._now = now_fn
        self._on_trip = on_trip

    async def chat(self, req):
        try:
            resp = await self._inner.chat(req)
        except FatalError as exc:
            self._fail(exc, fatal=True)
            raise
        except Exception as exc:
            self._fail(exc, fatal=False)
            raise
        self.breaker.record_success(self.provider)
        return resp

    def _fail(self, exc: Exception, fatal: bool) -> None:
        now = self._now()
        tripped = self.breaker.record_failure(
            self.provider, now, f"{type(exc).__name__}: {str(exc)[:100]}", fatal=fatal
        )
        if tripped and self._on_trip:
            self._on_trip(self.provider, now, exc, fatal)

    async def aclose(self) -> None:
        await self._inner.aclose()
