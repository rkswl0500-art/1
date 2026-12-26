"""v13 — 읽기 전용 입력 커넥터(connectors) · 3교대 출퇴근·수면 계산기(shifts) 테스트."""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from debate import connectors, daily_digest, shifts
from debate.snapshots import SnapshotError

KST = daily_digest.KST
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=KST)
REPO = Path(__file__).resolve().parents[1]


def _row(summary, start, hours):
    return {"summary": summary, "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _write_snapshots(directory: Path, *, now=NOW):
    directory.mkdir(parents=True, exist_ok=True)
    calendar = [_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 1),
                _row("나이트", datetime(2027, 1, 2, 8, 0, tzinfo=KST), 49)]
    cards = {"as_of": now.isoformat(), "cards": [{"name": "예시카드A", "spend": 100000, "target": 300000,
                                                   "rate": 0.05, "cap": 30000}], "fixed_costs": []}
    budget = {"day": now.strftime("%Y-%m-%d"), "tokens": 10, "limit_tokens": 100, "usd": "0",
              "limit_usd": "1", "paused": False}
    (directory / "calendar.json").write_text(json.dumps(calendar, ensure_ascii=False), encoding="utf8")
    (directory / "cards.json").write_text(json.dumps(cards, ensure_ascii=False), encoding="utf8")
    (directory / "budget.json").write_text(json.dumps(budget, ensure_ascii=False), encoding="utf8")
    return calendar, cards, budget


# ── connectors ────────────────────────────────────────────────────────────────
def test_connectors_read_only_protocols_have_no_write_methods():
    assert isinstance(connectors.MockCalendarSource(NOW), connectors.CalendarSource)
    assert isinstance(connectors.MockLedgerSource(), connectors.LedgerSource)
    assert isinstance(connectors.MockCardsSource(NOW), connectors.CardsSource)
    assert isinstance(connectors.MockBudgetSource(NOW), connectors.BudgetSource)
    for cls in (connectors.FileCalendarSource, connectors.FileCardsSource, connectors.FileBudgetSource,
                connectors.StateBudgetSource, connectors.JsonLedgerSource, connectors.CsvLedgerSource,
                connectors.EmptyCalendarSource, connectors.EmptyLedgerSource, connectors.EmptyCardsSource,
                connectors.EmptyBudgetSource):
        for forbidden in ("post", "send", "write", "sync", "save", "publish", "apply"):
            assert not hasattr(cls, forbidden), f"{cls.__name__}.{forbidden} — 커넥터는 읽기 전용이어야 합니다"


def test_from_dir_empty_is_data_none_and_never_auto_mocks(tmp_path):
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={})
    assert [i["source"] for i in cs.status()] == ["none", "none", "none", "none"]
    assert cs.uses_mock() is False and cs.degraded() == []
    assert cs.calendar.events(NOW, NOW + timedelta(days=3)) == []
    assert cs.ledger.rows() == [] and cs.cards.snapshot() is None and cs.budget.snapshot() is None
    text = connectors.render_status(cs)
    assert "자동 Mock 대체 안 함" in text and "입력 커넥터 상태" in text and "외부 호출 0회" in text


def test_from_dir_reads_files_with_source_as_of_and_validity(tmp_path):
    calendar, _cards, _budget = _write_snapshots(tmp_path)
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={})
    status = {i["name"]: i for i in cs.status()}
    assert status["calendar"]["source"] == "file" and status["calendar"]["ok"]
    assert status["calendar"]["as_of"] and "앞으로 72시간 근무 1건" in status["calendar"]["detail"]
    assert status["cards"]["source"] == "file" and status["cards"]["stale"] is False
    assert status["cards"]["as_of"] == NOW.isoformat()
    assert status["budget"]["stale"] is False and status["ledger"]["source"] == "none"
    # 기간 필터: 72시간 창 밖의 나이트는 빠진다
    rows = cs.calendar.events(NOW, NOW + timedelta(hours=72))
    assert [r["summary"] for r in rows] == ["데이"]
    assert len(calendar) == 2
    # 오래된 카드 스냅샷(as_of 130시간 전)은 stale
    cs_old = connectors.ConnectorSet.from_dir(tmp_path, now=NOW + timedelta(days=6), env={})
    old_cards = {i["name"]: i for i in cs_old.status()}["cards"]
    assert old_cards["stale"] is True and old_cards["age_hours"] > connectors.CARDS_STALE_HOURS
    # 예산 날짜가 오늘이 아니면 stale
    assert {i["name"]: i for i in cs_old.status()}["budget"]["stale"] is True


def test_allow_mock_is_explicit_only_and_marked(tmp_path):
    _write_snapshots(tmp_path)
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={}, allow_mock=True)
    status = {i["name"]: i for i in cs.status()}
    assert status["calendar"]["source"] == "file" and status["ledger"]["source"] == "mock"
    assert cs.uses_mock() is True and "Mock 소스가 섞여" in connectors.render_status(cs)
    # 파일이 깨져 있어도 allow_mock 으로 몰래 대체하지 않는다(ok=False + 빈 소스)
    (tmp_path / "cards.json").write_text("{broken", encoding="utf8")
    cs2 = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={}, allow_mock=True)
    broken = {i["name"]: i for i in cs2.status()}["cards"]
    assert broken["ok"] is False and broken["source"] == "file" and broken["error"]
    assert cs2.cards.snapshot() is None and cs2.degraded() == ["cards"]
    assert "✗" in connectors.render_status(cs2)


def test_broken_snapshot_is_reported_not_swallowed(tmp_path):
    (tmp_path / "calendar.json").write_text(json.dumps([{"summary": "데이", "start": {}, "end": {}}]), encoding="utf8")
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={})
    cal = {i["name"]: i for i in cs.status()}["calendar"]
    assert cal["ok"] is False and cal["source"] == "file" and cal["error"]
    assert cs.calendar.events(NOW, NOW + timedelta(hours=1)) == []


def test_state_budget_source_uses_env_limits(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "budget.json").write_text(json.dumps({"day": "2026-12-28", "tokens": 20, "usd": "0", "paused": False}),
                                       encoding="utf8")
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={"DAILY_TOKENS": "500", "DAILY_USD": "2"},
                                          state_dir=state)
    info = {i["name"]: i for i in cs.status()}["budget"]
    assert info["source"] == "env" and info["stale"] is False
    snap = cs.budget.snapshot()
    assert snap["limit_tokens"] == 500 and snap["limit_usd"] == "2" and snap["tokens"] == 20
    # state/BudgetSource 파일이 없으면 None (데이터 없음)
    empty = connectors.StateBudgetSource(state / "missing.json", {"DAILY_TOKENS": "500"})
    assert empty.snapshot() is None


def test_connectorset_repr_does_not_leak_env_secrets(tmp_path):
    _write_snapshots(tmp_path)
    env = {"DAILY_TOKENS": "5000", "DAILY_USD": "1", "SLACK_BOT_TOKEN": "sentinel-slack-value",
           "GEMINI_API_KEY": "sentinel-gemini-value"}
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env=env)
    text = repr(cs) + json.dumps(cs.env_snapshot, ensure_ascii=False)
    assert "sentinel-slack-value" not in text and "sentinel-gemini-value" not in text
    assert cs.env_snapshot == {"DAILY_TOKENS": "5000", "DAILY_USD": "1"}
    assert cs.refresh(NOW).env_snapshot == cs.env_snapshot


def test_state_budget_source_keeps_cached_snapshot_after_file_removed(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    path = state / "budget.json"
    path.write_text(json.dumps({"day": "2026-12-28", "tokens": 20, "usd": "0", "paused": False}), encoding="utf8")
    src = connectors.StateBudgetSource(path, {"DAILY_TOKENS": "500", "DAILY_USD": "1"}, now=NOW)
    first = src.snapshot()
    path.unlink()
    assert src.snapshot() == first          # 고정 스냅샷은 refresh 전까지 유지
    fresh = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={"DAILY_TOKENS": "500", "DAILY_USD": "1"},
                                             state_dir=state)
    assert {i["name"]: i for i in fresh.status()}["budget"]["source"] == "none"


def test_state_budget_incomplete_is_error_not_silently_normalized(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    path = state / "budget.json"
    # 날짜만 있는 파일 — 사용량 0·한도 100,000·정상으로 지어내면 안 된다
    path.write_text(json.dumps({"day": "2026-12-28"}), encoding="utf8")
    with pytest.raises(SnapshotError):
        connectors.StateBudgetSource(path, {"DAILY_TOKENS": "500"}, now=NOW).snapshot()
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={"DAILY_TOKENS": "500"}, state_dir=state)
    info = {i["name"]: i for i in cs.status()}["budget"]
    assert info["ok"] is False and "tokens" in info["error"] and cs.budget.snapshot() is None
    # paused 는 bool 만 · 한도는 파일 또는 env 에 있어야 한다(기본값 100,000 을 지어내지 않음)
    path.write_text(json.dumps({"day": "2026-12-28", "tokens": 5, "usd": "0", "paused": "false"}), encoding="utf8")
    with pytest.raises(SnapshotError):
        connectors.StateBudgetSource(path, {"DAILY_TOKENS": "500"}, now=NOW).snapshot()
    path.write_text(json.dumps({"day": "2026-12-28", "tokens": 5, "usd": "0", "paused": False}), encoding="utf8")
    with pytest.raises(SnapshotError):
        connectors.StateBudgetSource(path, {}, now=NOW).snapshot()
    assert connectors.StateBudgetSource(path, {"DAILY_TOKENS": "500", "DAILY_USD": "1"},
                                        now=NOW).snapshot()["limit_tokens"] == 500


def test_connectorset_is_consistent_snapshot_until_refresh(tmp_path):
    _write_snapshots(tmp_path)
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={})
    before_rows = cs.calendar.events(NOW, NOW + timedelta(days=3))
    before_info = {i["name"]: i for i in cs.status()}["calendar"]["as_of"]
    # 호출자가 받은 데이터를 고쳐 써도 고정된 스냅샷은 변하지 않는다(깊은 복사)
    before_rows[0]["summary"] = "조작"
    assert cs.calendar.events(NOW, NOW + timedelta(days=3))[0]["summary"] == "데이"
    # 파일을 모자-바꿔치기·삭제해도 이미 읽은 ConnectorSet 의 데이터·출처는 엇갈리지 않는다
    new_rows = [_row("오피스", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 1)]
    (tmp_path / "calendar.json").write_text(json.dumps(new_rows, ensure_ascii=False), encoding="utf8")
    assert [r["summary"] for r in cs.calendar.events(NOW, NOW + timedelta(days=3))] == ["데이"]
    assert {i["name"]: i for i in cs.status()}["calendar"]["as_of"] == before_info
    (tmp_path / "calendar.json").unlink()
    assert cs.calendar.events(NOW, NOW + timedelta(days=3))       # 고정 스냅샷은 refresh 전까지 유지
    # refresh 는 데이터와 출처를 함께 다시 읽는다(삭제됐으면 none)
    gone = cs.refresh(NOW)
    assert {i["name"]: i for i in gone.status()}["calendar"]["source"] == "none"
    (tmp_path / "calendar.json").write_text(json.dumps(new_rows, ensure_ascii=False), encoding="utf8")
    fresh = cs.refresh(NOW)
    assert [r["summary"] for r in fresh.calendar.events(NOW, NOW + timedelta(days=3))] == ["오피스"]
    assert "일정 1건" in {i["name"]: i for i in fresh.status()}["calendar"]["detail"]


def test_calendar_events_filter_uses_normalized_shift_time(tmp_path):
    # 나이트를 08:00~09:00 으로 잘못 적어 둔 달력 → 정규화는 20:00~21:00
    night = _row("나이트", datetime(2026, 12, 27, 8, 0, tzinfo=KST), 1)
    (tmp_path / "calendar.json").write_text(json.dumps([night], ensure_ascii=False), encoding="utf8")
    src = connectors.FileCalendarSource(tmp_path / "calendar.json", now=NOW)
    assert [r["summary"] for r in src.events(
        datetime(2026, 12, 27, 20, 30, tzinfo=KST), datetime(2026, 12, 27, 21, 30, tzinfo=KST))] == ["나이트"]
    assert src.events(datetime(2026, 12, 27, 10, 0, tzinfo=KST),
                      datetime(2026, 12, 27, 11, 0, tzinfo=KST)) == []


def test_ledger_json_and_csv_are_read_only_rows(tmp_path):
    (tmp_path / "ledger.csv").write_text("id,task,status\nA-1,예시 업무,예정\nA-2,둘째 업무,완료\n", encoding="utf8")
    cs = connectors.ConnectorSet.from_dir(tmp_path, now=NOW, env={})
    assert [r["id"] for r in cs.ledger.rows()] == ["A-1", "A-2"]
    (tmp_path / "ledger.csv").unlink()
    (tmp_path / "ledger.json").write_text(json.dumps({"rows": [{"id": "B-1"}]}), encoding="utf8")
    assert connectors.JsonLedgerSource(tmp_path / "ledger.json").rows() == [{"id": "B-1"}]
    (tmp_path / "ledger.json").write_text(json.dumps({"nope": 1}), encoding="utf8")
    with pytest.raises(SnapshotError):
        connectors.JsonLedgerSource(tmp_path / "ledger.json").rows()


def test_file_calendar_source_validates_before_returning(tmp_path):
    calendar, _c, _b = _write_snapshots(tmp_path)
    src = connectors.FileCalendarSource(tmp_path / "calendar.json", now=NOW)
    assert len(src.events(NOW, NOW + timedelta(days=10))) == len(calendar)
    # validate_calendar 를 통과하지 못하는 스냅샷은 거부
    (tmp_path / "calendar.json").write_text(
        json.dumps([{"summary": "이름이 들어간 일정", "start": {"dateTime": "2026-12-28T08:00:00+09:00"},
                     "end": {"dateTime": "2026-12-28T09:00:00+09:00"}}], ensure_ascii=False), encoding="utf8")
    with pytest.raises(SnapshotError):
        connectors.FileCalendarSource(tmp_path / "calendar.json", now=NOW).rows()


def test_load_connectors_reads_env_directory_and_mock_flag(tmp_path, monkeypatch):
    _write_snapshots(tmp_path)
    monkeypatch.setenv("JARVIS_CONNECTORS_DIR", str(tmp_path))
    monkeypatch.delenv("JARVIS_CONNECTORS_MOCK", raising=False)
    cs = connectors.load_connectors(root=tmp_path, env={"JARVIS_CONNECTORS_DIR": str(tmp_path)})
    assert {i["name"]: i for i in cs.status()}["cards"]["source"] == "file"
    cs_mock = connectors.load_connectors(root=tmp_path,
                                         env={"JARVIS_CONNECTORS_DIR": str(tmp_path), "JARVIS_CONNECTORS_MOCK": "1"})
    assert {i["name"]: i for i in cs_mock.status()}["ledger"]["source"] == "mock"


# ── shifts ────────────────────────────────────────────────────────────────────
def test_normalize_night_logging_0800_to_actual_2000_and_day_0800():
    rows = [_row("나이트", datetime(2027, 1, 2, 8, 0, tzinfo=KST), 49),
            _row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 1),
            _row("일정", datetime(2026, 12, 28, 10, 0, tzinfo=KST), 1)]
    out = shifts.normalize(rows)
    assert [s["kind"] for s in out] == ["데이", "나이트"]
    night = out[1]
    assert night["start"] == datetime(2027, 1, 2, 20, 0, tzinfo=KST)
    assert night["end"] == datetime(2027, 1, 3, 8, 0, tzinfo=KST)   # 12시간 상한
    assert night["corrected"] is True and night["logged_start"].hour == 8 and night["hours"] == 12.0
    day = out[0]
    assert day["start"] == datetime(2026, 12, 28, 8, 0, tzinfo=KST) and day["corrected"] is False


def test_duplicate_rows_deduped_and_overlaps_counted_once():
    night = _row("나이트", datetime(2027, 1, 2, 8, 0, tzinfo=KST), 49)
    dup = shifts.normalize([night, dict(night)])
    assert len(dup) == 1
    rows = [_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 12),
            _row("데이", datetime(2026, 12, 28, 12, 0, tzinfo=KST), 8)]       # 08~20 과 12~20 이 겹침
    out = shifts.normalize(rows)
    intervals = shifts.merge_intervals(out)
    assert len(intervals) == 1
    assert shifts.hours_in(intervals, datetime(2026, 12, 28, 0, 0, tzinfo=KST),
                           datetime(2026, 12, 29, 0, 0, tzinfo=KST)) == 12.0


def test_sleep_window_states_and_disclaimer():
    night = shifts.normalize([_row("나이트", datetime(2027, 1, 2, 8, 0, tzinfo=KST), 49)])
    during = shifts.sleep_window(night, datetime(2027, 1, 2, 22, 0, tzinfo=KST))
    assert during["state"] == "night_shift" and during["sleeping"] is False and during["start"] is None
    post = shifts.sleep_window(night, datetime(2027, 1, 3, 10, 0, tzinfo=KST))
    assert post["state"] == "post_night_sleep" and post["sleeping"] is True
    assert (post["start"].hour, post["end"].hour) == (9, 17)
    sleepy = shifts.sleep_window([], datetime(2026, 12, 28, 2, 0, tzinfo=KST))
    assert sleepy["state"] == "night_sleep" and sleepy["sleeping"] is True
    assert (sleepy["start"].hour, sleepy["end"].hour) == (23, 7) and sleepy["start"].date().isoformat() == "2026-12-27"
    awake = shifts.sleep_window([], datetime(2026, 12, 28, 14, 0, tzinfo=KST))
    assert awake["state"] == "awake" and awake["sleeping"] is False and awake["start"].date().isoformat() == "2026-12-28"
    day_shift = shifts.normalize([_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 1)])
    working = shifts.sleep_window(day_shift, datetime(2026, 12, 28, 8, 30, tzinfo=KST))
    assert working["state"] == "working" and working["sleeping"] is False
    for state in (during, post, sleepy, awake, working):
        assert state["disclaimer"] == shifts.SLEEP_DISCLAIMER and "실제 수면 기록이 아님" in state["disclaimer"]


def test_prep_window_boundaries():
    rows = [_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 1)]
    sh = shifts.normalize(rows)
    assert shifts.prep_window(sh, datetime(2026, 12, 28, 6, 59, tzinfo=KST))["active"] is False
    inside = shifts.prep_window(sh, datetime(2026, 12, 28, 7, 0, tzinfo=KST))
    assert inside["active"] is True and inside["start"].hour == 7 and inside["end"].hour == 8
    assert shifts.prep_window(sh, datetime(2026, 12, 28, 8, 0, tzinfo=KST))["active"] is False
    assert shifts.prep_window([], NOW)["shift"] is None


def test_quiet_delegates_to_v5_policy():
    night = shifts.normalize([_row("나이트", datetime(2027, 1, 2, 8, 0, tzinfo=KST), 49)])
    during = shifts.quiet(datetime(2027, 1, 2, 22, 0, tzinfo=KST), night)
    assert during["quiet"] is True and during["allowed"] == {"P0", "P1"} and during["reason"] == "night_shift"
    post = shifts.quiet(datetime(2027, 1, 3, 10, 0, tzinfo=KST), night)
    assert post["allowed"] == {"P0"} and post["reason"] == "post_night_sleep"
    awake = shifts.quiet(datetime(2026, 12, 28, 14, 0, tzinfo=KST), night)
    assert awake["quiet"] is False and awake["reason"] == "awake"


def test_fatigue_weekly_requires_coverage_and_counts_union():
    rows = []
    start = datetime(2026, 12, 21, 8, 0, tzinfo=KST)
    for i in range(8):                                                    # 12/21~12/28
        rows.append(_row("데이", start + timedelta(days=i), 12))
    rows.append(_row("데이", start + timedelta(days=6, hours=4), 8))      # 겹침 → 두 번 세지 않음
    full = (NOW - timedelta(days=8), NOW)
    # 조회 범위(coverage)가 없으면 데이터 완전성을 증명할 수 없다 → 계산 불가
    no_cov = shifts.fatigue(rows, NOW)
    assert no_cov["weekly_ready"] is False and no_cov["weekly_hours"] is None and "coverage" in no_cov["weekly_note"]
    # 지난 7일을 덮는 조회 범위 → 합집합 84시간(겹침 중복 미포함)
    f7 = shifts.fatigue(rows, NOW, coverage=full)
    assert f7["weekly_ready"] is True and f7["weekly_hours"] == 84.0
    assert any(h["kind"] == "weekly_high" for h in f7["hints"])
    # 7일치인데 40시간 이하 → 주간 경고 없음
    light = [_row("데이", start + timedelta(days=i), 5) for i in range(8)]
    fl = shifts.fatigue(light, NOW, coverage=full)
    assert fl["weekly_ready"] is True and fl["weekly_hours"] == 35.0
    assert not any(h["kind"].startswith("weekly") for h in fl["hints"])
    # 데이터 없음
    assert shifts.fatigue([], NOW)["available"] is False
    # 과거 한 건 + 먼 미래 한 건 — coverage 없이 '충분하다'고 하지 않는다
    mixed = [_row("데이", datetime(2026, 12, 25, 8, 0, tzinfo=KST), 12),
             _row("데이", datetime(2027, 1, 20, 8, 0, tzinfo=KST), 12)]
    fm = shifts.fatigue(mixed, NOW)
    assert fm["weekly_ready"] is False and fm["weekly_hours"] is None
    # 조회 범위가 지난 7일을 덮으면 근무가 없어도 0시간이 정답이다
    future_only = [_row("데이", datetime(2027, 1, 4, 8, 0, tzinfo=KST), 12),
                   _row("데이", datetime(2027, 1, 12, 8, 0, tzinfo=KST), 12)]
    cov = shifts.fatigue(future_only, NOW, coverage=(NOW - timedelta(days=8), NOW))
    assert cov["weekly_ready"] is True and cov["weekly_hours"] == 0.0
    cov_short = shifts.fatigue(future_only, NOW, coverage=(NOW - timedelta(days=2), NOW))
    assert cov_short["weekly_ready"] is False and cov_short["weekly_hours"] is None
    # 완전한 7일 조회 결과가 빈 목록이면 0시간이 정답이다
    empty_cov = shifts.fatigue([], NOW, coverage=(NOW - timedelta(days=8), NOW))
    assert empty_cov["weekly_ready"] is True and empty_cov["weekly_hours"] == 0.0


def test_fatigue_consecutive_and_short_rest_hints():
    rows = [_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 10),          # 08:00~18:00
            _row("나이트", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 24),        # 20:00~익일 08:00 (휴식 2시간)
            _row("나이트", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 24)]        # 20:00~08:00 (휴식 12시간)
    f = shifts.fatigue(rows, datetime(2026, 12, 26, 12, 0, tzinfo=KST))
    assert f["min_rest_hours"] == 2.0 and f["consecutive"] == 3
    kinds = {h["kind"] for h in f["hints"]}
    assert "short_rest" in kinds and "consecutive" in kinds


def test_plan_missing_rows_and_render_text():
    missing = shifts.plan(None, NOW)
    assert missing["provided"] is False and missing["sleep"]["state"] == "unknown"
    assert "계산할 수 없습니다" in shifts.render_text(missing)
    rows = [_row("나이트", datetime(2027, 1, 2, 8, 0, tzinfo=KST), 49)]
    p = shifts.plan(rows, datetime(2027, 1, 2, 19, 0, tzinfo=KST))
    assert p["due"] is True and p["prep"]["active"] is True and p["next"]["kind"] == "나이트"
    assert any("로깅 01/02 08:00 → 실제 출근 01/02 20:00" in w for w in p["warnings"])
    text = shifts.render_text(p)
    assert "나이트 01/02 20:00~01/03 08:00 KST" in text and "실제 수면 기록이 아님" in text and "외부 호출 0회" in text


# ── CLI ───────────────────────────────────────────────────────────────────────
def test_cli_connectors_and_shift_plan(tmp_path):
    _write_snapshots(tmp_path)
    now = "2026-12-28T07:00:00+09:00"
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--connectors", "--connectors-dir", str(tmp_path),
                           "--connectors-now", now], cwd=tmp_path, capture_output=True, text=True, encoding="utf8",
                          timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "calendar · file" in proc.stdout and "cards · file" in proc.stdout and "ledger · none" in proc.stdout
    assert "자동 Mock 대체 안 함" in proc.stdout

    mock = subprocess.run([sys.executable, "-m", "debate.jarvis", "--connectors", "--connectors-mock",
                           "--connectors-now", now], cwd=tmp_path, capture_output=True, text=True, encoding="utf8",
                          timeout=120)
    assert mock.returncode == 0 and "리플레이·드라이런 전용" in mock.stdout

    empty = subprocess.run([sys.executable, "-m", "debate.jarvis", "--connectors", "--connectors-now", now],
                           cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert empty.returncode == 0 and "calendar · none" in empty.stdout and "mock" not in empty.stdout.splitlines()[-1]

    plan = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan",
                           "--shift-calendar", str(tmp_path / "calendar.json"), "--shift-now", now],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert plan.returncode == 0, plan.stderr[-500:]
    assert "데이 12/28 08:00~12/28 09:00 KST" in plan.stdout and "출근 준비 창" in plan.stdout
    assert "권장 시간대이며 실제 수면 기록이 아님" in plan.stdout and "외부 호출 0회" in plan.stdout


def test_cli_shift_plan_distinguishes_none_broken_and_mock(tmp_path):
    now = "2026-12-28T07:00:00+09:00"
    # 데이터 없음 → 샘플로 대신하지 않고 '계산할 수 없음', 종료 코드 0
    none = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan", "--shift-now", now],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert none.returncode == 0, none.stderr[-500:]
    assert "캘린더 데이터 없음" in none.stdout and "다음 근무" not in none.stdout
    # 손상된 캘린더 → 종료 코드 2
    snap = tmp_path / "snaps"
    snap.mkdir()
    (snap / "calendar.json").write_text(json.dumps([{"summary": "데이", "start": {}, "end": {}}]), encoding="utf8")
    broken = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan", "--connectors-dir", str(snap),
                             "--shift-now", now], cwd=tmp_path, capture_output=True, text=True, encoding="utf8",
                            timeout=120)
    assert broken.returncode == 2 and "손상" in broken.stderr
    # 정상 빈 일정([]) → 데이터 있음으로 계산(다음 근무 없음)
    (snap / "calendar.json").write_text("[]", encoding="utf8")
    empty = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan", "--connectors-dir", str(snap),
                            "--shift-now", now], cwd=tmp_path, capture_output=True, text=True, encoding="utf8",
                           timeout=120)
    assert empty.returncode == 0 and "다음 근무: 예정된 근무 없음" in empty.stdout
    # --connectors-mock 명시 시에만 Mock 이며, 가짜라고 표시
    mocked = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan", "--connectors-mock",
                             "--shift-now", now], cwd=tmp_path, capture_output=True, text=True, encoding="utf8",
                            timeout=120)
    assert mocked.returncode == 0 and "Mock 캘린더" in mocked.stdout and "가짜 데이터" in mocked.stdout
    # --shift-calendar 파일이 없으면 종료 코드 2
    missing = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan", "--shift-calendar",
                              str(tmp_path / "nope.json"), "--shift-now", now], cwd=tmp_path, capture_output=True,
                             text=True, encoding="utf8", timeout=120)
    assert missing.returncode == 2 and "캘린더 파일이 없습니다" in missing.stderr
    # --shift-calendar 직접 입력에도 v12 검증기(시작=종료 같은 비정상 일정 거부) → 종료 코드 2
    bad = tmp_path / "bad-calendar.json"
    bad.write_text(json.dumps([{"summary": "데이", "start": {"dateTime": "2026-12-28T08:00:00+09:00"},
                                "end": {"dateTime": "2026-12-28T08:00:00+09:00"}}], ensure_ascii=False), encoding="utf8")
    invalid = subprocess.run([sys.executable, "-m", "debate.jarvis", "--shift-plan", "--shift-calendar",
                              str(bad), "--shift-now", now], cwd=tmp_path, capture_output=True, text=True,
                             encoding="utf8", timeout=120)
    assert invalid.returncode == 2 and "출퇴근 계획 입력 오류" in invalid.stderr
    # --connectors 도 손상된 소스가 있으면 종료 코드 2
    broken_dir = tmp_path / "broken"
    broken_dir.mkdir()
    (broken_dir / "cards.json").write_text("{broken", encoding="utf8")
    broken_conn = subprocess.run([sys.executable, "-m", "debate.jarvis", "--connectors", "--connectors-dir",
                                  str(broken_dir), "--connectors-now", now], cwd=tmp_path, capture_output=True,
                                 text=True, encoding="utf8", timeout=120)
    assert broken_conn.returncode == 2 and "cards" in broken_conn.stdout


# ── 공개 예제 개인정보 정리 ────────────────────────────────────────────────────
def test_slack_agendas_example_has_no_real_name():
    real_name = "\ubc15\uc815\ub82c"      # 실명을 테스트 소스에 그대로 적지 않는다
    text = (REPO / "config" / "slack_agendas.example.json").read_text(encoding="utf8")
    assert real_name not in text and "U0A0PARKJ" not in text
    data = json.loads(text)
    assert {m["user_name"] for m in data["messages"]} == {"example_user"}
    assert {m["user"] for m in data["messages"]} == {"UEXAMPLE01"}
