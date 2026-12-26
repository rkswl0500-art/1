"""v12 — 통합 출근 브리핑 입력 스냅샷 어댑터·검증기 (읽기 전용, 네트워크 0).

원본(raw) JSON 을 데몬·`--digest` 가 읽는 **최소 스냅샷** JSON 으로 바꾼다:

    raw-calendar.json → calendar.json   (이벤트마다 summary·start·end 만 — 참석자·장소·회의 URL·설명은 버림)
    raw-cards.json    → cards.json      (as_of·cards·fixed_costs, 각 항목은 허용 키만 — 카드번호·명의자·계좌·거래처·승인번호·메모 버림)
    raw-budget.json   → budget.json     (day·tokens·limit_tokens·usd·limit_usd·paused 만)

원칙
  - **화이트리스트만** 남긴다. 허용 목록에 없는 필드(중첩 객체 포함)는 세어서 보고하고 버린다.
  - 카드·고정비 이름은 **별칭만** — 4자리 이상 연속 숫자·마스킹(`*`)·이메일 모양은 개인정보로 보고 거부한다.
  - 출력은 v10 `daily_digest.write_outputs` 와 같은 보호를 쓴다: `archive.ensure_safe_out`
    (Git 저장소 안이면 .gitignore 된 경로만) · 0600 파일 · 0700 폴더 · 원자적 쓰기.
  - 만들거나 검증한 스냅샷은 `daily_digest` 의 기존 검증기(`shift_plan`·`card_summary`·`api_section`)로 확인한다.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import archive, daily_digest, signals
from .watchers.calendar import KST, PAST_DAYS, SHIFT

SCHEMA = 1
RAW_FILES = {"calendar": "raw-calendar.json", "cards": "raw-cards.json", "budget": "raw-budget.json",
             "signals": "raw-signals.json"}
SNAPSHOT_FILES = {"calendar": "calendar.json", "cards": "cards.json", "budget": "budget.json",
                 "signals": "signals.json"}
#: v20 — 있으면 검증하는 선택 스냅샷(없어도 오류·missing 아님).
OPTIONAL_SNAPSHOTS = ("signals",)
CARD_KEYS = ("name", "spend", "target", "rate", "cap", "cashback_so_far", "deadline", "observed_at")
FIXED_KEYS = ("name", "amount", "due", "autopay", "observed_at")
BUDGET_KEYS = ("day", "tokens", "limit_tokens", "usd", "limit_usd", "paused")
CALENDAR_ROW_KEYS = ("summary", "start", "end")
#: 근무(오피스·데이·나이트)가 아닌 일정은 제목을 이 말로 바꾼다 — 이름·장소·회의 URL 이 제목에 섮여 오는 것을 막는다.
ANON_TITLE = "일정"
_SENSITIVE_NAME = re.compile(r"(\d{4,}|\*|@|://)")


class SnapshotError(ValueError):
    """원본이 스냅샷으로 바꿀 수 없거나 검증에 실패했을 때(개인정보로 보이는 값 포함)."""


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _alias(value, field: str, *, limit: int = 60) -> str:
    """카드·고정비 이름(별칭). 문자열만 받고, 숫자 4자리 이상·마스킹·이메일·URL 모양은 개인정보로 보고 거부한다."""
    if not isinstance(value, str):
        raise SnapshotError(f"{field}: 문자열 별칭만 허용합니다 ({type(value).__name__})")
    name = " ".join(value.split())[:limit]
    if not name:
        raise SnapshotError(f"{field}: 비어 있습니다")
    if _SENSITIVE_NAME.search(name):
        raise SnapshotError(f"{field}: 별칭만 쓰세요 (숫자 4자리 이상·*·@·:// 는 개인정보로 보고 거부)")
    return name


def _dropped(obj: dict, allowed: tuple[str, ...], field: str, dropped: list[str]) -> dict:
    for key in obj:
        if key not in allowed:
            dropped.append(f"{field}.{key}")
    return {k: obj[k] for k in allowed if k in obj}


# ── 캘린더 ───────────────────────────────────────────────────────────────────
def _event_rows(raw) -> list:
    """gog `--results-only`/`--json` 래퍼, Google `items`, 또는 순수 목록에서 이벤트 목록을 꺼낸다."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in ("items", "result", "events"):
            if isinstance(raw.get(key), list):
                return raw[key]
        data = raw.get("data")
        if isinstance(data, dict):
            return _event_rows(data)
    raise SnapshotError("calendar: 이벤트 목록(list) 또는 {'items': [...]} 가 필요합니다")


# v18 — 원본 시각과 정규화된 근무 시각의 차이(나이트 08:00 로깅 → 20:00 보정 등)를 흡수하는 여유.
# 데몬의 calendar.query_range 와 같은 ±24시간 여유를 스냅샷 필터에도 둔다 — 원본 시각으로만 자르면
# 경계에 걸친 나이트(원본이 범위 시작보다 13시간 앞섬)가 스냅샷 단계에서 다시 빠진다.
CALENDAR_QUERY_MARGIN_HOURS = 24


def sanitize_calendar(raw, *, now: datetime | None = None, past_hours: int = PAST_DAYS * 24,
                      future_days: int = 8,
                      margin_hours: int = CALENDAR_QUERY_MARGIN_HOURS,
                      window_hours: int | None = None) -> tuple[list[dict], list[str]]:
    """원본 캘린더 이벤트 → `[{summary, start, end}]` 만 남긴 목록(시간순).

    v17 — 창을 데몬과 같은 7일(과거 168시간 · 미래 8일)로 넓혔다. 과거 7일을 남겨야 주간 브리핑의
    '지난 7일 근무시간'이 조회 범위와 같은 데이터로 계산된다.
    v18 — 필터 경계에 ±`margin_hours`(기본 24시간) 여유를 둔다. 원본 시각으로만 자르면 v17 이 확보한
    나이트 보정 여유가 스냅샷 단계에서 다시 사라진다 — 실제 근무 구간 자르기는 정규화 뒤 coverage 로 한다.
    `window_hours` 를 주면 미래 보존 범위가 `now + window_hours`(+여유)가 된다(기본 168시간 설정이면
    기존 `future_days=8` = 192시간과 같은 8일 + 24시간 여유).
    """
    now = _now(now)
    rows = _event_rows(raw)
    dropped: list[str] = []
    out: list[dict] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SnapshotError(f"calendar[{idx}]: 객체가 필요합니다")
        _dropped(row, CALENDAR_ROW_KEYS + ("status",), f"calendar[{idx}]", dropped)
        if row.get("status") == "cancelled":
            continue
        raw_title = row.get("summary")
        if raw_title is None:
            continue
        if not isinstance(raw_title, str):
            raise SnapshotError(f"calendar[{idx}].summary: 문자열이 필요합니다 ({type(raw_title).__name__})")
        title_clean = " ".join(raw_title.split())[:120]
        if not title_clean:
            continue
        shift = SHIFT.fullmatch(title_clean)
        if shift:
            title = shift[1]                         # 오피스·데이·나이트 교대 이름만 남긴다
        else:
            title = ANON_TITLE                       # 근무 외 일정 제목은 기본 익명화(이름·회의 URL 차단)
            dropped.append(f"calendar[{idx}].summary(익명화)")
        start, end = row.get("start"), row.get("end")
        if not isinstance(start, dict) or not isinstance(end, dict):
            raise SnapshotError(f"calendar[{idx}]: start/end 객체가 필요합니다")
        bounds = {}
        for label, value in (("start", start), ("end", end)):
            if isinstance(value.get("dateTime"), str):
                try:
                    dt = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
                except ValueError:
                    raise SnapshotError(f"calendar[{idx}].{label}.dateTime: ISO 시각이 아닙니다") from None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=KST)
                bounds[label] = (dt.astimezone(KST), {"dateTime": dt.astimezone(KST).isoformat()})
            elif isinstance(value.get("date"), str):
                try:
                    day = date.fromisoformat(value["date"])
                except ValueError:
                    raise SnapshotError(f"calendar[{idx}].{label}.date: YYYY-MM-DD 가 아닙니다") from None
                bounds[label] = (datetime(day.year, day.month, day.day, tzinfo=KST), {"date": day.isoformat()})
            else:
                raise SnapshotError(f"calendar[{idx}].{label}: dateTime 또는 date 가 필요합니다")
        start_dt, start_val = bounds["start"]
        end_dt, end_val = bounds["end"]
        if end_dt <= start_dt:
            continue
        future_end = (now + timedelta(hours=window_hours) if window_hours is not None
                      else now + timedelta(days=future_days))
        if (end_dt <= now - timedelta(hours=past_hours + margin_hours)
                or start_dt >= future_end + timedelta(hours=margin_hours)):
            continue
        out.append({"summary": title, "start": start_val, "end": end_val})
    out.sort(key=lambda r: r["start"].get("dateTime") or r["start"]["date"])
    return out, sorted(set(dropped))


def _bound_dt(value: dict, field: str) -> datetime:
    """calendar start/end 경계를 엄격하게 해석한다(허용 키 dateTime|date 중 정확히 하나, 올바른 형식)."""
    if isinstance(value.get("dateTime"), str):
        try:
            dt = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
        except ValueError:
            raise SnapshotError(f"{field}.dateTime: ISO 시각이 아닙니다") from None
        return (dt if dt.tzinfo else dt.replace(tzinfo=KST)).astimezone(KST)
    try:
        day = date.fromisoformat(value["date"])
    except (KeyError, TypeError, ValueError):
        raise SnapshotError(f"{field}: dateTime 또는 date 가 필요합니다") from None
    return datetime(day.year, day.month, day.day, tzinfo=KST)


def validate_calendar(rows, *, now: datetime | None = None) -> dict:
    """calendar.json 검증 — 목록 모양·허용 키만·근무 외 제목 익명화·시간 형식/순서·`daily_digest.shift_plan` 통과."""
    now = _now(now)
    if not isinstance(rows, list):
        raise SnapshotError("calendar: 목록(list)이 필요합니다")
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SnapshotError(f"calendar[{idx}]: 객체가 필요합니다")
        extra = [k for k in row if k not in CALENDAR_ROW_KEYS]
        if extra:
            raise SnapshotError(f"calendar[{idx}]: 화이트리스트 밖 필드 {', '.join(sorted(extra))}")
        title = row.get("summary")
        if not isinstance(title, str) or not title.strip():
            raise SnapshotError(f"calendar[{idx}].summary: 문자열이 필요합니다")
        title_clean = " ".join(title.split())
        if not SHIFT.fullmatch(title_clean) and title_clean != ANON_TITLE:
            raise SnapshotError(f"calendar[{idx}].summary: 근무 외 일정 제목은 '{ANON_TITLE}' 으로 익명화하세요")
        bounds = {}
        for label in ("start", "end"):
            value = row.get(label)
            if not isinstance(value, dict):
                raise SnapshotError(f"calendar[{idx}].{label}: 객체가 필요합니다")
            nested = [k for k in value if k not in ("dateTime", "date")]
            if nested:
                raise SnapshotError(f"calendar[{idx}].{label}: 화이트리스트 밖 필드 {', '.join(sorted(nested))}")
            present = [k for k in value if k in ("dateTime", "date")]
            if len(present) != 1:
                raise SnapshotError(f"calendar[{idx}].{label}: dateTime 또는 date 중 하나가 필요합니다")
            if not isinstance(value[present[0]], str):
                raise SnapshotError(f"calendar[{idx}].{label}.{present[0]}: 문자열이 필요합니다")
            bounds[label] = _bound_dt(value, f"calendar[{idx}].{label}")
        if bounds["end"] <= bounds["start"]:
            raise SnapshotError(f"calendar[{idx}]: end 가 start 보다 빠르거나 같습니다")
    plan = daily_digest.shift_plan(rows, now)
    return {"rows": len(rows), "due": plan.get("due"), "next": plan["next"]["kind"] if plan.get("next") else None}


# ── 카드·고정비 ──────────────────────────────────────────────────────────────
def _deadline(value, field: str) -> str:
    """카드 실적 마감일(선택) — YYYY-MM-DD 문자열만. 다른 모양은 거부한다."""
    if not isinstance(value, str):
        raise SnapshotError(f"{field}: YYYY-MM-DD 문자열이 필요합니다")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise SnapshotError(f"{field}: YYYY-MM-DD 형식이 아닙니다") from None
    return value


def _observed_at(value, field: str) -> str:
    """항목별 관측 시각(선택, v25) — ISO 8601 문자열만. 다른 모양은 거부한다."""
    if not isinstance(value, str) or not value.strip():
        raise SnapshotError(f"{field}: ISO 8601 시각 문자열이 필요합니다")
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SnapshotError(f"{field}: ISO 8601 시각이 아닙니다") from None
    if at.tzinfo is None:
        raise SnapshotError(f"{field}: 시간대가 있는 ISO 8601 시각이 필요합니다")
    return value


def _number_like(value, field: str):
    if isinstance(value, bool) or value is None:
        raise SnapshotError(f"{field}: 숫자가 필요합니다")
    if isinstance(value, str):
        try:
            Decimal(value.replace(",", "").strip())
        except (InvalidOperation, ValueError):
            raise SnapshotError(f"{field}: 숫자가 아닙니다") from None
        return value.replace(",", "").strip()
    if isinstance(value, (int, float, Decimal)):
        return value
    raise SnapshotError(f"{field}: 숫자가 아닙니다")


def sanitize_cards(raw) -> tuple[dict, list[str]]:
    """원본 카드 스냅샷 → 허용 키만 남긴다(cards·fixed_costs 항목도 화이트리스트)."""
    if not isinstance(raw, dict):
        raise SnapshotError("cards: 객체가 필요합니다")
    dropped: list[str] = []
    top = _dropped(raw, ("as_of", "cards", "fixed_costs"), "cards", dropped)
    out: dict = {}
    if top.get("as_of") is not None:
        out["as_of"] = top["as_of"]
    cards_in = top.get("cards", [])
    fixed_in = top.get("fixed_costs", [])
    if not isinstance(cards_in, list):
        raise SnapshotError("cards.cards: 목록(list)이 필요합니다")
    if not isinstance(fixed_in, list):
        raise SnapshotError("cards.fixed_costs: 목록(list)이 필요합니다")
    cards_out = []
    for idx, item in enumerate(cards_in):
        if not isinstance(item, dict):
            raise SnapshotError(f"cards[{idx}]: 객체가 필요합니다")
        kept = _dropped(item, CARD_KEYS, f"cards[{idx}]", dropped)
        entry = {"name": _alias(kept.get("name"), f"cards[{idx}].name")}
        entry["spend"] = _number_like(kept.get("spend"), f"cards[{idx}].spend")
        for key in ("target", "rate", "cap", "cashback_so_far"):
            if kept.get(key) is not None:
                entry[key] = _number_like(kept[key], f"cards[{idx}].{key}")
        if kept.get("deadline") is not None:
            entry["deadline"] = _deadline(kept["deadline"], f"cards[{idx}].deadline")
        if kept.get("observed_at") is not None:
            entry["observed_at"] = _observed_at(kept["observed_at"], f"cards[{idx}].observed_at")
        cards_out.append(entry)
    fixed_out = []
    for idx, item in enumerate(fixed_in):
        if not isinstance(item, dict):
            raise SnapshotError(f"fixed_costs[{idx}]: 객체가 필요합니다")
        kept = _dropped(item, FIXED_KEYS, f"fixed_costs[{idx}]", dropped)
        entry = {"name": _alias(kept.get("name"), f"fixed_costs[{idx}].name")}
        entry["amount"] = _number_like(kept.get("amount"), f"fixed_costs[{idx}].amount")
        entry["due"] = kept.get("due")
        entry["autopay"] = kept.get("autopay", False)
        if kept.get("observed_at") is not None:
            entry["observed_at"] = _observed_at(kept["observed_at"], f"fixed_costs[{idx}].observed_at")
        fixed_out.append(entry)
    out["cards"] = cards_out
    out["fixed_costs"] = fixed_out
    return out, sorted(set(dropped))


def validate_cards(snapshot, *, now: datetime | None = None) -> dict:
    """cards.json 검증 — 허용 키만(화이트리스트 밖은 개인정보 위험으로 거부) + `daily_digest.card_summary` 통과."""
    now = _now(now)
    if not isinstance(snapshot, dict):
        raise SnapshotError("cards: 객체가 필요합니다")
    extra = [k for k in snapshot if k not in ("as_of", "cards", "fixed_costs")]
    if extra:
        raise SnapshotError(f"cards: 화이트리스트 밖 필드 {', '.join(sorted(extra))}")
    for idx, item in enumerate(snapshot.get("cards", []) or []):
        if not isinstance(item, dict):
            raise SnapshotError(f"cards[{idx}]: 객체가 필요합니다")
        extra = [k for k in item if k not in CARD_KEYS]
        if extra:
            raise SnapshotError(f"cards[{idx}]: 화이트리스트 밖 필드 {', '.join(sorted(extra))}")
        _alias(item.get("name"), f"cards[{idx}].name")
        if item.get("deadline") is not None:
            _deadline(item["deadline"], f"cards[{idx}].deadline")
        if item.get("observed_at") is not None:
            _observed_at(item["observed_at"], f"cards[{idx}].observed_at")
    for idx, item in enumerate(snapshot.get("fixed_costs", []) or []):
        if not isinstance(item, dict):
            raise SnapshotError(f"fixed_costs[{idx}]: 객체가 필요합니다")
        extra = [k for k in item if k not in FIXED_KEYS]
        if extra:
            raise SnapshotError(f"fixed_costs[{idx}]: 화이트리스트 밖 필드 {', '.join(sorted(extra))}")
        _alias(item.get("name"), f"fixed_costs[{idx}].name")
        if item.get("observed_at") is not None:
            _observed_at(item["observed_at"], f"fixed_costs[{idx}].observed_at")
    summary = daily_digest.card_summary(snapshot, now)
    return {"cards": len(summary["cards"]), "fixed_costs": len(summary["fixed_costs"]),
            "as_of": summary["as_of"].isoformat() if summary.get("as_of") else None}


# ── 예산 ─────────────────────────────────────────────────────────────────────
def sanitize_budget(raw, *, limit_tokens=None, limit_usd=None) -> tuple[dict, list[str]]:
    """원본 예산(예: state/budget.json) → budget.json. 한도가 없으면 인자로 채운다."""
    if not isinstance(raw, dict):
        raise SnapshotError("budget: 객체가 필요합니다")
    dropped: list[str] = []
    kept = _dropped(raw, BUDGET_KEYS, "budget", dropped)
    out = dict(kept)
    if out.get("limit_tokens") is None and limit_tokens is not None:
        out["limit_tokens"] = limit_tokens
    if out.get("limit_usd") is None and limit_usd is not None:
        out["limit_usd"] = limit_usd
    out.setdefault("paused", False)
    return {k: out[k] for k in BUDGET_KEYS if k in out}, sorted(set(dropped))


def validate_budget(snapshot, *, now: datetime | None = None) -> dict:
    """budget.json 검증 — 허용 키만 + `daily_digest.api_section` 통과(오래된 날짜는 경고로 남긴다)."""
    now = _now(now)
    if not isinstance(snapshot, dict):
        raise SnapshotError("budget: 객체가 필요합니다")
    extra = [k for k in snapshot if k not in BUDGET_KEYS]
    if extra:
        raise SnapshotError(f"budget: 화이트리스트 밖 필드 {', '.join(sorted(extra))}")
    sec = daily_digest.api_section(snapshot, None, today=now.date())
    return {"warnings": sec["warnings"]}


# ── 시그널 (v20) ──────────────────────────────────────────────────────────────
def sanitize_signals(raw, *, now: datetime | None = None, env=None,
                     previous: dict | None = None) -> tuple[dict, list[str]]:
    """원본 시그널 피드(raw-signals.json 모양) → 검증된 signals 스냅샷(신선·검증 레코드만).

    오래됨·형식 오류·출처/URL 없음·모순 항목은 signals 가 아니라 quarantined 로 가고 버린 목록으로 보고한다.
    """
    now = _now(now)
    try:
        snap = signals.build_snapshot([("fixture", raw)], now=now, env=env, previous=previous)
    except signals.SignalError as exc:
        raise SnapshotError(f"signals: {exc}") from None
    dropped = [f"{q.get('id') or q.get('index')}:{q.get('reason')}" for q in snap.get("quarantined") or []]
    return snap, dropped


def validate_signals_snapshot(data, *, now: datetime | None = None, env=None) -> dict:
    """signals.json 검증 — 구조 오류는 SnapshotError, 오래된 레코드는 경고로 남긴다."""
    now = _now(now)
    try:
        return signals.validate_signals(data, now=now, env=env)
    except signals.SignalError as exc:
        raise SnapshotError(f"signals: {exc}") from None


# ── 읽기·쓰기·검증 ────────────────────────────────────────────────────────────
def _read(path: Path, label: str):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except OSError as exc:
        raise SnapshotError(f"{label}: 읽을 수 없습니다 ({type(exc).__name__})") from None
    except ValueError as exc:
        raise SnapshotError(f"{label}: JSON 이 아닙니다 ({exc})") from None


def _write(path: Path, data) -> None:
    """archive._atomic_text(고유 임시 파일 O_EXCL · 0600 · 원자적 교체)로 쓴다. Git 저장소 안이면 무시된 경로만."""
    out = archive.ensure_safe_out(path.parent)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        out.chmod(0o700)
    except OSError:
        pass
    archive._atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def validate_snapshots(directory: Path | str, *, now: datetime | None = None, env=None) -> dict:
    """폴더의 calendar.json·cards.json·budget.json(+선택 signals.json)을 읽어 검증한다(없는 파일은 건너뜀)."""
    now = _now(now)
    base = Path(directory)
    if not base.is_dir():
        raise SnapshotError(f"스냅샷 폴더가 없습니다: {base}")
    report: dict = {"ok": True, "dir": str(base), "now": now.isoformat(), "checked": [], "missing": [],
                    "errors": [], "warnings": [], "summaries": {}}
    validators = {"calendar": validate_calendar, "cards": validate_cards, "budget": validate_budget,
                  "signals": validate_signals_snapshot}
    for name, filename in SNAPSHOT_FILES.items():
        path = base / filename
        if not path.is_file():
            if name in OPTIONAL_SNAPSHOTS:            # signals.json 은 없어도 'missing' 으로 세지 않는다
                continue
            report["missing"].append(filename)
            continue
        try:
            data = _read(path, filename)
            summary = (validators[name](data, now=now, env=env) if name in OPTIONAL_SNAPSHOTS
                       else validators[name](data, now=now))
            report["checked"].append(filename)
            report["summaries"][name] = summary
            report["warnings"] += summary.get("warnings", [])
        except (SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
            report["ok"] = False
            report["errors"].append(f"{filename}: {exc}")
    if not report["checked"]:
        report["ok"] = False
        report["errors"].append("검증할 스냅샷 파일이 없습니다 (calendar.json · cards.json · budget.json)")
    return report


def build_snapshots(src_dir: Path | str, out_dir: Path | str, *, now: datetime | None = None,
                    limit_tokens=None, limit_usd=None, calendar_window_hours: int | None = None,
                    env=None) -> dict:
    """raw-*.json → 스냅샷 JSON. **모든 입력을 먼저 검증**하고, 오류가 하나라도 있으면 하나도 쓰지 않는다.

    기존 스냅샷 파일은 전부 통과했을 때만 원자적으로 교체된다 — 부분 저장으로 기존 파일이 바뀌지 않는다.
    """
    now = _now(now)
    src, out = Path(src_dir), Path(out_dir)
    if not src.is_dir():
        raise SnapshotError(f"원본 폴더가 없습니다: {src}")
    pending: dict[str, object] = {}              # name -> validated snapshot data
    dropped: dict[str, list[str]] = {}
    errors: list[str] = []
    for name, raw_name in RAW_FILES.items():
        raw_path = src / raw_name
        if not raw_path.is_file():
            continue
        try:
            raw = _read(raw_path, raw_name)
            if name == "calendar":
                data, dropped_fields = sanitize_calendar(raw, now=now, window_hours=calendar_window_hours)
                validator = validate_calendar
            elif name == "cards":
                data, dropped_fields = sanitize_cards(raw)
                validator = validate_cards
            elif name == "signals":
                previous = None
                existing = out / SNAPSHOT_FILES["signals"]
                if existing.is_file():
                    try:
                        previous = signals.read_snapshot(existing)   # 델타 계산용 — 깨졌으면 쓰지 않음
                    except signals.SignalError:
                        previous = None
                data, dropped_fields = sanitize_signals(raw, now=now, env=env, previous=previous)
                validator = validate_signals_snapshot
            else:
                data, dropped_fields = sanitize_budget(raw, limit_tokens=limit_tokens, limit_usd=limit_usd)
                validator = validate_budget
            if name == "signals":
                validator(data, now=now, env=env)        # 쓰기 전에 전부 검증
            else:
                validator(data, now=now)
            pending[name] = data
            dropped[name] = dropped_fields
        except (SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
            errors.append(f"{raw_name}: {exc}")
    built: list[str] = []
    files: dict[str, str] = {}
    validators = {"calendar": validate_calendar, "cards": validate_cards, "budget": validate_budget,
                  "signals": validate_signals_snapshot}
    # 쓰기 전에 바뀌지 않을 **기존** 스냅샷까지 포함해 최종 상태를 검증한다 —
    # 기존 파일이 깨져 있으면 하나도 쓰지 않고 기존 파일을 그대로 둔다.
    if not errors:
        for name, filename in SNAPSHOT_FILES.items():
            if name in pending:
                continue
            existing = out / filename
            if not existing.is_file():
                continue
            try:
                if name == "signals":
                    validators[name](_read(existing, filename), now=now, env=env)
                else:
                    validators[name](_read(existing, filename), now=now)
            except (SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                errors.append(f"{filename}(기존 파일): {exc} — 쓰지 않고 기존 스냅샷을 그대로 둡니다")
    if not errors:
        try:
            archive.ensure_safe_out(out).mkdir(parents=True, exist_ok=True, mode=0o700)   # 경로 안전을 먼저 확인
        except ValueError as exc:
            errors.append(str(exc))
    partial = False
    if not errors:
        for name, data in pending.items():
            target = out / SNAPSHOT_FILES[name]
            try:
                _write(target, data)                     # 파일 하나는 원자적으로 교체된다
            except (OSError, ValueError) as exc:
                partial = bool(built)
                msg = f"{SNAPSHOT_FILES[name]}: {type(exc).__name__}: {exc}"
                if partial:
                    msg += (f" — 파일 단위 원자성만 보장(묶음 전체는 원자적이지 않음): "
                            f"이미 새로 쓰인 파일 {', '.join(built)}")
                errors.append(msg)
                break
            built.append(SNAPSHOT_FILES[name])
            files[name] = str(target)
    report = {"ok": not errors, "src": str(src), "out": str(out), "built": built, "files": files,
              "partial_write": partial, "dropped_fields": dropped, "errors": errors, "validation": None}
    if built:
        validation = validate_snapshots(out, now=now, env=env)
        report["validation"] = validation
        report["ok"] = report["ok"] and validation["ok"]
    if not pending and not errors:
        errors.append(f"원본 파일이 없습니다: {src} 에 raw-calendar.json / raw-cards.json / raw-budget.json / raw-signals.json 중 하나 이상 필요")
        report["ok"] = False
    return report


def render_report(report: dict) -> str:
    """사람이 읽는 한글 요약(빌드·검증 공통)."""
    lines = ["스냅샷 빌드 결과: " + ("통과" if report.get("ok") else "실패")]
    if report.get("built") is not None:
        lines.append(f"- 원본: {report['src']} → 출력: {report['out']}")
        lines.append("- 만든 파일: " + (", ".join(report["built"]) or "없음"))
        if report.get("partial_write"):
            lines.append("- ⚠ 부분 저장: 디스크 쓰기 실패로 일부 파일만 갱신됐습니다(파일 단위 원자성만 보장)")
        for name, fields in (report.get("dropped_fields") or {}).items():
            lines.append(f"- 버린 필드({name}): {len(fields)}개" + (f" — {', '.join(fields[:8])}" if fields else ""))
    for err in report.get("errors") or []:
        lines.append(f"- ✗ {err}")
    val = report.get("validation") or (report if report.get("checked") is not None else None)
    if val:
        lines.append(f"- 검증: {'통과' if val['ok'] else '실패'} — 검사 {', '.join(val['checked']) or '없음'}"
                     + (f" · 없음 {', '.join(val['missing'])}" if val.get("missing") else ""))
        for key, summary in (val.get("summaries") or {}).items():
            lines.append(f"  · {key}: {json.dumps(summary, ensure_ascii=False, default=str)}")
        for warn in val.get("warnings") or []:
            lines.append(f"  · ⚠ {warn}")
        for err in val.get("errors") or []:
            lines.append(f"  · ✗ {err}")
    lines.append("- 외부 호출 0회 · 유료 호출 0회")
    return "\n".join(lines)
