"""Read-only daemon diagnostics."""

from decimal import Decimal
from html import escape

import httpx

from .config import OLLAMA


async def ollama_health(transport=None):
    try:
        async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=2) as client:
            response = await client.get(OLLAMA.base_url.removesuffix("/v1") + "/api/tags")
            models = response.raise_for_status().json()["models"]
            if isinstance(models, list) and models:
                return f"정상 ({len(models)}개 모델)"
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return "확인 실패"


def usage(budget):
    budget.roll()
    d = budget.data
    tokens, usd = budget.limit
    left = max(0, tokens - d["tokens"])
    money = max(Decimal(0), usd - Decimal(d["usd"]))
    return f"오늘 {d['day']} KST · 사용 {d['tokens']:,} 토큰 / USD {d['usd']}\n잔여 {left:,} 토큰 / USD {money:f}" + (
        " · 호출 중지" if d["paused"] else ""
    )


def render(watchers, health, budget, done, *, mode="local", route="로컬", fallback="없음", cost=None):
    flags = " · ".join(f"WATCH_{name}={'ON' if active else 'OFF'}" for name, active in watchers.items())
    recent = " → ".join(escape(key[:100], quote=False) for key in reversed(done[-5:]))
    lines = [
        "*Jarvis 상태*",
        f"모드 · {mode} / {route} · 폴백 · {fallback}",
        flags,
        f"Ollama · {health}",
        usage(budget),
    ]
    if cost:
        lines.append(cost)
    lines += [
        f"processed.json · 누적 {len(done):,}건",
        f"최근 처리 (최신순) · {recent or '없음'}",
    ]
    return "\n".join(lines)
