"""v21 — 대화형 봇 명령 라우터 테스트 (읽기 전용 · 외부 호출 0)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from debate import bot_commands as bot
from debate import signals

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 26, 17, 0, tzinfo=KST)          # 토요일 17:00
REPO = Path(__file__).resolve().parents[1]


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"summary": summary, "start": {"dateTime": _iso(start)},
            "end": {"dateTime": _iso(start + timedelta(hours=hours))}}


def _night_rows(now=NOW):
    # 나이트는 08:00 로깅(24시간) 습관 — 정규화하면 20:00~익일 08:00 (12시간)
    day = now.replace(hour=8, minute=0, second=0, microsecond=0)
    next_day = (day + timedelta(days=2)).replace(hour=8)
    return [
        {"summary": "나이트", "start": {"dateTime": _iso(day)}, "end": {"dateTime": _iso(day + timedelta(hours=24))}},
        {"summary": "데이", "start": {"dateTime": _iso(next_day)}, "end": {"dateTime": _iso(next_day + timedelta(hours=12))}},
    ]


def _cards(as_of=NOW):
    return {"as_of": _iso(as_of),
            "cards": [{"name": "예시카드A", "spend": 120000, "target": 300000, "rate": 0.05, "cap": 10000,
                       "deadline": (NOW + timedelta(days=2)).date().isoformat()}],
            "fixed_costs": [{"name": "통신요금(샘플)", "amount": 55000, "due": (NOW + timedelta(days=1)).date().isoformat(),
                             "autopay": True}]}


def _signal_snapshot(now=NOW, *, observed=None, stale=False):
    observed = observed or (now - timedelta(hours=1))
    raw = [{"type": "fx", "pair": "USD/KRW", "value": 1462.5, "observed_at": _iso(observed),
            "source": "예시 출처", "url": "https://example.com/fx/usd"},
           {"type": "news", "title": "반도체 수출통제 새 규정", "url": "https://example.com/news/1",
            "published_at": _iso(observed), "observed_at": _iso(observed), "source": "예시 피드"}]
    return signals.build_snapshot([("fixture", raw)], now=now, env={})


def make_root(tmp_path, *, now=NOW, calendar=None, cards="fresh", signals_snap="fresh",
              state=None, breaker=None, lease=None, archive_manifests=()):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    if calendar is not None:
        (snap / "calendar.json").write_text(json.dumps(calendar), encoding="utf8")
    if cards == "fresh":
        (snap / "cards.json").write_text(json.dumps(_cards(now)), encoding="utf8")
    elif cards == "stale":
        (snap / "cards.json").write_text(json.dumps(_cards(now - timedelta(hours=49))), encoding="utf8")
    if isinstance(signals_snap, dict):
        (snap / "signals.json").write_text(json.dumps(signals_snap), encoding="utf8")
    elif signals_snap == "fresh":
        (snap / "signals.json").write_text(json.dumps(_signal_snapshot(now)), encoding="utf8")
    elif signals_snap == "bad":
        (snap / "signals.json").write_text("{not json", encoding="utf8")
    # 예산 (state/budget.json)
    (root / "state" / "budget.json").write_text(json.dumps({
        "day": now.date().isoformat(), "tokens": 1200, "limit_tokens": 100000, "usd": "0",
        "limit_usd": "1", "paused": False}), encoding="utf8")
    if state is not None:
        (root / "state" / "processed.json").write_text(json.dumps(state), encoding="utf8")
    if breaker is not None:
        (root / "state" / "breaker.json").write_text(json.dumps(breaker), encoding="utf8")
    if lease is not None:
        (root / "state" / "lease.json").write_text(json.dumps(lease), encoding="utf8")
    for i, m in enumerate(archive_manifests):
        d = root / "archive" / "slack" / f"run{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text(json.dumps(m), encoding="utf8")
    return root


def _ctx(root, *, now=NOW, env=None):
    return bot.load_context(root, env or {}, now)


def _allow_env(**extra):
    env = {"BOT_COMMANDS_ENABLED": "1", "BOT_ALLOWED_TEAMS": "T1",
           "BOT_ALLOWED_USERS": "U1,U2", "BOT_ALLOWED_CHANNELS": "C1"}
    env.update(extra)
    return env


# ── 명령 정규화 ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,expected", [
    ("상태", "상태"), ("[상태]", "상태"), ("<@U123> 상태 알려줘", "상태"), ("상태요", "상태"),
    ("STATUS", "상태"), ("근무", "근무"), ("근무일정 보여줘", "근무"),
    ("카드 어때?", "카드"), ("카드실적", "카드"), ("환율 알려줘", "시그널"), ("시그널", "시그널"),
    ("브리핑", "브리핑"), ("주간 브리핑 보여줘", "주간"), ("weekly", "주간"),
    ("무료전환", "무료전환"), ("무료 플랜", "무료전환"), ("도움", "도움말"), ("help", "도움말"),
    ("", None), ("   ", None), ("오늘 뭐 해", None), (None, None), (123, None),
])
def test_normalize_command(text, expected):
    assert bot.normalize_command(text) == expected


# ── 명령 응답 ───────────────────────────────────────────────────────────────
def test_status_command_summary(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows(), state={"jobs": {}, "done": ["a"], "hold": False,
                                                               "proactive": {"records": {}}},
                     breaker={"providers": {"groq": {"failures": 1,
                                                     "open_until": _iso(NOW + timedelta(hours=1))}}},
                     lease={"owner": "pc", "heartbeat_epoch": NOW.timestamp() - 5, "ttl_s": 60,
                            "heartbeat_at": _iso(NOW - timedelta(seconds=5))},
                     archive_manifests=[{"channel": "CDEMO", "created_at": _iso(NOW - timedelta(hours=2)),
                                         "complete": True}])
    ctx = _ctx(root, env={"SLACK_FREE_PLAN_DATE": "2027-01-02"})
    res = bot.answer("상태", ctx)
    assert res["ok"] and res["command"] == "상태"
    reply = res["reply"]
    assert "자비스 상태 — 2026-12-26 17:00 KST" in reply
    assert "임대: 활성 · owner pc" in reply
    assert "대기 작업 0 · 보류 0 · 완료 이력 1" in reply
    assert "회로 차단기: 열림 — groq" in reply
    assert "예산: 오늘 · 토큰 1,200/100,000 (1%)" in reply
    assert "아카이브: manifest 1개" in reply and "CDEMO" in reply and "미검증" in reply
    assert "Slack 무료 플랜: D-7 · 전환 2027-01-02" in reply
    assert "시그널: 신선·검증 2건" in reply


def test_status_command_hold_and_lease_expired_and_no_state(tmp_path):
    root = make_root(tmp_path, state=None)
    ctx = _ctx(root)
    reply = bot.answer("상태", ctx)["reply"]
    assert "state/processed.json 없음" in reply
    assert "임대: 임대 없음" in reply
    assert "회로 차단기: 열림 없음 (회로 기록 없음)" in reply
    root2 = make_root(tmp_path / "b", state={"jobs": {"j1": {"deferred": True}, "j2": {}}, "done": [], "hold": True},
                      lease={"owner": "pc", "heartbeat_epoch": NOW.timestamp() - 999, "ttl_s": 60,
                             "heartbeat_at": "old"})
    reply2 = bot.answer("상태", _ctx(root2))["reply"]
    assert "보류 1" in reply2 and "HOLD(.bak 복구 대조 대기)" in reply2
    assert "임대: 만료" in reply2


def test_shift_command_normalizes_night_and_caps_12h(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows(), signals_snap=None, cards=None)
    reply = bot.answer("근무", _ctx(root))["reply"]
    assert "근무 (3교대) — 기준 2026-12-26 17:00 KST" in reply
    assert "다음 근무: 나이트 12/26 20:00~12/27 08:00 KST (12.0시간)" in reply
    assert "로깅 12/26 08:00 → 실제 12/26 20:00 보정" in reply
    assert "앞으로 7일: 2교대" in reply and "부분 합계(조회 범위 미확인) 24.0시간 (겹침 합집합)" in reply
    # 캘린더 없음 → 정직하게 계산 불가
    root2 = make_root(tmp_path / "b", calendar=None, signals_snap=None, cards=None)
    reply2 = bot.answer("근무", _ctx(root2))["reply"]
    assert "캘린더 스냅샷이 없거나 깨져서 근무를 계산할 수 없어요" in reply2


def test_shift_command_shows_12h_cap_for_long_day_record(tmp_path):
    day = NOW.replace(hour=8, minute=0, second=0, microsecond=0)
    rows = [{"summary": "데이", "start": {"dateTime": _iso(day)},
             "end": {"dateTime": _iso(day + timedelta(hours=25))}}]
    root = make_root(tmp_path, calendar=rows, signals_snap=None, cards=None)
    ctx = _ctx(root, now=NOW + timedelta(days=1))          # 다음 날: 지난 교대지만 경고 확인용으로 미래 데이 추가
    reply = bot.answer("근무", ctx)["reply"]
    assert "근무" in reply
    # 오늘 08:00~20:00 데이 — 25시간 기록은 12시간으로 보정
    root2 = make_root(tmp_path / "b", calendar=[
        {"summary": "데이", "start": {"dateTime": _iso(NOW + timedelta(days=1))},
         "end": {"dateTime": _iso(NOW + timedelta(days=1, hours=25))}}], signals_snap=None, cards=None)
    reply2 = bot.answer("근무", _ctx(root2))["reply"]
    assert "로그 종료" in reply2 and "최대 12시간 보정" in reply2


def test_card_command_fresh_stale_missing(tmp_path):
    reply = bot.answer("카드", _ctx(make_root(tmp_path / "fresh")))["reply"]
    assert "현재 스냅샷 기준" in reply and "예시카드A · 120,000원 / 300,000원 (40.0%)" in reply
    assert "통신요금(샘플) 55,000원" in reply
    stale = bot.answer("카드", _ctx(make_root(tmp_path / "stale", cards="stale")))["reply"]
    assert "카드 스냅샷이 오래됐어요" in stale and "기준 48시간 초과" in stale
    assert "예시카드A" not in stale and "120,000" not in stale        # 오래된 숫자를 현재처럼 보여주지 않는다
    missing = bot.answer("카드", _ctx(make_root(tmp_path / "missing", cards=None)))["reply"]
    assert "카드 스냅샷이 없어요" in missing


def test_signal_command_fresh_stale_missing_bad(tmp_path):
    fresh = bot.answer("시그널", _ctx(make_root(tmp_path / "f")))["reply"]
    assert "신선·검증 2건" in fresh and "USD/KRW 1462.5원" in fresh and "https://example.com/fx/usd" in fresh
    assert "반도체 수출통제 새 규정" in fresh and "출처 예시 피드" in fresh
    # 스냅샷이 오래되면(30시간 뒤) FX 는 오래됨으로 빠지고 뉴스만 남는다
    root = make_root(tmp_path / "s")
    later = NOW + timedelta(hours=30)
    reply = bot.answer("시그널", _ctx(root, now=later))["reply"]
    assert "오래됨 1건 제외" in reply and "USD/KRW" not in reply and "반도체 수출통제" in reply
    missing = bot.answer("시그널", _ctx(make_root(tmp_path / "m", signals_snap=None)))["reply"]
    assert "시그널 스냅샷 없음" in missing
    bad = bot.answer("시그널", _ctx(make_root(tmp_path / "b", signals_snap="bad")))["reply"]
    assert "검증을 통과하지 못했어요" in bad


def test_briefing_and_weekly_commands_build_from_snapshots(tmp_path):
    ctx = _ctx(make_root(tmp_path, calendar=_night_rows()))
    brief = bot.answer("브리핑", ctx)
    assert brief["ok"] and "통합 브리핑" in brief["reply"] and "미리보기" in brief["reply"]
    weekly = bot.answer("주간", ctx)
    assert weekly["ok"] and "주간 브리핑" in weekly["reply"] and "실제 일요일 21:00 발송 아님" in weekly["reply"]
    # 아무 데이터도 없어도 지어내지 않고 실행된다
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    assert bot.answer("브리핑", _ctx(empty_root))["ok"]
    assert bot.answer("주간", _ctx(empty_root))["ok"]


def test_free_plan_command(tmp_path):
    root = make_root(tmp_path, archive_manifests=[
        {"channel": "CDEMO", "created_at": _iso(NOW - timedelta(hours=2)), "complete": True}])
    (root / "archive" / "slack" / "free-plan-checklist.md").write_text("# 점검표", encoding="utf8")
    reply = bot.answer("무료전환", _ctx(root, env={"SLACK_FREE_PLAN_DATE": "2027-01-02"}))["reply"]
    assert "D-7" in reply and "전환일 2027-01-02" in reply and "90일 경계 2026-10-04" in reply
    assert "아카이브 manifest 1개" in reply and "CDEMO" in reply and "미검증" in reply
    assert "점검표: 있음" in reply
    reply2 = bot.answer("무료전환", _ctx(make_root(tmp_path / "b"), env={"SLACK_FREE_PLAN_DATE": "2027-01-02"}))["reply"]
    assert "아카이브 manifest 0개" in reply2 and "점검표: 없음" in reply2


def test_help_and_unknown_command():
    ctx = {"now": NOW, "root": Path("."), "env": {}}
    help_res = bot.answer("도움말", ctx)
    assert help_res["ok"] and all(cmd in help_res["reply"] for cmd in bot.COMMANDS)
    unknown = bot.answer("그거 뭐야", ctx)
    assert unknown["ok"] is False and unknown["command"] is None and "도움말" in unknown["reply"]


def test_load_context_survives_corrupt_snapshots(tmp_path):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True)
    (snap / "calendar.json").write_text("{broken", encoding="utf8")
    (snap / "cards.json").write_text(json.dumps({"as_of": _iso(NOW), "cards": [{"name": "no", "spend": -1}]}),
                                     encoding="utf8")
    (root / "state").mkdir(exist_ok=True)
    (root / "state" / "processed.json").write_text("[]", encoding="utf8")
    ctx = bot.load_context(root, {}, NOW)
    assert ctx["calendar_rows"] is None and ctx["cards"] is None and ctx["state"] is None
    assert any("캘린더" in n for n in ctx["notes"]) and any("카드" in n for n in ctx["notes"])
    assert bot.answer("상태", ctx)["ok"] and bot.answer("근무", ctx)["ok"] and bot.answer("카드", ctx)["ok"]


# ── 읽기 전용 ────────────────────────────────────────────────────────────────
def test_commands_are_read_only(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows())
    before = {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
              for p in root.rglob("*") if p.is_file()}
    router = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    for cmd in bot.COMMANDS:
        res = router.ask(cmd, now=NOW)
        assert res["status"] in {"replied", "unknown_command"} and res["reply"]
    after = {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
             for p in root.rglob("*") if p.is_file()}
    assert before == after


# ── 허용 목록 · 이벤트 처리 · 중복 · 속도 제한 ──────────────────────────────────
def test_allowlist_fail_closed(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows())
    router = bot.BotRouter(root, {"BOT_ALLOWED_USERS": "U1, U2", "BOT_ALLOWED_CHANNELS": "C1"}, now_fn=lambda: NOW)
    assert router.ask("상태", user="U9", channel="C1", now=NOW)["reason"] == "unauthorized_user"
    assert router.ask("상태", user="U1", channel="C9", now=NOW)["reason"] == "unauthorized_channel"
    ok = router.ask("도움말", user="U2", channel="C1", now=NOW)
    assert ok["status"] == "replied"
    # 설정했는데 빈 값 → 전부 차단(fail-closed)
    locked = bot.BotRouter(root, {"BOT_ALLOWED_USERS": "", "BOT_ALLOWED_CHANNELS": "C1"}, now_fn=lambda: NOW)
    assert locked.ask("상태", user="U1", channel="C1", now=NOW)["reason"] == "unauthorized_user"
    # 미설정이면 통과
    assert bot.parse_allowlist(None) is None
    open_router = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    assert open_router.ask("도움말", user="anyone", channel="any", now=NOW)["status"] == "replied"


def _event(text="상태", user="U1", channel="C1", ts="100.001", etype="app_mention", **extra):
    return {"type": etype, "user": user, "channel": channel, "ts": ts, "text": f"<@UBOT> {text}", **extra}


def test_slack_event_requires_enabled_flag_and_filters_bots(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows())
    off = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    res = off.handle_event(_event(), event_id="Ev1", now=NOW)
    assert res["status"] == "ignored" and res["reason"] == "disabled" and res["reply"] is None
    on = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW)
    assert on.handle_event(_event(), event_id="Ev1", team_id="T1", now=NOW)["status"] == "replied"
    assert on.handle_event(_event(bot_id="B1"), event_id="Ev2", team_id="T1", now=NOW)["reason"] == "bot_message"
    assert on.handle_event(_event(subtype="message_changed"), event_id="Ev3", team_id="T1", now=NOW)["reason"] == "bot_message"
    assert on.handle_event(_event(user="USLACKBOT"), event_id="Ev4", team_id="T1", now=NOW)["reason"] == "missing_user_or_channel"
    assert on.handle_event(_event(etype="reaction_added"), event_id="Ev5", team_id="T1", now=NOW)["reason"] == "unsupported_type"
    assert on.handle_event(_event(ts=None), event_id=None, team_id="T1", now=NOW)["reason"] == "missing_event_id"
    # team_id + ts 로도 이벤트 ID 를 만든다
    derived = on.handle_event(_event(ts="200.002"), event_id=None, team_id="T1", now=NOW + timedelta(seconds=10))
    assert derived["status"] == "replied" and derived["event_id"] == "T1:C1:200.002"


def test_duplicate_event_is_handled_once(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows())
    on = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW, cooldown_s=0)
    first = on.handle_event(_event(), event_id="Ev-dup", team_id="T1", now=NOW)
    second = on.handle_event(_event(), event_id="Ev-dup", team_id="T1", now=NOW + timedelta(seconds=1))
    assert first["status"] == "replied" and second["status"] == "ignored"
    assert second["reason"] == "duplicate_event" and second["reply"] is None
    assert on.stats["duplicate"] == 1 and on.stats["handled"] == 1
    # 같은 이벤트 ID 없이 같은 ts 로 와도 중복으로 본다
    a = on.handle_event(_event(ts="300.001"), team_id="T1", now=NOW + timedelta(seconds=5))
    b = on.handle_event(_event(ts="300.001"), team_id="T1", now=NOW + timedelta(seconds=20))
    assert a["status"] == "replied" and b["reason"] == "duplicate_event"


def test_cooldown_and_rate_limit(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows())
    router = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW, cooldown_s=3, rate_max=2,
                           rate_window_s=60)
    e1 = router.handle_event(_event(ts="1.001"), event_id="E1", team_id="T1", now=NOW)
    e2 = router.handle_event(_event(ts="1.002"), event_id="E2", team_id="T1", now=NOW + timedelta(seconds=1))
    assert e1["status"] == "replied" and e2["reason"] == "cooldown"
    e3 = router.handle_event(_event(ts="1.003"), event_id="E3", team_id="T1", now=NOW + timedelta(seconds=4))
    assert e3["status"] == "replied"
    e4 = router.handle_event(_event(ts="1.004"), event_id="E4", team_id="T1", now=NOW + timedelta(seconds=8))
    assert e4["reason"] == "rate_limited"            # 60초 창 안에 2회 사용
    e5 = router.handle_event(_event(ts="1.005"), event_id="E5", team_id="T1", now=NOW + timedelta(seconds=70))
    assert e5["status"] == "replied"                 # 창이 지나면 다시 허용
    # 다른 사용자는 따로 센다
    e6 = router.handle_event(_event(user="U2", ts="1.006"), event_id="E6", team_id="T1", now=NOW + timedelta(seconds=2))
    assert e6["status"] == "replied"


def test_invalid_bot_env_fails_closed(tmp_path):
    root = make_root(tmp_path)
    with pytest.raises(ValueError):
        bot.BotRouter(root, {"BOT_COMMANDS_ENABLED": "maybe"})
    with pytest.raises(ValueError):
        bot.BotRouter(root, {"BOT_COOLDOWN_SECONDS": "-1"})
    with pytest.raises(ValueError):
        bot.BotRouter(root, {"BOT_RATE_MAX": "0"})
    with pytest.raises(ValueError):
        bot.BotRouter(root, {"BOT_RATE_WINDOW_SECONDS": "abc"})


# ── 길이 절단 · XSS/멘션 · PII ───────────────────────────────────────────────
def test_truncate_reply_limits_length():
    text = "가" * 5000
    out, truncated = bot.truncate_reply(text)
    assert truncated is True and len(out) <= bot.REPLY_MAX_CHARS and out.endswith(bot.TRUNCATE_SUFFIX)
    short, tr2 = bot.truncate_reply("짧은 답")
    assert short == "짧은 답" and tr2 is False


def test_sanitize_outbound_escapes_mentions_and_blocks_pii():
    safe, findings = bot.sanitize_outbound("<@U1> <!channel> <script>alert(1)</script> ![x](y)", {})
    assert findings == []
    assert "<@" not in safe and "<!channel>" not in safe and "<script>" not in safe
    assert "&lt;@U1&gt;" in safe and "&lt;!channel&gt;" in safe
    phone = "010-" + "1234-" + "5678"          # 파일에 그대로 쓰지 않고 조립 — 개인정보 스캔이 오탐하지 않게
    blocked, found = bot.sanitize_outbound(f"연락처 {phone} 로 주세요", {})
    assert found and phone not in blocked and "개인정보" in blocked


def test_router_blocks_reply_when_pii_found(tmp_path, monkeypatch):
    root = make_root(tmp_path, calendar=_night_rows())
    email = "someone@" + "private-mail.kr"          # 조립해서 쓴다 — 파일 자체에 이메일 모양이 남지 않게
    monkeypatch.setitem(bot.HANDLERS, "상태", lambda ctx: [f"이메일 {email} 확인"])
    router = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    res = router.ask("상태", now=NOW)
    assert res["pii_blocked"] is True and "private-mail.kr" not in res["reply"]
    assert any("pii" in w for w in res["warnings"])


# ── dry-run 어댑터 ───────────────────────────────────────────────────────────
def test_dry_run_event_payloads(tmp_path):
    root = make_root(tmp_path, calendar=_night_rows())
    on = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW)
    payload = {"team_id": "T1", "event_id": "Ev-1", "event": _event("상태")}
    res = bot.dry_run_event(payload, router=on, now=NOW)
    assert res["dry_run"] is True and res["would_reply"] is True and res["command"] == "상태"
    assert "자비스 상태" in res["reply"]
    dup = bot.dry_run_event(payload, router=on, now=NOW + timedelta(seconds=1))
    assert dup["would_reply"] is False and dup["reason"] == "duplicate_event"
    assert bot.dry_run_event({"event": "nope"}, router=on)["reason"] == "missing_event"
    assert bot.dry_run_event([], router=on)["reason"] == "invalid_payload"
    off = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    assert bot.dry_run_event(payload, router=off, now=NOW)["reason"] == "disabled"


# ── CLI ─────────────────────────────────────────────────────────────────────
def _run_cli(*args, cwd=None, env=None):
    import os
    merged = {k: v for k, v in os.environ.items() if not k.startswith("BOT_")}
    merged.update(env or {})
    return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=cwd or REPO,
                          capture_output=True, text=True, timeout=120, env=merged)


def _cli_root(tmp_path):
    # CLI 는 cwd 를 루트로 본다 — 스냅샷·상태를 cwd 아래에 둔 작업 폴더
    work = tmp_path / "work"
    snap = work / "state" / "snapshots"
    snap.mkdir(parents=True)
    (snap / "calendar.json").write_text(json.dumps(_night_rows()), encoding="utf8")
    (snap / "signals.json").write_text(json.dumps(_signal_snapshot()), encoding="utf8")
    (work / "state" / "budget.json").write_text(json.dumps({
        "day": NOW.date().isoformat(), "tokens": 0, "limit_tokens": 1000, "usd": "0", "limit_usd": "1",
        "paused": False}), encoding="utf8")
    return work


def test_cli_ask_and_json_and_bot_dry_run(tmp_path):
    work = _cli_root(tmp_path)
    p = _run_cli("--ask", "근무", "--ask-now", NOW.isoformat(), cwd=work)
    assert p.returncode == 0, p.stderr
    assert "근무 (3교대)" in p.stdout and "나이트 12/26 20:00" in p.stdout

    pj = _run_cli("--ask", "시그널", "--ask-now", NOW.isoformat(), "--ask-json", cwd=work)
    assert pj.returncode == 0, pj.stderr
    data = json.loads(pj.stdout)
    assert data["command"] == "시그널" and data["status"] == "replied" and data["truncated"] is False
    assert "USD/KRW" in data["reply"]

    # 허용 목록이 있으면 CLI --ask 도 똑같이 대조한다
    blocked = _run_cli("--ask", "상태", "--ask-user", "U2", "--ask-now", NOW.isoformat(), "--ask-json",
                       cwd=work, env={"BOT_ALLOWED_USERS": "U1"})
    assert blocked.returncode == 0
    bdata = json.loads(blocked.stdout)
    assert bdata["status"] == "blocked" and bdata["reason"] == "unauthorized_user" and bdata["reply"] is None
    allowed = _run_cli("--ask", "도움말", "--ask-user", "U1", "--ask-now", NOW.isoformat(), cwd=work,
                       env={"BOT_ALLOWED_USERS": "U1"})
    assert "자비스 봇 명령" in allowed.stdout

    payload = tmp_path / "event.json"
    payload.write_text(json.dumps({"team_id": "T1", "event_id": "Ev-cli", "event": _event("상태")}), encoding="utf8")
    dry_off = _run_cli("--bot-dry-run", str(payload), "--ask-now", NOW.isoformat(), cwd=work)
    assert dry_off.returncode == 0 and "응답 없음" in dry_off.stdout and "disabled" in dry_off.stdout
    dry_on = _run_cli("--bot-dry-run", str(payload), "--ask-now", NOW.isoformat(), "--ask-json",
                      cwd=work, env=_allow_env())
    assert dry_on.returncode == 0, dry_on.stderr
    r = json.loads(dry_on.stdout)
    assert r["dry_run"] is True and r["would_reply"] is True and r["command"] == "상태"
    missing = _run_cli("--bot-dry-run", str(tmp_path / "nope.json"), cwd=work)
    assert missing.returncode == 2


# ── 리뷰 보강 (아스트라 v21 재검토 5건) ──────────────────────────────────────────
def test_slack_events_require_all_three_allowlists(tmp_path):
    """P0 — 워크스페이스·사용자·채널 허용 목록이 모두 설정돼 있을 때만 Slack 이벤트에 응답한다."""
    root = make_root(tmp_path, calendar=_night_rows())
    only_flag = bot.BotRouter(root, {"BOT_COMMANDS_ENABLED": "1"}, now_fn=lambda: NOW)
    res = only_flag.handle_event(_event(), event_id="Ev-a", team_id="T1", now=NOW)
    assert res["status"] == "blocked" and res["reason"] == "allowlist_unset" and res["reply"] is None
    no_team_list = bot.BotRouter(root, {"BOT_COMMANDS_ENABLED": "1", "BOT_ALLOWED_USERS": "U1",
                                         "BOT_ALLOWED_CHANNELS": "C1"}, now_fn=lambda: NOW)
    assert no_team_list.handle_event(_event(), event_id="Ev-b", team_id="T1", now=NOW)["reason"] == "allowlist_unset"
    empty_list = bot.BotRouter(root, _allow_env(BOT_ALLOWED_TEAMS=""), now_fn=lambda: NOW)
    assert empty_list.handle_event(_event(), event_id="Ev-c", team_id="T1", now=NOW)["reason"] == "allowlist_unset"
    r = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW)
    assert r.handle_event(_event(), event_id="Ev-d", now=NOW)["reason"] == "missing_team"
    assert r.handle_event(_event(), event_id="Ev-e", team_id="T9", now=NOW)["reason"] == "unauthorized_team"
    assert r.handle_event(_event(), event_id="Ev-f", team_id="T1", now=NOW)["status"] == "replied"
    # 로컬 --ask 는 허용 목록 미설정이어도 동작(명시 실행) — 기존 동작 유지
    local = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    assert local.ask("도움말", now=NOW)["status"] == "replied"


def test_same_message_app_mention_and_message_is_deduped_by_ts(tmp_path):
    """P1 — 같은 메시지가 app_mention·message 로 따로 와도 team:channel:ts 로 한 번만."""
    root = make_root(tmp_path, calendar=_night_rows())
    r = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW, cooldown_s=0)
    first = r.handle_event(_event(ts="500.001", etype="app_mention"), event_id="Ev-x1", team_id="T1", now=NOW)
    second = r.handle_event(_event(ts="500.001", etype="message"), event_id="Ev-x2", team_id="T1",
                            now=NOW + timedelta(seconds=1))
    assert first["status"] == "replied" and second["reason"] == "duplicate_event" and second["reply"] is None
    assert r.stats["duplicate"] == 1 and r.stats["handled"] == 1


def test_general_chatter_gets_no_reply_but_unknown_cli_still_helps(tmp_path):
    """P1 — 명시적 명령이 아닌 일반 대화는 Slack 이벤트에서 무응답."""
    root = make_root(tmp_path, calendar=_night_rows())
    r = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW, cooldown_s=0)
    chit = r.handle_event(_event("오늘 점심 뭐 먹지", ts="600.001"), event_id="Ev-chat", team_id="T1", now=NOW)
    assert chit["status"] == "ignored" and chit["reason"] == "not_a_command" and chit["reply"] is None
    ok = r.handle_event(_event("상태", ts="600.002"), event_id="Ev-ok", team_id="T1", now=NOW + timedelta(seconds=1))
    assert ok["status"] == "replied"
    # CLI --ask 의 모르는 명령 응답(도움말 안내)은 그대로
    assert bot.answer("그거 뭐야", _ctx(root))["ok"] is False


def test_stale_cards_not_leaked_into_briefing_or_weekly(tmp_path):
    """P1 — 72시간 지난 카드 스냅샷은 브리핑·주간에서도 금액을 빼고 경고한다."""
    root = make_root(tmp_path, calendar=_night_rows(), cards="stale")
    ctx = _ctx(root)
    assert ctx["cards_check"] == {"fresh": False, "reason": "stale"}
    brief = bot.answer("브리핑", ctx)["reply"]
    weekly = bot.answer("주간", ctx)["reply"]
    for reply in (brief, weekly):
        assert "예시카드A" not in reply and "120,000" not in reply and "120000" not in reply
        assert "카드 스냅샷이 오래됐어요" in reply and "카드 금액을 빼고 보여요" in reply
    # 카드 명령은 이유를 정직하게 말한다
    assert "카드 스냅샷이 오래됐어요" in bot.answer("카드", ctx)["reply"]
    # 48시간 안의 신선한 스냅샷은 그대로 보인다
    fresh = _ctx(make_root(tmp_path / "f", calendar=_night_rows()))
    assert "예시카드A" in bot.answer("브리핑", fresh)["reply"]


def test_paid_api_flag_warning_reaches_replies(tmp_path):
    """P1 — ALLOW_PAID_API=1 이면 봇 응답에서도 경고를 전달한다."""
    root = make_root(tmp_path, calendar=_night_rows())
    env = {"ALLOW_PAID_API": "1"}
    ctx = _ctx(root, env=env)
    for cmd in ("상태", "브리핑", "주간"):
        assert "ALLOW_PAID_API=1" in bot.answer(cmd, ctx)["reply"], cmd
    plain = _ctx(root, env={"ALLOW_PAID_API": "0"})
    for cmd in ("상태", "브리핑", "주간"):
        assert "ALLOW_PAID_API=1" not in bot.answer(cmd, plain)["reply"], cmd


def test_outbound_sanitize_order_checks_pii_before_and_after_clip(tmp_path, monkeypatch):
    """P1 — 원문 검사 → 이스케이프 → 길이 제한 → 최종 검사. 이스케이프로 길이가 늘어도 제한을 넘지 않는다."""
    root = make_root(tmp_path, calendar=_night_rows())
    phone = "010-" + "1234-" + "5678"
    # 2800자 뒤에 숨은 PII 도 원문 검사에서 걸린다
    late = ("가" * (bot.REPLY_MAX_CHARS + 50)) + f" 연락 {phone}"
    blocked, found = bot.sanitize_outbound(late, {})
    assert found and phone not in blocked
    # & 가 이스케이프돼 늘어나도 최종 길이는 제한 이하
    text = "&" * 3000
    monkeypatch.setitem(bot.HANDLERS, "상태", lambda ctx: [text])
    router = bot.BotRouter(root, {}, now_fn=lambda: NOW)
    res = router.ask("상태", now=NOW)
    assert res["truncated"] is True and len(res["reply"]) <= bot.REPLY_MAX_CHARS
    assert res["reply"].endswith(bot.TRUNCATE_SUFFIX)
    # 잘린 조각에서 다시 나타날 수 있는 조각도 최종 검사에서 막힌다
    tail = ("a" * (bot.REPLY_MAX_CHARS - 5)) + phone
    blocked2, found2 = bot.sanitize_outbound(tail, {})
    assert found2 and phone not in blocked2


async def test_archive_complete_uses_verify_archive(tmp_path):
    """P1 — 변조된 manifest 의 complete="false" 문자열을 '완전'으로 표시하지 않는다."""
    from debate import archive
    root = tmp_path / "root"
    root.mkdir()
    m = await archive.export(archive.DemoWeb(), "CDEMO", out_root=root, team="T1", now=NOW - timedelta(hours=2))
    aenv = {"ARCHIVE_DIR": str(root)}
    reply = bot.answer("무료전환", _ctx(root, env=aenv))["reply"]
    assert "CDEMO" in reply and "완전" in reply and "미검증" not in reply
    # complete 를 문자열 "false" 로 바꿔치면 검증 결과상 불완전/미검증이어야 한다
    manifest_path = Path(m["dir"]) / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf8"))
    data["complete"] = "false"
    manifest_path.write_text(json.dumps(data), encoding="utf8")
    reply2 = bot.answer("무료전환", _ctx(root, env=aenv))["reply"]
    line = next(x for x in reply2.splitlines() if "아카이브 manifest" in x)
    assert "완전" not in line.replace("불완전", "")
    state = bot.answer("상태", _ctx(root, env=aenv))["reply"]
    assert "미검증" in state or "불완전" in state


# ── 리뷰 보강 2 (아스트라 경계 조건 3건) ────────────────────────────────────────
def test_chatter_does_not_consume_cooldown_and_requires_strict_command(tmp_path):
    """경계 1 — 일반 대화는 쿨다운을 쓰지 않고, '카드 분실했어'·다른 사람 멘션은 명령이 아니다."""
    assert bot.normalize_command("카드 분실했어") is None
    assert bot.normalize_command("카드해지했어") is None        # 붙은 꼬리말도 허용 목록만
    assert bot.normalize_command("카드확인했어") is None
    assert bot.normalize_command("카드해줘") == "카드"
    assert bot.normalize_command("카드 어때?") == "카드"
    assert bot.normalize_command("무료 플랜") == "무료전환"
    assert bot.normalize_command("<@U9> 카드", strip_mention=False) is None   # message 이벤트에서 다른 사람 멘션 → 명령 아님
    assert bot.normalize_command("<@UBOT> 상태 알려줘") == "상태"
    root = make_root(tmp_path, calendar=_night_rows())
    r = bot.BotRouter(root, _allow_env(), now_fn=lambda: NOW, cooldown_s=30)
    chat = r.handle_event(_event("오늘 점심 뭐 먹지", ts="700.001"), event_id="Ev-c1", team_id="T1", now=NOW)
    assert chat["reason"] == "not_a_command"
    # 바로 이어서 온 정상 명령이 쿨다운에 막히면 안 된다
    ok = r.handle_event(_event("상태", ts="700.002"), event_id="Ev-c2", team_id="T1", now=NOW + timedelta(seconds=1))
    assert ok["status"] == "replied"
    # message 이벤트로 다른 사람을 멘션한 카드 → 명령 아님
    other = r.handle_event({"type": "message", "user": "U1", "channel": "C1", "text": "<@U9> 카드", "ts": "700.003"},
                           event_id="Ev-c3", team_id="T1", now=NOW + timedelta(seconds=40))
    assert other["reason"] == "not_a_command"
    # app_mention 에서도 봇 멘션 뒤에 다른 사람 멘션이 더 있으면 명령 아님
    both = r.handle_event({"type": "app_mention", "user": "U1", "channel": "C1", "text": "<@UBOT> <@U9> 카드",
                           "ts": "700.004"}, event_id="Ev-c4", team_id="T1", now=NOW + timedelta(seconds=80))
    assert both["reason"] == "not_a_command"
    # '카드 분실했어' 는 Slack 에서도 무응답
    lost = r.handle_event(_event("카드 분실했어", ts="700.005"), event_id="Ev-c5", team_id="T1",
                          now=NOW + timedelta(seconds=120))
    assert lost["reason"] == "not_a_command" and lost["reply"] is None


def test_shift_empty_snapshot_without_coverage_not_definitive(tmp_path):
    """경계 3 — coverage 없는 빈 스냅샷에서 '예정된 근무 없음'이라고 단정하지 않는다."""
    root = make_root(tmp_path, calendar=[])
    reply = bot.answer("근무", _ctx(root))["reply"]
    assert "스냅샷 내 근무 없음 — 전체 조회 범위 미확인" in reply
    assert "현재 근무 확인 불가 — 조회 범위 미확인" in reply
    assert "예정된 근무 없음" not in reply and "근무 중 아님" not in reply


async def test_corrupt_archive_index_is_not_complete(tmp_path):
    """경계 2 — index.json 이 손상되면 개별 manifest 가 멀쩡해도 '완전·verified'가 아니다."""
    from debate import archive
    root = tmp_path / "root"
    root.mkdir()
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=root, team="T1", now=NOW - timedelta(hours=2))
    aenv = {"ARCHIVE_DIR": str(root)}
    assert "완전" in bot.answer("무료전환", _ctx(root, env=aenv))["reply"]
    (root / "index.json").write_text("{broken json", encoding="utf8")
    reply = bot.answer("무료전환", _ctx(root, env=aenv))["reply"]
    line = next(x for x in reply.splitlines() if "아카이브 manifest" in x)
    assert "미검증" in line or "불완전" in line
    assert "완전" not in line.replace("불완전", "")
