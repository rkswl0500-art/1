"""v29 — Situational Awareness Engine & Adaptive Briefings (로컬 · LLM 0 · 외부 호출 0).

  python -m debate.jarvis --situational-brief [--now <ISO>] [--situational-json]

지금 생활 모드를 3교대 근무표(나이트 08:00 로깅 → 실제 20:00 출근)와 시각으로 판단한다.
  pre_day           출근 3시간 안 · 데이/오피스
  pre_night         출근 3시간 안 · 나이트
  on_shift          근무 중(나이트 20:00~23:00·06:00~08:00 포함)
  night_quiet       나이트 근무 중 깊은 밤(23:00~06:00 · 조용한 시간)
  post_shift        퇴근 3시간 안 — 조용히 쉬어 갈 시간
  weekend_relaxed   주말이고 임박한 근무 없음 — 주간 개요 + 열린 선택지
  morning_off       그 외(쉬는 날 낮·평일 비근무 시간)

알림 우선순위
  P0 꼭 필요한 것 · P1 곧 처리할 것 · P2 참고
  on_shift / night_quiet / post_shift 에서는 P0 만 지금 보여 주고, P1·P2 는 다음 창(퇴근 후·다음 브리핑)으로 모은다.
  "알림 일시중지 N분"(기억 저장소의 TTL 메모)이 살아 있으면 모든 모드에서 P0 만 통과한다.
  날씨는 데이터가 없으면 지어내지 않고 '확인 창(출근 30분 전)'만 알려 준다.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import daily_digest, memory_store, shifts, signals

KST = ZoneInfo("Asia/Seoul")
MODES = ("pre_day", "pre_night", "on_shift", "night_quiet", "post_shift", "weekend_relaxed", "morning_off")
MODE_LABELS = {
    "pre_day": "출근 준비 · 데이/오피스",
    "pre_night": "출근 준비 · 나이트",
    "on_shift": "근무 중",
    "night_quiet": "나이트 조용한 시간",
    "post_shift": "퇴근 후 휴식",
    "weekend_relaxed": "주말 여유",
    "morning_off": "쉬는 날 낮",
}
MODE_TONES = {
    "pre_day": "focused", "pre_night": "focused", "on_shift": "silent", "night_quiet": "silent",
    "post_shift": "calm", "weekend_relaxed": "relaxed", "morning_off": "steady",
}
PRE_WINDOW = timedelta(hours=3)
POST_WINDOW = timedelta(hours=3)
SNOOZE_PREFIX = "알림 일시중지"
SNOOZE_RE = re.compile(r"^알림 일시중지 ([0-9]{1,4})분$")
SNOOZE_MIN_MINUTES = 1
SNOOZE_MAX_MINUTES = 1440          # v28 제안과 같은 범위(1~1440분 · 24시간)
PROMPT_HINT = '자연어로 물어보세요: python -m debate.jarvis --chat "이번 주 출근 언제야?"'


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _parse_now(raw) -> datetime | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("--now 가 ISO 시각이 아닙니다") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _coverage_covers(plan: dict, now: datetime) -> bool:
    """캘린더 조회 범위가 지금 판단 구간(지난 3시간 ~ 다음 3시간)을 실제로 덮는지."""
    cov = plan.get("coverage")
    if not cov:
        return False
    try:
        start, end = cov
        return _kst(start) <= now - POST_WINDOW and _kst(end) >= now + PRE_WINDOW
    except (TypeError, ValueError):
        return False


# ── 모드 판정 ────────────────────────────────────────────────────────────────
def detect_mode(plan: dict | None, now: datetime) -> dict:
    now = _kst(now)
    plan = plan if isinstance(plan, dict) else {}
    provided = bool(plan.get("provided"))
    current = plan.get("current")
    nxt = plan.get("next")
    all_shifts = plan.get("shifts") or []
    reason = ""
    if current:
        deep_night = now.hour >= 23 or now.hour < 6          # 나이트 근무 중 깊은 밤(23:00~06:00)
        if current.get("kind") == "나이트" and deep_night:
            mode = "night_quiet"
            reason = "나이트 근무 중 깊은 밤(23:00~06:00) — P0 만 통과"
        else:
            mode = "on_shift"
            reason = f"{current.get('kind')} 근무 중 — P0 만 통과"
    else:
        ended = [s for s in all_shifts if s.get("end") and s["end"] <= now]
        last = max(ended, key=lambda s: s["end"]) if ended else None
        if last and (now - last["end"]) <= POST_WINDOW:
            mode = "post_shift"
            reason = f"{last.get('kind')} 퇴근 {shifts._when(int((last['end'] - now).total_seconds() // 60 * -1))} — 조용히 쉬어 갈 시간"
        elif nxt and (nxt["start"] - now) <= PRE_WINDOW:
            mode = "pre_night" if nxt.get("kind") == "나이트" else "pre_day"
            reason = f"{nxt.get('kind')} 출근 {shifts._when(int((nxt['start'] - now).total_seconds() // 60))} 전"
        elif now.weekday() >= 5:
            mode = "weekend_relaxed"
            reason = "주말이고 3시간 안에 임박한 근무가 없음"
        else:
            mode = "morning_off"
            reason = "임박한 근무 없음(쉬는 날 낮·평일 비근무 시간)"
    if not provided:
        reason = "캘린더 스냅샷 없음 — 시간대만으로 판단: " + reason
    coverage_unknown = bool(provided and not _coverage_covers(plan, now))
    if coverage_unknown:
        reason += " · 캘린더 조회 범위 미확인 — 임박 근무·휴무를 단정하지 않아요"
    return {"mode": mode, "label": MODE_LABELS[mode], "tone": MODE_TONES[mode], "reason": reason,
            "calendar_provided": provided, "coverage_unknown": coverage_unknown}


def is_snooze(rec: dict, now: datetime) -> bool:
    """일시중지 메모 판정 — 정확한 제어 문구('알림 일시중지 N분') · tag=shift · 미래 만료 시각을 모두 만족해야 한다."""
    return _match_snooze(rec, now) is not None


def _match_snooze(rec: dict, now: datetime) -> dict | None:
    note = str((rec or {}).get("note") or "")
    m = SNOOZE_RE.fullmatch(note)
    if not m:
        return None
    minutes = int(m.group(1))
    if not (SNOOZE_MIN_MINUTES <= minutes <= SNOOZE_MAX_MINUTES):
        return None
    if rec.get("tag") != "shift":
        return None
    exp = rec.get("expires_at")
    if not exp:
        return None
    try:
        exp_dt = datetime.fromisoformat(str(exp))
    except ValueError:
        return None
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=KST)
    if exp_dt <= _kst(now):
        return None
    return {"note": note, "expires_at": str(exp), "id": rec.get("id")}


def memory_counts_summary(items: list[dict]) -> str:
    """대시보드 기본 표시용 — 기억 원문 없이 건수·분류만."""
    if not items:
        return "기억 — 저장된 기억 없음"
    by_tag = {t: sum(1 for r in items if r.get("tag") == t) for t in memory_store.TAGS}
    parts = [f"{memory_store.TAG_LABELS[t]} {by_tag[t]}" for t in memory_store.TAGS if by_tag[t]]
    return f"기억 {len(items)}개 (" + " · ".join(parts) + ")"


# ── 알림 항목 ────────────────────────────────────────────────────────────────
def _item(kind: str, priority: str, title: str, detail: str = "", source: str = "") -> dict:
    return {"kind": kind, "priority": priority, "title": title, "detail": detail, "source": source}


def collect_items(now: datetime, plan: dict, cards_summary: dict | None, free_plan: dict | None,
                  signal_line: str | None, signal_warning: str | None,
                  memory_items: list[dict]) -> tuple[list[dict], dict | None]:
    now = _kst(now)
    items: list[dict] = []
    current = plan.get("current")
    nxt = plan.get("next")
    starts_in_min = plan.get("starts_in_min")
    if current:
        items.append(_item("shift", "P2",
                           f"{current['kind']} 근무 중 ({current['start']:%H:%M}~{current['end']:%H:%M})",
                           f"퇴근까지 {shifts._when(int((current['end'] - now).total_seconds() // 60))}", "calendar"))
    elif nxt and starts_in_min is not None:
        prio = "P0" if starts_in_min <= 60 else ("P1" if starts_in_min <= 180 else "P2")
        items.append(_item("shift", prio, f"{nxt['kind']} 출근 {nxt['start']:%m/%d %H:%M}",
                           f"출근까지 {shifts._when(starts_in_min)}", "calendar"))
    if isinstance(cards_summary, dict) and cards_summary.get("provided"):
        for c in cards_summary.get("cards") or []:
            if c.get("observed_stale"):
                # 오래된 관측 — 금액·마감을 사실처럼 써서 긴급(P0/P1)으로 승격하지 않는다. 갱신 안내(P2)만.
                items.append(_item("data", "P2", f"{c['name']} 카드 관측이 오래됨 — 갱신이 필요해요",
                                   str(c.get("stale_reason") or "관측 시각이 오래됐어요"), "cards"))
                continue
            remaining = c.get("remaining_to_target")
            deadline = c.get("deadline")
            if remaining and deadline:
                days_left = (datetime.fromisoformat(deadline).date() - now.date()).days
                if days_left < 0:
                    prio, due = "P0", f"마감 D+{abs(days_left)} 지남"
                elif days_left <= 1:
                    prio, due = "P0", f"마감 D-{days_left}"
                elif days_left <= 3:
                    prio, due = "P1", f"마감 D-{days_left}"
                else:
                    prio, due = "P2", f"마감 D-{days_left}"
                items.append(_item("card", prio, f"{c['name']} · {due} · 남은 실적 {int(remaining):,}원",
                                   "실적을 채우면 캐시백 조건을 지킵니다", "cards"))
        stale_fixed: set[str] = set()
        for f in cards_summary.get("overdue_fixed_costs") or []:
            if f.get("observed_stale"):
                stale_fixed.add(str(f.get("name")))
                items.append(_item("data", "P2", f"{f['name']} 고정비 관측이 오래됨 — 갱신이 필요해요",
                                   "관측 시각이 오래돼 납부 판단을 보류했어요", "cards"))
                continue
            items.append(_item("fixed", "P1", f"미납 {f['name']} {int(f['amount']):,}원",
                               "납부일이 지났어요", "cards"))
        for f in cards_summary.get("fixed_costs") or []:
            if f.get("observed_stale"):
                if str(f.get("name")) not in stale_fixed:
                    items.append(_item("data", "P2", f"{f['name']} 고정비 관측이 오래됨 — 갱신이 필요해요",
                                       "관측 시각이 오래돼 납부 판단을 보류했어요", "cards"))
                continue
            if f.get("soon") and not f.get("autopay"):
                items.append(_item("fixed", "P1", f"수동 납부 {f['name']} {int(f['amount']):,}원",
                                   f"납부일 {f['due'].month}/{f['due'].day} 임박", "cards"))
    if isinstance(free_plan, dict) and free_plan.get("days_left") is not None and not free_plan.get("transitioned"):
        days_left = int(free_plan["days_left"])
        if days_left <= 3:
            items.append(_item("free_plan", "P1" if days_left > 0 else "P0",
                               f"Slack 무료 플랜 전환 D-{days_left}", "전환 준비 상태를 확인하세요", "free_plan"))
    if signal_warning:
        items.append(_item("signals", "P2", f"시그널 확인 필요: {signal_warning[:80]}", "", "signals"))
    elif signal_line:
        items.append(_item("signals", "P2", f"시그널 한 줄: {signal_line}", "", "signals"))
    snooze = None
    for rec in memory_items or []:
        matched = _match_snooze(rec, now)
        if matched is not None:
            if snooze is None:
                snooze = matched
            continue
        note = str(rec.get("note") or "")
        exp = rec.get("expires_at")
        if exp:
            try:
                left = (datetime.fromisoformat(exp) - now).total_seconds() / 3600
            except ValueError:
                left = 99
            if 0 < left <= 6:
                items.append(_item("memory", "P2", f"임시 기억 만료 임박: {note}", f"{left:.1f}시간 뒤 만료", "memory"))
    # 같은 종류·제목 중복 제거
    seen: set[tuple[str, str]] = set()
    uniq: list[dict] = []
    for it in items:
        key = (it["kind"], it["title"])
        if key not in seen:
            seen.add(key)
            uniq.append(it)
    return uniq, snooze


# ── 브리핑 조립 ──────────────────────────────────────────────────────────────
def build(now: datetime, *, plan: dict | None, cards_summary: dict | None = None, free_plan: dict | None = None,
          signal_line: str | None = None, signal_warning: str | None = None, memory_items: list[dict] | None = None,
          memory_summary: str = "", notes: list[str] | None = None) -> dict:
    now = _kst(now)
    plan = plan if isinstance(plan, dict) else {"provided": False}
    mode_info = detect_mode(plan, now)
    mode = mode_info["mode"]
    items, snooze = collect_items(now, plan, cards_summary, free_plan, signal_line, signal_warning,
                                  memory_items or [])
    if snooze:
        passed = [i for i in items if i["priority"] == "P0"]
        deferred = [i for i in items if i["priority"] != "P0"]
    elif mode in ("on_shift", "night_quiet", "post_shift"):
        passed = [i for i in items if i["priority"] == "P0"]
        deferred = [i for i in items if i["priority"] != "P0"]
    else:
        passed = [i for i in items if i["priority"] in ("P0", "P1")]
        deferred = [i for i in items if i["priority"] == "P2"]
    open_choices = deferred if mode == "weekend_relaxed" else []

    current = plan.get("current")
    nxt = plan.get("next")
    if mode in ("on_shift", "night_quiet"):
        end = current["end"] if current else None
        next_window = f"{end:%m/%d %H:%M} 퇴근 후" if end else "다음 퇴근 후"
    elif mode == "post_shift":
        next_window = "다음 출근 전" if nxt else "내일 오전"
    elif mode in ("pre_day", "pre_night"):
        next_window = "출근 후 여유 시간"
    else:
        next_window = "지금"

    headline = _headline(mode, now, plan, snooze, items, passed, deferred)
    notes_out = list(notes or [])
    if mode_info.get("coverage_unknown"):
        notes_out.append("캘린더 조회 범위 미확인 — 임박 근무·휴무를 단정하지 않았어요")
    hide_bodies = mode in ("on_shift", "night_quiet", "post_shift") or bool(snooze)
    deferred_count = len(deferred)
    if hide_bodies:
        # P0 전용 모드 — 어떤 출력(텍스트·JSON)에도 보류 본문·기억 원문을 싣지 않는다(건수만)
        deferred_public: list[dict] = []
        open_public: list[dict] = []
        memory_summary = memory_counts_summary(memory_items or [])
    else:
        deferred_public = deferred
        open_public = open_choices
    result = {
        "now": now.isoformat(), "mode": mode, "mode_label": mode_info["label"], "tone": mode_info["tone"],
        "reason": mode_info["reason"], "calendar_provided": mode_info["calendar_provided"],
        "coverage_unknown": bool(mode_info.get("coverage_unknown")),
        "headline": headline, "passed": passed, "deferred": deferred_public, "deferred_count": deferred_count,
        "open_choices": open_public, "snooze": snooze, "next_window": next_window,
        "memory_summary": memory_summary, "memory_count": len(memory_items or []),
        "prompt_hint": PROMPT_HINT, "notes": notes_out, "external_calls": 0,
        "delivery": "preview_only", "bodies_hidden": hide_bodies,
    }
    result["text"] = render_text(result, plan=plan, now=now)
    return result


def _headline(mode: str, now: datetime, plan: dict, snooze: dict | None, items: list[dict],
              passed: list[dict], deferred: list[dict]) -> str:
    if snooze:
        return f"{snooze['note']} 중 — P0 만 보여 드려요 (보류 {len(deferred)}건)"
    if mode == "on_shift":
        return f"근무 중이에요. P0 {len(passed)}건만 보여 드리고 {len(deferred)}건은 퇴근 후에 모아 드릴게요."
    if mode == "night_quiet":
        return f"조용한 나이트 시간이에요. P0 {len(passed)}건만 지금 보여 드리고 {len(deferred)}건은 보류할게요."
    if mode == "post_shift":
        return f"퇴근했어요. 지금은 P0 {len(passed)}건만 — 나머지 {len(deferred)}건은 나중에 조용히 챙겨 드릴게요."
    if mode == "pre_day" or mode == "pre_night":
        nxt = plan.get("next")
        if nxt:
            return f"{nxt['kind']} 출근 {shifts._when(plan.get('starts_in_min') or 0)} 전 — 준비할 것만 골라 보여 드려요."
        return "출근 준비 시간이에요."
    if mode == "weekend_relaxed":
        return f"주말 여유 모드 — 꼭 할 일 {len(passed)}건, 해볼 만한 선택지 {len(deferred)}건."
    return f"쉬는 시간 — 꼭 할 일 {len(passed)}건, 참고 {len(deferred)}건."


def _item_line(item: dict) -> str:
    tag = {"P0": "‼", "P1": "·", "P2": "◦"}.get(item["priority"], "·")
    line = f"{tag} [{item['priority']}] {item['title']}"
    if item.get("detail"):
        line += f" — {item['detail']}"
    return line


def render_text(result: dict, *, plan: dict | None = None, now: datetime | None = None) -> str:
    now = _kst(now)
    plan = plan if isinstance(plan, dict) else {}
    mode = result["mode"]
    lines = [f"자비스 모드: {result['mode_label']} ({mode}) · {now:%Y-%m-%d %H:%M} KST",
             result["headline"], f"· 판단: {result['reason']}"]
    current, nxt = plan.get("current"), plan.get("next")
    if mode in ("pre_day", "pre_night"):
        if nxt:
            lines.append(f"· 출근: {shifts._shift_line(nxt)} · 출근까지 {shifts._when(plan.get('starts_in_min') or 0)}")
        weather_at = (nxt["start"] - timedelta(minutes=30)) if nxt else now
        lines.append(f"· 날씨 확인 창: {weather_at:%m/%d %H:%M} (출근 30분 전) — 이 브리핑은 날씨 값을 지어내지 않아요")
    elif mode == "post_shift":
        lines.append("· 지금은 조용히 쉬어 갈 시간이에요. 급하지 않은 알림은 보류했어요.")
        lines.append("· 다음 근무: " + (shifts._shift_line(nxt) if nxt else "예정된 근무 없음"))
    elif mode in ("on_shift", "night_quiet"):
        if current:
            lines.append(f"· 지금: {shifts._shift_line(current)}")
        lines.append(f"· P0 만 지금 표시 · P1/P2 {result['deferred_count']}건은 {result['next_window']}에 모아 드릴게요")
    elif mode == "weekend_relaxed":
        week = plan.get("week") or []
        lines.append("· 이번 주 근무: " + (", ".join(f"{s['kind']} {s['start']:%m/%d %H:%M}" for s in week)
                                          if week else "예정된 근무 없음"))
        if nxt:
            lines.append(f"· 다음 근무: {shifts._shift_line(nxt)}")
    else:
        if nxt:
            lines.append(f"· 다음 근무: {shifts._shift_line(nxt)}")
    if result["snooze"]:
        lines.append(f"· 알림 일시중지 활성: {result['snooze']['note']} (만료 {str(result['snooze'].get('expires_at') or '')[:16]})")
    lines.append(f"· 지금 보여 드리는 것 ({len(result['passed'])}건)")
    lines += ["  " + _item_line(it) for it in result["passed"]] or ["  · 지금 급한 항목 없음"]
    if result["deferred_count"]:
        if result.get("bodies_hidden"):
            # P0 만 보여 주는 모드 — 보류 항목 본문은 지금 화면에 쓰지 않는다(건수만)
            lines.append(f"· 보류 {result['deferred_count']}건 — {result['next_window']}에 모아서 (지금은 본문을 표시하지 않아요)")
        elif mode == "weekend_relaxed":
            lines.append(f"· 열린 선택지 ({result['deferred_count']}건) — 하고 싶은 것만 골라요")
            lines += ["  " + _item_line(it) for it in result["deferred"][:6]]
        else:
            lines.append(f"· 보류 ({result['deferred_count']}건) — 참고용(미리보기)")
            lines += ["  " + _item_line(it) for it in result["deferred"][:6]]
            if result["deferred_count"] > 6:
                lines.append(f"  · 외 {result['deferred_count'] - 6}건")
    if result.get("memory_summary") and "저장된 기억 없음" not in result["memory_summary"]:
        summary_line = result["memory_summary"].replace("\n", " · ")
        lines.append("· " + summary_line)
    for note in result.get("notes") or []:
        lines.append(f"· 참고: {note}")
    lines.append("· 이 브리핑은 미리보기예요 — 알림 예약·발송을 제어하지 않아요")
    lines.append(f"· {result['prompt_hint']}")
    lines.append("· 외부 호출 0회 · 유료 0")
    return "\n".join(lines)


# ── 컨텍스트에서 브리핑 ──────────────────────────────────────────────────────
def brief_from_ctx(ctx: dict, *, root: Path | str | None = None) -> dict:
    """bot_commands.load_context() 결과(+루트)로 지금 모드 브리핑을 만든다(읽기 전용)."""
    now = _kst(ctx.get("now"))
    env = ctx.get("env") or {}
    rows = ctx.get("calendar_rows")
    plan = shifts.plan(rows if rows is not None else None, now)
    cards_summary = None
    if isinstance(ctx.get("cards"), dict):
        try:
            cards_summary = daily_digest.card_summary(ctx["cards"], now)
        except (daily_digest.DigestInputError, KeyError, ValueError, TypeError):
            cards_summary = None
    signal_line, signal_warning = None, ctx.get("signals_error")
    if ctx.get("signals") is not None and not ctx.get("signals_error"):
        try:
            usable = signals.usable_signals(ctx["signals"], now=now, env=env)
            if usable:
                signal_line = signals.safe_signal_line(usable[0], env=env)
        except signals.SignalError as exc:
            signal_warning = str(exc)[:80]
    elif ctx.get("signals") is None and not ctx.get("signals_error"):
        signal_warning = None
    memory_items: list[dict] = []
    memory_summary = "기억 요약 — 저장된 기억 없음"
    if root is not None:
        try:
            store = memory_store.MemoryStore(root, env)
            memory_items = store.active(now)
            memory_summary = store.summary(now=now, max_chars=300)
        except memory_store.MemoryStoreError as exc:
            memory_summary = f"기억 저장소를 읽지 못했어요 ({type(exc).__name__})"
    return build(now, plan=plan, cards_summary=cards_summary, free_plan=ctx.get("free_plan"),
                 signal_line=signal_line, signal_warning=signal_warning, memory_items=memory_items,
                 memory_summary=memory_summary, notes=ctx.get("notes") or [])


# ── CLI ───────────────────────────────────────────────────────────────────────
def cli(args, *, root: Path | str | None = None, env: dict | None = None) -> int:
    from . import bot_commands

    root = Path(root) if root is not None else Path.cwd()
    env = dict(env or {})
    try:
        now = _parse_now(getattr(args, "now", None))
    except ValueError as exc:
        print(str(exc))
        return 2
    ctx = bot_commands.load_context(root, env, now=now)
    result = brief_from_ctx(ctx, root=root)
    import json as _json
    if getattr(args, "situational_json", False):
        print(_json.dumps({k: v for k, v in result.items() if k != "text"}, ensure_ascii=False))
    else:
        print(result["text"])
    return 0
