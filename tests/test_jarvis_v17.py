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
    start, end = calendar.query_range(NOW)
    assert start == NOW - timedelta(days=7) and end == NOW + timedelta(hours=168)
    with pytest.raises(ValueError):
        calendar.query_range(NOW, 0)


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
    assert source.calls == [(SUNDAY - timedelta(days=7), SUNDAY + timedelta(hours=168))]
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
    assert source.calls == [(SUNDAY - timedelta(days=7), SUNDAY + timedelta(hours=48))]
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
        _row("데이", now - timedelta(days=8), 12),
        _row("데이", now + timedelta(days=7), 12),
    ]
    rows, _dropped = snapshots.sanitize_calendar(raw, now=now)
    assert len(rows) == 2
    rows_strict, _ = snapshots.sanitize_calendar(raw, now=now, past_hours=24)
    assert len(rows_strict) == 1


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
    # 다음 주가 되면 새 주 id 라 다시 울린다
    clock.now = NOW + timedelta(days=7)
    rows3 = [_row("데이", clock.now - timedelta(days=d) + timedelta(hours=1), 12) for d in (1, 2, 3, 4)]
    source.rows = rows3
    await app.tick()
    assert len([p for p in web.posts if "최근 7일 근무가 48.0시간" in (p["text"] or "")]) == 2


def test_status_page_uses_last_calendar_coverage_for_weekly_hours(tmp_path):
    now = SUNDAY
    rows = [_row("데이", now - timedelta(days=1) + timedelta(hours=11), 12)]     # 12/26 08:00~20:00 (지난 7일)
    snap_dir = tmp_path / "state" / "snapshots"
    snap_dir.mkdir(parents=True)
    (snap_dir / "calendar.json").write_text(json.dumps(rows), encoding="utf8")
    (tmp_path / "state" / "processed.json").write_text(json.dumps({
        "last_calendar_coverage": [(now - timedelta(days=7)).isoformat(),
                                   (now + timedelta(hours=168)).isoformat()],
    }), encoding="utf8")
    model = status_page.collect_status(now, tmp_path, {}, doctor_checks=None)
    assert model["plan"]["fatigue"]["weekly_ready"] is True
    assert model["plan"]["fatigue"]["weekly_hours"] == 12.0
    html_text = status_page.render_html(model)
    assert "최근 7일 12.0시간" in html_text
    # coverage 가 없으면(예전 state) 숫자를 지어내지 않는다
    (tmp_path / "state" / "processed.json").write_text(json.dumps({"done": []}), encoding="utf8")
    model2 = status_page.collect_status(now, tmp_path, {}, doctor_checks=None)
    assert model2["plan"]["fatigue"]["weekly_ready"] is False
    assert "계산 불가" in status_page.render_html(model2)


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
