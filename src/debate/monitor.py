"""토큰·비용 리포트, 예산 임계치 경고, 무료 API 한도 경고 메일 규칙.

- 로그(logs/token_usage.jsonl)에서 한국 시간 오늘의 호출 행만 골라 모델별로 묶는다.
- 예산 임계치(기본 50%·80%)는 하루 한 번만 알린다. 100%는 기존 Kill-switch 가 맡는다.
- API 한도 경고 메일은 '신뢰 가능한 발신 도메인 + 경고 키워드'가 동시에 맞을 때만
  잡는다. 광고·프로모션·스팸 라벨은 먼저 뺀다. 이 규칙은 모델 호출 없이 돌아가므로
  예산이 멈춘 상태에서도 계속 작동한다.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parseaddr
from html import escape
import json
from pathlib import Path

KST = timezone(timedelta(hours=9))

#: 제공자별 (발신 도메인, 경고 키워드). 도메인과 키워드가 둘 다 맞아야 한다.
PROVIDERS: dict[str, dict[str, tuple[str, ...]]] = {
    "OpenAI": {
        "domains": ("openai.com",),
        "keywords": ("usage limit", "spend alert", "spend limit", "budget", "billing", "quota", "한도", "결제 실패", "결제 오류"),
    },
    "Gemini": {
        "domains": ("google.com",),
        "keywords": ("cloud billing", "budget alert", "quota", "gemini api", "할당량", "한도", "결제 실패", "결제 오류"),
    },
    "OpenRouter": {
        "domains": ("openrouter.ai",),
        "keywords": ("credits", "insufficient credits", "rate limit", "크레딧", "한도"),
    },
    "Groq": {
        "domains": ("groq.com",),
        "keywords": ("spend limit", "usage alert", "quota", "한도", "과금"),
    },
}
#: 실제 결제 실패·크레딧 소진·과금 신호. 이게 걸리면 P0(즉시)로 올리고 1시간 구간으로 묶는다.
BILLING_WORDS = (
    "payment failed", "payment error", "charge failed", "insufficient credits", "charged",
    "card declined", "결제 실패", "결제 오류", "유료 전환", "잔액 부족", "카드 거절",
)


def today_kst(now: datetime | None = None) -> str:
    now = now.astimezone(KST) if now else datetime.now(KST)
    return now.date().isoformat()


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def load_usage(root: Path | str, day: str | None = None) -> list[dict]:
    """token_usage.jsonl 에서 KST 날짜가 day 인 행만 돌려준다. 깨진 줄은 건넌다."""
    try:
        path = Path(root) / "logs" / "token_usage.jsonl"
        if not path.exists():
            return []
        text = path.read_text(encoding="utf8")
    except OSError:
        return []
    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            at = datetime.fromisoformat(str(row.get("at", "")).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if day and at.astimezone(KST).date().isoformat() != day:
            continue
        rows.append(row)
    return rows


def summarize(rows: list[dict]) -> dict[str, dict]:
    """모델별 호출 수·토큰·USD 합계."""
    out: dict[str, dict] = {}
    for row in rows:
        model = str(row.get("model") or "?")
        item = out.setdefault(model, {"calls": 0, "input": 0, "output": 0, "usd": Decimal(0)})
        item["calls"] += 1
        item["input"] += _int(row.get("input"))
        item["output"] += _int(row.get("output"))
        try:
            item["usd"] += Decimal(str(row.get("usd") or "0"))
        except ArithmeticError:
            pass
    return out


def usage_line(root: Path | str, budget, now: datetime | None = None) -> str:
    """한 줄 요약. status/briefing 에 덧붙인다. 로그가 깨져도 상태·브리핑은 계속 나가게 예외를 격리한다."""
    try:
        day = today_kst(now)
        rows = load_usage(root, day)
        total_tokens = sum(_int(r.get("input")) + _int(r.get("output")) for r in rows)
        total_usd = sum((Decimal(str(r.get("usd") or "0")) for r in rows), Decimal(0))
        return f"오늘 호출 {len(rows)}회 · {total_tokens:,} tok · USD {total_usd:f} (로그 합계)"
    except (ArithmeticError, ValueError, TypeError):
        return "오늘 기록 조회 실패"


def token_report(root: Path | str, budget, now: datetime | None = None) -> str:
    """[비용]/[TOKEN-REPORT] 응답 본문."""
    try:
        now = now.astimezone(KST) if now else datetime.now(KST)
        day = today_kst(now)
        rows = load_usage(root, day)
        summary = summarize(rows)
        limit_tokens, limit_usd = budget.limit
        data = budget.data
        lines = [f"*토큰·비용 리포트* · {day} KST"]
        if summary:
            for model, item in sorted(summary.items(), key=lambda kv: -(kv[1]["input"] + kv[1]["output"])):
                tokens = item["input"] + item["output"]
                lines.append(
                    f"· {model} — 호출 {item['calls']}회 · {tokens:,} tok "
                    f"(in {item['input']:,} / out {item['output']:,}) · USD {item['usd']:f}"
                )
        else:
            lines.append("· 오늘 기록된 호출 없음")
        lines.append(
            f"예산 · 사용 {data['tokens']:,}/{limit_tokens:,} 토큰 · USD {data['usd']}/{limit_usd}"
            + (" · 호출 중지" if data["paused"] else "")
        )
        diverged = data["tokens"] - sum(_int(r.get("input")) + _int(r.get("output")) for r in rows)
        if diverged:
            # 예산 상태는 로그와 별개로 정산된다(중단된 예약은 추정치로 전액 청구).
            lines.append(f"예산-로그 차이 {diverged:+,} tok (중단·추정 정산분)")
        lines.append("무료 할당량은 제공자 콘솔에서 확인하세요. 이 데몬은 추정 단가 0을 가정합니다.")
        return "\n".join(lines)
    except (ArithmeticError, KeyError, ValueError, TypeError):
        return "*토큰·비용 리포트* · 리포트를 만들지 못했습니다 (로그·예산 파일 확인 필요)"


def _ratio(value, limit) -> float:
    try:
        limit = Decimal(str(limit)) if not isinstance(limit, Decimal) else limit
        value = Decimal(str(value)) if not isinstance(value, Decimal) else value
    except ArithmeticError:
        return 0.0
    if limit <= 0:
        return 1.0 if value > 0 else 0.0
    return float(value / limit)


def crossed_thresholds(budget, pcts: list[int]) -> list[int]:
    """오늘 이미 넘어선 임계치 중 아직 안 알린 것 — 호출자가 alert_keys 로 거른다."""
    d = budget.data
    token_ratio = _ratio(d.get("tokens", 0), budget.limit[0])
    usd_ratio = _ratio(d.get("usd", "0"), budget.limit[1])
    ratio = max(token_ratio, usd_ratio)
    return [pct for pct in pcts if ratio >= pct / 100]


def render_threshold(pct: int, budget) -> str:
    d = budget.data
    tokens, usd = budget.limit
    return (
        f"⚠ *예산 알림* · 오늘 한도의 {pct}%에 도달했습니다\n"
        f"사용 {d['tokens']:,}/{tokens:,} 토큰 · USD {d['usd']}/{usd}"
    )


def _sender_domain(sender: str) -> str:
    """'이름 <a@b.com>' 에서 실제 주소의 도메인만 꺼낸다."""
    _, addr = parseaddr(sender or "")
    addr = addr.strip().lower()
    if "@" not in addr:
        return ""
    return addr.rsplit("@", 1)[1].rstrip(".")


def _domain_match(domain: str, allowed: tuple[str, ...]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in allowed)


def api_warning(mail: dict) -> dict | None:
    """API 한도·과금 경고 메일이면 {'provider','kind','matched'} 를 돌려준다.

    표시 이름이나 부분 문자열이 아니라 실제 발신 주소의 도메인을 정확히 비교한다.
    Gmail 인증(SPF/DKIM) 결과는 이 입력에 없으므로 결과·본문에 '인증 미확인'을 밝힌다.
    """
    labels = set(mail.get("labels") or [])
    if labels & {"CATEGORY_PROMOTIONS", "SPAM"}:
        return None
    domain = _sender_domain(mail.get("from") or "")
    if not domain:
        return None
    text = ((mail.get("subject") or "") + "\n" + (mail.get("snippet") or "")).lower()
    for provider, spec in PROVIDERS.items():
        if not _domain_match(domain, spec["domains"]):
            continue
        matched = next((kw for kw in spec["keywords"] if kw in text), None)
        billing = next((word for word in BILLING_WORDS if word in text), None)
        if not matched and not billing:
            continue
        kind = "billing" if billing else "limit"
        return {"provider": provider, "kind": kind, "matched": billing or matched}
    return None


def api_bucket(now: datetime, kind: str, limit_hours: int = 6) -> str:
    """경고 묶음 구간 키. 과금 의심(billing)은 1시간, 한도 경고는 기본 6시간."""
    now = now.astimezone(KST)
    span = 1 if kind == "billing" else max(1, int(limit_hours))
    hour = (now.hour // span) * span
    return f"{now.date().isoformat()}T{hour:02d}"


def render_api_alert(provider: str, kind: str, mails: list[dict]) -> str:
    label = "과금·결제 확인 필요" if kind == "billing" else "무료 한도 경고"
    titles = " / ".join(escape(" ".join((m.get("subject") or "제목 없음").split())[:80], quote=False) for m in mails[:3])
    more = f" 외 {len(mails) - 3}건" if len(mails) > 3 else ""
    return (
        f"⚠ *API 경고* · {provider} ({label})\n"
        f"메일 {len(mails)}건 — {titles}{more}\n"
        "발신 도메인 규칙 판정(인증 헤더 미확인) — 과금·결제 메일은 Gmail에서 발신자를 직접 확인하세요.\n"
        "자체 일일 상한(DAILY_TOKENS·DAILY_USD)과 제공자 콘솔의 무료 할당량을 함께 확인하세요."
    )
