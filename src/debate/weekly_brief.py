"""v14 — 일요일 21:00 주간 브리핑 (카드 · 고정비 · 예산 · 3교대 요약 + 다음 주 3교대).

원칙
  - **단일 스냅샷으로 과거 실적을 추정하지 않는다**: 카드 스냅샷은 '현재 스냅샷(as_of)' 기준으로만 보여주고
    '지난주 카드 실적'이라고 부르지 않는다. 지난주 숫자는 시간 표시가 있는 토큰 사용 로그에서만 계산한다.
  - **주간 근무시간은 조회 범위(coverage)가 지난 7일을 덮을 때만** 숫자로 낸다. 아니면 '계산 불가' + 이유.
    겹치는 근무는 합집합으로 한 번만 센다.
  - 수면 창 라벨은 '권장 시간대'로만 표기한다(실제 수면 기록 아님 — shifts 모듈의 표현을 그대로 쓴다).
  - 출력은 네트워크 없이 로컬에서만 만든다(외부 호출 0).

CLI: `python -m debate.jarvis --weekly [--weekly-now ISO] [--weekly-calendar FILE] [--weekly-cards FILE]
                                  [--weekly-budget FILE] [--dry-run] [--out DIR]`
데몬: `.env` `WEEKLY_BRIEF=1` 이면 일요일 21:00~21:59 창에서 키 `weekly:YYYY-MM-DD` 로 한 번 게시(P1).

v17 — 데몬 캘린더 조회 창이 7일(168시간, `CALENDAR_WINDOW_HOURS`)로 넓어져 `coverage` 가 `[지금-7일, 지금+168시간]`을
덮으면 '다음 주 3교대'가 전체 합계로 나오고, 다음 주 3교대와 겹치는 일반 일정은 '다음 주 챙길 것'에 `⚠ 근무 충돌`
으로 붙는다. 창을 48시간으로 줄이면(`.env` `CALENDAR_WINDOW_HOURS=48`) 예전처럼 '일부만 보일 수 있음'을 밝힌다.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

from . import archive, daily_digest, shifts, snapshots
from .watchers.calendar import KST

SCHEMA = 1
WEEKLY_WEEKDAY = 6            # 일요일 (월=0)
WEEKLY_HOUR = 21
SLACK_SECTION_LIMIT = 2800
CLASH_LIMIT = 10
#: v17 보강 — 일반 일정(근무가 아닌 일정)의 제목 기본값. 데몬은 실제 캘린더 원본을 넘기므로
#: 제목은 기본적으로 익명화하고 `show_titles=True`(명시적 설정)일 때만 원문을 보인다.
ANON_EVENT_TITLE = "일정"
FUTURE_SKEW_MINUTES = 5
MOCK_MODEL_PREFIXES = ("fake", "mock")


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _safe(line) -> str:
    text = escape(str(line), quote=False)
    return re.sub(r"!\[", lambda _m: "\\![\u200b", text)


def due_key(now: datetime | None) -> str | None:
    """일요일 21:00~21:59 창이면 `weekly:YYYY-MM-DD`, 아니면 None."""
    now = _kst(now)
    if now.weekday() == WEEKLY_WEEKDAY and now.hour == WEEKLY_HOUR:
        return f"weekly:{now.date().isoformat()}"
    return None


def _is_mock_row(row: dict) -> bool:
    """모의(fake/mock) 모델 호출 로그 — 실제 사용량 합계에 섞지 않는다."""
    model = str(row.get("model") or "").strip().lower()
    return model.startswith(MOCK_MODEL_PREFIXES)


def usage_summary(usage_rows, start: datetime, end: datetime) -> dict:
    """토큰 사용 로그(행마다 `at` ISO · `model` · `input` · `output` · `usd`)에서 [start, end) 합계를 낸다.

    모의(fake/mock) 모델 행은 합계에서 빼고 `mock_calls` 로 따로 센다.
    """
    calls = tokens = mock_calls = 0
    usd = Decimal(0)
    for row in usage_rows or []:
        if not isinstance(row, dict):
            continue
        raw = row.get("at")
        if not isinstance(raw, str):
            continue
        try:
            at = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=KST)
        at = at.astimezone(KST)
        if not (start <= at < end):
            continue
        if _is_mock_row(row):
            mock_calls += 1
            continue
        calls += 1
        try:
            tokens += int(row.get("input") or 0) + int(row.get("output") or 0)
        except (TypeError, ValueError):
            pass
        try:
            usd += Decimal(str(row.get("usd") or "0"))
        except (InvalidOperation, ValueError):
            pass
    return {"calls": calls, "tokens": tokens, "usd": str(usd), "mock_calls": mock_calls}


def _shift_line(s: dict) -> str:
    line = f"{s['kind']} {s['start']:%m/%d %H:%M}~{s['end']:%m/%d %H:%M} KST ({s['hours']:.1f}시간)"
    if s["corrected"]:
        line += f" — 로깅 {s['logged_start']:%m/%d %H:%M} → 실제 {s['start']:%m/%d %H:%M} 보정"
    if s.get("capped"):
        line += f" — 로그 종료 {s['logged_end']:%m/%d %H:%M} → 최대 12시간 보정"
    return line


def build_weekly(now: datetime, *, calendar_rows=None, cards_snapshot=None, budget=None, usage_rows=None,
                 coverage=None, thresholds=(50, 80), paid_allowed: bool = False,
                 sample_sources: list[str] | None = None, show_titles: bool = False,
                 signals=None, free_plan=None, signals_error: str | None = None, env=None) -> dict:
    """주간 요약을 한 통으로 조립한다(네트워크 0).

    usage_rows=None 은 '토큰 사용 로그 파일 없음'을 뜻한다(0회로 지어내지 않는다).
    coverage=(시작, 끝)는 캘린더를 조회한 범위다 — 지난 7일 근무시간과 '다음 주 3교대'가
    그 범위 안에 들어올 때만 합계를 내고, 아니면 일부만 보인다고 밝힌다.
    """
    now = _kst(now)
    start = now - timedelta(days=7)
    plan = shifts.plan(calendar_rows, now, coverage=coverage) if calendar_rows is not None else None
    cards_note = None
    if cards_snapshot is not None:
        if not isinstance(cards_snapshot, dict):
            raise daily_digest.DigestInputError("cards_snapshot: 객체가 필요합니다")
        snapshots.validate_cards(cards_snapshot, now=now)       # 화이트리스트 검증 — 실패 시 SnapshotError
        as_of_raw = cards_snapshot.get("as_of")
        if as_of_raw is not None:
            try:
                at = datetime.fromisoformat(str(as_of_raw).replace("Z", "+00:00"))
            except ValueError:
                at = None
            if at is not None:
                if at.tzinfo is None:
                    at = at.replace(tzinfo=KST)
                if at.astimezone(KST) > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
                    cards_note = "카드 스냅샷 as_of 가 미래 시각 — 쓰지 않음"
                    cards_snapshot = None
    cards = daily_digest.card_summary(cards_snapshot, now) if cards_snapshot is not None else None
    api = (daily_digest.api_section(budget, None, thresholds=thresholds, paid_allowed=paid_allowed, today=now.date())
           if budget is not None else None)

    warnings: list[str] = []
    sections: list[dict] = []

    # ① 지난 7일 — 시간 표시가 있는 로그에서만
    last_lines = []
    if usage_rows is None:
        last_lines.append("토큰 사용 로그 파일 없음 — 지난 7일 사용량 계산 불가")
    else:
        usage = usage_summary(usage_rows, start, now)
        line = f"토큰 사용 로그 {usage['calls']}회 · {usage['tokens']:,} tok · USD {usage['usd']}"
        if usage["mock_calls"]:
            line += f" (모의 호출 {usage['mock_calls']}회 제외)"
        last_lines.append(line)
        if usage["calls"] == 0 and usage["mock_calls"]:
            last_lines.append("실제(비모의) 호출 기록 없음 — 모의 호출은 합계에서 제외")
    if plan is None:
        last_lines.append("캘린더 없음 — 지난 7일 근무시간 계산 불가")
    else:
        fatigue = plan["fatigue"]
        if fatigue.get("weekly_ready"):
            last_lines.append(f"지난 7일 근무 {fatigue['weekly_hours']:.1f}시간 (겹침 합집합 · 조회 범위 검증)")
        else:
            last_lines.append(f"지난 7일 근무시간: {fatigue.get('weekly_note') or '계산 불가'}")
    sections.append({"id": "last_week", "title": "지난 7일 (로그 기준)", "lines": last_lines})

    # ② 카드·고정비 — 현재 스냅샷 기준(과거 실적이라고 부르지 않는다)
    card_lines = []
    if cards_note:
        card_lines.append(cards_note)
    if cards is None or not cards.get("provided"):
        card_lines.append("카드·고정비 스냅샷 없음 — 건너뜀")
    else:
        as_of = cards.get("as_of")
        card_lines.append(f"현재 스냅샷 기준 · as_of {as_of:%m/%d %H:%M}" if as_of else "현재 스냅샷 기준")
        card_lines += daily_digest._card_lines(cards)
        warnings += list(cards.get("warnings") or [])
    sections.append({"id": "cards", "title": "카드·고정비 (현재 스냅샷 기준)", "lines": card_lines})

    # ③ 예산 — 오늘 기준
    api_lines = []
    if api is None:
        api_lines.append("예산 스냅샷 없음 — 건너뜀")
    else:
        api_lines += api["warnings"] + api["lines"]
        warnings += list(api["warnings"])
    sections.append({"id": "api", "title": "예산 (오늘 기준)", "lines": api_lines})

    # ③-b 시그널 (v22) — 일요일 21:00 투자 브리핑 연계: 신선·검증 항목만 + 출처 링크 + 주의 문구
    sig_block = None
    if signals is not None or signals_error:
        sig_block = daily_digest.signal_lines(signals, now, limit=8, env=env, signals_error=signals_error)
        sig_lines = sig_block["lines"] + ["⚠ 신선도·형식 검증은 자동 검사 기준 — 출처 내용의 사실 여부는 직접 확인하세요"]
        sections.append({"id": "signals", "title": "환율·반도체·정책 시그널 (투자 브리핑)", "lines": sig_lines})
        warnings += list(sig_block["warnings"])

    # ③-c Slack 무료 플랜 상태 줄 (v22 · v24: 아카이브 검증 X/Y · 앱 수 안내 포함 요약)
    if free_plan is not None:
        if free_plan.get("lines"):
            fp_lines: list[str] = list(free_plan["lines"])          # v24 free_plan_summary — D-day + 아카이브 X/Y + 앱 수
        elif free_plan.get("transitioned"):
            fp_lines = [f"이미 무료 플랜으로 전환됨 · 전환일 {str(free_plan.get('transition'))[:10]} · "
                        f"90일 경계 {str(free_plan.get('boundary'))[:10]}"]
        elif free_plan.get("days_left") is not None:
            fp_lines = [f"D-{free_plan['days_left']} · 전환 {str(free_plan.get('transition'))[:10]} 00:00 KST · "
                        f"90일 경계 {str(free_plan.get('boundary'))[:10]} (그 전 메시지는 로컬 아카이브에만)"]
        else:
            fp_lines = ["무료 플랜 전환일 미지정 (SLACK_FREE_PLAN_DATE)"]
        for warning in (free_plan.get("warnings") or [])[:2]:
            fp_lines.append(f"⚠ {warning}")
        sections.append({"id": "free_plan", "title": "Slack 무료 플랜", "lines": fp_lines})

    # ④ 다음 주 3교대 (향후 7일) — 조회 범위가 7일을 다 덮을 때만 합계를 낸다
    next_lines = []
    if plan is None:
        next_lines.append("캘린더 없음 — 다음 주 근무 계산 불가")
    else:
        week = plan["week"]
        covers_next = False
        horizon_hours = None
        if coverage is not None:
            try:
                cov_start, cov_end = coverage
                cov_start, cov_end = _kst(cov_start), _kst(cov_end)
                # 시작·종료 양쪽 경계: 조회가 지금보다 뒤에서 시작하거나 7일 뒤까지 닿지 않으면 '일부'다
                covers_next = (cov_start <= now + timedelta(minutes=FUTURE_SKEW_MINUTES)
                               and cov_end >= now + timedelta(days=7))
                horizon_hours = max(0.0, (cov_end - now).total_seconds() / 3600)
            except (TypeError, ValueError):
                covers_next = False
        listed = [_shift_line(s) for s in week]
        if not covers_next:
            if horizon_hours is not None:
                next_lines.append(f"⚠ 캘린더 조회 범위가 앞으로 {horizon_hours:.0f}시간까지만 덮어요 — "
                                  "다음 주 3교대가 일부만 보일 수 있음(전체 7일 합계 없음)")
            else:
                next_lines.append("⚠ 캘린더 조회 범위(coverage) 미지정 — 다음 주 3교대가 일부만 보일 수 있음(전체 7일 합계 없음)")
            next_lines += listed or ["조회 범위 안에 예정된 근무 없음"]
        elif not week:
            next_lines.append("향후 7일 예정된 근무 없음")
        else:
            next_lines = listed
            intervals = shifts.merge_intervals(week)
            total = shifts.hours_in(intervals, now, now + timedelta(days=7))
            next_lines.append(f"합계 {len(week)}교대 · {total:.1f}시간 (캘린더에 잡힌 근무 · 겹침 합집합)")
    sections.append({"id": "next_week", "title": "다음 주 3교대 (향후 7일)", "lines": next_lines})

    # ⑤ 다음 주 챙길 것
    todo = []
    if cards is not None and cards.get("provided"):
        for c in cards.get("cards") or []:
            if c.get("deadline") and c.get("remaining_to_target"):
                days = c.get("days_to_deadline")
                if days is not None and 0 <= days <= 7:
                    todo.append(f"{c['name']} 실적 마감 {c['deadline'][5:].replace('-', '/')} (D-{days}) — "
                                f"{c['remaining_to_target']:,}원 남음")
        for f in cards.get("fixed_costs") or []:
            todo.append(f"{f['name']} {f['amount']:,}원 · {f['due']:%m/%d} · "
                        + ("자동납부" if f["autopay"] else "수동 납부"))
        for f in cards.get("overdue_fixed_costs") or []:
            todo.append(f"⚠ {f['name']} {f['amount']:,}원 납부일({f['due']:%m/%d}) 경과")
    # v17 — 다음 주 3교대와 겹치는 일반 일정(근무 충돌). 일정 제목은 스냅샷에서 이미 익명화('일정')돼 있다.
    clashes: list[dict] = []
    if calendar_rows is not None:
        try:
            clashes = shifts.conflicts(calendar_rows, now)
        except (KeyError, TypeError, ValueError):
            clashes = []
        for c in clashes[:CLASH_LIMIT]:
            title = c["title"] if show_titles else ANON_EVENT_TITLE
            todo.append(f"⚠ 근무 충돌: {c['start']:%m/%d %H:%M}~{c['end']:%m/%d %H:%M} {title} "
                        f"({', '.join(c['kinds'])} 근무와 겹침)")
        if len(clashes) > CLASH_LIMIT:
            todo.append(f"⚠ 근무 충돌 외 {len(clashes) - CLASH_LIMIT}건")
    if api is not None:
        todo += api["warnings"]
    sections.append({"id": "todo", "title": "다음 주 챙길 것", "lines": todo or ["없음"]})

    title = f"주간 브리핑 · {now:%m/%d %H:%M} KST"
    return {
        "schema": SCHEMA, "generated_at": now.isoformat(), "title": title,
        "window": {"from": start.isoformat(), "to": now.isoformat()},
        "sections": sections, "warnings": warnings, "sample_sources": list(sample_sources or []),
    }


def render_markdown(weekly: dict) -> str:
    lines = [f"# {_safe(weekly['title'])}", ""]
    if weekly.get("sample_sources"):
        lines.append(f"> 샘플 데이터 사용: {_safe(', '.join(weekly['sample_sources']))} (실제 개인정보 아님)")
        lines.append("")
    if weekly.get("warnings"):
        lines.append("**한눈에 경고**")
        lines += [f"- {_safe(w)}" for w in weekly["warnings"]]
        lines.append("")
    for sec in weekly["sections"]:
        lines.append(f"## {_safe(sec['title'])}")
        lines += [f"- {_safe(line)}" for line in sec["lines"]] or ["- 없음"]
        lines.append("")
    lines.append(f"_생성 {weekly['generated_at']} · 외부 호출 0_")
    return "\n".join(lines) + "\n"


def render_slack_blocks(weekly: dict) -> dict:
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": _safe(weekly["title"])[:150]}}]
    if weekly.get("sample_sources"):
        note = _safe("샘플 데이터 사용: " + ", ".join(weekly["sample_sources"]) + " (실제 개인정보 아님)")
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    if weekly.get("warnings"):
        warn = "\n".join(f"• {_safe(w)}" for w in weekly["warnings"])[:SLACK_SECTION_LIMIT]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*한눈에 경고*\n{warn}"}})
    for sec in weekly["sections"]:
        body = f"*{_safe(sec['title'])}*\n" + ("\n".join(_safe(line) for line in sec["lines"]) or "없음")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": body[:SLACK_SECTION_LIMIT]}})
    sample_mark = " [샘플 데이터]" if weekly.get("sample_sources") else ""
    plain = weekly["title"] + sample_mark + "\n" + "\n".join(
        f"[{sec['title']}] " + " / ".join(sec["lines"][:2]) for sec in weekly["sections"]
    )
    return {"text": _safe(plain)[:SLACK_SECTION_LIMIT], "blocks": blocks}


def write_outputs(weekly: dict, out_dir: Path | str) -> dict:
    out = archive.ensure_safe_out(out_dir)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        out.chmod(0o700)
    except OSError:
        pass
    paths = {"markdown": out / "weekly.md", "json": out / "weekly.json", "slack_blocks": out / "weekly.slack.json"}
    archive._atomic_text(paths["markdown"], render_markdown(weekly))
    archive._atomic_text(paths["json"], json.dumps(weekly, ensure_ascii=False, indent=2, default=str))
    archive._atomic_text(paths["slack_blocks"], json.dumps(render_slack_blocks(weekly), ensure_ascii=False, indent=2))
    return {key: str(path) for key, path in paths.items()}


def load_json(path: Path | str):
    try:
        return json.loads(Path(path).read_text(encoding="utf8"))
    except OSError as exc:
        raise daily_digest.DigestInputError(f"{path}: 읽을 수 없습니다 ({type(exc).__name__})") from None
    except ValueError as exc:
        raise daily_digest.DigestInputError(f"{path}: JSON 이 아닙니다 ({exc})") from None


def sample_inputs(now: datetime) -> dict:
    """CLI 샘플 입력(가짜 · 실제 개인정보 아님). now 기준 상대 날짜로 만든다."""
    now = _kst(now)

    def _shift(summary: str, start: datetime, hours: float) -> dict:
        return {"summary": summary, "start": {"dateTime": start.isoformat()},
                "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}

    def _at(days: int, hour: int) -> datetime:
        day = (now + timedelta(days=days)).date()
        return datetime(day.year, day.month, day.day, hour, 0, tzinfo=KST)

    calendar = [
        _shift("데이", _at(-3, 8), 12),
        _shift("나이트", _at(-1, 8), 24),
        _shift("데이", _at(2, 8), 12),
        _shift("나이트", _at(5, 8), 24),
    ]
    cards = {
        "as_of": now.isoformat(),
        "cards": [
            {"name": "샘플카드A", "spend": 412000, "target": 500000, "rate": 0.05, "cap": 30000,
             "cashback_so_far": 12000, "deadline": (now.date() + timedelta(days=3)).isoformat()},
            {"name": "샘플카드B", "spend": 610000, "target": 600000, "rate": 0.03, "cap": 20000},
        ],
        "fixed_costs": [
            {"name": "통신요금(샘플)", "amount": 55000, "due": (now.date() + timedelta(days=1)).isoformat(),
             "autopay": True},
            {"name": "전기요금(샘플)", "amount": 43000, "due": (now.date() + timedelta(days=3)).isoformat(),
             "autopay": False},
        ],
    }
    budget = dict(daily_digest.SAMPLE_BUDGET, day=now.strftime("%Y-%m-%d"))
    usage_rows = [
        {"at": (now - timedelta(days=5)).isoformat(), "model": "fake/sample", "input": 1200, "output": 400, "usd": "0"},
        {"at": (now - timedelta(days=2)).isoformat(), "model": "fake/sample", "input": 800, "output": 200, "usd": "0"},
    ]
    return {"calendar_rows": calendar, "cards_snapshot": cards, "budget": budget, "usage_rows": usage_rows}
