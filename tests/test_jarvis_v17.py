"""v17 — 캘린더 조회 창 48h → 7일(168h) 확장 · 경계/중복/KST/종일/근무 충돌 검증 테스트."""

import json
from datetime import datetime, timedelta

import pytest

from debate import daily_digest, proactive, shifts, snapshots, status_page, weekly_brief
from debate.jarvis import Daemon
from debate.watchers import calendar

KST = daily_digest.KST
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=KST)             # 월요일 07:00
SUNDAY = datetime(2026, 12, 27, 21, 0, tzinfo=KST)          # 일요일 21:00


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class RecordingWeb:
    def __init__(self):
        self.posts: list[dict] = []
        self.attempts: list[dict] = []

    async def _call(self, method, params):
        if method == "conversations.history":
            return {"ok": True, "messages": [], "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(method)

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, blocks=None):
        self.attempts.append({"text": text, "blocks": blocks, "client_msg_id": client_msg_id,
                              "metadata": metadata, "thread_ts": thread_ts})
        ts = f"{2000 + len(self.posts)}.{len(self.attempts)}"
        self.posts.append({"ts": ts, "channel": channel, "text": text, "blocks": blocks,
                           "client_msg_id": client_msg_id, "metadata": metadata, "thread_ts": thread_ts})
        return {"ok": True, "ts": ts}

    async def history(self, channel, *, limit=50, oldest=None):
        return [{"ts": p["ts"], "text": p["text"], "metadata": p["metadata"]}
                for p in self.posts if p["channel"] == channel][-limit:]


class RecordingCalendar:
    """조회 범위 [start, end) 안의 행만 돌려주고, 요청 범위를 기록한다."""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls: list[tuple[datetime, datetime]] = []

    async def events(self, start, end):
        self.calls.append((start, end))
        out = []
        for r in self.rows:
            s = calendar.instant(r["start"])
            e = calendar.instant(r["end"])
            if s < end and e > start:
                out.append(r)
        return out


def _row(summary, start, hours, *, rid=None, updated="v1"):
    return {"id": rid or summary, "updated": updated, "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _allday(summary, day, days=1, *, rid=None):
    start = datetime.fromisoformat(day).replace(tzinfo=KST)
    end = start + timedelta(days=days)
    return {"id": rid or summary, "updated": "v1", "summary": summary,
            "start": {"date": start.date().isoformat()}, "end": {"date": end.date().isoformat()}}


def _env(**extra):
    env = {"OLDEST": "0", "WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
           "EXECUTION_MODE": "local", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
           "BRIEFING_MINUTES": "60"}
    env.update(extra)
    return env


# ── 창 설정 ──────────────────────────────────────────────────────────────────
def test_window_hours_default_configurable_and_validated():
    assert calendar.WINDOW_HOURS == 168 and calendar.PAST_DAYS == 7
    assert calendar.parse_window_hours(None) == 168
    assert calendar.parse_window_hours("") == 168 and calendar.parse_window_hours("  ") == 168
    assert calendar.parse_window_hours("48") == 48 and calendar.parse_window_hours(" 336 ") == 336
    assert calendar.window_from_env({"CALENDAR_WINDOW_HOURS": "48"}) == 48
    assert calendar.window_from_env({}) == 168
    for bad in ("0", "-1", "337", "abc", "48.5", "1e3"):
        with pytest.raises(ValueError, match="CALENDAR_WINDOW_HOURS"):
            calendar.parse_window_hours(bad)
    start, end = calendar.coverage_range(NOW)
    assert start == NOW - timedelta(days=7) and end == NOW + timedelta(hours=168)
    # 요청 범위는 양옆 24시간 여유 포함 — 정규화(08:00 로깅→20:00)가 원본과 어긋나는 구간을 놓치지 않게
    q_start, q_end = calendar.query_range(NOW)
    assert q_start == NOW - timedelta(days=7, hours=24) and q_end == NOW + timedelta(hours=192)
    with pytest.raises(ValueError):
        calendar.query_range(NOW, 0)
    with pytest.raises(ValueError):
        calendar.coverage_range(NOW, 999)


async def test_poll_and_detect_use_window_and_boundaries():
    # 창 안(+73시간)의 충돌은 잡고, 창 밖(48시간 설정)에서는 같은 일정을 건너뛴다
    rows = [
        _row("데이", datetime(2026, 12, 31, 8, 0, tzinfo=KST), 12, rid="sh1"),
        _row("회의", datetime(2026, 12, 31, 10, 0, tzinfo=KST), 1, rid="ev1"),
    ]
    items = await calendar.poll(calendar.MockCalendar(rows), NOW)
    assert set(items) == {"calendar:ev1:v1"} and "충돌" in items["calendar:ev1:v1"]["topic"]
    assert await calendar.poll(calendar.MockCalendar(rows), NOW, window_hours=48) == {}
    assert calendar.detect(calendar.entries(rows), NOW, window_hours=48) == {}

    # 경계: 종료 == now 는 빠지고, 시작 == horizon 은 열린 구간이라 빠진다. 맞닿은 일정은 충돌 아님.
    horizon = NOW + timedelta(hours=168)
    edge_rows = [
        _row("데이", datetime(2026, 12, 28, 0, 0, tzinfo=KST), 7, rid="ended"),          # end == NOW
        _row("오피스", horizon - timedelta(hours=2), 4, rid="sh2"),                      # horizon 넘어까지 이어지는 근무
        _row("경계밖", horizon, 1, rid="athorizon"),
        _row("경계안", horizon - timedelta(hours=1), 1, rid="justinside"),
        _row("데이", datetime(2026, 12, 31, 8, 0, tzinfo=KST), 12, rid="sh3"),            # 08~20
        _row("맞닿음", datetime(2026, 12, 31, 20, 0, tzinfo=KST), 1, rid="touching"),      # 데이 종료에 맞닿음
    ]
    found = calendar.detect(calendar.entries(edge_rows), NOW)
    assert "calendar:ended:v1" not in found and "calendar:athorizon:v1" not in found
    assert "calendar:touching:v1" not in found
    assert "calendar:justinside:v1" in found and "calendar:sh2:v1" not in found
    assert "오피스 충돌" in found["calendar:justinside:v1"]["topic"]

    # 2시간 임박 경계: now+2h 까지가 urgent, 시작이 now 이전이면 임박 아님
    urgent_rows = [
        _row("임박", NOW + timedelta(hours=2), 1, rid="u1"),
        _row("곧아님", NOW + timedelta(hours=2, seconds=1), 1, rid="u2"),
        _row("이미시작", NOW - timedelta(minutes=30), 1, rid="u3"),
    ]
    got = calendar.detect(calendar.entries(urgent_rows), NOW)
    assert got["calendar:u1:v1"]["urgent"] is True
    # 임박도 충돌도 아니면 알림 항목을 만들지 않는다(경계: now+2h+1초 · 이미 시작한 일정)
    assert "calendar:u2:v1" not in got and "calendar:u3:v1" not in got


async def test_daemon_requests_7day_window_and_stores_coverage(tmp_path):
    rows = [_row("나이트", datetime(2026, 12, 27, 8, 0, tzinfo=KST), 24)]      # 12/27 20:00~12/28 08:00
    source = RecordingCalendar(rows)
    web = RecordingWeb()
    clock = Clock(SUNDAY)
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WEEKLY_BRIEF="1", WATCH_SLACK="0"), True,
                 calendar_source=source, clock=clock)
    await app.tick()
    assert source.calls == [(SUNDAY - timedelta(days=7, hours=24), SUNDAY + timedelta(hours=192))]
    assert app.state["last_calendar_coverage"] == [
        (SUNDAY - timedelta(days=7)).isoformat(), (SUNDAY + timedelta(hours=168)).isoformat()]
    posts = [p for p in web.posts if "주간 브리핑" in (p["text"] or "")]
    assert len(posts) == 1
    text = "\n".join(b["text"]["text"] for b in posts[0]["blocks"][1:])
    assert "합계 1교대" in text and "일부만 보일 수 있음" not in text
    assert "나이트 12/27 20:00~12/28 08:00 KST" in text


async def test_calendar_window_env_48_restores_partial_and_invalid_env_raises(tmp_path):
    rows = [_row("나이트", datetime(2026, 12, 27, 8, 0, tzinfo=KST), 24)]
    source = RecordingCalendar(rows)
    web = RecordingWeb()
    clock = Clock(SUNDAY)
    app = Daemon(tmp_path / "w48", web, Demo_ledger(),
                 _env(WEEKLY_BRIEF="1", WATCH_SLACK="0", CALENDAR_WINDOW_HOURS="48"), True,
                 calendar_source=source, clock=clock)
    await app.tick()
    assert source.calls == [(SUNDAY - timedelta(days=7, hours=24), SUNDAY + timedelta(hours=72))]
    posts = [p for p in web.posts if "주간 브리핑" in (p["text"] or "")]
    text = "\n".join(b["text"]["text"] for b in posts[0]["blocks"][1:])
    assert "앞으로 48시간까지만 덮어요" in text and "합계 1교대" not in text
    for bad in ("abc", "0", "-5", "999"):
        with pytest.raises(ValueError, match="CALENDAR_WINDOW_HOURS"):
            Daemon(tmp_path / f"bad-{bad}", RecordingWeb(), Demo_ledger(),
                   _env(CALENDAR_WINDOW_HOURS=bad), True, calendar_source=source, clock=clock)


class Demo_ledger:
    """Ledger 대역 — 원장 동기화 호출만 받고 아무것도 쓰지 않는다."""

    def sync(self, channel, job):
        return None


# ── 주간 브리핑 7일 전체 렌더링 ───────────────────────────────────────────────
def _week_rows():
    return [
        _row("데이", datetime(2026, 12, 22, 8, 0, tzinfo=KST), 12),                # 지난 7일 안(12h)
        _row("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), 24),              # 지난 7일 안(보정 20:00→08:00 12h)
        _row("나이트", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 24),              # 다음 주: 12/29 20:00~12/30 08:00
        _row("데이", datetime(2026, 12, 31, 8, 0, tzinfo=KST), 12),                # 다음 주: 12/31 08:00~20:00
        _row("일정", datetime(2026, 12, 31, 10, 0, tzinfo=KST), 1, rid="ev1"),      # 데이와 겹침
        _allday("일정", "2026-12-30", 1, rid="ad1"),                                # 12/30 00:00~24:00 → 나이트와 겹침
    ]


def test_weekly_brief_renders_full_7day_window_with_night_fix_and_conflicts():
    now = SUNDAY
    rows = _week_rows()
    weekly = weekly_brief.build_weekly(
        now, calendar_rows=rows, cards_snapshot=None, budget=None, usage_rows=[],
        coverage=(now - timedelta(days=7), now + timedelta(hours=168)))
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    # 지난 7일 근무 24.0시간 (조회 범위가 지난 7일을 덮음)
    assert "지난 7일 근무 24.0시간" in text
    # 다음 주 3교대 전체: 나이트 보정 + 데이 + 합계, 부분 표시 없음
    assert "나이트 12/29 20:00~12/30 08:00 KST (12.0시간)" in text
    assert "로깅 12/29 08:00 → 실제 12/29 20:00 보정" in text
    assert "데이 12/31 08:00~12/31 20:00 KST (12.0시간)" in text
    assert "합계 2교대 · 24.0시간" in text and "일부만 보일 수 있음" not in text
    # 종일 일정은 근무로 세지 않고, 근무 충돌로만 표시한다
    assert "합계 3교대" not in text
    assert "⚠ 근무 충돌: 12/31 10:00~12/31 11:00 일정 (데이 근무와 겹침)" in text
    assert "⚠ 근무 충돌: 12/30 00:00~12/31 00:00 일정 (나이트 근무와 겹침)" in text
    md = weekly_brief.render_markdown(weekly)
    assert "합계 2교대" in md and "근무 충돌" in md


def test_weekly_brief_boundaries_duplicates_kst_and_coverage_edges():
    now = SUNDAY
    cov = (now - timedelta(days=7), now + timedelta(hours=168))
    # 경계: now+7일 정각 시작은 다음 주에 안 들어가고, now-7일 정각 이전 시작도 지난 7일 밖
    rows = [
        _row("데이", now, 12),                                              # 종료 == now → 빠짐
        _row("데이", now + timedelta(days=7), 12),                          # 시작 == now+7일 → 빠짐
        _row("데이", now + timedelta(days=7) - timedelta(minutes=1), 12),    # 안쪽 → 들어옴
        _row("데이", now + timedelta(hours=30), 12),
        _row("데이", now + timedelta(hours=30), 12),                        # 같은 근무 중복 행 → 한 번만
        _row("데이", now + timedelta(hours=60), 12),
    ]
    weekly = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=None, budget=None,
                                       usage_rows=[], coverage=cov)
    nxt = next(sec for sec in weekly["sections"] if sec["id"] == "next_week")
    kinds = [line for line in nxt["lines"] if line.startswith("데이")]
    assert len(kinds) == 3                                   # 중복 1건 제거, 경계 밖 2건 제외
    assert any("합계 3교대 · 36.0시간" in line for line in nxt["lines"])
    total = next(line for line in nxt["lines"] if line.startswith("합계"))
    assert "36.0시간" in total                              # 중복 근무가 두 번 세어지지 않았다

    # KST 변환: UTC 로 적힌 행도 KST 기준으로 읽는다 (23:00Z → 다음 날 08:00 KST)
    utc_rows = [{"summary": "데이",
                 "start": {"dateTime": "2026-12-28T23:00:00+00:00"},
                 "end": {"dateTime": "2026-12-29T11:00:00+00:00"}}]
    weekly_utc = weekly_brief.build_weekly(now, calendar_rows=utc_rows, cards_snapshot=None, budget=None,
                                           usage_rows=[], coverage=cov)
    utc_text = "\n".join(line for sec in weekly_utc["sections"] for line in sec["lines"])
    assert "데이 12/29 08:00~12/29 20:00 KST (12.0시간)" in utc_text and "12/28 23:00" not in utc_text

    # 조회 범위 경계: 정확히 지금+7일이면 전체, 1분 모자라면 부분 표시
    exact = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=None, budget=None,
                                      usage_rows=[], coverage=(now, now + timedelta(days=7)))
    exact_next = next(sec for sec in exact["sections"] if sec["id"] == "next_week")
    assert any(line.startswith("합계") for line in exact_next["lines"])
    short = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=None, budget=None,
                                      usage_rows=[], coverage=(now, now + timedelta(days=7) - timedelta(minutes=1)))
    short_next = next(sec for sec in short["sections"] if sec["id"] == "next_week")
    assert any("일부만 보일 수 있음" in line for line in short_next["lines"])


def test_shifts_conflicts_respect_kst_adjacency_and_all_day_events():
    now = SUNDAY
    rows = [
        _row("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 12),           # 12/29 08:00~20:00
        _row("일정", datetime(2026, 12, 29, 20, 0, tzinfo=KST), 1, rid="touch"),   # 맞닿음 → 충돌 아님
        _row("일정", datetime(2026, 12, 29, 19, 59, tzinfo=KST), 1, rid="over"),   # 겹침
        _allday("일정", "2026-12-29", 2, rid="allday"),                        # 12/29 종일 → 겹침
        _row("일정", datetime(2026, 12, 27, 10, 0, tzinfo=KST), 1, rid="past"),    # 과거 → 제외
    ]
    got = shifts.conflicts(rows, now)
    titles = [(c["start"].strftime("%m/%d %H:%M"), c["kinds"]) for c in got]
    assert ("12/29 19:59", ["데이"]) in titles and ("12/29 00:00", ["데이"]) in titles
    assert all(c["start"] != datetime(2026, 12, 29, 20, 0, tzinfo=KST) for c in got)
    assert all(c["start"] > now for c in got)
    assert shifts.conflicts(None, now) == []


def test_sanitize_calendar_window_covers_past_7_days():
    now = NOW
    raw = [
        _row("데이", now - timedelta(days=3), 12),
        _row("데이", now - timedelta(days=8), 12),          # 7일 경계 밖이지만 ±24h 여유가 걸쳐 있음(v18)
        _row("데이", now - timedelta(days=9), 12),          # 여유 밖 → 버림
        _row("데이", now + timedelta(days=7), 12),
    ]
    rows, _dropped = snapshots.sanitize_calendar(raw, now=now)
    assert len(rows) == 3                                       # 과거 7일 + 경계 여유 24h
    starts = sorted(r["start"]["dateTime"][:10] for r in rows)
    assert (now - timedelta(days=9)).date().isoformat() not in starts
    rows_strict, _ = snapshots.sanitize_calendar(raw, now=now, past_hours=24, margin_hours=0)
    assert len(rows_strict) == 1
    rows_no_margin, _ = snapshots.sanitize_calendar(raw, now=now, margin_hours=0)
    assert len(rows_no_margin) == 2
    assert snapshots.CALENDAR_QUERY_MARGIN_HOURS == 24


# ── 데몬·대시보드·능동 트리거 연결 ─────────────────────────────────────────────
async def test_daemon_proactive_weekly_high_fires_once_per_iso_week(tmp_path):
    # 지난 7일 동안 12시간 데이 4교대(48시간) → 주간 과로 힌트가 '검증된' 숫자로 나온다
    rows = [_row("데이", NOW - timedelta(days=d) + timedelta(hours=1), 12) for d in (1, 2, 3, 4)]
    source = RecordingCalendar(rows)
    web = RecordingWeb()
    clock = Clock(NOW)
    app = Daemon(tmp_path, web, Demo_ledger(), _env(PROACTIVE="1", WATCH_SLACK="0"), True,
                 calendar_source=source, clock=clock)
    await app.tick()
    fired = [k for k in app.state["jobs"] if k.startswith("proactive:fatigue:weekly_high:")]
    if not fired:
        fired = [k for k in app.state["done"] if k.startswith("proactive:fatigue:weekly_high:")]
    iso = NOW.isocalendar()
    assert fired and all(f"proactive:fatigue:weekly_high:{iso[0]}-W{iso[1]:02d}#" in k for k in fired)
    deliver_msgs = [p["text"] for p in web.posts if "최근 7일 근무가 48.0시간" in (p["text"] or "")]
    assert len(deliver_msgs) == 1
    # 다음 날: 같은 주 → 같은 id + 쿨다운으로 다시 말 걸지 않는다
    clock.now = NOW + timedelta(days=1)
    rows2 = [_row("데이", clock.now - timedelta(days=d) + timedelta(hours=1), 12) for d in (1, 2, 3, 4)]
    source.rows = rows2
    await app.tick()
    assert len([p for p in web.posts if "최근 7일 근무가 48.0시간" in (p["text"] or "")]) == 1
    # 같은 ISO 주의 일요일(월요일 발송 6일 뒤)에도 다시 나가지 않는다 — 쿨다운 168시간
    clock.now = NOW + timedelta(days=6)
    assert clock.now.isocalendar()[:2] == NOW.isocalendar()[:2]
    rows_sun = [_row("데이", clock.now - timedelta(days=d) + timedelta(hours=1), 12) for d in (1, 2, 3, 4)]
    source.rows = rows_sun
    await app.tick()
    assert len([p for p in web.posts if "최근 7일 근무가 48.0시간" in (p["text"] or "")]) == 1
    # 다음 주가 되면 새 주 id 라 다시 울린다
    clock.now = NOW + timedelta(days=7)
    rows3 = [_row("데이", clock.now - timedelta(days=d) + timedelta(hours=1), 12) for d in (1, 2, 3, 4)]
    source.rows = rows3
    await app.tick()
    assert len([p for p in web.posts if "최근 7일 근무가 48.0시간" in (p["text"] or "")]) == 2


def test_status_page_never_mixes_state_coverage_with_snapshot_rows(tmp_path):
    now = SUNDAY
    rows = [_row("데이", now - timedelta(days=1) + timedelta(hours=11), 12)]     # 12/26 08:00~20:00 (지난 7일)
    snap_dir = tmp_path / "state" / "snapshots"
    snap_dir.mkdir(parents=True)
    (snap_dir / "calendar.json").write_text(json.dumps(rows), encoding="utf8")
    # 데몬 state 의 실시간 조회 범위(last_calendar_coverage)가 있어도 별도 스냅샷에 적용하지 않는다
    (tmp_path / "state" / "processed.json").write_text(json.dumps({
        "last_calendar_coverage": [(now - timedelta(days=7)).isoformat(),
                                   (now + timedelta(hours=168)).isoformat()],
    }), encoding="utf8")
    model = status_page.collect_status(now, tmp_path, {}, doctor_checks=None)
    assert model["plan"]["fatigue"]["weekly_ready"] is False
    assert "계산 불가" in status_page.render_html(model)
    # 같은 조회 결과로 스냅샷과 범위를 함께 넘겼을 때만(명시적) 숫자를 낸다
    model2 = status_page.collect_status(
        now, tmp_path, {}, doctor_checks=None,
        calendar_coverage=(now - timedelta(days=7), now + timedelta(hours=168)))
    assert model2["plan"]["fatigue"]["weekly_ready"] is True
    assert model2["plan"]["fatigue"]["weekly_hours"] == 12.0
    assert "최근 7일 12.0시간" in status_page.render_html(model2)
    # 범위가 지난 7일을 덮지 않으면 숫자를 내지 않는다
    model3 = status_page.collect_status(
        now, tmp_path, {}, doctor_checks=None,
        calendar_coverage=(now - timedelta(days=2), now + timedelta(hours=168)))
    assert model3["plan"]["fatigue"]["weekly_ready"] is False


def test_digest_window_hours_default_168_and_configurable():
    now = NOW
    rows = [_row("데이", now + timedelta(hours=30), 12),            # 다음 근무 (48시간 밖, 7일 안)
            _row("데이", now + timedelta(hours=50), 12)]            # 그 다음 근무
    digest = daily_digest.build_digest(now, calendar_rows=rows, cards_snapshot=None, budget=None)
    shift_sec = next(sec for sec in digest["sections"] if sec["id"] == "shift")
    assert any("· 예정 데이" in line for line in shift_sec["lines"])
    narrow = daily_digest.build_digest(now, calendar_rows=rows, cards_snapshot=None, budget=None,
                                       window_hours=24)
    narrow_sec = next(sec for sec in narrow["sections"] if sec["id"] == "shift")
    assert not any("· 예정" in line for line in narrow_sec["lines"])
    # 다음 근무 줄은 범위 밖이어도 남는다 — 범위는 '예정' 목록에만 적용된다
    assert any(line.startswith("다음 근무: 데이") for line in narrow_sec["lines"])


def test_proactive_fatigue_weekly_high_id_uses_iso_week():
    plan = {"provided": True, "fatigue": {
        "available": True, "weekly_ready": True, "weekly_hours": 52.0, "weekly_note": "",
        "consecutive": 1, "min_rest_hours": 20.0,
        "hints": [{"kind": "weekly_high", "severity": "warn", "text": "x"}],
    }}
    trig = proactive.fatigue_triggers(plan, NOW)
    iso = NOW.isocalendar()
    assert [t["id"] for t in trig] == [f"fatigue:weekly_high:{iso[0]}-W{iso[1]:02d}"]
    assert trig[0]["cooldown_hours"] == proactive.WEEKLY_FATIGUE_COOLDOWN_HOURS
    end_of_day = (NOW.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).isoformat()
    assert trig[0]["expires"] == end_of_day


# ── v17 리뷰 보강 회귀 테스트 ────────────────────────────────────────────────────
class ContainedCalendar:
    """원본 일정의 [start, end] 가 조회 범위 안에 **완전히** 들어오는 행만 돌려주는 소스.

    경계에 걸친 일정을 돌려주지 않는 조달자를 흉내 낸다 — v17 보강의 여유 구간(±24h)이 없으면
    원본 08:00 로깅 나이트(정규화 20:00~08:00)가 조회 경계에서 통째로 빠질 수 있다.
    """

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def events(self, start, end):
        self.calls.append((start, end))
        out = []
        for r in self.rows:
            s, e = calendar.instant(r["start"]), calendar.instant(r["end"])
            if s >= start and e <= end:
                out.append(r)
        return out


async def test_query_margin_keeps_night_shift_clipped_to_coverage(tmp_path):
    # 일요일 21:00 기준: 지난 7일 = [12/20 21:00, 12/27 21:00]. 12/20 08:00 로깅 나이트 → 정규화 12/20 20:00~12/21 08:00.
    # 검증 범위와 겹치는 부분은 11시간(21:00~08:00) — 원본 시각은 범위 시작보다 13시간 앞선다.
    night = _row("나이트", datetime(2026, 12, 20, 8, 0, tzinfo=KST), 25)      # 원본 12/20 08:00 ~ 12/21 09:00
    source = ContainedCalendar([night])
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WEEKLY_BRIEF="1", WATCH_SLACK="0"), True,
                 calendar_source=source, clock=Clock(SUNDAY))
    await app.tick()
    # 요청은 검증 범위보다 양쪽 24시간 넓다
    assert source.calls == [(SUNDAY - timedelta(days=7, hours=24), SUNDAY + timedelta(hours=192))]
    posts = [p for p in web.posts if "주간 브리핑" in (p["text"] or "")]
    text = "\n".join(b["text"]["text"] for b in posts[0]["blocks"][1:])
    assert "지난 7일 근무 11.0시간" in text                       # 정규화 뒤 범위로 잘라 11시간(12시간 아님)
    # 여유 없는 범위로 같은 소스를 부르면 원본 시각이 범위보다 앞서서 통째로 빠진다(보강 이유)
    rows_no_margin = await source.events(SUNDAY - timedelta(days=7), SUNDAY + timedelta(hours=168))
    assert rows_no_margin == []


def test_all_day_shift_rows_are_capped_at_12h_not_24h():
    day = shifts.normalize([_allday("데이", "2026-12-29")])
    assert len(day) == 1 and day[0]["hours"] == 12.0
    assert day[0]["start"] == datetime(2026, 12, 29, 8, 0, tzinfo=KST)
    assert day[0]["end"] == datetime(2026, 12, 29, 20, 0, tzinfo=KST)
    night = shifts.normalize([_allday("나이트", "2026-12-29")])
    assert night[0]["hours"] == 12.0 and night[0]["start"].hour == 20 and night[0]["end"].hour == 8
    weekly = weekly_brief.build_weekly(SUNDAY, calendar_rows=[_allday("데이", "2026-12-29")],
                                       cards_snapshot=None, budget=None, usage_rows=[],
                                       coverage=(SUNDAY - timedelta(days=7), SUNDAY + timedelta(hours=168)))
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    assert "데이 12/29 08:00~12/29 20:00 KST (12.0시간)" in text and "24.0시간" not in text


def test_weekly_conflict_titles_anonymized_by_default_shown_only_when_enabled():
    now = SUNDAY
    rows = [
        _row("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 12),
        _row("수민이 생일 연세리더스치과 예약", datetime(2026, 12, 29, 10, 0, tzinfo=KST), 1, rid="ev1"),
    ]
    cover = (now - timedelta(days=7), now + timedelta(hours=168))
    weekly = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=None, budget=None,
                                       usage_rows=[], coverage=cover)
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    md = weekly_brief.render_markdown(weekly)
    slack = json.dumps(weekly_brief.render_slack_blocks(weekly), ensure_ascii=False)
    assert "⚠ 근무 충돌: 12/29 10:00~12/29 11:00 일정 (데이 근무와 겹침)" in text
    for out in (text, md, slack):
        assert "수민이" not in out and "연세리더스" not in out
    shown = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=None, budget=None,
                                      usage_rows=[], coverage=cover, show_titles=True)
    shown_text = "\n".join(line for sec in shown["sections"] for line in sec["lines"])
    assert "수민이 생일 연세리더스치과 예약" in shown_text          # 명시적 설정에서만 원문


async def test_stale_calendar_jobs_are_dropped_before_send(tmp_path):
    source = RecordingCalendar([])                      # 이제 충돌 일정이 없다(취소·변경·지나감)
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WATCH_SLACK="0"), True,
                 calendar_source=source, clock=Clock(NOW))
    key = "calendar:ev9:v1"
    app.state["jobs"][key] = {"topic": "일정 데이 충돌 · 12/29 10:00~11:00 KST 대응안 검토. 회의",
                              "user": "", "thread": None, "urgent": False,
                              "expires": (NOW + timedelta(days=2)).isoformat()}
    app.save()
    await app.tick()
    assert key not in app.state["jobs"] and key in app.state["done"]
    assert app.state["calendar_cancelled"][-1]["key"] == key
    assert web.posts == []


async def test_calendar_jobs_held_when_fetch_fails_and_ambiguous_untouched(tmp_path):
    class DownCalendar:
        async def events(self, start, end):
            raise RuntimeError("calendar down")

    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WATCH_SLACK="0"), True,
                 calendar_source=DownCalendar(), clock=Clock(NOW))
    key = "calendar:ev9:v1"
    app.state["jobs"][key] = {"topic": "일정 데이 충돌 · 대응안 검토", "user": "", "thread": None,
                              "urgent": False, "expires": (NOW + timedelta(days=2)).isoformat()}
    app.save()
    with pytest.raises(RuntimeError):
        await app.tick()
    assert key in app.state["jobs"] and web.posts == []     # 조회 실패 → 보류(발송·취소 안 함)
    assert "calendar_cancelled" not in app.state


async def test_calendar_fallback_queue_queued_cancelled_ambiguous_kept(tmp_path):
    qdir = tmp_path / "logs" / "fallback"
    qdir.mkdir(parents=True)
    base = {"channel": "C1", "thread_ts": None, "created_at": NOW.isoformat(), "attempts": 0,
            "last_error": None, "delivered_at": None, "ts": None, "email_file": None, "payload_file": None}
    stale = dict(base, id="a1", key="calendar:ev1:v1", content_id="c1", text="일정 알림(취소됨)", status="queued")
    amb = dict(base, id="a2", key="calendar:ev2:v1", content_id="c2", text="일정 알림(불명)", status="ambiguous")
    (qdir / "queue.jsonl").write_text(
        json.dumps(stale, ensure_ascii=False) + "\n" + json.dumps(amb, ensure_ascii=False) + "\n", encoding="utf8")
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WATCH_SLACK="0"), True,
                 calendar_source=RecordingCalendar([]), clock=Clock(NOW))
    await app.tick()
    by_id = {e["id"]: e for e in app.notifier.entries}
    assert by_id["a1"]["status"] == "cancelled" and by_id["a1"]["cancel_reason"] == "calendar_stale"
    assert by_id["a2"]["status"] == "ambiguous"             # 불명 항목은 이력 대조 규칙에 맡긴다
    assert [p for p in web.posts if "일정 알림" in (p["text"] or "")] == []


# ── v17 리뷰 보강 2 회귀 테스트 ──────────────────────────────────────────────────
async def test_temporarily_resolved_calendar_job_is_not_done_and_urgent_realerts(tmp_path):
    base = datetime(2026, 12, 29, 8, 0, tzinfo=KST)             # 데이 08:00~20:00
    meeting = _row("회의", base + timedelta(hours=2), 1, rid="ev1", updated="u1")    # 10:00~11:00
    shift = _row("데이", base, 12, rid="sh1", updated="u1")

    class SwitchCalendar:
        def __init__(self, rows):
            self.rows = rows

        async def events(self, start, end):
            return list(self.rows)

    source = SwitchCalendar([shift, meeting])
    web = RecordingWeb()
    clock = Clock(base - timedelta(hours=6))                    # 02:00 조용한 시간 → P1 보류
    app = Daemon(tmp_path, web, Demo_ledger(),
                 _env(WATCH_SLACK="0", QUIET_START="23:00", QUIET_END="07:00"), True,
                 calendar_source=source, clock=clock)
    key = "calendar:ev1:u1"
    await app.tick()
    assert key in app.state["jobs"] and app.state["jobs"][key].get("deferred") is True
    assert web.posts == []
    # 근무가 잠깐 바뀌어 충돌이 해소 → 발송 전 폐기. 하지만 일정은 아직 살아있다 → done 에 넣지 않는다
    clock.now = base - timedelta(hours=5, minutes=55)           # 02:05
    source.rows = [meeting]
    await app.tick()
    assert key not in app.state["jobs"]
    assert key not in app.state["done"]                         # 일시적 해소 — 영구 폐기 아님
    rec = app.state["calendar_cancelled"][-1]
    assert rec["key"] == key and rec["permanent"] is False
    # 같은 일정이 2시간 이내로 임박(08:30 · 10:00 시작) → 같은 키로 P0 임박 알림이 다시 나간다
    clock.now = base + timedelta(minutes=30)
    source.rows = [shift, meeting]
    await app.tick()
    assert key in app.state["done"]
    assert any("임박 일정 알림" in (p["text"] or "") and "회의" in (p["text"] or "") for p in web.posts)


async def test_derived_debate_job_follows_parent_calendar_validity(tmp_path):
    now = NOW
    rows = [
        _row("데이", now + timedelta(hours=1), 12, rid="sh1"),                 # 08:00~20:00
        _row("미팅", now + timedelta(hours=2), 1, rid="ev1", updated="u1"),     # 09:00~10:00 → 임박+충돌
    ]
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WATCH_SLACK="0"), True,
                 calendar_source=RecordingCalendar(rows), clock=Clock(now))
    parent = "calendar:ev1:u1"
    derived = "debate:" + parent
    app.state["jobs"][derived] = {"topic": "일정 데이 충돌 · 대응안 검토", "user": "", "thread": None,
                                  "expires": (now + timedelta(days=1)).isoformat()}
    app.save()
    # 부모 일정이 유효(임박+충돌)하면 파생 작업도 유지된다(이 틱에 처리 시도 — 여기선 유효 키 확인만)
    await app.tick()
    assert parent in app.state["done"]
    # 이제 일정이 사라지면 파생 토론 작업은 부모를 따라 폐기된다
    root2 = tmp_path / "gone"
    app2 = Daemon(root2, RecordingWeb(), Demo_ledger(), _env(WATCH_SLACK="0"), True,
                  calendar_source=RecordingCalendar([]), clock=Clock(now))
    app2.state["jobs"][derived] = {"topic": "일정 데이 충돌 · 대응안 검토", "user": "", "thread": None,
                                   "expires": (now + timedelta(days=1)).isoformat()}
    app2.save()
    await app2.tick()
    assert derived not in app2.state["jobs"]


async def test_token_log_keys_are_not_revalidated_as_calendar_and_watch_off_holds(tmp_path):
    # TOKEN-LOG 키는 일정 키가 아니다(파생 로그) — 일정 재검증에서 제외
    assert Daemon._calendar_parent_key("calendar:ev1:u1:log:abcd1234") is None
    assert Daemon._calendar_parent_key("debate:calendar:ev1:u1:log:abcd1234") is None
    assert Daemon._calendar_parent_key("debate:calendar:ev1:u1") == "calendar:ev1:u1"
    assert Daemon._calendar_parent_key("calendar:ev1:u1") == "calendar:ev1:u1"
    assert Daemon._calendar_parent_key("briefing:2026-12-29:데이") is None
    # TODO: WATCH_CALENDAR=0 — 캘린더 감시 OFF 면 기존 일정 알림 검증을 못 하므로 발송을 보류한다
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo_ledger(), _env(WATCH_CALENDAR="0", WATCH_SLACK="0"), True,
                 calendar_source=RecordingCalendar([]), clock=Clock(NOW))
    key = "calendar:ev9:v1"
    app.state["jobs"][key] = {"topic": "일정 데이 충돌 · 대응안 검토", "user": "", "thread": None,
                              "urgent": True, "expires": (NOW + timedelta(days=2)).isoformat()}
    app.save()
    await app.tick()
    assert key in app.state["jobs"] and web.posts == []         # 감시 OFF → 미검증 일정 발송 보류


async def test_fallback_queued_imminent_alert_resurfaces_after_temporary_resolution(tmp_path):
    """Slack 503 → 큐 보관 → 충돌 해소(일시적) → 일정 임박 → P0 전달 1회 → 그 응답까지 유실돼도 이력 대조로 delivered."""
    base = datetime(2026, 12, 29, 8, 0, tzinfo=KST)             # 데이 08:00~20:00
    shift = _row("데이", base, 12, rid="sh1", updated="u1")
    meeting = _row("회의", base + timedelta(hours=2, minutes=30), 1, rid="ev1", updated="u1")   # 10:30~11:30

    class SwitchCalendar:
        def __init__(self, rows):
            self.rows = rows

        async def events(self, start, end):
            return list(self.rows)

    class FlakyWeb(RecordingWeb):
        def __init__(self):
            super().__init__()
            self.fail = True
            self.timeout = False

        async def post(self, channel, text, **kwargs):
            if self.fail:
                self.attempts.append({"text": text})
                raise RuntimeError("Slack 503 service unavailable")
            if self.timeout:
                # 게시는 됐는데 응답만 유실 — 같은 메시지 ID(metadata)로 남는다
                await super().post(channel, text, **kwargs)
                raise TimeoutError("read timed out")
            return await super().post(channel, text, **kwargs)

    key = "calendar:ev1:u1"
    web = FlakyWeb()
    source = SwitchCalendar([shift, meeting])
    clock = Clock(base)                                          # 08:00 — 10:30 일정은 아직 임박 아님(P1 충돌)
    app = Daemon(tmp_path, web, Demo_ledger(),
                 _env(WATCH_SLACK="0", FALLBACK_AFTER="2", FALLBACK_COOLDOWN_S="300"), True,
                 calendar_source=source, clock=clock)
    await app.tick()
    assert key in app.state["done"] and key not in app.state["jobs"]       # P1 을 폴백 큐에 보관하고 키를 done 에
    first_entry = next(e for e in app.notifier.entries if e.get("key") == key)
    assert first_entry["status"] == "queued" and web.posts == []
    # 근무가 잠깐 바뀌어 충돌이 해소 → 큐 항목은 취소되지만 일정은 살아있으므로 done 에서도 빼야 한다
    clock.now = base + timedelta(minutes=5)
    source.rows = [meeting]
    await app.tick()
    assert first_entry["status"] == "cancelled"
    assert key not in app.state["done"]
    assert app.state["calendar_rounds"][key] == 2                        # 다음 회차 메시지 키(#r2) 확정
    # 일정이 임박하면 같은 논리 키로 P0 임박 알림이 나간다 — 응답까지 유실돼도 새 회차 ID 라 이력 대조가 찾는다
    web.fail = False
    web.timeout = True
    clock.now = base + timedelta(minutes=45)                     # 08:45 — 10:30 은 1시간 45분 뒤
    source.rows = [shift, meeting]
    await app.tick()
    urgent_posts = [p for p in web.posts if "임박 일정 알림" in (p["text"] or "") and "회의" in (p["text"] or "")]
    assert len(urgent_posts) == 1
    new_id = (urgent_posts[0].get("metadata") or {}).get("event_payload", {}).get("id")
    assert new_id and new_id != first_entry["id"]                        # 취소된 회차의 메시지 ID 와 다르다
    amb = [e for e in app.notifier.entries if e.get("status") == "ambiguous"]
    assert len(amb) == 1 and amb[0]["id"] == new_id                      # 폴백 큐에도 같은 새 회차 ID
    # 다음 틱: 이력 대조로 delivered 처리(재전송 0)
    web.timeout = False
    clock.now = base + timedelta(minutes=50)
    await app.tick()
    assert amb[0]["status"] == "delivered"
    assert len([p for p in web.posts if "임박 일정 알림" in (p["text"] or "")]) == 1
    assert key in app.state["done"]


async def test_reactivated_p0_round2_recognized_by_revalidation_and_recovers_after_503(tmp_path):
    """회차 키(#r2)도 논리 부모로 재검증된다: 정상 일정의 #r2 폴백 항목은 허용, 부모가 없으면 취소."""
    assert Daemon._calendar_parent_key("calendar:ev1:u1#r2") == "calendar:ev1:u1"
    assert Daemon._calendar_parent_key("debate:calendar:ev1:u1#r2") == "calendar:ev1:u1"
    assert Daemon._calendar_parent_key("calendar:ev1:u1#r2:log:abcd1234") is None
    assert Daemon._calendar_parent_key("calendar:ev1:u1#notround") == "calendar:ev1:u1#notround"

    base = datetime(2026, 12, 29, 8, 0, tzinfo=KST)
    shift = _row("데이", base, 12, rid="sh1", updated="u1")
    meeting = _row("회의", base + timedelta(hours=2, minutes=30), 1, rid="ev1", updated="u1")   # 10:30~11:30

    class SwitchCalendar:
        def __init__(self, rows):
            self.rows = rows

        async def events(self, start, end):
            return list(self.rows)

    class FlakyWeb(RecordingWeb):
        def __init__(self):
            super().__init__()
            self.fail = True

        async def post(self, channel, text, **kwargs):
            if self.fail:
                self.attempts.append({"text": text})
                raise RuntimeError("Slack 503 service unavailable")
            return await super().post(channel, text, **kwargs)

    key = "calendar:ev1:u1"
    web = FlakyWeb()
    source = SwitchCalendar([shift, meeting])
    clock = Clock(base)
    app = Daemon(tmp_path, web, Demo_ledger(),
                 _env(WATCH_SLACK="0", FALLBACK_AFTER="2", FALLBACK_COOLDOWN_S="1"), True,
                 calendar_source=source, clock=clock)
    await app.tick()                                             # 08:00 P1 충돌 → 503 → 큐 보관(회차 1)
    first = next(e for e in app.notifier.entries if e.get("key") == key)
    assert first["status"] == "queued"
    clock.now = base + timedelta(minutes=5)
    source.rows = [meeting]                                      # 일시적 해소 → 큐 항목 취소 · done 제거
    await app.tick()
    assert first["status"] == "cancelled" and key not in app.state["done"]
    # 08:45 임박 P0 (회차 2) — 이번엔 Slack 이 503 이라 폴백 큐에 새 회차 ID 로 보관된다
    clock.now = base + timedelta(minutes=45)
    source.rows = [shift, meeting]
    await app.tick()
    round2 = [e for e in app.notifier.entries if e.get("key") == f"{key}#r2"]
    assert len(round2) == 1 and round2[0]["status"] == "queued"
    assert round2[0]["id"] != first["id"] and not round2[0]["id"].endswith("-2")
    # 다음 틱: Slack 복구 — 회차 2 폴백 항목은 정상 일정의 #r2 라 재검증을 통과해 그대로 전달된다(1회)
    web.fail = False
    clock.now = base + timedelta(minutes=50)
    await app.tick()
    assert round2[0]["status"] == "delivered"
    urgent = [p for p in web.posts if "임박 일정 알림" in (p["text"] or "") and "회의" in (p["text"] or "")]
    assert len(urgent) == 1
    assert (urgent[0].get("metadata") or {}).get("event_payload", {}).get("id") == round2[0]["id"]
