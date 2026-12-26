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
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

from . import archive, briefing, signals as signal_mod
from .watchers.calendar import KST, WINDOW_HOURS as CALENDAR_WINDOW_HOURS, entries

SCHEMA = 1
SHIFT_LEAD_MINUTES = 60
#: v17 — 앞으로의 근무 목록 기본 범위를 캘린더 조회 창과 같은 7일(168시간)로 넓혔다(예전 72시간).
SHIFT_HORIZON_HOURS = CALENDAR_WINDOW_HOURS
FIXED_COST_HORIZON_DAYS = 7
FIXED_COST_SOON_DAYS = 3
#: v25 — 항목별 관측 시각(observed_at)이 이보다 오래되면 '오래됨' 경고(능동 카드 트리거 기준과 동일)
CARD_OBSERVED_WARN_HOURS = 48
#: 관측 시각이 지금보다 이만큼 넘게 미래면 시계 오류로 보고 신선하지 않다고 본다
FUTURE_SKEW_MINUTES = 5
SLACK_SECTION_LIMIT = 2800


class DigestInputError(ValueError):
    """입력 스냅샷이 스키마와 맞지 않을 때. 메시지에 필드 경로를 담는다."""


def _safe(line) -> str:
    """출력 직전 이스케이프 — HTML 태그·Slack 멘션(<!channel> 등)·Markdown 이미지 문법을 무력화한다.

    데이터(경고·섹션)에는 원문을 두고, Markdown·Slack Block 으로 내보내는 모든 줄에 이걸 통과시킨다.
    """
    text = escape(str(line), quote=False)
    return re.sub(r"!\[", lambda _m: "\\![\u200b", text)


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
    for start, end, _title, shift, row in entries(calendar_rows):
        if shift:
            raw_by_row[id(row)] = (start, end)
    shifts = []
    for start, end, title, shift, row in normalized:
        if not shift or end <= now:
            continue
        raw, raw_end = raw_by_row.get(id(row)) or (start, start)
        logged_end = start + (raw_end - raw)
        shifts.append({
            "kind": shift, "title": title, "start": start, "end": end,
            "logged_start": raw, "logged_end": logged_end,
            "corrected": raw != _normalized_start(raw, shift),
            "capped": bool(end < logged_end and shift != "나이트"),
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
        if s.get("capped"):
            warnings.append(
                f"{s['kind']} 기록 종료 {s['logged_end']:%m/%d %H:%M} → 최대 12시간({s['start']:%H:%M}~{s['end']:%H:%M})으로 보정"
            )
    return {
        "provided": True, "due": due, "now": now, "lead_minutes": lead_minutes,
        "on_shift": on_shift, "next": next_shift,
        "starts_in_min": int(starts_in.total_seconds() // 60) if starts_in is not None else None,
        "upcoming": upcoming, "warnings": warnings,
    }


def due_keys(calendar_rows, now: datetime, *, lead_minutes: int = SHIFT_LEAD_MINUTES) -> list[tuple[str, dict]]:
    """출근 `lead_minutes` 분 전 창에 들어온 근무의 브리핑 키와 근무 정보.

    키 형식은 v3 `briefing.due()` 와 같은 `briefing:YYYY-MM-DD:<교대>` 다 — 같은 근무에 대해
    기존 출근 브리핑과 통합 브리핑이 따로 게시되지 않는다(상태의 done/jobs 가 같은 키로 막는다).
    """
    plan = shift_plan(calendar_rows, now, lead_minutes=lead_minutes)
    nxt = plan.get("next")
    if not plan.get("due") or not nxt:
        return []
    return [(f"briefing:{nxt['start'].date().isoformat()}:{nxt['kind']}", nxt)]


def _horizon_label(hours: int) -> str:
    """168 → '7일', 72 → '72시간' 처럼 앞으로의 근무 범위를 읽기 쉽게."""
    return f"{hours // 24}일" if hours and hours % 24 == 0 else f"{hours}시간"


def _shift_lines(plan: dict, *, horizon_hours: int = SHIFT_HORIZON_HOURS) -> list[str]:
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
        if s.get("capped"):
            line += f" (로그 종료 {s['logged_end']:%m/%d %H:%M} → 최대 12시간 보정)"
        if plan.get("due"):
            line += " · ⏰ 출근 60분 전 브리핑 시점"
        lines.append(line)
    if not lines:
        lines.append(f"앞으로 {_horizon_label(horizon_hours)} 안에 예정된 근무 없음")
    others = [s for s in plan.get("upcoming", []) if s is not plan.get("next")]
    for s in others[:3]:
        lines.append(f"· 예정 {s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M} KST")
    for w in plan.get("warnings", [])[:2]:
        lines.append(f"ℹ {w}")
    return lines


# ── ② 카드 캐시백·고정비 ─────────────────────────────────────────────────────
def item_freshness(observed_raw, as_of, now: datetime) -> tuple[bool, datetime | None, str | None]:
    """v25 — 공통 최신성 검증기: 항목 관측 시각(없으면 스냅샷 as_of)이 지금 기준으로 신선한가.

    관측 시각이 없거나·형식이 틀리거나·미래이거나·48시간을 넘으면 신선하지 않다(사유 문자열을 함께 돌려준다).
    """
    now = now.astimezone(KST)
    if observed_raw is not None:
        try:
            eff = _parse_iso(observed_raw, "observed_at")
        except DigestInputError:
            return False, None, "관측 시각 형식 오류"
    else:
        eff = as_of
    if eff is None:
        return False, None, "관측 시각 없음"
    eff = eff.astimezone(KST)
    if eff > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
        return False, eff, "미래 관측 시각"
    if (now - eff) > timedelta(hours=CARD_OBSERVED_WARN_HOURS):
        return False, eff, f"{CARD_OBSERVED_WARN_HOURS}시간 넘게 지남"
    return True, eff, None


def fresh_cards_snapshot(snapshot, now: datetime):
    """v25 — 최신성 검증을 통과한 카드·고정비만 남긴 스냅샷(능동 알림·합계용). 하나도 없으면 None."""
    if snapshot is None:
        return None
    now = now.astimezone(KST)
    as_of = _parse_iso(snapshot["as_of"], "as_of") if isinstance(snapshot, dict) and snapshot.get("as_of") else None
    if not isinstance(snapshot, dict):
        return None
    keep_cards, keep_fixed = [], []
    for c in snapshot.get("cards") or []:
        if isinstance(c, dict) and item_freshness(c.get("observed_at"), as_of, now)[0]:
            keep_cards.append(c)
    for f in snapshot.get("fixed_costs") or []:
        if isinstance(f, dict) and item_freshness(f.get("observed_at"), as_of, now)[0]:
            keep_fixed.append(f)
    if not keep_cards and not keep_fixed:
        return None
    out = dict(snapshot)
    out["cards"], out["fixed_costs"] = keep_cards, keep_fixed
    return out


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
    deadline = item.get("deadline")
    deadline_date = None
    if deadline is not None:                                           # 선택 필드(v14) — 실적 마감일
        if not isinstance(deadline, str):
            raise DigestInputError(f"cards[{idx}].deadline: YYYY-MM-DD 문자열이 필요합니다")
        try:
            deadline_date = date.fromisoformat(deadline)
        except ValueError:
            raise DigestInputError(f"cards[{idx}].deadline: YYYY-MM-DD 형식이 아닙니다") from None
    observed_raw = item.get("observed_at")
    observed = _parse_iso(observed_raw, f"cards[{idx}].observed_at") if observed_raw is not None else None
    out = {
        "name": name, "spend": spend, "rate": rate, "target": target, "cap": cap,
        "observed_at": observed.isoformat() if observed is not None else None,
        "expected_cashback": earned.quantize(Decimal(1)),
        "cashback_so_far": paid.quantize(Decimal(1)),
        "remaining_cashback": max(Decimal(0), (earned - paid)).quantize(Decimal(1)),
        "progress_pct": None, "remaining_to_target": None,
        "deadline": deadline_date.isoformat() if deadline_date else None,
        "days_to_deadline": None,
    }
    if target is not None:
        out["progress_pct"] = float((spend / target * 100).quantize(Decimal("0.1")))
        out["remaining_to_target"] = int(max(Decimal(0), target - spend))
    return out


def _fixed_entry(item, idx: int, today: date, horizon_days: int) -> dict:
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
    autopay = item.get("autopay", False)
    if not isinstance(autopay, bool):                                 # "false" 같은 문자열 거부
        raise DigestInputError(f"fixed_costs[{idx}].autopay: true/false 가 필요합니다")
    days = (due - today).days
    if days > horizon_days:
        return None
    observed_raw = item.get("observed_at")
    observed = _parse_iso(observed_raw, f"fixed_costs[{idx}].observed_at") if observed_raw is not None else None
    return {"name": name, "amount": amount, "due": due, "days_left": days,
            "observed_at": observed.isoformat() if observed is not None else None,
            "autopay": autopay, "soon": 0 <= days <= FIXED_COST_SOON_DAYS, "overdue": days < 0}


def card_summary(snapshot, now: datetime, *, horizon_days: int = FIXED_COST_HORIZON_DAYS) -> dict:
    """카드 캐시백·고정비 스냅샷 요약. 스키마: `SAMPLE_CARDS` 참고.

    고정비 날짜 계산은 스냅샷 작성일(as_of)이 아니라 **지금(now, KST)** 기준이다 —
    오래된 스냅샷을 봐도 임박한 납부를 놓치지 않는다. 0~`horizon_days`일 합계와 납부일 경과 항목을 나눈다.
    """
    now = now.astimezone(KST)
    if snapshot is None:
        return {"provided": False, "as_of": None, "cards": [], "fixed_costs": [], "overdue_fixed_costs": [],
                "warnings": [], "totals": {}}
    if not isinstance(snapshot, dict):
        raise DigestInputError("cards_snapshot: 객체가 필요합니다")
    as_of = _parse_iso(snapshot["as_of"], "as_of") if snapshot.get("as_of") else None   # v25 — 없으면 '관측 시각 모름'(최신 아님)
    raw_cards = snapshot.get("cards", [])
    raw_fixed = snapshot.get("fixed_costs", [])
    if not isinstance(raw_cards, list):
        raise DigestInputError("cards: 목록(list)이 필요합니다")
    if not isinstance(raw_fixed, list):
        raise DigestInputError("fixed_costs: 목록(list)이 필요합니다")
    cards = [_card_entry(item, i) for i, item in enumerate(raw_cards)]
    today = now.date()
    upcoming = []
    overdue = []
    for i, item in enumerate(raw_fixed):
        entry_ = _fixed_entry(item, i, today, horizon_days)
        if entry_ is None:
            continue
        (overdue if entry_["overdue"] else upcoming).append(entry_)
    upcoming.sort(key=lambda f: f["due"])
    overdue.sort(key=lambda f: f["due"])
    warnings = []
    # v25 — 항목별 최신성(공통 검증기): 관측 시각(항목 observed_at → 없으면 스냅샷 as_of)이 없거나·형식 오류·미래·
    #   48시간 초과면 최신이 아니다. 오래된 항목은 경고하고 합계에서 뺀다.
    for c in cards:
        fresh, eff, reason = item_freshness(c.get("observed_at"), as_of, now)
        c["effective_observed_at"] = eff.isoformat() if eff is not None else None
        c["observed_stale"] = not fresh
        c["stale_reason"] = reason
        if not fresh:
            when = f" ({eff:%m/%d %H:%M})" if eff is not None else ""
            warnings.append(f"⚠ {c['name']} 관측 시각{when} — {reason} (갱신 필요)")
    for f in list(upcoming) + list(overdue):
        fresh_f, eff_f, reason_f = item_freshness(f.get("observed_at"), as_of, now)
        f["effective_observed_at"] = eff_f.isoformat() if eff_f is not None else None
        f["observed_stale"] = not fresh_f
        f["stale_reason"] = reason_f
        if not fresh_f:
            when = f" ({eff_f:%m/%d %H:%M})" if eff_f is not None else ""
            warnings.append(f"⚠ 고정비 {f['name']} 관측 시각{when} — {reason_f} (갱신 필요)")
    fresh_cards = [c for c in cards if not c.get("observed_stale")]
    stale_excluded = len(cards) - len(fresh_cards)
    stale_fixed_excluded = sum(1 for f in list(upcoming) + list(overdue) if f.get("observed_stale"))
    totals = {
        "spend": int(sum((c["spend"] for c in fresh_cards), Decimal(0))),
        "expected_cashback": int(sum((c["expected_cashback"] for c in fresh_cards), Decimal(0))),
        "cashback_so_far": int(sum((c["cashback_so_far"] for c in fresh_cards), Decimal(0))),
        "remaining_cashback": int(sum((c["remaining_cashback"] for c in fresh_cards), Decimal(0))),
        "stale_excluded": stale_excluded,
        "stale_fixed_excluded": stale_fixed_excluded,
        "fixed_cost_total": int(sum(f["amount"] for f in upcoming if not f.get("observed_stale"))),
        "fixed_cost_overdue": int(sum(f["amount"] for f in overdue if not f.get("observed_stale"))),
    }
    for c in cards:
        if c["deadline"] is not None:
            c["days_to_deadline"] = (date.fromisoformat(c["deadline"]) - today).days
            if 0 <= c["days_to_deadline"] <= 3 and c["remaining_to_target"]:
                warnings.append(f"⚠ {c['name']} 실적 마감 D-{c['days_to_deadline']} — {c['remaining_to_target']:,}원 남음")
        if c["target"] is not None and c["remaining_to_target"]:
            warnings.append(f"{c['name']} 실적 {c['remaining_to_target']:,}원 남음 ({c['progress_pct']}%)")
        if c["cap"] is not None and c["spend"] * c["rate"] >= c["cap"]:
            warnings.append(f"{c['name']} 캐시백 한도 {int(c['cap']):,}원 도달")
        if c["remaining_cashback"] > 0:
            warnings.append(f"{c['name']} 받을 캐시백 {int(c['remaining_cashback']):,}원 남음")
    for f in overdue:
        warnings.append(f"⚠ {f['name']} {f['amount']:,}원 납부일({f['due'].isoformat()}) 지남")
    for f in upcoming:
        if f["soon"] and not f["autopay"]:
            warnings.append(f"⚠ {f['name']} {f['amount']:,}원 {f['due'].month}/{f['due'].day} 마감 · 자동납부 아님")
        elif f["soon"]:
            warnings.append(f"{f['name']} {f['amount']:,}원 {f['due'].month}/{f['due'].day} 자동납부 예정")
    return {"provided": True, "as_of": as_of, "today": today.isoformat(), "cards": cards,
            "fixed_costs": upcoming, "overdue_fixed_costs": overdue, "warnings": warnings, "totals": totals}


def _card_lines(summary: dict) -> list[str]:
    if not summary.get("provided"):
        return ["카드·고정비 스냅샷 없음 — 건너뜀"]
    lines = []
    for c in summary["cards"]:
        line = f"{c['name']} · {int(c['spend']):,}원"
        if c["target"] is not None:
            line += f" / {int(c['target']):,}원 ({c['progress_pct']}%) · 남은 실적 {c['remaining_to_target']:,}원"
        if c["rate"] > 0:
            line += f" · 예상 캐시백 {int(c['expected_cashback']):,}원"
            if c["cap"] is not None:
                line += f" (한도 {int(c['cap']):,})"
        if c.get("observed_stale"):
            when = str(c.get("effective_observed_at") or "")[5:16].replace("T", " ")
            tag = f"{when} · {c.get('stale_reason') or '관측 오래됨'}" if when else (c.get("stale_reason") or "관측 오래됨")
            line = f"⚠ [관측 오래됨 {tag}] " + line
        lines.append(line)
    for f in summary.get("overdue_fixed_costs", []):
        tail = " · 관측 오래됨(확인 필요)" if f.get("observed_stale") else ""
        lines.append(f"⚠ 미납 {f['name']} {f['amount']:,}원 · 납부일 {f['due'].month}/{f['due'].day} 경과{tail}")
    for f in summary["fixed_costs"][:5]:
        mark = "⚠ " if (f["soon"] and not f["autopay"]) else ""
        pay = "자동납부" if f["autopay"] else "수동 납부"
        tail = " · 관측 오래됨" if f.get("observed_stale") else ""
        lines.append(f"{mark}{f['name']} {f['amount']:,}원 · {f['due'].month}/{f['due'].day} · {pay}{tail}")
    if summary.get("totals"):
        t = summary["totals"]
        stale_n = int(t.get("stale_excluded") or 0)
        stale_f = int(t.get("stale_fixed_excluded") or 0)
        counts = f"카드 {stale_n}개 · 고정비 {stale_f}개"
        fresh_card = any(not c.get("observed_stale") for c in summary["cards"])
        fresh_fixed = any(not f.get("observed_stale") for f in list(summary["fixed_costs"]) + list(summary.get("overdue_fixed_costs") or []))
        if (stale_n or stale_f) and not fresh_card and not fresh_fixed:
            # 전부 관측 오래됨: 0원 합계로 보여 '실적 0'처럼 오해되지 않게 확인 불가로 표시
            lines.append(f"합계 — 확인 불가 (관측 오래된 항목 제외: {counts} · 최신 스냅샷으로 다시 확인 필요)")
        else:
            label = "부분 합계(신선한 항목만)" if (stale_n or stale_f) else "합계"
            line = (f"{label} · 사용 {t['spend']:,}원 · 예상 캐시백 {t['expected_cashback']:,}원 · "
                    f"{FIXED_COST_HORIZON_DAYS}일 내 고정비 {t['fixed_cost_total']:,}원")
            if t.get("fixed_cost_overdue"):
                line += f" · 미납 {t['fixed_cost_overdue']:,}원"
            if stale_n or stale_f:
                line += f" · 관측 오래된 항목 제외({counts}, 확인 불가)"
            lines.append(line)
    return lines


# ── ③ API 한도·비용·결제 경고 + 보류 알림 ────────────────────────────────────
def api_section(budget: dict | None, deferred: list | None, *, thresholds=(50, 80),
                cost_line: str | None = None, fallback_status: str | None = None,
                paid_allowed: bool = False, today: date | None = None) -> dict:
    """예산 스냅샷과 보류 알림 → 경고 줄과 상태. 예산 스냅샷은 필수 필드를 모두 검증한다.

    today: 지금 KST 날짜. 주어지면 예산 스냅샷의 day 가 오늘인지 확인한다(오래된 스냅샷을 오늘 예산으로 보이지 않는다).
    """
    warnings: list[str] = []
    lines: list[str] = []
    if budget is None:
        lines.append("예산 스냅샷 없음 — 건너뜀")
    elif not isinstance(budget, dict):
        raise DigestInputError("budget: 객체가 필요합니다")
    else:
        for key in ("day", "tokens", "limit_tokens", "usd", "limit_usd"):
            if key not in budget:
                raise DigestInputError(f"budget.{key}: 필요합니다")
        day = budget["day"]
        if not isinstance(day, str):
            raise DigestInputError("budget.day: YYYY-MM-DD 문자열이 필요합니다")
        try:
            date.fromisoformat(day)
        except ValueError:
            raise DigestInputError("budget.day: YYYY-MM-DD 형식이 아닙니다") from None
        paused = budget.get("paused", False)
        if not isinstance(paused, bool):
            raise DigestInputError("budget.paused: true/false 가 필요합니다")
        tokens = _num(budget.get("tokens"), "budget.tokens")
        limit_tokens = _num(budget.get("limit_tokens"), "budget.limit_tokens")
        usd = _decimal(budget.get("usd"), "budget.usd")
        limit_usd = _decimal(budget.get("limit_usd"), "budget.limit_usd")
        if limit_tokens <= 0:
            raise DigestInputError("budget.limit_tokens: 0 보다 커야 합니다")
        if float(limit_usd) <= 0:
            raise DigestInputError("budget.limit_usd: 0 보다 커야 합니다")
        pct_tokens = tokens / limit_tokens * 100
        pct_usd = float(usd) / float(limit_usd) * 100
        if today is not None and day != today.isoformat():
            warnings.append(f"⚠ 예산 스냅샷 날짜({day})가 오늘이 아닙니다 (오늘 {today.isoformat()}) — 오래된 스냅샷으로 보고 기준으로 쓰지 않습니다")
        lines.append(f"오늘 {day} KST · 토큰 {int(tokens):,} / {int(limit_tokens):,} ({pct_tokens:.0f}%)")
        lines.append(f"비용 USD {usd} / {limit_usd} ({pct_usd:.0f}%)")
        if paused:
            warnings.append("⚠ 호출 중지 상태 — KST 자정까지 새 무료 API 호출이 막혀 있습니다")
        for pct in sorted(thresholds):
            if pct_tokens >= pct:
                warnings.append(f"⚠ 무료 토큰 상한 {pct}% 돌파 ({pct_tokens:.0f}%)")
            if pct_usd >= pct:
                warnings.append(f"⚠ 비용 한도 {pct}% 돌파 ({pct_usd:.0f}%) — 결제·과금 확인")
        if not paid_allowed and usd > 0:
            warnings.append("ℹ USD 사용 기록 있음 — 이번 달 명세서에서 결제 여부를 확인하세요")
        if not warnings and not paid_allowed:
            lines.append("한도 여유 있음 · 결제 경고 없음")
    if paid_allowed:
        # 유료 호출 허용은 예산 스냅샷이 있든 없든 항상 경고한다.
        warnings.append("⚠ 유료 호출 허용(ALLOW_PAID_API=1) 상태 — 실제 과금이 생길 수 있습니다")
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
            lines.append(f"· [{label}] {text[:100]}")
        if len(deferred_list) > 3:
            lines.append(f"· 외 {len(deferred_list) - 3}건")
    if cost_line:
        lines.append(str(cost_line))
    if fallback_status:
        lines.append(f"알림 경로 · {fallback_status}")
    return {"warnings": warnings, "lines": lines, "deferred_count": len(deferred_list)}


# ── ④ 환율·반도체·정책 시그널 (v22) ─────────────────────────────────────────
def signal_lines(signals_data, now: datetime, *, limit: int = 5, env=None, signals_error=None) -> dict:
    """시그널 스냅샷 → 짧은 줄 목록. **신선·검증 항목만** 보여 주고 오래됨/미수집/검증 오류를 숨기지 않는다.

    `env` 는 수집 때와 같은 설정(커스텀 FX 규칙 등)으로 재검증하기 위해 반드시 같이 넘긴다.
    `signals_error` 는 스냅샷을 못 믿는 사유(검증 실패) — 오류 안내 절을 따로 보여 준다.
    """
    now = now.astimezone(KST)
    if signals_error:
        return {"lines": ["시그널 스냅샷이 검증을 통과하지 못했어요 — 쓰지 않았어요.",
                         f"({str(signals_error)[:120]})",
                         "형식·신선도 검증만 통과한 항목 — 출처 내용의 사실 검증은 아님"],
                "warnings": ["시그널 스냅샷 검증 실패"], "fresh": 0, "stale": 0, "quarantined": 0}
    if signals_data is None:
        return {"lines": ["시그널 스냅샷 없음 — 아직 수집하지 않았어요(미수집)"], "warnings": [],
                "fresh": 0, "stale": 0, "quarantined": 0}
    try:
        usable = signal_mod.usable_signals(signals_data, now=now, env=env)
        summary = signal_mod.validate_signals(signals_data, now=now, env=env)
    except signal_mod.SignalError as exc:
        return {"lines": [f"시그널 스냅샷이 검증을 통과하지 못했어요 ({str(exc)[:80]}) — 쓰지 않았어요"],
                "warnings": ["시그널 스냅샷 검증 실패"], "fresh": 0, "stale": 0, "quarantined": 0}
    lines: list[str] = []
    warnings: list[str] = []
    if not usable:
        lines.append("지금 쓸 수 있는(신선하고 검증된) 시그널이 없어요.")
    for rec in usable[:limit]:
        lines.append(signal_mod.safe_signal_line(rec, env=env))
    if len(usable) > limit:
        lines.append(f"· 외 {len(usable) - limit}건")
    # v23 — 출처 간 값 차이 경고를 숨기지 않는다(기본 기준 0.5% 초과 시).
    for rec in usable[:limit]:
        spread_line = signal_mod.spread_warning(rec, env=env)
        if spread_line:
            lines.append(spread_line)
            warnings.append(f"시그널 출처 간 차이 — {rec.get('label')}")
    # v23 — 부분 갱신(일부 출처 실패 → 직전 신선 데이터 유지) 사실을 브리핑에도 표시한다
    partial = signals_data.get("partial") if isinstance(signals_data, dict) else None
    if isinstance(partial, dict):
        lines.append("⚠ " + signal_mod.partial_warning(partial))
        warnings.append(f"시그널 부분 갱신 — 출처 {len(partial.get('sources') or [])}곳")
    if summary["stale"]:
        lines.append(f"오래된 시그널 {summary['stale']}건 제외 — 다시 수집이 필요해요")
        warnings.append(f"시그널 오래됨 {summary['stale']}건 제외")
    if summary["future"]:
        lines.append(f"미래 시각 시그널 {summary['future']}건 제외")
    if summary["quarantined"]:
        lines.append(f"검증에서 격리한 항목 {summary['quarantined']}건")
    lines.append("형식·신선도 검증만 통과한 항목 — 출처 내용의 사실 검증은 아님")
    return {"lines": lines, "warnings": warnings, "fresh": len(usable), "stale": summary["stale"],
            "quarantined": summary["quarantined"]}


# ── 조립 ──────────────────────────────────────────────────────────────────
def build_digest(now: datetime, *, calendar_rows=None, cards_snapshot=None, budget=None,
                 deferred=None, cost_line=None, fallback_status=None, thresholds=(50, 80),
                 paid_allowed: bool = False, lead_minutes: int = SHIFT_LEAD_MINUTES,
                 sample_sources: list[str] | None = None, agenda: list[str] | None = None,
                 mail: list[str] | None = None, window_hours: int = SHIFT_HORIZON_HOURS,
                 signals=None, signals_error: str | None = None, env=None) -> dict:
    """세 갈래 입력을 한 통의 출근 전 브리핑으로 조립한다. 네트워크를 쓰지 않는다."""
    now = now.astimezone(KST)
    plan = shift_plan(calendar_rows, now, lead_minutes=lead_minutes, horizon_hours=window_hours)
    cards = card_summary(cards_snapshot, now)
    api = api_section(budget, deferred, thresholds=thresholds, cost_line=cost_line,
                      fallback_status=fallback_status, paid_allowed=paid_allowed, today=now.date())
    sections = [
        {"id": "shift", "title": "근무 (3교대)", "lines": _shift_lines(plan, horizon_hours=window_hours)},
        {"id": "cards", "title": "카드·고정비", "lines": _card_lines(cards)},
        {"id": "api", "title": "API 한도·비용·결제", "lines": api["warnings"] + api["lines"]},
    ]
    sig_block = None
    if signals is not None or signals_error:
        sig_block = signal_lines(signals, now, env=env, signals_error=signals_error)
        sections.append({"id": "signals", "title": "환율·반도체·정책 시그널",
                         "lines": sig_block["lines"]})
    if mail:
        sections.append({"id": "mail", "title": "중요 메일", "lines": [s[:100] for s in mail[:5]]})
    if agenda:
        sections.append({"id": "agenda", "title": "다음 일정", "lines": [s[:100] for s in agenda[:5]]})
    warnings = list(cards.get("warnings") or []) + list(api["warnings"])
    if sig_block:
        warnings += list(sig_block["warnings"])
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
        "cards": {"totals": cards.get("totals"), "warnings": cards.get("warnings"),
                  "overdue_count": len(cards.get("overdue_fixed_costs") or [])},
        "api": {"warnings": api["warnings"], "deferred_count": api["deferred_count"]},
    }
    if sig_block is not None:
        digest["signals"] = {"fresh": sig_block["fresh"], "stale": sig_block["stale"],
                             "quarantined": sig_block["quarantined"]}
    return digest


def render_markdown(digest: dict) -> str:
    lines = [f"# {_safe(digest['title'])}", ""]
    if digest.get("sample_sources"):
        lines.append(f"> 샘플 데이터 사용: {_safe(', '.join(digest['sample_sources']))} (실제 개인정보 아님)")
        lines.append("")
    if digest.get("warnings"):
        lines.append("**한눈에 경고**")
        lines += [f"- {_safe(w)}" for w in digest["warnings"]]
        lines.append("")
    for sec in digest["sections"]:
        lines.append(f"## {_safe(sec['title'])}")
        lines += [f"- {_safe(line)}" for line in sec["lines"]] or ["- 없음"]
        lines.append("")
    lines.append(f"_생성 {digest['generated_at']} · 외부 호출 0_")
    return "\n".join(lines) + "\n"


def render_slack_blocks(digest: dict) -> dict:
    """Slack Block Kit 호환 dict — text 는 알림 미리보기용 평문, blocks 는 header+section 목록.

    모든 줄을 `_safe()` 로 이스케이프해 <!channel> 같은 멘션·HTML 태그·이미지 문법이 살아나지 않게 한다.
    """
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": _safe(digest["title"])[:150]}}]
    if digest.get("warnings"):
        warn = "\n".join(f"• {_safe(w)}" for w in digest["warnings"])[:SLACK_SECTION_LIMIT]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*한눈에 경고*\n{warn}"}})
    for sec in digest["sections"]:
        body = f"*{_safe(sec['title'])}*\n" + ("\n".join(_safe(line) for line in sec["lines"]) or "없음")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": body[:SLACK_SECTION_LIMIT]}})
    plain = digest["title"] + "\n" + "\n".join(
        f"[{sec['title']}] " + " / ".join(sec["lines"][:2]) for sec in digest["sections"]
    )
    return {"text": _safe(plain)[:SLACK_SECTION_LIMIT], "blocks": blocks}


def write_outputs(digest: dict, out_dir: Path | str) -> dict:
    """Markdown·JSON·Slack Block 파일로 저장. 아카이브와 같은 보호를 쓴다 —
    Git 저장소 안이면 .gitignore 된 경로만(아니면 오류), 파일 0600·폴더 0700, 원자적 쓰기."""
    out = archive.ensure_safe_out(out_dir)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        out.chmod(0o700)
    except OSError:
        pass
    paths = {"markdown": out / "digest.md", "json": out / "digest.json", "slack_blocks": out / "digest.slack.json"}
    archive._atomic_text(paths["markdown"], render_markdown(digest))
    archive._atomic_text(paths["json"], json.dumps(digest, ensure_ascii=False, indent=2, default=str))
    archive._atomic_text(paths["slack_blocks"], json.dumps(render_slack_blocks(digest), ensure_ascii=False, indent=2))
    return {key: str(path) for key, path in paths.items()}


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
        budget=dict(SAMPLE_BUDGET, day=now.astimezone(KST).strftime("%Y-%m-%d")), deferred=SAMPLE_DEFERRED,
        fallback_status="폴백 없음", sample_sources=["calendar", "cards", "budget", "deferred"],
    )
