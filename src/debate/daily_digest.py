"""출근 60분 전 통합 브리핑 — 매일 챙기는 세 가지를 한 통으로 묶는다 (v10).

  1. ASML 3교대 근무 일정: 캘린더 스냅샷(이벤트 목록)을 `briefing.schedule()` 로 정규화한다
     (나이트 08:00 로깅 → 실제 20:00~익일 08:00, 최대 12시간). 다음 근무·출근까지 남은 시간·
     지금 근무 중인지·다음 72시간 근무를 보여준다.
  2. 카드 캐시백·고정비 실적: 입력 JSON 스냅샷(또는 시트에서 뽑은 같은 모양의 JSON)을 요약한다
     — 카드별 실적 진행률·남은 실적·예상 캐시백(한도 반영)·곧 나갈 고정비(자동납부 여부).
     스키마는 `SAMPLE_CARDS` 참고. **실제 개인정보·카드번호는 넣지 않는다** — 이름·금액만.
  3. API 한도·비용·결제 경고 + 보류 알림: 예산 스냅샷(tokens/limit/usd/paused), 보류 알림(v5 의
     조용한 시간 보류: 예산 경고·API 경고), 폴백 알림 상태를 한 줄씩 정리한다.

출력: 읽기 쉬운 Markdown, 구조화 JSON, Slack Block Kit 호환 dict(text + blocks).
이 모듈은 네트워크를 쓰지 않는다(외부 호출 0, 유료 호출 0).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

from . import briefing
from .watchers.calendar import KST, entries

SCHEMA = 1
SHIFT_LEAD_MINUTES = 60
SHIFT_HORIZON_HOURS = 72
FIXED_COST_HORIZON_DAYS = 7
FIXED_COST_SOON_DAYS = 3
SLACK_SECTION_LIMIT = 2800


class DigestInputError(ValueError):
    """입력 스냅샷이 스키마와 맞지 않을 때. 메시지에 필드 경로를 담는다."""


def _esc(value) -> str:
    """Slack mrkdwn·Markdown 에서 모양을 바꿀 수 있는 문자를 무력화한다."""
    return escape(str(value), quote=False)


def _num(value, field: str, *, minimum: float | None = 0) -> float:
    if isinstance(value, bool) or value is None:
        raise DigestInputError(f"{field}: 숫자가 필요합니다")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise DigestInputError(f"{field}: 숫자가 아닙니다") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise DigestInputError(f"{field}: 유한한 숫자가 아닙니다")
    if minimum is not None and number < minimum:
        raise DigestInputError(f"{field}: {minimum} 이상이어야 합니다")
    return number


def _decimal(value, field: str, *, minimum: Decimal | None = Decimal(0)) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise DigestInputError(f"{field}: 숫자가 필요합니다")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise DigestInputError(f"{field}: 숫자가 아닙니다") from None
    if not number.is_finite():
        raise DigestInputError(f"{field}: 유한한 숫자가 아닙니다")
    if minimum is not None and number < minimum:
        raise DigestInputError(f"{field}: {minimum} 이상이어야 합니다")
    return number


def _parse_iso(value, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise DigestInputError(f"{field}: ISO 시각 문자열이 필요합니다")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise DigestInputError(f"{field}: ISO 시각이 아닙니다") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


# ── ① 3교대 근무 ──────────────────────────────────────────────────────────────
def _normalized_start(raw_start: datetime, shift: str) -> datetime:
    """briefing.schedule 과 같은 규칙: 오피스·데이 08:00, 나이트 20:00 (로깅용 표기를 실제 출근으로)."""
    hour = 20 if shift == "나이트" else 8
    return raw_start.replace(hour=hour, minute=0, second=0, microsecond=0)


def shift_plan(calendar_rows, now: datetime, *, lead_minutes: int = SHIFT_LEAD_MINUTES,
               horizon_hours: int = SHIFT_HORIZON_HOURS) -> dict:
    """캘린더 스냅샷 → 다음 근무·남은 시간·출근 60분 창 안 여부·앞으로의 근무 목록."""
    now = now.astimezone(KST)
    if calendar_rows is None:
        return {"provided": False, "due": False, "next": None, "on_shift": None, "upcoming": [], "warnings": []}
    if not isinstance(calendar_rows, list):
        raise DigestInputError("calendar: 이벤트 목록(list)이 필요합니다")
    normalized = briefing.schedule(calendar_rows)            # (start, end, title, shift, row)
    raw_by_row = {}
    for start, _end, _title, shift, row in entries(calendar_rows):
        if shift:
            raw_by_row[id(row)] = start
    shifts = []
    for start, end, title, shift, row in normalized:
        if not shift or end <= now:
            continue
        raw = raw_by_row.get(id(row)) or start
        shifts.append({
            "kind": shift, "title": title, "start": start, "end": end,
            "logged_start": raw, "corrected": raw != _normalized_start(raw, shift),
            "hours": round((end - start).total_seconds() / 3600, 1),
        })
    shifts.sort(key=lambda item: item["start"])
    horizon = now + timedelta(hours=horizon_hours)
    upcoming = [s for s in shifts if s["start"] <= horizon]
    on_shift = next((s for s in shifts if s["start"] <= now < s["end"]), None)
    next_shift = next((s for s in shifts if s["start"] > now), None)
    starts_in = (next_shift["start"] - now) if next_shift else None
    due = bool(next_shift and timedelta(0) < starts_in <= timedelta(minutes=lead_minutes))
    warnings = []
    for s in upcoming:
        if s["corrected"]:
            warnings.append(
                f"{s['kind']} 로깅 {s['logged_start']:%m/%d %H:%M} → 실제 출근 {s['start']:%m/%d %H:%M} KST 로 보정"
            )
    return {
        "provided": True, "due": due, "now": now, "lead_minutes": lead_minutes,
        "on_shift": on_shift, "next": next_shift,
        "starts_in_min": int(starts_in.total_seconds() // 60) if starts_in is not None else None,
        "upcoming": upcoming, "warnings": warnings,
    }


def _shift_lines(plan: dict) -> list[str]:
    if not plan.get("provided"):
        return ["캘린더 스냅샷 없음 — 근무 일정은 건너뜀"]
    lines = []
    if plan.get("on_shift"):
        s = plan["on_shift"]
        left = int((s["end"] - plan["now"]).total_seconds() // 3600)
        lines.append(f"지금 {s['kind']} 근무 중 · {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M} KST (약 {left}시간 남음)")
    if plan.get("next"):
        s = plan["next"]
        mins = plan["starts_in_min"]
        when = f"{mins // 60}시간 {mins % 60}분" if mins is not None and mins >= 60 else f"{mins}분"
        line = f"다음 근무: {s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M} KST · 출근까지 {when}"
        if s["corrected"]:
            line += f" (로깅 {s['logged_start']:%H:%M} → 실제 {s['start']:%H:%M} 보정)"
        if plan.get("due"):
            line += " · ⏰ 출근 60분 전 브리핑 시점"
        lines.append(line)
    if not lines:
        lines.append(f"앞으로 {SHIFT_HORIZON_HOURS}시간 안에 예정된 근무 없음")
    others = [s for s in plan.get("upcoming", []) if s is not plan.get("next")]
    for s in others[:3]:
        lines.append(f"· 예정 {s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M} KST")
    for w in plan.get("warnings", [])[:2]:
        lines.append(f"ℹ {w}")
    return lines


# ── ② 카드 캐시백·고정비 ─────────────────────────────────────────────────────
def _card_entry(item, idx: int) -> dict:
    if not isinstance(item, dict):
        raise DigestInputError(f"cards[{idx}]: 객체가 필요합니다")
    name = str(item.get("name") or "").strip()
    if not name:
        raise DigestInputError(f"cards[{idx}].name: 비어 있습니다")
    spend = _decimal(item.get("spend"), f"cards[{idx}].spend")
    rate = _decimal(item.get("rate", 0), f"cards[{idx}].rate", minimum=Decimal(0))
    if rate > 1:
        raise DigestInputError(f"cards[{idx}].rate: 0~1 사이 비율(0.05 = 5%)")
    target = _decimal(item["target"], f"cards[{idx}].target", minimum=Decimal(0)) if item.get("target") is not None else None
    if target == 0:
        raise DigestInputError(f"cards[{idx}].target: 0 보다 커야 합니다")
    cap = _decimal(item["cap"], f"cards[{idx}].cap") if item.get("cap") is not None else None
    earned = min(spend * rate, cap) if cap is not None else spend * rate
    paid = _decimal(item.get("cashback_so_far", 0), f"cards[{idx}].cashback_so_far") if item.get("cashback_so_far") is not None else Decimal(0)
    out = {
        "name": name, "spend": spend, "rate": rate, "target": target, "cap": cap,
        "expected_cashback": earned.quantize(Decimal(1)),
        "cashback_so_far": paid.quantize(Decimal(1)),
        "remaining_cashback": max(Decimal(0), (earned - paid)).quantize(Decimal(1)),
        "progress_pct": None, "remaining_to_target": None,
    }
    if target is not None:
        out["progress_pct"] = float((spend / target * 100).quantize(Decimal("0.1")))
        out["remaining_to_target"] = int(max(Decimal(0), target - spend))
    return out


def _fixed_entry(item, idx: int, today: date, horizon_days: int) -> dict | None:
    if not isinstance(item, dict):
        raise DigestInputError(f"fixed_costs[{idx}]: 객체가 필요합니다")
    name = str(item.get("name") or "").strip()
    if not name:
        raise DigestInputError(f"fixed_costs[{idx}].name: 비어 있습니다")
    amount = int(_decimal(item.get("amount"), f"fixed_costs[{idx}].amount").quantize(Decimal(1)))
    if not isinstance(item.get("due"), str):
        raise DigestInputError(f"fixed_costs[{idx}].due: YYYY-MM-DD 문자열이 필요합니다")
    try:
        due = date.fromisoformat(item["due"])
    except ValueError:
        raise DigestInputError(f"fixed_costs[{idx}].due: YYYY-MM-DD 형식이 아닙니다") from None
    days = (due - today).days
    if days > horizon_days:
        return None
    return {"name": name, "amount": amount, "due": due, "days_left": days,
            "autopay": bool(item.get("autopay", False)), "soon": 0 <= days <= FIXED_COST_SOON_DAYS,
            "overdue": days < 0}


def card_summary(snapshot, now: datetime, *, horizon_days: int = FIXED_COST_HORIZON_DAYS) -> dict:
    """카드 캐시백·고정비 스냅샷 요약. 스키마: `SAMPLE_CARDS` 참고."""
    now = now.astimezone(KST)
    if snapshot is None:
        return {"provided": False, "as_of": None, "cards": [], "fixed_costs": [], "warnings": [], "totals": {}}
    if not isinstance(snapshot, dict):
        raise DigestInputError("cards_snapshot: 객체가 필요합니다")
    as_of = _parse_iso(snapshot["as_of"], "as_of") if snapshot.get("as_of") else now
    raw_cards = snapshot.get("cards", [])
    raw_fixed = snapshot.get("fixed_costs", [])
    if not isinstance(raw_cards, list):
        raise DigestInputError("cards: 목록(list)이 필요합니다")
    if not isinstance(raw_fixed, list):
        raise DigestInputError("fixed_costs: 목록(list)이 필요합니다")
    cards = [_card_entry(item, i) for i, item in enumerate(raw_cards)]
    fixed_all = []
    for i, item in enumerate(raw_fixed):
        entry_ = _fixed_entry(item, i, as_of.date(), horizon_days)
        if entry_ is not None:
            fixed_all.append(entry_)
    fixed_all.sort(key=lambda f: f["due"])
    warnings = []
    totals = {
        "spend": int(sum((c["spend"] for c in cards), Decimal(0))),
        "expected_cashback": int(sum((c["expected_cashback"] for c in cards), Decimal(0))),
        "cashback_so_far": int(sum((c["cashback_so_far"] for c in cards), Decimal(0))),
        "remaining_cashback": int(sum((c["remaining_cashback"] for c in cards), Decimal(0))),
        "fixed_cost_total": int(sum(f["amount"] for f in fixed_all)),
    }
    for c in cards:
        if c["target"] is not None and c["remaining_to_target"]:
            warnings.append(f"{c['name']} 실적 {c['remaining_to_target']:,}원 남음 ({c['progress_pct']}%)")
        if c["cap"] is not None and c["spend"] * c["rate"] >= c["cap"]:
            warnings.append(f"{c['name']} 캐시백 한도 {int(c['cap']):,}원 도달")
        if c["remaining_cashback"] > 0:
            warnings.append(f"{c['name']} 받을 캐시백 {int(c['remaining_cashback']):,}원 남음")
    for f in fixed_all:
        if f["overdue"]:
            warnings.append(f"⚠ {f['name']} {f['amount']:,}원 납부일({f['due'].isoformat()}) 지남")
        elif f["soon"] and not f["autopay"]:
            warnings.append(f"⚠ {f['name']} {f['amount']:,}원 {f['due'].month}/{f['due'].day} 마감 · 자동납부 아님")
        elif f["soon"]:
            warnings.append(f"{f['name']} {f['amount']:,}원 {f['due'].month}/{f['due'].day} 자동납부 예정")
    return {"provided": True, "as_of": as_of, "cards": cards, "fixed_costs": fixed_all,
            "warnings": warnings, "totals": totals}


def _card_lines(summary: dict) -> list[str]:
    if not summary.get("provided"):
        return ["카드·고정비 스냅샷 없음 — 건너뜀"]
    lines = []
    for c in summary["cards"]:
        line = f"{_esc(c['name'])} · {int(c['spend']):,}원"
        if c["target"] is not None:
            line += f" / {int(c['target']):,}원 ({c['progress_pct']}%) · 남은 실적 {c['remaining_to_target']:,}원"
        if c["rate"] > 0:
            line += f" · 예상 캐시백 {int(c['expected_cashback']):,}원"
            if c["cap"] is not None:
                line += f" (한도 {int(c['cap']):,})"
        lines.append(line)
    for f in summary["fixed_costs"][:5]:
        mark = "⚠ " if (f["soon"] and not f["autopay"]) or f["overdue"] else ""
        pay = "자동납부" if f["autopay"] else "수동 납부"
        lines.append(f"{mark}{_esc(f['name'])} {f['amount']:,}원 · {f['due'].month}/{f['due'].day} · {pay}")
    if summary.get("totals"):
        t = summary["totals"]
        lines.append(f"합계 · 사용 {t['spend']:,}원 · 예상 캐시백 {t['expected_cashback']:,}원 · "
                     f"7일 내 고정비 {t['fixed_cost_total']:,}원")
    return lines


# ── ③ API 한도·비용·결제 경고 + 보류 알림 ────────────────────────────────────
def api_section(budget: dict | None, deferred: list | None, *, thresholds=(50, 80),
                cost_line: str | None = None, fallback_status: str | None = None,
                paid_allowed: bool = False) -> dict:
    """예산 스냅샷과 보류 알림 → 경고 줄과 상태."""
    warnings: list[str] = []
    lines: list[str] = []
    if budget is None:
        lines.append("예산 스냅샷 없음 — 건너뜀")
    elif not isinstance(budget, dict):
        raise DigestInputError("budget: 객체가 필요합니다")
    else:
        tokens = _num(budget.get("tokens", 0), "budget.tokens")
        limit_tokens = _num(budget.get("limit_tokens", 0), "budget.limit_tokens")
        usd = _decimal(budget.get("usd", "0"), "budget.usd")
        limit_usd = _decimal(budget.get("limit_usd", "0"), "budget.limit_usd")
        paused = bool(budget.get("paused", False))
        pct_tokens = (tokens / limit_tokens * 100) if limit_tokens > 0 else None
        pct_usd = (float(usd) / float(limit_usd) * 100) if float(limit_usd) > 0 else None
        lines.append(f"오늘 {budget.get('day', '-')} KST · 토큰 {int(tokens):,} / {int(limit_tokens):,}"
                     + (f" ({pct_tokens:.0f}%)" if pct_tokens is not None else ""))
        lines.append(f"비용 USD {usd} / {limit_usd}" + (f" ({pct_usd:.0f}%)" if pct_usd is not None else ""))
        if paused:
            warnings.append("⚠ 호출 중지 상태 — KST 자정까지 새 무료 API 호출이 막혀 있습니다")
        for pct in sorted(thresholds):
            if pct_tokens is not None and pct_tokens >= pct:
                warnings.append(f"⚠ 무료 토큰 상한 {pct}% 돌파 ({pct_tokens:.0f}%)")
            if pct_usd is not None and pct_usd >= pct:
                warnings.append(f"⚠ 비용 한도 {pct}% 돌파 ({pct_usd:.0f}%) — 결제·과금 확인")
        if paid_allowed:
            warnings.append("⚠ 유료 호출 허용(ALLOW_PAID_API=1) 상태 — 실제 과금이 생길 수 있습니다")
        elif usd > 0:
            warnings.append("ℹ USD 사용 기록 있음 — 이번 달 명세서에서 결제 여부를 확인하세요")
        if not warnings:
            lines.append("한도 여유 있음 · 결제 경고 없음")
    deferred_list = deferred or []
    if not isinstance(deferred_list, list):
        raise DigestInputError("deferred: 목록(list)이 필요합니다")
    if deferred_list:
        lines.append(f"보류 알림 {len(deferred_list)}건 (조용한 시간 동안 쌓인 예산·API 경고)")
        for item in deferred_list[:3]:
            if isinstance(item, dict):
                label = item.get("kind") or item.get("notice") or "알림"
                text = " ".join(str(item.get("summary") or item.get("text") or item.get("body") or "").split())
            else:
                label, text = "알림", " ".join(str(item).split())
            lines.append(f"· [{_esc(label)}] {_esc(text[:100])}")
        if len(deferred_list) > 3:
            lines.append(f"· 외 {len(deferred_list) - 3}건")
    if cost_line:
        lines.append(_esc(cost_line))
    if fallback_status:
        lines.append(f"알림 경로 · {_esc(fallback_status)}")
    return {"warnings": warnings, "lines": lines, "deferred_count": len(deferred_list)}


# ── 조립 ────────────────────────────────────────────────────────────────────
def build_digest(now: datetime, *, calendar_rows=None, cards_snapshot=None, budget=None,
                 deferred=None, cost_line=None, fallback_status=None, thresholds=(50, 80),
                 paid_allowed: bool = False, lead_minutes: int = SHIFT_LEAD_MINUTES,
                 sample_sources: list[str] | None = None, agenda: list[str] | None = None,
                 mail: list[str] | None = None) -> dict:
    """세 갈래 입력을 한 통의 출근 전 브리핑으로 조립한다. 네트워크를 쓰지 않는다."""
    now = now.astimezone(KST)
    plan = shift_plan(calendar_rows, now, lead_minutes=lead_minutes)
    cards = card_summary(cards_snapshot, now)
    api = api_section(budget, deferred, thresholds=thresholds, cost_line=cost_line,
                      fallback_status=fallback_status, paid_allowed=paid_allowed)
    sections = [
        {"id": "shift", "title": "근무 (3교대)", "lines": _shift_lines(plan)},
        {"id": "cards", "title": "카드·고정비", "lines": _card_lines(cards)},
        {"id": "api", "title": "API 한도·비용·결제", "lines": api["warnings"] + api["lines"]},
    ]
    if mail:
        sections.append({"id": "mail", "title": "중요 메일", "lines": [_esc(s[:100]) for s in mail[:5]]})
    if agenda:
        sections.append({"id": "agenda", "title": "다음 일정", "lines": [_esc(s[:100]) for s in agenda[:5]]})
    warnings = list(cards.get("warnings") or []) + list(api["warnings"])
    title = f"출근 60분 전 통합 브리핑 · {now:%m/%d %H:%M} KST"
    if plan.get("next"):
        s = plan["next"]
        title = f"{s['kind']} 출근 60분 전 통합 브리핑 · {s['start']:%m/%d %H:%M} KST"
    digest = {
        "schema": SCHEMA, "generated_at": now.isoformat(), "title": title,
        "due": bool(plan.get("due")), "sections": sections,
        "warnings": warnings, "sample_sources": list(sample_sources or []),
        "shift": {"due": plan.get("due"), "starts_in_min": plan.get("starts_in_min"),
                  "next": ({"kind": plan["next"]["kind"], "start": plan["next"]["start"].isoformat(),
                            "end": plan["next"]["end"].isoformat(),
                            "logged_start": plan["next"]["logged_start"].isoformat(),
                            "corrected": plan["next"]["corrected"]} if plan.get("next") else None)},
        "cards": {"totals": cards.get("totals"), "warnings": cards.get("warnings")},
        "api": {"warnings": api["warnings"], "deferred_count": api["deferred_count"]},
    }
    return digest


def render_markdown(digest: dict) -> str:
    lines = [f"# {digest['title']}", ""]
    if digest.get("sample_sources"):
        lines.append(f"> 샘플 데이터 사용: {', '.join(digest['sample_sources'])} (실제 개인정보 아님)")
        lines.append("")
    if digest.get("warnings"):
        lines.append("**한눈에 경고**")
        lines += [f"- {w}" for w in digest["warnings"]]
        lines.append("")
    for sec in digest["sections"]:
        lines.append(f"## {sec['title']}")
        lines += [f"- {line}" for line in sec["lines"]] or ["- 없음"]
        lines.append("")
    lines.append(f"_생성 {digest['generated_at']} · 외부 호출 0_")
    return "\n".join(lines) + "\n"


def render_slack_blocks(digest: dict) -> dict:
    """Slack Block Kit 호환 dict — text 는 알림 미리보기용 평문, blocks 는 header+section 목록."""
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": digest["title"][:150]}}]
    if digest.get("warnings"):
        warn = "\n".join(f"• {w}" for w in digest["warnings"])[:SLACK_SECTION_LIMIT]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*한눈에 경고*\n{warn}"}})
    for sec in digest["sections"]:
        body = f"*{sec['title']}*\n" + ("\n".join(sec["lines"]) or "없음")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": body[:SLACK_SECTION_LIMIT]}})
    plain = digest["title"] + "\n" + "\n".join(
        f"[{sec['title']}] " + " / ".join(sec["lines"][:2]) for sec in digest["sections"]
    )
    return {"text": plain[:SLACK_SECTION_LIMIT], "blocks": blocks}


def write_outputs(digest: dict, out_dir: Path | str) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    md = out / "digest.md"
    js = out / "digest.json"
    bl = out / "digest.slack.json"
    md.write_text(render_markdown(digest), encoding="utf8")
    js.write_text(json.dumps(digest, ensure_ascii=False, indent=2, default=str), encoding="utf8")
    bl.write_text(json.dumps(render_slack_blocks(digest), ensure_ascii=False, indent=2), encoding="utf8")
    return {"markdown": str(md), "json": str(js), "slack_blocks": str(bl)}


def load_json(path: Path | str):
    try:
        return json.loads(Path(path).read_text(encoding="utf8"))
    except OSError as exc:
        raise DigestInputError(f"{path}: 읽을 수 없습니다 ({type(exc).__name__})") from None
    except ValueError as exc:
        raise DigestInputError(f"{path}: JSON 이 아닙니다 ({exc})") from None


# ── 샘플 입력 (실제 개인정보 아님 — 스키마 예시) ─────────────────────────────
SAMPLE_CARDS = {
    "as_of": "2026-12-27T07:00:00+09:00",
    "cards": [
        {"name": "샘플카드A", "spend": 412000, "target": 500000, "rate": 0.05, "cap": 30000, "cashback_so_far": 12000},
        {"name": "샘플카드B", "spend": 610000, "target": 600000, "rate": 0.03, "cap": 20000},
    ],
    "fixed_costs": [
        {"name": "통신요금(샘플)", "amount": 55000, "due": "2026-12-28", "autopay": True},
        {"name": "전기요금(샘플)", "amount": 43000, "due": "2026-12-30", "autopay": False},
        {"name": "정기구독(샘플)", "amount": 11000, "due": "2027-01-20", "autopay": True},
    ],
}
SAMPLE_BUDGET = {"day": "2026-12-27", "tokens": 16000, "limit_tokens": 19167, "usd": "0", "limit_usd": "1", "paused": False}
SAMPLE_DEFERRED = [
    {"kind": "API 경고", "summary": "openrouter-free 사용량 경고 메일 1건 (조용한 시간 보류)"},
    {"kind": "예산", "summary": "일일 토큰 50% 도달"},
]


def sample_calendar(now: datetime) -> list[dict]:
    """샘플 캘린더: 오늘 나이트를 08:00 로깅(24시간)으로 적어 둔 실제 습관을 흉내 낸다."""
    now = now.astimezone(KST)
    day = now.date()
    if now.hour >= 20:
        day = day + timedelta(days=1)
    start = datetime(day.year, day.month, day.day, 8, 0, tzinfo=KST)
    return [
        {"summary": "나이트", "start": {"dateTime": start.isoformat()},
         "end": {"dateTime": (start + timedelta(hours=24)).isoformat()}},
    ]


def sample_digest(now: datetime) -> dict:
    return build_digest(
        now, calendar_rows=sample_calendar(now), cards_snapshot=SAMPLE_CARDS,
        budget=SAMPLE_BUDGET, deferred=SAMPLE_DEFERRED, fallback_status="폴백 없음",
        sample_sources=["calendar", "cards", "budget", "deferred"],
    )
