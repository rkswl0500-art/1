"""알림 우선순위(P0/P1/P2)·조용한 시간(quiet hours)·중복 억제.

원칙:
  - 조용한 시간은 '일정'이 아니라 '실제 근무'에서 나온다. briefings.schedule 이
    나이트를 20:00 출근·최대 12시간(익일 08:00)으로 정규화한 근무 구간을 받는다.
      오피스·데이 근무일  : 23:00~07:00  (P0 만)
      나이트 근무 중      : 제한 없음     (P0·P1, P2 는 보류)
      나이트 퇴근 후      : 09:00~17:00  (P0 만)  ← 종료 08:00 기준 1시간 뒤부터 9시간
      휴무               : 23:00~07:00  (P0 만)
  - 캘린더를 못 읽었을 때는 '휴무'로 단정하지 않는다. 마지막으로 확인된 근무 일정
    (state.last_shifts)으로 같은 판정을 하고, 그것도 없으면 기본 조용한 시간만 쓴다.
  - QUIET_AUTO=0 이고 QUIET_START/END 가 비어 있으면 조용한 시간은 꺼져 있다
    (v4 동작 유지 — 기존 설치가 조용히 바뀌지 않게).
  - P0: 사용자가 직접 요청한 [상태]/[비용], 출근 브리핑, 예산 Kill-switch,
    실제 과금 의심 API 경고, 2시간 이내 임박 일정.
    P1: 예산 임계치 경고, API 한도 경고, 근무 충돌 일정, 중요 메일.
    P2: 일반 안건 토론 결과.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Iterable

KST = timezone(timedelta(hours=9))
ALL = ("P0", "P1", "P2")
DEFAULT_START = 23 * 60
DEFAULT_END = 7 * 60


def parse_hhmm(value: str) -> int:
    """'HH:MM' → 자정부터의 분. 잘못된 값은 ValueError('QUIET_...')."""
    text = (value or "").strip()
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError("quiet time must be HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("quiet time out of range")
    return hour * 60 + minute


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True, slots=True)
class QuietConfig:
    auto: bool = False
    start: int | None = None
    end: int | None = None

    @property
    def enabled(self) -> bool:
        return self.auto or (self.start is not None and self.end is not None)


def quiet_config(env) -> QuietConfig:
    """환경변수에서 조용한 시간 설정을 읽는다. 빈 값이면 꺼짐."""
    def flag(name: str) -> bool:
        raw = (env.get(name) or "0").strip().lower()
        if raw not in {"0", "1", "true", "false"}:
            raise ValueError(name)
        return raw in {"1", "true"}

    auto = flag("QUIET_AUTO")
    start_raw = (env.get("QUIET_START") or "").strip()
    end_raw = (env.get("QUIET_END") or "").strip()
    if bool(start_raw) != bool(end_raw):
        raise ValueError("QUIET_START and QUIET_END must be set together")
    start = parse_hhmm(start_raw) if start_raw else None
    end = parse_hhmm(end_raw) if end_raw else None
    return QuietConfig(auto=auto, start=start, end=end)


def priority(job: dict) -> str:
    """작업 하나의 알림 우선순위."""
    notice = job.get("notice")
    if notice in {"status", "tokens", "briefing", "digest_briefing", "urgent"}:
        return "P0"
    if notice == "api_alert":
        return "P0" if job.get("level") == "billing" else "P1"
    if notice == "budget":
        return "P1"
    if notice in {"breaker", "recovery", "proactive", "weekly_brief"}:
        # v22 — 능동 트리거가 지정한 우선순위가 있으면 그대로 쓴다(시그널 alert → P0, 기본은 P1).
        if notice == "proactive" and job.get("priority") in {"P0", "P1"}:
            return job["priority"]
        return "P1"
    if job.get("urgent"):
        return "P0"
    topic = job.get("topic") or ""
    if topic.startswith(("일정 ", "개인 메일", "예약", "결제", "API 한도")):
        return "P1"
    if topic.startswith("[실행]"):
        return "P1"
    return "P2"


def _in_window(minutes: int, start: int, end: int) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def normalize_shifts(shifts: Iterable[tuple[datetime, datetime, str]]) -> list[tuple[datetime, datetime, str]]:
    """KST 로 맞추고 중복을 없앤 근무 목록. 나이트 12시간 상한은 briefing.schedule 이 한다."""
    out: list[tuple[datetime, datetime, str]] = []
    for start, end, kind in shifts:
        out.append((start.astimezone(KST), end.astimezone(KST), kind))
    return sorted(set(out), key=lambda item: item[0])


def evaluate(now: datetime, shifts: list[tuple[datetime, datetime, str]], cfg: QuietConfig) -> dict:
    """지금 조용한 시간인지, 어떤 우선순위까지 보낼 수 있는지 돌려준다."""
    now = now.astimezone(KST)
    awake = {"quiet": False, "allowed": set(ALL), "reason": "awake"}
    if not cfg.auto:
        if not cfg.enabled:
            return {"quiet": False, "allowed": set(ALL), "reason": "off"}
        minutes = now.hour * 60 + now.minute
        if _in_window(minutes, cfg.start, cfg.end):
            return {"quiet": True, "allowed": {"P0"}, "reason": f"quiet {hhmm(cfg.start)}-{hhmm(cfg.end)}"}
        return awake

    start_min = cfg.start if cfg.start is not None else DEFAULT_START
    end_min = cfg.end if cfg.end is not None else DEFAULT_END
    nights = [(s, e) for s, e, kind in normalize_shifts(shifts) if kind == "나이트"]
    for start, end in nights:
        if start <= now < end:
            # 나이트 근무 중: P0·P1 은 바로, P2 는 보류(요약 전달)
            return {"quiet": True, "allowed": {"P0", "P1"}, "reason": "night_shift"}
    for _, end in nights:
        if end + timedelta(hours=1) <= now < end + timedelta(hours=9):
            return {"quiet": True, "allowed": {"P0"}, "reason": "post_night_sleep"}
    minutes = now.hour * 60 + now.minute
    if _in_window(minutes, start_min, end_min):
        return {"quiet": True, "allowed": {"P0"}, "reason": f"quiet {hhmm(start_min)}-{hhmm(end_min)}"}
    return awake


def shifts_from_state(state: dict) -> list[tuple[datetime, datetime, str]]:
    """state.last_shifts(문자열) → 정규화된 근무 목록. 깨진 값은 버린다."""
    out: list[tuple[datetime, datetime, str]] = []
    for item in state.get("last_shifts") or []:
        try:
            start, end, kind = item
            out.append((datetime.fromisoformat(start), datetime.fromisoformat(end), str(kind)))
        except (TypeError, ValueError):
            continue
    return out


def shifts_to_state(shifts: list[tuple[datetime, datetime, str]]) -> list[list[str]]:
    return [[start.astimezone(KST).isoformat(), end.astimezone(KST).isoformat(), kind] for start, end, kind in shifts]


def dedupe_ok(state: dict, key: str) -> bool:
    """같은 알림 키가 이미 기록돼 있으면 False (하루 1회·구간 1회 억제)."""
    return key not in (state.get("alert_keys") or {})


def remember(state: dict, key: str, now: datetime, keep_days: int = 14) -> None:
    seen = state.setdefault("alert_keys", {})
    seen[key] = now.astimezone(KST).isoformat()
    cutoff = now.astimezone(KST) - timedelta(days=keep_days)
    for old_key, value in list(seen.items()):
        try:
            if datetime.fromisoformat(value) < cutoff:
                del seen[old_key]
        except (TypeError, ValueError):
            del seen[old_key]


def digest(jobs: list[dict]) -> str:
    """조용한 시간 동안 보류된 알림을 한 건의 요약으로 묶는다. 자르지 않는다 — 나눠 보내는 건 호출자 몫."""
    lines = [f"*조용한 시간 보류 알림* {len(jobs)}건"]
    for job in jobs:
        body = job.get("body") or ""
        first = " ".join(body.split())[:200]
        lines.append(f"• {first}")
    return "\n".join(lines)


def urgent_notice(job: dict) -> str:
    """모델을 못 부를 때도 임박 일정(P0)을 규칙만으로 알리는 본문."""
    topic = " ".join((job.get("topic") or "").split())[:600]
    return "⏰ *임박 일정 알림* (모델 호출 없음 — 규칙 알림)\n" + escape(topic, quote=False)
