"""v13 — 3교대 출퇴근·수면 창·출근 준비 창·피로도 계산기 (읽기 전용, 네트워크 0).

정규화 규칙은 `briefing.schedule()` 하나만 쓴다(v3~v11 과 같은 규칙):
  - 오피스·데이 : 08:00 출근 (로깅 시각과 같은 날)
  - 나이트      : 로깅 08:00 → 실제 그날 20:00 출근 ~ 익일 08:00 (최대 12시간)

원칙 (v13 리뷰 반영)
  - **겹치는 근무는 합집합(union)으로 합쳐** 근무시간을 두 번 세지 않는다.
  - **수면 창은 '권장 시간대'** 다 — 실제 수면 기록이 아니다(결과에 항상 `disclaimer` 를 붙인다).
      나이트 근무 중        : 수면 창 없음
      나이트 퇴근 후        : 09:00~17:00 (퇴근 1시간 뒤 ~ 9시간)
      그 외                 : 23:00~07:00 (v5 조용한 시간 기본값과 같은 창)
  - **7일 피로도(주간 근무시간)는 7일 이상을 덮는 근무 데이터가 있을 때만** 계산한다.
    데이터가 그보다 짧으면 숫자를 지어내지 않고 `weekly_hours=None` + 이유(`weekly_note`)를 남긴다.
  - 연속 근무·교대 간 최소 휴식은 가진 근무 데이터로 계산할 수 있는 만큼만 내고, 부족하면 unknown 이다.

CLI: `python -m debate.jarvis --shift-plan [--shift-calendar FILE] [--shift-now ISO] [--shift-lead N]`
"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import briefing, notify
from .watchers.calendar import KST, entries

DEFAULT_LEAD_MINUTES = 60
HORIZON_HOURS = 72
WEEK_DAYS = 7
MIN_REST_HOURS = 11.0
HIGH_WEEKLY_HOURS = 48.0
NOTE_WEEKLY_HOURS = 40.0
CONSECUTIVE_LIMIT = 3
QUIET_START_MIN = 23 * 60
QUIET_END_MIN = 7 * 60
POST_NIGHT_SLEEP_START_H = 1
POST_NIGHT_SLEEP_END_H = 9
SLEEP_DISCLAIMER = "권장 시간대이며 실제 수면 기록이 아님"


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _normalized_start(raw: datetime, shift: str) -> datetime:
    hour = 20 if shift == "나이트" else 8
    return raw.replace(hour=hour, minute=0, second=0, microsecond=0)


def normalize(rows) -> list[dict]:
    """캘린더 행 → 정규화된 근무 목록(시간순). 근무(오피스·데이·나이트)가 아닌 행은 버린다."""
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError("calendar: 이벤트 목록(list)이 필요합니다")
    raw_by_row = {}
    for start, end, _title, shift, row in entries(rows):
        if shift:
            raw_by_row[id(row)] = (start, end)
    out: list[dict] = []
    last_key = None
    for start, end, _title, shift, row in briefing.schedule(rows):
        if not shift or end <= start:
            continue
        raw, raw_end = raw_by_row.get(id(row)) or (start, start)
        # v18 — 기록 길이를 출근 기준 시각에 그대로 붙인 '보정 전 종료'. 12시간을 넘으면 최대 12시간으로 잘린다.
        logged_end = start + (raw_end - raw)
        capped = bool(end < logged_end and shift != "나이트")
        key = (shift, start, end)
        if key == last_key:                      # 같은 근무가 두 번 들어온 경우(중복 행)는 한 번만
            continue
        last_key = key
        out.append({
            "kind": shift, "start": start, "end": end, "logged_start": raw,
            "logged_end": logged_end, "capped": capped,
            "corrected": raw != _normalized_start(raw, shift),
            "hours": round((end - start).total_seconds() / 3600, 2),
        })
    out.sort(key=lambda item: (item["start"], item["end"], item["kind"]))
    return out


def merge_intervals(shifts: list[dict], *, now: datetime | None = None) -> list[tuple[datetime, datetime]]:
    """겹치는 근무 구간을 합집합으로 합친다 — 근무시간을 두 번 세지 않기 위해서다."""
    spans = sorted((s["start"], s["end"]) for s in shifts if now is None or s["end"] > now)
    merged: list[tuple[datetime, datetime]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def hours_in(intervals: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> float:
    """합집합 구간이 [start, end) 와 겹치는 총 시간(시간 단위)."""
    total = 0.0
    for a, b in intervals:
        lo, hi = max(a, start), min(b, end)
        if hi > lo:
            total += (hi - lo).total_seconds() / 3600
    return round(total, 2)


def sleep_window(shifts: list[dict], now: datetime | None = None) -> dict:
    """지금 근무 상태를 반영한 '권장 수면 시간대'. 실제 수면 기록이 아니다(disclaimer 항상 포함)."""
    now = _kst(now)
    for s in shifts:
        if s["start"] <= now < s["end"]:
            if s["kind"] == "나이트":
                return {"state": "night_shift", "sleeping": False, "start": None, "end": None,
                        "label": "나이트 근무 중 — 수면 창 없음", "disclaimer": SLEEP_DISCLAIMER}
            return {"state": "working", "sleeping": False, "start": None, "end": None,
                    "label": f"{s['kind']} 근무 중 — 수면 창 없음", "disclaimer": SLEEP_DISCLAIMER}
    for s in shifts:
        if s["kind"] != "나이트":
            continue
        a = s["end"] + timedelta(hours=POST_NIGHT_SLEEP_START_H)
        b = s["end"] + timedelta(hours=POST_NIGHT_SLEEP_END_H)
        if a <= now < b:
            return {"state": "post_night_sleep", "sleeping": True, "start": a, "end": b,
                    "label": f"나이트 퇴근 후 권장 수면 창 {a:%H:%M}~{b:%H:%M}", "disclaimer": SLEEP_DISCLAIMER}
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    length = timedelta(minutes=(24 * 60 - QUIET_START_MIN + QUIET_END_MIN))
    for delta in (-1, 0):
        start = midnight + timedelta(days=delta, minutes=QUIET_START_MIN)
        end = start + length
        if start <= now < end:
            return {"state": "night_sleep", "sleeping": True, "start": start, "end": end,
                    "label": f"권장 수면 시간대 {start:%H:%M}~{end:%H:%M}", "disclaimer": SLEEP_DISCLAIMER}
    start = midnight + timedelta(minutes=QUIET_START_MIN)
    if now >= start:
        start = start + timedelta(days=1)
    end = start + length
    return {"state": "awake", "sleeping": False, "start": start, "end": end,
            "label": f"권장 수면 시간대 {start:%m/%d %H:%M}~{end:%H:%M}", "disclaimer": SLEEP_DISCLAIMER}


def prep_window(shifts: list[dict], now: datetime | None = None, lead_minutes: int = DEFAULT_LEAD_MINUTES) -> dict:
    """다음 근무 출근 `lead_minutes` 분 전 ~ 출근 시각. 지금이 그 창 안인지(`active`)를 알려준다."""
    now = _kst(now)
    nxt = next((s for s in shifts if s["start"] > now), None)
    if nxt is None:
        return {"active": False, "shift": None, "start": None, "end": None, "lead_minutes": lead_minutes}
    start = nxt["start"] - timedelta(minutes=lead_minutes)
    return {"active": bool(start <= now < nxt["start"]), "shift": nxt, "start": start,
            "end": nxt["start"], "lead_minutes": lead_minutes}


def quiet(now: datetime, shifts: list[dict], cfg: notify.QuietConfig | None = None) -> dict:
    """조용한 시간 판정 — v5 `notify.evaluate` 에 그대로 위임한다(자동=근무 기반 기본값)."""
    cfg = cfg or notify.QuietConfig(auto=True)
    return notify.evaluate(_kst(now), [(s["start"], s["end"], s["kind"]) for s in shifts], cfg)


def fatigue(rows, now: datetime | None = None, *, coverage=None) -> dict:
    """연속 근무·최소 휴식·7일 근무시간 힌트.

    - 7일 근무시간(`weekly_hours`)은 **명시적 조회 범위(coverage=(시작, 끝))가 지난 7일을 덮을 때**만 숫자를 낸다.
      coverage 가 없으면 데이터 완전성을 증명할 수 없으므로 `weekly_hours=None` + 이유를 남긴다 —
      첫·마지막 일정 간격 같은 추정으로 숫자를 지어내지 않는다(과거 한 건 + 먼 미래 한 건이 섞여도 계산 불가).
    - 겹치는 근무는 합집합으로 합쳐 한 번만 센다.
    - 데이터가 아예 없으면 `available=False`.
    """
    now = _kst(now)
    info = {"available": False, "span_days": None, "weekly_hours": None, "weekly_ready": False,
            "weekly_note": "", "consecutive": None, "min_rest_hours": None, "hints": []}
    covered = False
    if coverage is not None:
        try:
            cov_start, cov_end = coverage
            covered = _kst(cov_start) <= now - timedelta(days=WEEK_DAYS) and _kst(cov_end) >= now
        except (TypeError, ValueError):
            covered = False
    try:
        shifts = normalize(rows)
    except (ValueError, KeyError, TypeError) as exc:
        info["weekly_note"] = f"근무 데이터를 읽지 못함({type(exc).__name__})"
        return info
    if not shifts:
        if covered:
            # 완전한 7일 조회 결과가 빈 목록 → 지난 7일 근무 0시간이 정답이다
            return {"available": True, "span_days": 0.0, "weekly_hours": 0.0, "weekly_ready": True,
                    "weekly_note": "", "consecutive": 0, "min_rest_hours": None, "hints": []}
        info["weekly_note"] = "근무 데이터 없음 — 피로도 계산 불가"
        return info
    info["available"] = True
    first, last = min(s["start"] for s in shifts), max(s["end"] for s in shifts)
    span_days = round((last - first).total_seconds() / 86400, 1)
    info["span_days"] = span_days
    window_start, window_end = now - timedelta(days=WEEK_DAYS), now + timedelta(days=WEEK_DAYS)
    near = [s for s in shifts if s["end"] > window_start and s["start"] < window_end]
    intervals = merge_intervals(shifts)
    if coverage is None:
        reason = "조회 범위(coverage)가 없어 7일 데이터 완전성을 확인할 수 없음"
    elif not covered:
        reason = "조회 범위가 지난 7일을 덮지 않아"
    else:
        reason = ""
    if covered:
        info["weekly_hours"] = hours_in(intervals, now - timedelta(days=WEEK_DAYS), now)
        info["weekly_ready"] = True
    else:
        info["weekly_note"] = f"{reason} — 주간 근무시간 계산 불가"
    # 연속 근무(앞 근무 종료와 다음 근무 시작 간격 < 24시간이면 같은 묶음) — 가장 긴 묶음
    longest = 0
    run = 0
    prev_end = None
    rests: list[float] = []
    for s in near:
        if prev_end is not None:
            gap = (s["start"] - prev_end).total_seconds() / 3600
            rests.append(round(gap, 1))
            run = run + 1 if gap < 24 else 1
        else:
            run = 1
        longest = max(longest, run)
        prev_end = max(prev_end, s["end"]) if prev_end is not None else s["end"]
    info["consecutive"] = longest if near else None
    info["min_rest_hours"] = min(rests) if rests else None
    hints = info["hints"]
    if info["min_rest_hours"] is not None:
        if info["min_rest_hours"] < 0:
            hints.append({"kind": "overlap", "severity": "warn",
                          "text": "겹치는 근무가 있음 — 근무시간은 합집합으로 한 번만 계산"})
        elif info["min_rest_hours"] < MIN_REST_HOURS:
            hints.append({"kind": "short_rest", "severity": "warn",
                          "text": f"교대 사이 휴식 {info['min_rest_hours']:.1f}시간 — 수면 부족 주의"})
    if (info["consecutive"] or 0) >= CONSECUTIVE_LIMIT:
        hints.append({"kind": "consecutive", "severity": "warn",
                      "text": f"연속 {info['consecutive']}교대 근무 — 피로 누적 주의"})
    if info["weekly_ready"]:
        if info["weekly_hours"] >= HIGH_WEEKLY_HOURS:
            hints.append({"kind": "weekly_high", "severity": "warn",
                          "text": f"최근 7일 근무 {info['weekly_hours']:.1f}시간 — 피로 누적, 휴식 우선"})
        elif info["weekly_hours"] >= NOTE_WEEKLY_HOURS:
            hints.append({"kind": "weekly_note", "severity": "info",
                          "text": f"최근 7일 근무 {info['weekly_hours']:.1f}시간"})
    return info


def week_shifts(shifts: list[dict], now: datetime, days: int = WEEK_DAYS) -> list[dict]:
    now = _kst(now)
    end = now + timedelta(days=days)
    return [s for s in shifts if s["end"] > now and s["start"] < end]


def conflicts(rows, now: datetime | None = None, *, days: int = WEEK_DAYS) -> list[dict]:
    """v17 — [now, now+days) 안에서 정규화된 근무(오피스·데이·나이트)와 겹치는 '근무가 아닌 일정' 목록.

    - 겹침 판정은 calendar.detect 와 같은 규칙: start < shift_end and shift_start < end (맞닿음은 아님).
    - 종료 <= now 인 근무·일정은 보지 않는다. 종일 일정(start·end 가 날짜)은 KST 자정 기준이다.
    - 결과는 시작 시각 순으로 돌려준다: [{start, end, title, kinds}].
    """
    now = _kst(now)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError("calendar: 이벤트 목록(list)이 필요합니다")
    horizon = now + timedelta(days=days)
    work_spans, events = [], []
    for start, end, title, shift, _row in briefing.schedule(rows):
        if end <= now or start >= horizon:
            continue
        if shift:
            work_spans.append((start, end, shift))
        else:
            events.append((start, end, title))
    out = []
    for start, end, title in events:
        kinds = [kind for a, b, kind in work_spans if start < b and a < end]
        if kinds:
            out.append({"start": start, "end": end, "title": title, "kinds": kinds})
    out.sort(key=lambda item: (item["start"], item["end"], item["title"]))
    return out


def plan(rows, now: datetime | None = None, *, lead_minutes: int = DEFAULT_LEAD_MINUTES,
         horizon_hours: int = HORIZON_HOURS, coverage=None) -> dict:
    """캘린더 행 → 출퇴근·수면·준비 창·조용한 시간·피로도 한 묶음. rows 가 None 이면 provided=False."""
    now = _kst(now)
    empty = {"provided": False, "now": now, "lead_minutes": lead_minutes, "current": None, "next": None,
             "starts_in_min": None, "due": False, "upcoming": [], "week": [], "coverage": coverage,
             "prep": {"active": False, "shift": None, "start": None, "end": None, "lead_minutes": lead_minutes},
             "sleep": {"state": "unknown", "sleeping": False, "start": None, "end": None,
                       "label": "캘린더 없음 — 수면 창을 계산할 수 없음", "disclaimer": SLEEP_DISCLAIMER},
             "quiet": {"quiet": False, "allowed": set(notify.ALL), "reason": "calendar_missing"},
             "fatigue": {"available": False, "span_days": None, "weekly_hours": None, "weekly_ready": False,
                         "weekly_note": "캘린더 없음 — 피로도 계산 불가", "consecutive": None,
                         "min_rest_hours": None, "hints": []},
             "warnings": []}
    if rows is None:
        return empty
    shifts = normalize(rows)
    current = next((s for s in shifts if s["start"] <= now < s["end"]), None)
    nxt = next((s for s in shifts if s["start"] > now), None)
    horizon = now + timedelta(hours=horizon_hours)
    upcoming = [s for s in shifts if s["start"] <= horizon and s["end"] > now]
    starts_in = (nxt["start"] - now) if nxt else None
    due = bool(nxt and timedelta(0) < starts_in <= timedelta(minutes=lead_minutes))
    prep = prep_window(shifts, now, lead_minutes)
    sleep = sleep_window(shifts, now)
    q = quiet(now, shifts)
    fat = fatigue(rows, now, coverage=coverage)
    warnings = [f"{s['kind']} 로깅 {s['logged_start']:%m/%d %H:%M} → 실제 출근 {s['start']:%m/%d %H:%M} KST 로 보정"
                for s in upcoming if s["corrected"]]
    warnings += [f"{s['kind']} 기록 종료 {s['logged_end']:%m/%d %H:%M} → 최대 12시간({s['start']:%H:%M}~{s['end']:%H:%M})으로 보정"
                 for s in upcoming if s.get("capped")]
    return {
        "provided": True, "now": now, "lead_minutes": lead_minutes, "shifts": shifts,
        "current": current, "next": nxt,
        "starts_in_min": int(starts_in.total_seconds() // 60) if starts_in is not None else None,
        "due": due, "upcoming": upcoming, "week": week_shifts(shifts, now), "coverage": coverage,
        "prep": prep, "sleep": sleep,
        "quiet": {"quiet": q["quiet"], "allowed": sorted(q["allowed"]), "reason": q["reason"]},
        "fatigue": fat, "warnings": warnings,
    }


def _when(delta_min: int) -> str:
    if delta_min < 0:
        return f"{-delta_min}분 지남"
    days, rest = divmod(delta_min, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}일 {hours}시간 {minutes}분"
    if hours:
        return f"{hours}시간 {minutes}분"
    return f"{minutes}분"


def _shift_line(s: dict) -> str:
    line = f"{s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M} KST ({s['hours']:.1f}시간)"
    if s["corrected"]:
        line += f" · 로깅 {s['logged_start']:%m/%d %H:%M} → 실제 {s['start']:%m/%d %H:%M} 보정"
    if s.get("capped"):
        line += f" · 로그 종료 {s['logged_end']:%m/%d %H:%M} → 최대 12시간 보정"
    return line


def render_text(p: dict) -> str:
    """사람이 읽는 한글 요약(CLI --shift-plan)."""
    now = p["now"]
    lines = [f"3교대 출퇴근·수면 계획 — 기준 {now:%Y-%m-%d %H:%M} KST"]
    if not p.get("provided"):
        lines.append("- 캘린더 데이터 없음 — 계산할 수 없습니다.")
        return "\n".join(lines)
    lines.append("- 지금: " + (_shift_line(p["current"]) if p.get("current") else "근무 중 아님"))
    if p.get("next"):
        s = p["next"]
        lines.append(f"- 다음 근무: {_shift_line(s)} · 출근까지 {_when(p['starts_in_min'] or 0)}")
    else:
        lines.append("- 다음 근무: 예정된 근무 없음")
    prep = p["prep"]
    if prep.get("shift"):
        mark = "지금 출근 준비 창 안" if prep["active"] else "지금 아님"
        lines.append(f"- 출근 준비 창: {prep['start']:%m/%d %H:%M}~{prep['end']:%H:%M} ({prep['lead_minutes']}분 전) · {mark}")
    else:
        lines.append("- 출근 준비 창: 없음")
    sl = p["sleep"]
    span = (f" ({sl['start']:%m/%d %H:%M}~{sl['end']:%m/%d %H:%M})" if sl.get("start") and sl.get("end") else "")
    lines.append(f"- 수면 창: {sl['label']}{span} · {sl['disclaimer']}")
    q = p["quiet"]
    lines.append(f"- 조용한 시간: {'조용함' if q['quiet'] else '아님'} · 허용 {','.join(q['allowed'])} · 이유 {q['reason']}")
    f = p["fatigue"]
    if not f.get("available"):
        lines.append(f"- 피로도: {f.get('weekly_note') or '계산 불가'}")
    else:
        if f.get("weekly_ready"):
            weekly = f"최근 7일 근무 {f['weekly_hours']:.1f}시간"
        else:
            weekly = f.get("weekly_note") or "주간 근무시간 계산 불가"
        rest = f"{f['min_rest_hours']:.1f}시간" if f.get("min_rest_hours") is not None else "알 수 없음"
        cons = f"{f['consecutive']}교대" if f.get("consecutive") is not None else "알 수 없음"
        lines.append(f"- 피로도: 연속 {cons} · 교대 간 최소 휴식 {rest} · {weekly}")
        for hint in f.get("hints") or []:
            lines.append(f"  · {'⚠ ' if hint['severity'] == 'warn' else 'ℹ '}{hint['text']}")
    lines.append(f"- 다음 {HORIZON_HOURS}시간 근무: " + (
        ", ".join(f"{s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M}" for s in p["upcoming"]) or "없음"))
    if p.get("coverage"):
        cov_start, cov_end = p["coverage"]
        lines.append(f"- 조회 범위: {cov_start:%m/%d %H:%M}~{cov_end:%m/%d %H:%M} KST")
    lines.append(f"- 이번 주({WEEK_DAYS}일) 근무: " + (
        ", ".join(f"{s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M}" for s in p["week"]) or "없음"))
    for w in p["warnings"][:3]:
        lines.append(f"  · ℹ {w}")
    lines.append("- 외부 호출 0회")
    return "\n".join(lines)
