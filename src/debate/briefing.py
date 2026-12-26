"""KST shift times and deterministic pre-shift summaries."""

from datetime import timedelta
from html import escape

from .status import usage
from .watchers.calendar import KST, entries


def schedule(rows):
    events = []
    for start, end, title, shift, row in entries(rows):
        if shift:
            duration = end - start
            start = start.replace(hour=20 if shift == "나이트" else 8, minute=0, second=0, microsecond=0)
            end = start + duration
            # v17 — 종일(날짜만) 근무 기록은 원본이 24시간이라 그대로 두면 24시간 교대로 계산된다.
            # 나이트처럼 최대 12시간으로 묶는다(데이·오피스 08:00~20:00, 나이트 20:00~익일 08:00).
            date_only = "dateTime" not in (row.get("start") or {}) and "date" in (row.get("start") or {})
            if shift == "나이트" or date_only:
                # 로깅용으로 길게 잡아도 실제 나이트 근무는 20:00~익일 08:00(12시간)을 넘지 않는다.
                # 브리핑·일정 충돌·조용한 시간이 모두 이 하나의 정규화를 쓴다.
                end = min(end, start + timedelta(hours=12))
        events.append((start, end, title, shift, row))
    return sorted(events, key=lambda item: item[0])


def due(events, now, minutes):
    now = now.astimezone(KST)
    for start, end, _, shift, _ in events:
        if shift and now < start <= now + timedelta(minutes=minutes):
            yield f"briefing:{start.date()}:{shift}", (start, end, shift)


def important(items, accepted):
    subjects = []
    for key, job in items.items():
        mail = job["mail"]
        labels = set(mail["labels"])
        if "CATEGORY_PROMOTIONS" not in labels and (key in accepted or labels & {"IMPORTANT", "STARRED"}):
            subjects.append(mail["subject"] or "제목 없음")
    return subjects


def section(label, lines, limit):
    shown = [escape(line, quote=False) for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"외 {len(lines) - limit}건")
    return label + "\n" + ("\n".join(shown) or "없음")


def render(work, events, now, mail, budget, *, shifts=None, cost=None, processed=None):
    start, end, shift = work
    agenda = []
    for a, b, title, kind, _ in events:
        if b <= now or a >= now + timedelta(hours=24) or (a == start and kind == shift):
            continue
        warning = "⚠ 근무 충돌 " if a < end and start < b else ""
        agenda.append(f"{warning}{a:%m/%d %H:%M}~{b:%m/%d %H:%M} {title[:100]}")
    agenda.sort(key=lambda line: not line.startswith("⚠"))
    shift_lines = []
    for a, b, kind in shifts or []:
        if b > now and a < now + timedelta(hours=24):
            shift_lines.append(f"{kind} {a:%m/%d %H:%M}~{b:%m/%d %H:%M} KST")
    lines = [f"*출근 브리핑* · {shift} {start:%m/%d %H:%M} KST"]
    if shift_lines:
        lines.append(section("근무 일정", shift_lines, 4))
    lines += [
        section("향후 24시간 일정", agenda, 10),
        section("중요 메일", [s[:100] for s in mail], 5),
        usage(budget),
    ]
    if cost:
        lines.append(cost)
    if processed is not None:
        lines.append(f"처리 누적 {processed:,}건")
    return "\n".join(lines)
