"""v14 — 결정론적 능동 트리거 엔진 (규칙 기반 · 외부 호출 0 · 읽기 전용 입력).

정렬님 취향: 정기 리포트보다 '지금 말 걸어야 할 때' 먼저 말을 거는 것.
이 모듈은 로컬 스냅샷(카드·고정비 · 예산 · 3교대 캘린더)과 로컬 신호 JSON 만 보고
지금 말 걸 만한 일을 규칙으로 고른다. 네트워크 · 유료 호출 0.

트리거 종류
  card_deadline    카드 실적 마감 D-7 / D-3 / D-1 — 아직 실적이 모자랄 때(remaining_to_target > 0)
  fixed_cost_due   고정비 마감 D-3 / D-1 · 납부일 경과(미납)
  budget_warning   토큰/USD 50% · 80% 돌파 또는 호출 중지(paused) — v5 예산 경고와 겹치면 억제
  threshold        로컬 signals JSON 의 환율 · 지수 등 임계치(above/below) 초과
  fatigue          연속 3교대 · 교대 간 휴식 < 11시간 · 주 48시간 이상(조회 범위로 검증된 경우만)
  pre_shift        출근 준비 창(lead 분 전) 안에 들어왔을 때 — 그 근무의 브리핑이 이미 있으면 억제

원칙
  - **알림 상태를 last_sent 하나로 판단하지 않는다**: 기존 장치(state.jobs · state.done · 폴백 큐 entries)의
    pending / deferred / queued / ambiguous / delivered / expired / dead 를 `notification_view()` 로 모아 보고,
    아직 살아 있는 상태(대기 · 보류 · 큐 · 불명)면 다시 큐에 넣지 않는다. 나간 뒤에는 키별 쿨다운을 둔다.
  - **실운영 알림에 Mock · 오래된 · 손상된 데이터를 쓰지 않는다** — 이 엔진은 호출자가 넘긴 값만 쓰고, 호출자
    (Daemon)가 live · 최신 스냅샷만 넘긴다. 예산 스냅샷 날짜가 오늘이 아니면 예산 트리거를 내지 않고,
    as_of 가 오래된 신호(기본 24시간 초과)도 건넌다.
  - 우선순위 점수 0~100. 모두 P1(조용한 시간 창에서는 v5 규칙대로 deferred).
  - 초안은 짧은 한국어 1~2줄. 데이터에서 온 이름 · 문구는 HTML 이스케이프한다.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timedelta

from . import daily_digest, pii_guard, shifts, snapshots, signals as signal_mod
from .watchers.calendar import KST

DEFAULT_COOLDOWN_HOURS = 24
D1_COOLDOWN_HOURS = 12
#: v17 — 주간 과로(주 48시간 이상)는 같은 ISO 주에 한 번만 말을 건다.
#: id 가 ISO 주 단위(`fatigue:weekly_high:2026-W53`)이고 쿨다운을 168시간(7일)으로 두므로
#: 월요일에 보냈으면 같은 주 일요일에도 쿨다운 안이라 다시 나가지 않는다(6일이면 144h 뒤 재발송 됨).
WEEKLY_FATIGUE_COOLDOWN_HOURS = 168
SIGNAL_MAX_AGE_HOURS = 24
#: 외부 피드 시그널을 P0(조용한 시간·수면 시간 통과)로 올리려면 이 설정을 명시적으로 켜야 한다(기본 P1)
SIGNAL_P0_ENV = "PROACTIVE_SIGNAL_P0"


def _truthy(value) -> bool:
    return str(value if value is not None else "").strip().lower() in {"1", "true", "yes", "on"}


def trigger_digest(trigger: dict) -> str:
    """트리거 내용 지문 — 발송 직전에 ID 뿐 아니라 본문·우선순위·만료까지 같은지 대조한다."""
    core = {key: trigger.get(key) for key in ("id", "type", "priority", "title", "message", "score",
                                               "expires", "cooldown_hours")}
    core["dedupe_keys"] = list(trigger.get("dedupe_keys") or [])
    raw = json.dumps(core, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf8")).hexdigest()[:16]
#: v22 — 시그널 피드 트리거 쿨다운(시간): FX 단계 돌파 12시간, 뉴스 경보 168시간(같은 기사는 한 번만)
FX_SIGNAL_COOLDOWN_HOURS = 12
NEWS_ALERT_COOLDOWN_HOURS = 168
FUTURE_SKEW_MINUTES = 5
RECORD_KEEP_DAYS = 30
CARD_STALE_HOURS = 48

_safe = daily_digest._safe


class ProactiveInputError(ValueError):
    """능동 트리거 입력(예산 · 신호)이 규칙과 맞지 않을 때."""


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _end_of_day(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=KST) + timedelta(days=1)


def _num(value, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ProactiveInputError(f"{field}: 숫자가 필요합니다")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ProactiveInputError(f"{field}: 숫자가 아닙니다") from None
    if math.isnan(number) or math.isinf(number):
        raise ProactiveInputError(f"{field}: 유한한 숫자가 아닙니다")
    return number


def _fmt_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _trigger(tid, kind, score, title, message, *, cooldown=DEFAULT_COOLDOWN_HOURS, expires=None,
             dedupe_keys=(), source="", priority="P1") -> dict:
    return {
        "id": tid, "type": kind, "score": max(0, min(100, int(score))), "priority": priority if priority in {"P0", "P1"} else "P1",
        "title": title, "message": _safe(message), "cooldown_hours": cooldown,
        "expires": expires.astimezone(KST).isoformat() if isinstance(expires, datetime) else None,
        "dedupe_keys": list(dedupe_keys), "source": source,
    }


# ── 신호(임계치) ─────────────────────────────────────────────────────────────
def normalize_signals(raw) -> list[dict]:
    """로컬 signals JSON → 표준 목록.

    허용 모양: `[...]` · `{"signals": [...]}` · `{"signals": {id: {...}}}` · `{id: {...}}`
    항목: `id` · `label` · `value`(숫자) · `threshold`(숫자) · `direction`(`above`|`below`, 기본 above) ·
          `unit`(선택) · `note`(선택) · `as_of`(ISO, 선택 — 24시간 넘으면 오래된 신호로 건넌다)
    """
    if raw is None:
        return []
    if isinstance(raw, dict) and "signals" in raw:
        raw = raw["signals"]
    if isinstance(raw, dict):
        items = []
        for key, val in raw.items():
            if not isinstance(val, dict):
                raise ProactiveInputError(f"signals.{key}: 객체가 필요합니다")
            item = dict(val)
            item.setdefault("id", key)
            items.append(item)
    elif isinstance(raw, list):
        items = raw
    else:
        raise ProactiveInputError("signals: 목록 또는 객체가 필요합니다")
    out = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ProactiveInputError(f"signals[{idx}]: 객체가 필요합니다")
        sid = str(item.get("id") or "").strip()
        if not sid:
            raise ProactiveInputError(f"signals[{idx}].id: 필요합니다")
        direction = str(item.get("direction") or "above").strip().lower()
        if direction not in {"above", "below"}:
            raise ProactiveInputError(f"signals[{idx}].direction: above 또는 below 만 허용합니다")
        out.append({
            "id": sid, "label": str(item.get("label") or sid).strip(),
            "value": _num(item.get("value"), f"signals[{idx}].value"),
            "threshold": _num(item.get("threshold"), f"signals[{idx}].threshold"),
            "direction": direction, "unit": str(item.get("unit") or ""),
            "note": " ".join(str(item.get("note") or "").split())[:120],
            "as_of": item.get("as_of"),
        })
    return out


# ── 트리거별 규칙 ────────────────────────────────────────────────────────────
def card_deadline_triggers(cards_summary: dict, now: datetime) -> list[dict]:
    """카드 실적 마감 D-7 / D-3 / D-1 — 아직 실적이 모자랄 때만."""
    out = []
    if not cards_summary or not cards_summary.get("provided"):
        return out
    today = now.date()
    for c in cards_summary.get("cards") or []:
        if c.get("deadline") is None or not c.get("remaining_to_target"):
            continue
        deadline = date.fromisoformat(c["deadline"])
        days = (deadline - today).days
        if days < 0 or days > 7:
            continue
        level = 1 if days <= 1 else 3 if days <= 3 else 7
        when = "오늘 마감" if days == 0 else f"마감 D-{days}"
        message = (f"{c['name']} 실적 {when} — {c['remaining_to_target']:,}원 남았어요. "
                   f"지금 {c['progress_pct']}%, 예상 캐시백 {int(c['expected_cashback']):,}원.")
        score = 50 + {7: 8, 3: 20, 1: 34}[level]
        out.append(_trigger(
            f"card:{c['name']}:{c['deadline']}:{level}", "card_deadline", score,
            f"카드 실적 {when} ({c['name']})", message,
            cooldown=D1_COOLDOWN_HOURS if level == 1 else DEFAULT_COOLDOWN_HOURS,
            expires=_end_of_day(deadline), source="cards",
        ))
    return out


def fixed_cost_triggers(cards_summary: dict, now: datetime) -> list[dict]:
    """고정비 마감 D-3 / D-1 · 미납."""
    out = []
    if not cards_summary or not cards_summary.get("provided"):
        return out
    today = now.date()
    for f in cards_summary.get("overdue_fixed_costs") or []:
        due = f["due"]
        days = (today - due).days
        out.append(_trigger(
            f"fixed:{f['name']}:{due.isoformat()}:overdue", "fixed_cost_due", 82,
            f"고정비 미납 ({f['name']})",
            f"⚠ {f['name']} {f['amount']:,}원 납부일({due.month}/{due.day})이 {days}일 지났어요 — 직접 확인해 주세요.",
            expires=_end_of_day(today) + timedelta(days=1), source="cards",
        ))
    for f in cards_summary.get("fixed_costs") or []:
        due, days = f["due"], f["days_left"]
        if not 0 <= days <= 3:
            continue
        level = 1 if days <= 1 else 3
        when = "오늘" if days == 0 else f"D-{days}"
        autopay = bool(f.get("autopay"))
        if autopay:
            message = f"{f['name']} {f['amount']:,}원 {due.month}/{due.day} 자동납부 예정이에요."
            score = 58 + (8 if level == 1 else 0)
        else:
            message = f"⚠ {f['name']} {f['amount']:,}원 {due.month}/{due.day} 마감({when}) — 자동납부가 아니에요."
            score = 64 + (12 if level == 1 else 0)
        out.append(_trigger(
            f"fixed:{f['name']}:{due.isoformat()}:{level}", "fixed_cost_due", score,
            f"고정비 {when} ({f['name']})", message,
            cooldown=D1_COOLDOWN_HOURS if level == 1 else DEFAULT_COOLDOWN_HOURS,
            expires=_end_of_day(due), source="cards",
        ))
    return out


def budget_triggers(budget: dict | None, now: datetime, *, thresholds=(50, 80), paid_allowed: bool = False) -> list[dict]:
    """예산 경고(paused · 50% · 80%). 오늘 날짜의 예산 스냅샷이 아니면 아무것도 내지 않는다."""
    out = []
    if budget is None:
        return out
    if not isinstance(budget, dict):
        raise ProactiveInputError("budget: 객체가 필요합니다")
    daily_digest.api_section(budget, None, thresholds=thresholds, paid_allowed=paid_allowed, today=now.date())
    day = budget["day"]
    if day != now.date().isoformat():
        return out                                         # 오래된 예산 스냅샷 — 능동 알림에 쓰지 않는다
    pct_tokens = float(budget["tokens"]) / float(budget["limit_tokens"]) * 100
    pct_usd = float(budget["usd"]) / float(budget["limit_usd"]) * 100
    ratio = max(pct_tokens, pct_usd)
    expires = _end_of_day(now.date())
    if budget.get("paused"):
        out.append(_trigger(
            f"budget:{day}:paused", "budget_warning", 90, "API 예산 호출 중지",
            "오늘 API 예산 한도에 닿아서 자정까지 호출을 멈춰 뒀어요. 내일 자동으로 풀려요.",
            expires=expires, dedupe_keys=[f"daily-cap:{day}"], source="budget",
        ))
        return out
    crossed = [p for p in sorted(thresholds) if ratio >= p]
    if not crossed:
        return out
    pct = crossed[-1]
    out.append(_trigger(
        f"budget:{day}:{pct}", "budget_warning", 78 if pct >= 80 else 60,
        f"오늘 API 예산 {pct}% 돌파",
        f"오늘 무료 API 예산 {pct}% 썼어요 — 토큰 {int(budget['tokens']):,}/{int(budget['limit_tokens']):,}.",
        expires=expires, dedupe_keys=[f"budget:{day}:{pct}"], source="budget",
    ))
    return out


def threshold_triggers(signals: list[dict] | None, now: datetime) -> list[dict]:
    """로컬 신호 임계치 초과(above) / 미달(below).

    최신성을 확인할 수 없는 신호는 건넌다: `as_of` 가 없거나 · 24시간보다 오래됐거나 · 미래 시각(5분 넘게).
    """
    out = []
    for sig in normalize_signals(signals):
        as_of = _parse_iso(sig.get("as_of"))
        if as_of is None:
            continue                                   # as_of 없음 — 최신성 확인 불가
        if as_of > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
            continue                                   # 미래 시각
        if now - as_of > timedelta(hours=SIGNAL_MAX_AGE_HOURS):
            continue                                   # 오래된 신호
        value, threshold, unit = sig["value"], sig["threshold"], sig["unit"]
        hit = value >= threshold if sig["direction"] == "above" else value <= threshold
        if not hit:
            continue
        base = max(abs(threshold), 1e-9)
        excess_pct = min(20, int(abs(value - threshold) / base * 100))
        score = 55 + excess_pct
        verb = "넘었어요" if sig["direction"] == "above" else "아래로 내려왔어요"
        message = f"{sig['label']} {_fmt_num(value)}{unit} — 기준 {_fmt_num(threshold)}{unit}을 {verb}."
        if sig["note"]:
            message += f" {sig['note']}"
        out.append(_trigger(
            f"signal:{sig['id']}", "threshold", score, f"기준선 {verb} ({sig['label']})", message,
            expires=as_of + timedelta(hours=24), source="signals",      # 지금+24h 가 아니라 관측 시각 기준 고정
        ))
    return out


def signal_feed_triggers(signal_feed, now: datetime, *, env=None) -> list[dict]:
    """v22 — 검증된 시그널 스냅샷의 트리거: FX 단계 돌파(level≥1) · 고심각도(alert) 뉴스·정책 경보.

    - **fail-closed**: 스냅샷 검증 실패·미수집이면 아무 트리거도 내지 않는다(숫자를 지어내지 않음).
    - 신선·검증(`signals.usable_signals`) 항목만 본다.
    - 심각도 alert → P0(조용한 시간에도 통과), watch 이하(FX 1단계 등) → P1(조용한 시간 보류).
    - 멱등: FX 는 `signal:fx:<pair>:l<level>` + 날짜 얹제 키, 뉴스 경보는 `news_alert:<dedupe_key>`(같은 기사는 한 번만,
      쿨다운 168시간).
    """
    if not isinstance(signal_feed, dict):
        return []
    now = _kst(now)
    try:
        usable = signal_mod.usable_signals(signal_feed, now=now, env=env)
    except signal_mod.SignalError:
        return []
    # P0(수면 시간 통과)는 별도 승인 설정이 있을 때만 — 외부 피드가 스스로 alert 라 적었다고 조용한 시간을 뚫지 않는다(기본 P1)
    p0_allowed = _truthy((env or {}).get(SIGNAL_P0_ENV))
    denylist = pii_guard.load_denylist(env)
    out: list[dict] = []
    day = now.date().isoformat()
    for rec in usable:
        severity = rec.get("severity")
        priority = "P0" if (p0_allowed and severity == "alert") else "P1"
        if rec.get("category") in {"fx", "asset"} and isinstance(rec.get("level"), int) and rec["level"] >= 1:
            if severity == "info":
                continue
            label = rec.get("label") or rec["id"]
            value = rec["value"]
            number = str(int(value)) if float(value).is_integer() else f"{value:g}"
            threshold = rec.get("threshold")
            if threshold is not None:
                title = f"{label} 기준 {threshold:g} 돌파"
                message = f"{label} {number}{rec.get('unit') or ''} — 기준 {threshold:g} 돌파 (레벨 {rec['level']}). "
            else:
                title = f"{label} {severity} 시그널"
                message = f"{label} {number}{rec.get('unit') or ''} — {severity} 시그널. "
            if rec.get("delta") is not None:
                sign = "+" if rec["delta"] >= 0 else ""
                message += f"변동 {sign}{rec['delta']:g} ({sign}{rec['delta_pct']:g}%). "
            message += (f"출처 {rec.get('source')} · {str(rec.get('observed_at'))[:16].replace('T', ' ')} "
                        "· 자동 형식·신선도 검증만 통과(사실 미검증)")
            if pii_guard.scan_text(title + "\n" + message, denylist=denylist, source="signal-trigger"):
                continue                                        # 개인정보 의심 값이 섞이면 트리거하지 않는다
            tid = f"signal:{rec['id']}:l{rec['level']}"
            # 만료는 '지금+24h'가 아니라 원본 관측 시각 기준으로 고정 — 같은 데이터면 매 틱 지문이 같다
            observed = _parse_iso(rec.get("observed_at")) or now
            out.append(_trigger(
                tid, "signal_fx", 66 + min(rec["level"] * 6, 18), title,
                message, cooldown=FX_SIGNAL_COOLDOWN_HOURS, expires=observed + timedelta(hours=24),
                dedupe_keys=[f"signal:{rec['id']}:l{rec['level']}:{day}"], source="signals", priority=priority,
            ))
        elif rec.get("category") == "news" and severity == "alert":
            dedupe = rec.get("dedupe_key") or rec.get("id")
            message = (f"{rec.get('title')} · 출처 {rec.get('source')} · "
                       f"{str(rec.get('published_at'))[:16].replace('T', ' ')} · 자동 형식·신선도 검증만 통과(사실 미검증)")
            if pii_guard.scan_text(message, denylist=denylist, source="signal-trigger"):
                continue
            published = _parse_iso(rec.get("published_at")) or now
            out.append(_trigger(
                f"news_alert:{dedupe}", "signal_news", 85, "반도체·정책 경보",
                message,
                cooldown=NEWS_ALERT_COOLDOWN_HOURS, expires=published + timedelta(hours=72),
                dedupe_keys=[f"news_alert:{dedupe}"], source="signals", priority=priority,
            ))
    return out


def fatigue_triggers(shift_plan: dict | None, now: datetime) -> list[dict]:
    """연속 교대 · 짧은 휴식 · 주간 과로(주간 근무시간은 coverage 로 검증된 경우만 나온다)."""
    out = []
    if not shift_plan or not shift_plan.get("provided"):
        return out
    fatigue = shift_plan.get("fatigue") or {}
    today = now.date()
    for hint in fatigue.get("hints") or []:
        kind = hint.get("kind")
        if kind == "short_rest":
            message = (f"교대 사이 휴식이 {fatigue['min_rest_hours']:.1f}시간이에요 — "
                       "권장 수면 시간대에 푹 쉬어 두세요.")
            score = 56
        elif kind == "consecutive":
            message = f"연속 {fatigue['consecutive']}교대 근무가 이어지고 있어요 — 틈틈이 쉬고 무리하지 마세요."
            score = 52
        elif kind == "weekly_high":
            if not fatigue.get("weekly_ready") or fatigue.get("weekly_hours") is None:
                continue                                   # 주간 근무시간이 검증되지 않았으면 문장을 만들지 않는다
            message = (f"최근 7일 근무가 {fatigue['weekly_hours']:.1f}시간이에요 — "
                       "피로가 쌓였을 수 있으니 쉬는 날 회복에 집중하세요.")
            iso = today.isocalendar()
            out.append(_trigger(
                f"fatigue:weekly_high:{iso[0]}-W{iso[1]:02d}", "fatigue", 58, "근무 피로 (weekly_high)", message,
                cooldown=WEEKLY_FATIGUE_COOLDOWN_HOURS, expires=_end_of_day(today), source="shifts",
            ))
            continue
        else:
            continue
        out.append(_trigger(
            f"fatigue:{kind}:{today.isoformat()}", "fatigue", score, f"근무 피로 ({kind})", message,
            expires=_end_of_day(today), source="shifts",
        ))
    return out


def pre_shift_triggers(shift_plan: dict | None, now: datetime) -> list[dict]:
    """출근 준비 창 안이면 한 번. 같은 근무의 브리핑 키가 이미 있으면 억제된다."""
    out = []
    if not shift_plan or not shift_plan.get("provided"):
        return out
    prep = shift_plan.get("prep") or {}
    if not prep.get("active") or not prep.get("shift"):
        return out
    s = prep["shift"]
    mins = int((s["start"] - now).total_seconds() // 60)
    when = f"{mins}분 뒤" if mins > 0 else "곧"
    message = f"{s['kind']} 출근 {when}예요 — 출근 준비 시간이에요. 오늘 {s['start']:%H:%M} 출근, {s['end']:%H:%M} 퇴근."
    briefing_key = f"briefing:{s['start'].date().isoformat()}:{s['kind']}"
    out.append(_trigger(
        f"pre_shift:{s['start'].date().isoformat()}:{s['kind']}", "pre_shift", 66,
        f"{s['kind']} 출근 준비", message, cooldown=D1_COOLDOWN_HOURS, expires=s["start"],
        dedupe_keys=[briefing_key], source="shifts",
    ))
    return out


def evaluate(now: datetime, *, calendar_rows=None, cards_snapshot=None, budget=None, signals=None,
             thresholds=(50, 80), lead_minutes: int = 60, coverage=None, paid_allowed: bool = False,
             signal_feed=None, env=None) -> list[dict]:
    """모든 규칙을 돌려 지금 말 걸 만한 트리거를 점수 내림차순으로 돌려준다(상태 없음 — 순수 함수).

    카드 스냅샷은 보내기 전에 **v12 화이트리스트 검증**을 거치고, `as_of` 가 미래 시각이면 거부한다.
    """
    now = _kst(now)
    if cards_snapshot is not None:
        if not isinstance(cards_snapshot, dict):
            raise ProactiveInputError("cards_snapshot: 객체가 필요합니다")
        snapshots.validate_cards(cards_snapshot, now=now)       # 화이트리스트 밖 필드 거부 — 실패 시 SnapshotError
        as_of_raw = _parse_iso(cards_snapshot.get("as_of"))
        if as_of_raw is not None and as_of_raw > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
            raise ProactiveInputError("cards.as_of: 미래 시각입니다")
    # v25 — 직접 호출에서도 최신성 검증 통과 항목만 트리거로 쓴다(관측 오래된 카드·고정비 제외)
    if cards_snapshot is not None:
        cards_snapshot = daily_digest.fresh_cards_snapshot(cards_snapshot, now)
    cards_summary = daily_digest.card_summary(cards_snapshot, now) if cards_snapshot is not None else None
    shift_plan = shifts.plan(calendar_rows, now, lead_minutes=lead_minutes, coverage=coverage) \
        if calendar_rows is not None else None
    triggers: list[dict] = []
    triggers += card_deadline_triggers(cards_summary, now)
    triggers += fixed_cost_triggers(cards_summary, now)
    triggers += budget_triggers(budget, now, thresholds=thresholds, paid_allowed=paid_allowed)
    triggers += threshold_triggers(signals, now)
    triggers += signal_feed_triggers(signal_feed, now, env=env)      # v22 — 검증된 환율·정책 시그널
    triggers += fatigue_triggers(shift_plan, now)
    triggers += pre_shift_triggers(shift_plan, now)
    triggers.sort(key=lambda t: (-t["score"], t["id"]))
    return triggers


# ── 알림 상태 통합(기존 장치와 연결) ───────────────────────────────────────────
def job_prefix(trigger_or_id) -> str:
    """논리적 트리거 키 — 같은 트리거의 모든 회차를 한데 묶는 접두사(`proactive:<id>#`)."""
    tid = trigger_or_id["id"] if isinstance(trigger_or_id, dict) else str(trigger_or_id)
    return f"proactive:{tid}#"


def job_key(trigger_or_id, now: datetime) -> str:
    """회차별 작업·메시지 키 — 논리적 트리거 키 + 이번 회차 시각(분 단위).

    같은 트리거가 쿨다운 뒤 다시 나갈 때 메시지 ID(client_msg_id·metadata)가 바뀌도록 분리한다.
    """
    return job_prefix(trigger_or_id) + _kst(now).strftime("%Y%m%dT%H%M")


def notification_view(prefix: str, state: dict, entries=()) -> dict:
    """같은 논리 키의 현재 알림 상태를 하나로 모은다 — state.jobs · state.done · 폴백 큐 entries.

    prefix 는 `job_prefix()` 접두사(또는 예전 키 그대로). 상태: pending · deferred · queued ·
    ambiguous · delivered · expired · dead · none
    """
    base = prefix[:-1] if prefix.endswith("#") else prefix

    def match(key) -> bool:
        return isinstance(key, str) and (key == base or key.startswith(base + "#"))

    jobs = state.get("jobs") or {}
    for key in jobs:
        if match(key):
            job = jobs[key]
            return {"status": "deferred" if job.get("deferred") else "pending", "job_key": key}
    for entry in reversed(list(entries or [])):
        if match(entry.get("key")):
            status = entry.get("status")
            if status in {"queued", "ambiguous", "dead", "expired", "delivered"}:
                return {"status": status, "entry_id": entry.get("id"), "ts": entry.get("ts"),
                        "delivered_at": entry.get("delivered_at"), "job_key": entry.get("key")}
    for key in reversed(state.get("done") or []):
        if match(key):
            return {"status": "delivered", "job_key": key}
    return {"status": "none"}


ACTIVE_STATUSES = {"pending", "deferred", "queued", "ambiguous"}
SETTLED_STATUSES = {"delivered", "expired", "dead"}
#: 캘린더에 의존하는 트리거 접두사 — 캘린더를 못 읽은 틱엔 검증할 수 없어 보내지 않고 보류(hold)한다.
SHIFT_TRIGGER_PREFIXES = ("fatigue:", "pre_shift:")


def should_fire(trigger: dict, *, state: dict, entries=(), now: datetime, existing_keys=()) -> tuple[bool, str]:
    """이 트리거를 지금 큐에 넣어도 되는지 — (가능 여부, 이유).

    쿨다운은 **실제 전달 시점**(record.last_delivered · 폴백 엔트리 delivered_at) 기준이고,
    그 시각을 알 수 없을 때만 큐에 넣은 시각(last_attempt)을 쓴다.
    """
    now = _kst(now)
    for dedupe in trigger.get("dedupe_keys") or []:
        if dedupe in existing_keys:
            return False, "dedupe"
    view = notification_view(job_prefix(trigger), state, entries)
    status = view["status"]
    if status in ACTIVE_STATUSES:
        return False, status
    record = ((state.get("proactive") or {}).get("records") or {}).get(trigger["id"]) or {}
    last = (_parse_iso(record.get("last_delivered")) or _parse_iso(view.get("delivered_at"))
            or _parse_iso(record.get("last_attempt")))
    if status in SETTLED_STATUSES:
        cooldown = timedelta(hours=float(trigger.get("cooldown_hours") or DEFAULT_COOLDOWN_HOURS))
        if last is not None and now - last < cooldown:
            return False, "cooldown"
    return True, "ok"


def queue_triggers(triggers: list[dict], *, state: dict, entries=(), now: datetime,
                   existing_keys=()) -> list[dict]:
    """트리거 중 지금 말 걸 것만 state['jobs'] 에 넣는다(상태를 직접 바꾼다).

    - 작업 키는 `proactive:<id>#<회차>` — 논리 키(접두사)로 기존 상태를 확인하고, 메시지 ID 는 회차마다 새로 갖는다.
    - 활성 상태(pending·deferred·queued·ambiguous)면 다시 넣지 않는다.
    - delivered·expired·dead 뒤에는 키별 쿨다운(기본 24시간, D-1 은 12시간)이 지나야 다시 넣는다.
    - dedupe_keys(예: v5 `budget:날짜:80` · `briefing:날짜:교대`)가 이미 알림 이력에 있으면 억제한다.
    """
    now = _kst(now)
    state.setdefault("jobs", {})
    proactive = state.setdefault("proactive", {})
    if not isinstance(proactive, dict):
        proactive = state["proactive"] = {}
    records = proactive.setdefault("records", {})
    existing = set(existing_keys or ()) | set(state.get("alert_keys") or {}) | set(state["jobs"]) | set(state.get("done") or [])
    fired: list[dict] = []
    for trigger in sorted(triggers, key=lambda t: (-t["score"], t["id"])):
        ok, _reason = should_fire(trigger, state=state, entries=entries, now=now, existing_keys=existing)
        if not ok:
            continue
        key = job_key(trigger, now)
        if key in existing:
            # 같은 분 안에 취소·재등록되면 Minute 키가 겹친다 — 회차 접미사로 고유한 메시지 ID 확정
            prefix = job_prefix(trigger)
            rounds = proactive.setdefault("rounds", {})
            n = int(rounds.get(prefix, 1) or 1) + 1
            while f"{key}#r{n}" in existing:
                n += 1
            rounds[prefix] = n
            key = f"{key}#r{n}"
        state["jobs"][key] = {
            "notice": "proactive", "thread": None, "body": trigger["message"], "msg_key": key,
            "proactive_id": trigger["id"], "proactive_type": trigger["type"],
            "score": trigger["score"], "priority": trigger.get("priority", "P1"),
            "expires": trigger.get("expires"),
            "proactive_digest": trigger_digest(trigger),      # 발송 직전 내용 대조용(바뀌면 취소)
            "dedupe_keys": list(trigger.get("dedupe_keys") or []),   # 전달되면 alert_keys 에 기록된다
        }
        records[trigger["id"]] = {"last_attempt": now.isoformat(), "score": trigger["score"],
                                  "type": trigger["type"]}
        existing.add(key)
        fired.append(trigger)
    cutoff = now - timedelta(days=RECORD_KEEP_DAYS)
    for tid in [tid for tid, rec in records.items()
                if isinstance(rec, dict) and (_parse_iso(rec.get("last_delivered")) or _parse_iso(rec.get("last_attempt")) or now) < cutoff]:
        records.pop(tid, None)
    return fired


def render_list(triggers: list[dict], now: datetime | None = None) -> str:
    """CLI --proactive 출력 — 점수·종류·키·초안을 한 눈에."""
    now = _kst(now)
    lines = [f"능동 트리거 후보 — 기준 {now:%Y-%m-%d %H:%M} KST · 규칙 기반 · 외부 호출 0회"]
    if not triggers:
        lines.append("- 지금 말 걸 만한 것이 없습니다.")
        return "\n".join(lines)
    for t in triggers:
        lines.append(f"[{t['score']:>3}] {t['type']} · {t['id']} · 쿨다운 {t['cooldown_hours']}h"
                     + (f" · 만료 {t['expires']}" if t.get("expires") else ""))
        lines.append(f"      {t['message']}")
        if t.get("dedupe_keys"):
            lines.append(f"      (억제 키: {', '.join(t['dedupe_keys'])})")
    return "\n".join(lines)
