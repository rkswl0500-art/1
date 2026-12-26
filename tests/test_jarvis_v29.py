"""v29 — 상황 인지 엔진 · 적응형 브리핑 · 상태 대시보드 배지 테스트 (로컬 · 외부 호출 0)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from debate import memory_store, shifts, situational, status_page

KST = ZoneInfo("Asia/Seoul")
REPO = Path(__file__).resolve().parents[1]


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"summary": summary, "start": {"dateTime": _iso(start)},
            "end": {"dateTime": _iso(start + timedelta(hours=hours))}}


def _plan(rows, now):
    return shifts.plan(rows, now)


def _cards_summary(now: datetime, *, deadline_days: int = 2, remaining: int = 22010) -> dict:
    return {"provided": True, "as_of": now, "cards": [{
        "name": "신한 B.Big", "spend": 247990, "target": 270000, "rate": 0.05, "cap": 30000,
        "deadline": (now.date() + timedelta(days=deadline_days)).isoformat(),
        "remaining_to_target": remaining, "observed_stale": False}],
        "fixed_costs": [], "overdue_fixed_costs": [], "warnings": [], "totals": {}}


def test_detect_all_seven_modes_from_shift_schedule_and_time():
    # 2026-12-28 월요일
    mon = datetime(2026, 12, 28, tzinfo=KST)
    day_shift = [_row("데이", mon.replace(hour=8), 12)]                     # 08:00~20:00
    night_logged = [_row("나이트", mon.replace(hour=8), 24)]                # 로깅 08:00 → 실제 20:00~익일 08:00
    # pre_day: 06:00 (2시간 전)
    p = _plan(day_shift, mon.replace(hour=6))
    m = situational.detect_mode(p, mon.replace(hour=6))
    assert m["mode"] == "pre_day" and m["tone"] == "focused" and m["calendar_provided"] is True
    # pre_night: 18:00 → 나이트 20:00 출근 2시간 전
    t = mon.replace(hour=18)
    m = situational.detect_mode(_plan(night_logged, t), t)
    assert m["mode"] == "pre_night"
    # on_shift: 데이 10:00
    m = situational.detect_mode(_plan(day_shift, mon.replace(hour=10)), mon.replace(hour=10))
    assert m["mode"] == "on_shift" and m["tone"] == "silent"
    # night_quiet: 나이트 01:00 (다음 날)
    tue1 = mon + timedelta(days=1, hours=1)
    m = situational.detect_mode(_plan(night_logged, tue1), tue1)
    assert m["mode"] == "night_quiet"
    # on_shift: 나이트 21:00 (깊은 밤 전)
    m = situational.detect_mode(_plan(night_logged, mon.replace(hour=21)), mon.replace(hour=21))
    assert m["mode"] == "on_shift"
    # post_shift: 데이 퇴근 20:00, 21:30
    t = mon.replace(hour=21, minute=30)
    m = situational.detect_mode(_plan(day_shift, t), t)
    assert m["mode"] == "post_shift" and m["tone"] == "calm"
    # morning_off: 수요일 13:00, 임박한 근무 없음
    wed = datetime(2026, 12, 30, 13, 0, tzinfo=KST)
    m = situational.detect_mode(_plan(None, wed), wed)
    assert m["mode"] == "morning_off" and m["calendar_provided"] is False
    # weekend_relaxed: 토요일 17:00, 월요일 데이만 있음
    sat = datetime(2026, 12, 26, 17, 0, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    m = situational.detect_mode(_plan(rows, sat), sat)
    assert m["mode"] == "weekend_relaxed" and m["tone"] == "relaxed"
    assert set(situational.MODES) == {"pre_day", "pre_night", "on_shift", "night_quiet", "post_shift",
                                      "weekend_relaxed", "morning_off"}


def test_pre_shift_briefing_has_commute_weather_slot_deadlines_and_signal():
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)             # 08:00 데이 출근 2시간 전
    rows = [_row("데이", mon.replace(hour=8), 12)]
    res = situational.build(mon, plan=_plan(rows, mon), cards_summary=_cards_summary(mon, deadline_days=2),
                            signal_line="USD/KRW 1462.5", memory_summary="기억 요약 (1개)\n· 선호: 짧게")
    assert res["mode"] == "pre_day"
    text = res["text"]
    assert "출근 준비" in text and "데이" in text and "08:00" in text
    assert "날씨 확인 창" in text and "지어내지 않아요" in text            # 날씨 값은 지어내지 않음
    assert "신한 B.Big" in text and "P1" in text and "남은 실적 22,010원" in text   # 마감 D-2 → P1 통과
    assert "USD/KRW 1462.5" in text
    assert "--chat" in text and "외부 호출 0회" in text
    assert any(i["priority"] == "P1" and i["kind"] == "card" for i in res["passed"])


def test_on_shift_and_night_quiet_pass_only_p0_and_batch_rest():
    mon = datetime(2026, 12, 28, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    now = mon.replace(hour=10)
    # P0 카드(마감 D-1) + P1 카드 아님(임박 근무는 없음) → D-1 은 P0, 시그널 P2 는 보류
    res = situational.build(now, plan=_plan(rows, now), cards_summary=_cards_summary(now, deadline_days=1),
                            signal_line="USD/KRW 1462.5")
    assert res["mode"] == "on_shift"
    assert [i["priority"] for i in res["passed"]] == ["P0"]
    assert all(i["priority"] != "P0" for i in res["deferred"]) and res["deferred_count"] >= 2
    assert "퇴근 후" in res["next_window"] and "퇴근 후" in res["text"]
    assert "P0" in res["headline"]
    # night_quiet 01:00 — P0 만, D-2 P1 도 보류
    tue1 = mon + timedelta(days=1, hours=1)
    nrows = [_row("나이트", mon.replace(hour=8), 24)]
    res2 = situational.build(tue1, plan=_plan(nrows, tue1), cards_summary=_cards_summary(tue1, deadline_days=2))
    assert res2["mode"] == "night_quiet"
    assert res2["passed"] == [] and res2["deferred_count"] >= 1          # P1 카드도 보류
    assert "조용한 나이트" in res2["headline"]


def test_post_shift_weekend_and_snooze_behaviors():
    mon = datetime(2026, 12, 28, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    # post_shift: 21:30, D-1 카드 P0 는 통과, D-2 P1·시그널 P2 는 보류(조용히)
    t = mon.replace(hour=21, minute=30)
    res = situational.build(t, plan=_plan(rows, t), cards_summary=_cards_summary(t, deadline_days=2),
                            signal_line="USD/KRW 1462.5")
    assert res["mode"] == "post_shift" and "퇴근" in res["headline"]
    assert all(i["priority"] == "P0" for i in res["passed"]) and res["deferred_count"] >= 2
    assert "조용히 쉬어" in res["text"]
    # weekend_relaxed: 열린 선택지 + 주간 개요
    sat = datetime(2026, 12, 26, 17, 0, tzinfo=KST)
    srows = [_row("데이", mon.replace(hour=8), 12)]
    res = situational.build(sat, plan=_plan(srows, sat), cards_summary=_cards_summary(sat, deadline_days=2),
                            signal_line="USD/KRW 1462.5")
    assert res["mode"] == "weekend_relaxed" and "주말" in res["headline"]
    assert res["open_choices"] and "열린 선택지" in res["text"] and "이번 주 근무" in res["text"]
    # snooze(기억 TTL 메모) 활성 — pre_day 여도 P0 만
    pre = mon.replace(hour=6)
    snooze_items = [{"id": "mem-aaaaaaaa", "tag": "shift", "note": "알림 일시중지 60분",
                     "expires_at": _iso(pre + timedelta(minutes=30))}]
    res = situational.build(pre, plan=_plan(rows, pre), cards_summary=_cards_summary(pre, deadline_days=2),
                            memory_items=snooze_items)
    assert res["snooze"] and "일시중지" in res["headline"]
    assert all(i["priority"] == "P0" for i in res["passed"]) and res["deferred_count"] >= 1


def test_cli_situational_brief_json_and_guards(tmp_path):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True)
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)
    (snap / "calendar.json").write_text(json.dumps([_row("데이", mon.replace(hour=8), 12)]), encoding="utf8")
    cards = {"as_of": _iso(mon), "cards": [{"name": "신한 B.Big", "spend": 247990, "target": 270000,
                                             "rate": 0.05, "cap": 30000,
                                             "deadline": (mon.date() + timedelta(days=2)).isoformat()}],
             "fixed_costs": []}
    (snap / "cards.json").write_text(json.dumps(cards), encoding="utf8")
    memory_store.MemoryStore(root, {}).remember("선호: 아침 브리핑은 짧게", "pref", now=mon)

    env = {k: v for k, v in os.environ.items() if k not in ("DIGEST_SNAPSHOT_DIR", "JARVIS_MEMORY_PATH")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})

    def run(*args):
        return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=root,
                              capture_output=True, text=True, timeout=60, env=env)

    p = run("--situational-brief", "--now", _iso(mon))
    assert p.returncode == 0, p.stderr
    assert "자비스 모드: 출근 준비" in p.stdout and "데이" in p.stdout and "신한 B.Big" in p.stdout
    assert "아침 브리핑은 짧게" in p.stdout and "외부 호출 0회" in p.stdout
    p = run("--situational-brief", "--now", _iso(mon), "--situational-json")
    assert p.returncode == 0
    data = json.loads(p.stdout)
    assert data["mode"] == "pre_day" and data["external_calls"] == 0 and data["deferred_count"] >= 0
    assert any(i["priority"] == "P1" for i in data["passed"])
    assert run("--situational-brief", "--now", "bad-date").returncode == 2
    assert run("--now", _iso(mon)).returncode == 2
    assert run("--situational-brief", "--rollback-switches").returncode == 2


def test_status_page_shows_jarvis_mode_badge_memory_and_escapes(tmp_path):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True)
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)
    cal = [_row("데이", mon.replace(hour=8), 12)]
    (snap / "calendar.json").write_text(json.dumps(cal), encoding="utf8")
    store = memory_store.MemoryStore(root, {})
    store.remember("선호: 기억 <b>강조</b> 표시", "pref", now=mon)
    env = {"ALLOW_PAID_API": "0"}
    model = status_page.collect_status(mon, root, env, doctor_checks=None)
    sit = model["situational"]
    assert sit["mode"] == "pre_day" and "출근 준비" in sit["mode_label"]
    html_text = status_page.render_html(model)
    assert "자비스 모드" in html_text and "출근 준비" in html_text
    # 기본(show_texts=False): 기억 원문은 HTML에 넣지 않고 건수·분류만
    assert "선호: 기억" not in html_text and "강조" not in html_text
    assert "기억 1개 (선호 1)" in html_text
    assert "--chat" in html_text
    # 명시적 허용(show_texts=True)일 때만 원문 — 그래도 _esc 로 이스케이프
    model2 = status_page.collect_status(mon, root, env, doctor_checks=None, show_texts=True)
    html2 = status_page.render_html(model2)
    assert "선호: 기억 &lt;b&gt;강조&lt;/b&gt; 표시" in html2 and "<b>강조</b>" not in html2
    cleaned = html_text.replace("http://www.w3.org/2000/svg", "")       # 인라인 SVG 네임스페이스만 예외
    assert "http://" not in cleaned and "https://" not in cleaned and "<script" not in html_text.lower()
    assert status_page.pii_check_html(html_text, env) == []


def test_stale_card_and_fixed_cost_are_not_promoted_to_urgent():
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    cards = {"provided": True, "as_of": mon, "cards": [{
        "name": "신한 B.Big", "spend": 247990, "target": 270000, "rate": 0.05, "cap": 30000,
        "deadline": (mon.date() + timedelta(days=0)).isoformat(), "remaining_to_target": 22010,
        "observed_stale": True, "stale_reason": "관측 오래됨"}],
        "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": mon.date(), "autopay": False,
                         "soon": True, "overdue": True, "observed_stale": True}],
        "overdue_fixed_costs": [{"name": "통신요금", "amount": 55000, "due": mon.date(),
                                 "observed_stale": True}], "warnings": [], "totals": {}}
    res = situational.build(mon, plan=_plan(rows, mon), cards_summary=cards)
    # 오래된 카드·고정비는 마감 D-0 여도 P0/P1 로 승격하지 않는다 — 갱신 필요 P2 만
    assert not any(i["kind"] in ("card", "fixed") for i in res["passed"])
    assert not any(i["priority"] in ("P0", "P1") and i["kind"] in ("card", "fixed") for i in res["deferred"])
    data_items = [i for i in res["deferred"] if i["kind"] == "data"]
    assert data_items and all(i["priority"] == "P2" for i in data_items)
    assert any("카드 관측이 오래됨" in i["title"] for i in data_items)
    assert any("고정비 관측이 오래됨" in i["title"] for i in data_items)
    assert "남은 실적" not in res["text"]                     # 오래된 금액을 사실처럼 표시하지 않음


def test_snooze_requires_exact_phrase_shift_tag_and_future_expiry():
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    cards = _cards_summary(mon, deadline_days=2)
    future = _iso(mon + timedelta(minutes=30))
    past = _iso(mon - timedelta(minutes=30))
    base = {"id": "mem-aaaaaaaa", "tag": "shift", "note": "알림 일시중지 60분", "expires_at": future}
    ok = situational.build(mon, plan=_plan(rows, mon), cards_summary=cards, memory_items=[base])
    assert ok["snooze"] is not None and ok["deferred_count"] >= 1
    negatives = [
        {**base, "note": "알림 일시중지 필요 없음"},            # 정확 문구 아님
        {**base, "note": "알림 일시중지 60분 그리고 장보기"},     # fullmatch 아님
        {**base, "tag": "pref"},                               # 태그 불일치
        {**base, "expires_at": None},                          # TTL 없음
        {**base, "expires_at": past},                          # 이미 만료
        {**base, "expires_at": "not-a-date"},                  # 형식 오류
    ]
    for rec in negatives:
        res = situational.build(mon, plan=_plan(rows, mon), cards_summary=cards, memory_items=[rec])
        assert res["snooze"] is None, rec


def test_shift_modes_hide_deferred_titles_and_mark_preview_and_coverage():
    mon = datetime(2026, 12, 28, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12), _row("데이", mon.replace(hour=8) + timedelta(days=1), 12)]
    now = mon.replace(hour=14)
    res = situational.build(now, plan=_plan(rows, now), cards_summary=_cards_summary(now, deadline_days=2),
                            signal_line="USD/KRW 1462.5")
    assert res["mode"] == "on_shift" and res["deferred_count"] >= 1
    assert "USD/KRW 1462.5" not in res["text"]                  # 보류 본문은 지금 표시하지 않음
    assert f"보류 {res['deferred_count']}건" in res["text"]
    assert "미리보기" in res["text"] and res["delivery"] == "preview_only"
    # 조회 범위(coverage) 미확인 → 휴무로 단정하지 않는다는 표시
    sat = datetime(2026, 12, 26, 17, 0, tzinfo=KST)
    wk = [_row("데이", mon.replace(hour=8), 12)]
    res2 = situational.build(sat, plan=_plan(wk, sat))
    assert res2["mode"] == "weekend_relaxed" and res2["coverage_unknown"] is True
    assert any("조회 범위 미확인" in n for n in res2["notes"]) and "조회 범위 미확인" in res2["text"]
    assert res2["delivery"] == "preview_only"


def test_cli_rejects_situational_aux_with_other_commands_before_saving(tmp_path):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k not in ("DIGEST_SNAPSHOT_DIR", "JARVIS_MEMORY_PATH")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})

    def run(*args):
        return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=root,
                              capture_output=True, text=True, timeout=60, env=env)

    p = run("--remember", "메모", "--tag", "fact", "--now", "bad-date")
    assert p.returncode == 2 and not (root / "state" / "memory.jsonl").exists()
    p = run("--remember", "메모", "--tag", "fact", "--now", _iso(datetime(2026, 12, 28, 6, 0, tzinfo=KST)))
    assert p.returncode == 2 and not (root / "state" / "memory.jsonl").exists()
    p = run("--chat", "상태", "--situational-json")
    assert p.returncode == 2
    p = run("--situational-brief", "--now", "bad-date")
    assert p.returncode == 2


def test_snooze_range_is_1_to_1440_minutes():
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)
    future = _iso(mon + timedelta(hours=25))
    base = {"id": "mem-bbbbbbbb", "tag": "shift", "expires_at": future}
    assert situational.is_snooze({**base, "note": "알림 일시중지 1분"}, mon) is True
    assert situational.is_snooze({**base, "note": "알림 일시중지 999분"}, mon) is True
    assert situational.is_snooze({**base, "note": "알림 일시중지 1440분"}, mon) is True
    for bad in ("알림 일시중지 0분", "알림 일시중지 1441분", "알림 일시중지 14400분", "알림 일시중지 60분 추가"):
        assert situational.is_snooze({**base, "note": bad}, mon) is False, bad


def test_coverage_must_actually_cover_current_judgement_window():
    mon = datetime(2026, 12, 28, 6, 0, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    # 지금±3시간을 덮는 조회 범위 → coverage_unknown False
    p_ok = situational.shifts.plan(rows, mon, coverage=(mon - timedelta(hours=3), mon + timedelta(hours=3)))
    res = situational.build(mon, plan=p_ok)
    assert res["coverage_unknown"] is False and not any("조회 범위 미확인" in n for n in res["notes"])
    # 미래만·과거만·짧은 범위 → 미확인
    for cov in ((mon + timedelta(days=1), mon + timedelta(days=2)),
                (mon - timedelta(days=2), mon - timedelta(days=1)),
                (mon - timedelta(hours=1), mon + timedelta(hours=1))):
        p_bad = situational.shifts.plan(rows, mon, coverage=cov)
        res = situational.build(mon, plan=p_bad)
        assert res["coverage_unknown"] is True, cov
        assert any("조회 범위 미확인" in n for n in res["notes"])


def test_p0_only_modes_hide_deferred_and_memory_bodies_from_all_outputs(tmp_path):
    import json as _json

    mon = datetime(2026, 12, 28, tzinfo=KST)
    rows = [_row("데이", mon.replace(hour=8), 12)]
    now = mon.replace(hour=14)
    mem_items = [{"id": "mem-cccccccc", "tag": "fact", "note": "개인 메모 원문 ZZTOP",
                  "expires_at": _iso(now + timedelta(hours=2))}]
    res = situational.build(now, plan=_plan(rows, now), cards_summary=_cards_summary(now, deadline_days=2),
                            signal_line="USD/KRW 1462.5", memory_items=mem_items)
    assert res["mode"] == "on_shift" and res["bodies_hidden"] is True
    assert res["deferred"] == [] and res["deferred_count"] >= 1 and res["open_choices"] == []
    blob = _json.dumps(res, ensure_ascii=False)
    assert "USD/KRW" not in blob and "ZZTOP" not in blob               # JSON 에도 보류·기억 원문 없음
    assert "기억 1개 (사실 1)" in res["memory_summary"]
    assert "USD/KRW" not in res["text"] and "ZZTOP" not in res["text"]
    # 대시보드에도 coverage 미확인·미리보기 문구
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True)
    six = mon.replace(hour=6)
    (snap / "calendar.json").write_text(_json.dumps([_row("데이", six.replace(hour=8), 12)]), encoding="utf8")
    model = status_page.collect_status(six, root, {"ALLOW_PAID_API": "0"}, doctor_checks=None)
    html_text = status_page.render_html(model)
    assert "캘린더 조회 범위 미확인" in html_text and "미리보기 — 알림 예약·발송을 제어하지 않아요" in html_text
