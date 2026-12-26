"""v13 — 읽기 전용 입력 커넥터 추상화 (파일 · 환경변수 · 명시적 Mock).

데몬·브리핑·능동 알림이 바깥 데이터를 읽는 입구를 하나로 모은다. 네 가지만 읽는다:

    CalendarSource.events(start, end) -> list[dict]   캘린더 이벤트(calendar.json 스냅샷)
    LedgerSource.rows()               -> list[dict]   업무 원장(ledger.json / ledger.csv)
    CardsSource.snapshot()            -> dict | None  카드·고정비 스냅샷(cards.json)
    BudgetSource.snapshot()           -> dict | None  예산 스냅샷(budget.json · state/budget.json)

원칙 (v13 리뷰 반영)
  - **읽기 전용**: 어떤 커넥터에도 쓰기·게시·전송 메서드는 없다. 네트워크도 쓰지 않는다.
  - **실운영에서 Mock 자동 폴백 금지**: `ConnectorSet.from_dir(...)` 는 기본값(`allow_mock=False`)에서
    파일이 없으면 **데이터 없음**(빈 소스 · `source="none"`)으로 둔다. Mock 은 리플레이·드라이런이
    `allow_mock=True`(CLI `--connectors-mock`)를 명시했을 때만 쓴다.
  - **출처·갱신 시각·유효기간을 기록**: 커넥터마다 `ConnectorInfo`(source · path · as_of · age_hours ·
    stale · ok · error · detail)를 남겨, 오래된 스냅샷을 최신처럼 보이게 하지 않는다.
  - 깨진 파일은 조용히 삼키지 않는다 — `ok=False` + `error` 를 남기고 빈 소스로 둔다(자동 Mock 대체 없음).

CLI: `python -m debate.jarvis --connectors [--connectors-dir DIR] [--connectors-now ISO] [--connectors-mock]`
환경변수: `JARVIS_CONNECTORS_DIR` (디렉터리), `JARVIS_CONNECTORS_MOCK=1` (명시적 Mock 허용 — 리플레이 전용)
"""

from __future__ import annotations

import copy
import csv
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import briefing, daily_digest, snapshots
from .watchers.calendar import KST

CALENDAR = "calendar"
CARDS = "cards"
BUDGET = "budget"
LEDGER = "ledger"
ORDER = (CALENDAR, CARDS, BUDGET, LEDGER)

SNAPSHOT_FILES = {CALENDAR: "calendar.json", CARDS: "cards.json", BUDGET: "budget.json"}
LEDGER_FILES = ("ledger.json", "ledger.csv")

CALENDAR_STALE_HOURS = 168      # 7일 — 스냅샷 파일이 이보다 오래되면 '오래됨'
CARDS_STALE_HOURS = 48          # 카드 실적 스냅샷 유효기간(이틀)
CALENDAR_HORIZON_HOURS = 72


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _flag(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _read_json(path: Path, label: str):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except OSError as exc:
        raise snapshots.SnapshotError(f"{label}: 읽을 수 없습니다 ({type(exc).__name__})") from None
    except ValueError as exc:
        raise snapshots.SnapshotError(f"{label}: JSON 이 아닙니다 ({exc})") from None


# ── 읽기 전용 인터페이스 ─────────────────────────────────────────────────────
@runtime_checkable
class CalendarSource(Protocol):
    def events(self, start: datetime, end: datetime) -> list[dict]: ...


@runtime_checkable
class LedgerSource(Protocol):
    def rows(self) -> list[dict]: ...


@runtime_checkable
class CardsSource(Protocol):
    def snapshot(self) -> dict | None: ...


@runtime_checkable
class BudgetSource(Protocol):
    def snapshot(self) -> dict | None: ...


# ── 빈 소스 (데이터 없음 — 실운영 기본) ──────────────────────────────────────
class EmptyCalendarSource:
    def events(self, start: datetime, end: datetime) -> list[dict]:
        return []


class EmptyLedgerSource:
    def rows(self) -> list[dict]:
        return []


class EmptyCardsSource:
    def snapshot(self) -> dict | None:
        return None


class EmptyBudgetSource:
    def snapshot(self) -> dict | None:
        return None


# ── 파일 기반 (읽기 전용) ────────────────────────────────────────────────────
class FileCalendarSource:
    """calendar.json — v12 `snapshots.validate_calendar` 를 통과한 스냅샷만 읽는다.

    첫 읽기에 검증·고정(캐시)한다 — 한 평가 안에서 데이터와 출처 메타데이터가 엇갈리지 않도록,
    파일이 바뀌었으면 `ConnectorSet.refresh()` 로 둘을 함께 다시 읽는다.
    조회 필터는 **정규화된 근무 구간**(나이트 08:00 로깅 → 20:00~익일 08:00)을 기준으로 한다.
    """

    def __init__(self, path: Path | str, *, now: datetime | None = None):
        self.path = Path(path)
        self.now = now
        self._rows: list[dict] | None = None

    def _load(self) -> list[dict]:
        if self._rows is None:
            data = _read_json(self.path, self.path.name)
            snapshots.validate_calendar(data, now=self.now)
            self._rows = data
        return self._rows

    def rows(self) -> list[dict]:
        return copy.deepcopy(self._load())

    def events(self, start: datetime, end: datetime) -> list[dict]:
        start = _now(start)
        end = _now(end)
        out = []
        for a, b, _title, _shift, row in briefing.schedule(self._load()):
            if b <= start or a >= end:
                continue
            out.append(copy.deepcopy(row))
        return out


class FileCardsSource:
    """cards.json — v12 `snapshots.validate_cards` 를 통과한 스냅샷만 읽는다(첫 읽기 고정)."""

    def __init__(self, path: Path | str, *, now: datetime | None = None):
        self.path = Path(path)
        self.now = now
        self._data: dict | None = None

    def snapshot(self) -> dict | None:
        if self._data is None:
            data = _read_json(self.path, self.path.name)
            snapshots.validate_cards(data, now=self.now)
            self._data = data
        return json.loads(json.dumps(self._data))


class FileBudgetSource:
    """budget.json — v12 `snapshots.validate_budget` 를 통과한 스냅샷만 읽는다(첫 읽기 고정)."""

    def __init__(self, path: Path | str, *, now: datetime | None = None):
        self.path = Path(path)
        self.now = now
        self._data: dict | None = None

    def snapshot(self) -> dict | None:
        if self._data is None:
            data = _read_json(self.path, self.path.name)
            snapshots.validate_budget(data, now=self.now)
            self._data = data
        return json.loads(json.dumps(self._data))


class StateBudgetSource:
    """state/budget.json(데몬의 실시간 예산 상태) + 환경변수 한도 → budget 스냅샷 모양.

    - 파일이 없으면 None(데이터 없음).
    - **빠진 사용량·paused 를 임의 기본값(0 · False)으로 정상화하지 않는다** — `day`·`tokens`·`usd`·`paused` 가
      모두 있어야 하고 paused 는 bool 이어야 한다.
    - 한도(`limit_tokens`·`limit_usd`)는 파일 값이 우선, 없으면 `.env` 의 DAILY_TOKENS / DAILY_USD —
      그마저 없으면 오류(100,000 같은 기본값을 지어내지 않는다).
    """

    def __init__(self, path: Path | str, env=None, *, now: datetime | None = None):
        self.path = Path(path)
        # 환경변수 전체를 들고 있지 않는다 — 필요한 두 설정값만 화이트리스트로 보관한다
        env = env if isinstance(env, dict) else {}
        self.env = {k: env[k] for k in ("DAILY_TOKENS", "DAILY_USD") if k in env}
        self.now = now
        self._data: dict | None = None

    def snapshot(self) -> dict | None:
        if self._data is not None:
            return json.loads(json.dumps(self._data))    # 캐시 우선 — 원본 파일이 지워져도 고정 스냅샷은 유지
        if not self.path.is_file():
            return None
        data = _read_json(self.path, self.path.name)
        if not isinstance(data, dict):
            raise snapshots.SnapshotError("budget: 객체가 필요합니다")
        for key in ("day", "tokens", "usd", "paused"):
            if key not in data:
                raise snapshots.SnapshotError(
                    f"budget.{key}: 필요합니다 — 빠진 값을 임의 기본값으로 채우지 않습니다")
        if not isinstance(data["paused"], bool):
            raise snapshots.SnapshotError("budget.paused: true/false 가 필요합니다")
        limit_tokens = data.get("limit_tokens")
        if limit_tokens is None:
            raw = str(self.env.get("DAILY_TOKENS") or "").strip()
            if not raw.isdigit():
                raise snapshots.SnapshotError("budget.limit_tokens: 파일에 없고 DAILY_TOKENS 도 설정되지 않았습니다")
            limit_tokens = int(raw)
        limit_usd = data.get("limit_usd")
        if limit_usd is None:
            raw = str(self.env.get("DAILY_USD") or "").strip()
            if not raw:
                raise snapshots.SnapshotError("budget.limit_usd: 파일에 없고 DAILY_USD 도 설정되지 않았습니다")
            limit_usd = raw
        snap = {"day": data["day"], "tokens": data["tokens"], "limit_tokens": limit_tokens,
                "usd": str(data["usd"]), "limit_usd": str(limit_usd), "paused": data["paused"]}
        snapshots.validate_budget(snap, now=self.now)
        self._data = snap
        return json.loads(json.dumps(self._data))


class JsonLedgerSource:
    """ledger.json — `[{...}]` 또는 `{"rows": [...]}` / `{"items": [...]}`(첫 읽기 고정)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._rows: list[dict] | None = None

    def rows(self) -> list[dict]:
        if self._rows is None:
            data = _read_json(self.path, self.path.name)
            if isinstance(data, dict):
                for key in ("rows", "items", "ledger"):
                    if isinstance(data.get(key), list):
                        data = data[key]
                        break
            if not isinstance(data, list):
                raise snapshots.SnapshotError("ledger: 목록(list)이 필요합니다")
            out = []
            for idx, row in enumerate(data):
                if not isinstance(row, dict):
                    raise snapshots.SnapshotError(f"ledger[{idx}]: 객체가 필요합니다")
                out.append(dict(row))
            self._rows = out
        return copy.deepcopy(self._rows)


class CsvLedgerSource:
    """ledger.csv — 첫 줄 헤더, DictReader 로 읽는다(UTF-8 BOM 허용 · 첫 읽기 고정)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._rows: list[dict] | None = None

    def rows(self) -> list[dict]:
        if self._rows is None:
            try:
                with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
                    self._rows = [dict(row) for row in csv.DictReader(handle)]
            except OSError as exc:
                raise snapshots.SnapshotError(
                    f"{self.path.name}: 읽을 수 없습니다 ({type(exc).__name__})") from None
        return copy.deepcopy(self._rows)


# ── 결정론적 Mock (리플레이·드라이런 전용 — 명시적으로 허용할 때만) ───────────
class MockCalendarSource:
    def __init__(self, now: datetime | None = None, rows: list[dict] | None = None):
        self.now = _now(now)
        self._rows = rows

    def rows(self) -> list[dict]:
        if self._rows is not None:
            return [dict(r) for r in self._rows]
        return daily_digest.sample_calendar(self.now)

    def events(self, start: datetime, end: datetime) -> list[dict]:
        start, end = _now(start), _now(end)
        out = []
        for a, b, _title, _shift, row in briefing.schedule(self.rows()):
            if b <= start or a >= end:
                continue
            out.append(copy.deepcopy(row))
        return out


class MockCardsSource:
    def __init__(self, now: datetime | None = None, snapshot_data: dict | None = None):
        self.now = _now(now)
        self._data = snapshot_data

    def snapshot(self) -> dict | None:
        if self._data is not None:
            return json.loads(json.dumps(self._data))
        return json.loads(json.dumps(dict(daily_digest.SAMPLE_CARDS, as_of=self.now.isoformat())))


class MockBudgetSource:
    def __init__(self, now: datetime | None = None, snapshot_data: dict | None = None):
        self.now = _now(now)
        self._data = snapshot_data

    def snapshot(self) -> dict | None:
        if self._data is not None:
            return json.loads(json.dumps(self._data))
        return dict(daily_digest.SAMPLE_BUDGET, day=self.now.strftime("%Y-%m-%d"))


class MockLedgerSource:
    def rows(self) -> list[dict]:
        return [{"id": "SAMPLE-1", "task": "샘플 업무(가짜)", "status": "예정"}]


# ── 출처·유효기간 기록 ────────────────────────────────────────────────────────
@dataclass
class ConnectorInfo:
    name: str
    source: str                     # "file" | "env" | "mock" | "none"
    path: str | None = None
    ok: bool = True
    error: str | None = None
    as_of: str | None = None
    age_hours: float | None = None
    stale: bool | None = None
    detail: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "source": self.source, "path": self.path, "ok": self.ok,
                "error": self.error, "as_of": self.as_of, "age_hours": self.age_hours,
                "stale": self.stale, "detail": self.detail}


def _file_as_of(path: Path, now: datetime) -> tuple[str, float]:
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=KST)
    return mtime.isoformat(), round(max(0.0, (now - mtime).total_seconds() / 3600), 1)


def _mock_info(name: str, now: datetime, detail: str) -> ConnectorInfo:
    return ConnectorInfo(name=name, source="mock", ok=True, as_of=now.isoformat(), age_hours=0.0,
                         stale=False, detail=detail or "리플레이·드라이런용 가짜 샘플")


def _none_info(name: str, detail: str = "파일 없음 — 데이터 없음(자동 Mock 대체 안 함)") -> ConnectorInfo:
    return ConnectorInfo(name=name, source="none", ok=True, as_of=None, stale=None, detail=detail)


@dataclass
class ConnectorSet:
    calendar: CalendarSource
    ledger: LedgerSource
    cards: CardsSource
    budget: BudgetSource
    info: dict[str, ConnectorInfo] = field(default_factory=dict)
    now: datetime = field(default_factory=lambda: datetime.now(KST))
    allow_mock: bool = False
    directory: Path | None = None
    env_snapshot: dict = field(default_factory=dict)
    state_dir: Path | None = None

    def status(self) -> list[dict]:
        return [self.info[name].as_dict() for name in ORDER if name in self.info]

    def degraded(self) -> list[str]:
        return [name for name in ORDER if name in self.info and not self.info[name].ok]

    def uses_mock(self) -> bool:
        return any(item.source == "mock" for item in self.info.values())

    def refresh(self, now: datetime | None = None) -> "ConnectorSet":
        """파일이 바뀌었을 수 있을 때 데이터와 출처 메타데이터를 **함께** 다시 읽는다."""
        return ConnectorSet.from_dir(self.directory, now=now or self.now, env=self.env_snapshot,
                                     allow_mock=self.allow_mock, state_dir=self.state_dir)

    @classmethod
    def from_dir(cls, directory: Path | str | None = None, *, now: datetime | None = None, env=None,
                 allow_mock: bool = False, state_dir: Path | str | None = None) -> "ConnectorSet":
        """디렉터리의 스냅샷 파일 + state/budget.json(환경변수 한도)으로 커넥터를 연결한다.

        파일이 없으면 빈 소스(`source="none"`) — `allow_mock=True` 일 때만 Mock 으로 채운다.
        """
        now = _now(now)
        env = env if env is not None else {}
        base = Path(directory) if directory else None
        info: dict[str, ConnectorInfo] = {}

        def missing_or_mock(name: str, mock_factory, detail: str):
            if allow_mock:
                info[name] = _mock_info(name, now, detail)
                return mock_factory()
            info[name] = _none_info(name)
            return None

        # ① 캘린더 ────────────────────────────────────────────────────────────
        calendar = None
        path = base / SNAPSHOT_FILES[CALENDAR] if base else None
        if path is not None and path.is_file():
            try:
                src = FileCalendarSource(path, now=now)
                rows = src.rows()
                plan = daily_digest.shift_plan(rows, now, horizon_hours=CALENDAR_HORIZON_HOURS)
                as_of, age = _file_as_of(path, now)
                info[CALENDAR] = ConnectorInfo(
                    name=CALENDAR, source="file", path=str(path), ok=True, as_of=as_of, age_hours=age,
                    stale=age > CALENDAR_STALE_HOURS,
                    detail=f"일정 {len(rows)}건 · 앞으로 {CALENDAR_HORIZON_HOURS}시간 근무 {len(plan['upcoming'])}건",
                )
                calendar = src
            except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                info[CALENDAR] = ConnectorInfo(name=CALENDAR, source="file", path=str(path), ok=False,
                                               error=str(exc)[:200], detail="파일이 깨져 있어 읽지 못함")
        if calendar is None and not (path is not None and path.is_file()):
            calendar = missing_or_mock(CALENDAR, lambda: MockCalendarSource(now), "리플레이·드라이런용 샘플 근무")
        if calendar is None:
            calendar = EmptyCalendarSource()

        # ② 카드·고정비 ───────────────────────────────────────────────────────
        cards = None
        path = base / SNAPSHOT_FILES[CARDS] if base else None
        if path is not None and path.is_file():
            try:
                src = FileCardsSource(path, now=now)
                data = src.snapshot()
                as_of_raw, age = _file_as_of(path, now)
                as_of = data.get("as_of") if isinstance(data, dict) and data.get("as_of") else as_of_raw
                try:
                    as_of_dt = datetime.fromisoformat(str(as_of).replace("Z", "+00:00"))
                    if as_of_dt.tzinfo is None:
                        as_of_dt = as_of_dt.replace(tzinfo=KST)
                    age = round(max(0.0, (now - as_of_dt.astimezone(KST)).total_seconds() / 3600), 1)
                except ValueError:
                    pass
                info[CARDS] = ConnectorInfo(
                    name=CARDS, source="file", path=str(path), ok=True, as_of=str(as_of), age_hours=age,
                    stale=age > CARDS_STALE_HOURS,
                    detail=f"카드 {len(data.get('cards') or [])} · 고정비 {len(data.get('fixed_costs') or [])}",
                )
                cards = src
            except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                info[CARDS] = ConnectorInfo(name=CARDS, source="file", path=str(path), ok=False,
                                            error=str(exc)[:200], detail="파일이 깨져 있어 읽지 못함")
        if cards is None and not (path is not None and path.is_file()):
            cards = missing_or_mock(CARDS, lambda: MockCardsSource(now), "리플레이·드라이런용 샘플 카드")
        if cards is None:
            cards = EmptyCardsSource()

        # ③ 예산 ──────────────────────────────────────────────────────────────
        budget = None
        path = base / SNAPSHOT_FILES[BUDGET] if base else None
        if path is not None and path.is_file():
            try:
                src = FileBudgetSource(path, now=now)
                data = src.snapshot()
                as_of, age = _file_as_of(path, now)
                stale = str(data.get("day")) != now.date().isoformat()
                info[BUDGET] = ConnectorInfo(
                    name=BUDGET, source="file", path=str(path), ok=True, as_of=as_of, age_hours=age,
                    stale=stale, detail=f"예산 day {data.get('day')}" + (" · 오늘이 아님" if stale else ""),
                )
                budget = src
            except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                info[BUDGET] = ConnectorInfo(name=BUDGET, source="file", path=str(path), ok=False,
                                             error=str(exc)[:200], detail="파일이 깨져 있어 읽지 못함")
        state_path = Path(state_dir) / "budget.json" if state_dir else None
        if budget is None and state_path is not None and state_path.is_file():
            try:
                src = StateBudgetSource(state_path, env, now=now)
                data = src.snapshot()
                as_of, age = _file_as_of(state_path, now)
                stale = str(data.get("day")) != now.date().isoformat()
                info[BUDGET] = ConnectorInfo(
                    name=BUDGET, source="env", path=str(state_path), ok=True, as_of=as_of, age_hours=age,
                    stale=stale, detail=f"state 예산 day {data.get('day')} · 한도 env(DAILY_TOKENS/DAILY_USD)",
                )
                budget = src
            except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                info[BUDGET] = ConnectorInfo(name=BUDGET, source="env", path=str(state_path), ok=False,
                                             error=str(exc)[:200], detail="state 예산 파일이 깨져 있음")
        if budget is None and not (path is not None and path.is_file()) and not (
            state_path is not None and state_path.is_file()
        ):
            budget = missing_or_mock(BUDGET, lambda: MockBudgetSource(now), "리플레이·드라이런용 샘플 예산")
        if budget is None:
            budget = EmptyBudgetSource()

        # ④ 업무 원장 ─────────────────────────────────────────────────────────
        ledger = None
        ledger_path = None
        if base:
            for name in LEDGER_FILES:
                candidate = base / name
                if candidate.is_file():
                    ledger_path = candidate
                    break
        if ledger_path is not None:
            try:
                src = CsvLedgerSource(ledger_path) if ledger_path.suffix == ".csv" else JsonLedgerSource(ledger_path)
                rows = src.rows()
                as_of, age = _file_as_of(ledger_path, now)
                info[LEDGER] = ConnectorInfo(
                    name=LEDGER, source="file", path=str(ledger_path), ok=True, as_of=as_of, age_hours=age,
                    stale=age > CALENDAR_STALE_HOURS, detail=f"원장 행 {len(rows)}개",
                )
                ledger = src
            except (snapshots.SnapshotError, KeyError, ValueError, TypeError) as exc:
                info[LEDGER] = ConnectorInfo(name=LEDGER, source="file", path=str(ledger_path), ok=False,
                                             error=str(exc)[:200], detail="원장 파일이 깨져 있음")
        if ledger is None and ledger_path is None:
            ledger = missing_or_mock(LEDGER, MockLedgerSource, "리플레이·드라이런용 샘플 원장")
        if ledger is None:
            ledger = EmptyLedgerSource()

        return cls(calendar=calendar, ledger=ledger, cards=cards, budget=budget, info=info, now=now,
                   allow_mock=allow_mock, directory=base,
                   env_snapshot={k: env[k] for k in ("DAILY_TOKENS", "DAILY_USD") if k in env},
                   state_dir=state_path.parent if state_path else None)


def load_connectors(directory: Path | str | None = None, *, root: Path | str | None = None, env=None,
                    now: datetime | None = None, allow_mock: bool | None = None) -> ConnectorSet:
    """CLI·데몬 공통 진입점 — 인자 → 환경변수(JARVIS_CONNECTORS_DIR / JARVIS_CONNECTORS_MOCK) 순서."""
    env = env if env is not None else os.environ
    if directory is None:
        directory = (env.get("JARVIS_CONNECTORS_DIR") or "").strip() or None
    if allow_mock is None:
        allow_mock = _flag(env.get("JARVIS_CONNECTORS_MOCK"))
    state_dir = Path(root) / "state" if root is not None else None
    return ConnectorSet.from_dir(directory, now=now, env=env, allow_mock=bool(allow_mock), state_dir=state_dir)


def render_status(cs: ConnectorSet) -> str:
    """커넥터 상태 한글 요약 — 출처·갱신 시각·유효기간(오래됨)을 함께 보여준다."""
    lines = [f"입력 커넥터 상태 — 기준 {cs.now:%Y-%m-%d %H:%M} KST · 읽기 전용 · 외부 호출 0회"]
    marks = {"ok": "✓", "warn": "!", "fail": "✗"}
    for item in cs.status():
        if not item["ok"]:
            mark = marks["fail"]
        elif item["source"] == "none":
            mark = "-"
        elif item["stale"]:
            mark = marks["warn"]
        else:
            mark = marks["ok"]
        head = f"[{mark}] {item['name']} · {item['source']}"
        if item["path"]:
            head += f" · {item['path']}"
        parts = [head]
        if item["as_of"]:
            age = f"{item['age_hours']}시간 전" if item.get("age_hours") is not None else ""
            parts.append(f"기준 {item['as_of']}" + (f" ({age})" if age else ""))
        if item.get("stale"):
            parts.append("⚠ 오래됨 — 유효기간 지남")
        if item.get("error"):
            parts.append(f"오류: {item['error']}")
        if item.get("detail"):
            parts.append(item["detail"])
        lines.append(" · ".join(parts))
    if cs.uses_mock():
        lines.append("ℹ Mock 소스가 섞여 있습니다 — 리플레이·드라이런 전용이며 실운영 데이터가 아닙니다.")
    if cs.degraded():
        lines.append(f"✗ 깨진 커넥터 {len(cs.degraded())}개: {', '.join(cs.degraded())} (데이터 없음으로 처리 — 자동 Mock 대체 없음)")
    return "\n".join(lines)
