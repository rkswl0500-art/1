"""v14 — 능동 트리거 엔진(proactive) · 일요일 21:00 주간 브리핑(weekly_brief) 테스트."""

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from debate import daily_digest, notify, proactive, shifts, snapshots, weekly_brief
from debate.jarvis import Daemon, Demo

KST = daily_digest.KST
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=KST)          # 월요일 07:00
SUNDAY_2100 = datetime(2026, 12, 27, 21, 0, tzinfo=KST)  # 일요일 21:00


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class RecordingWeb:
    """Slack 스텁 — posts·attempts 기록 · fail=True 면 예외 · timeout=True 면 게시 후 응답 유실."""

    def __init__(self, *, fail=False, timeout=False):
        self.fail = fail
        self.timeout = timeout
        self.posts: list[dict] = []
        self.attempts: list[dict] = []

    async def _call(self, method, params):
        if method == "conversations.history":
            return {"ok": True, "messages": [], "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(method)

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, blocks=None):
        self.attempts.append({"text": text, "blocks": blocks, "client_msg_id": client_msg_id,
                              "metadata": metadata, "thread_ts": thread_ts})
        if self.fail:
            raise RuntimeError("Slack 503 service unavailable")
        ts = f"{2000 + len(self.posts)}.{len(self.attempts)}"
        self.posts.append({"ts": ts, "channel": channel, "text": text, "blocks": blocks,
                           "client_msg_id": client_msg_id, "metadata": metadata, "thread_ts": thread_ts})
        if self.timeout:
            raise TimeoutError("read timed out")
        return {"ok": True, "ts": ts}

    async def history(self, channel, *, limit=50, oldest=None):
        return [{"ts": p["ts"], "text": p["text"], "metadata": p["metadata"]}
                for p in self.posts if p["channel"] == channel][-limit:]


class Calendar:
    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error

    async def events(self, start, end):
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _row(summary, start, hours):
    return {"id": summary, "updated": "v1", "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _cards(now, *, deadline_days=3, as_of=None, name="예시카드A", spend=412000, target=500000):
    return {
        "as_of": (as_of or now).isoformat(),
        "cards": [{"name": name, "spend": spend, "target": target, "rate": 0.05, "cap": 30000,
                   "cashback_so_far": 12000,
                   "deadline": (now.date() + timedelta(days=deadline_days)).isoformat()}],
        "fixed_costs": [],
    }


def _write_cards(root: Path, cards: dict) -> None:
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "cards.json").write_text(json.dumps(cards, ensure_ascii=False), encoding="utf8")


def _env(**extra):
    env = {"OLDEST": "0", "WATCH_SLACK": "1", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
           "EXECUTION_MODE": "local", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
           "BRIEFING_MINUTES": "60", "FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}
    env.update(extra)
    return env


def _budget(day="2026-12-28", tokens=16000, limit_tokens=19167, usd="0", limit_usd="1", paused=False):
    return {"day": day, "tokens": tokens, "limit_tokens": limit_tokens, "usd": usd,
            "limit_usd": limit_usd, "paused": paused}


def _entry_id(key: str) -> str:
    return hashlib.sha256(f"key|{key}".encode()).hexdigest()[:12]


def _job_key(tid: str, now: datetime) -> str:
    return f"proactive:{tid}#{now:%Y%m%dT%H%M}"


def _posts_for(web, key: str) -> list[dict]:
    eid = _entry_id(key)
    return [p for p in web.posts if (p.get("metadata") or {}).get("event_payload", {}).get("id") == eid]


# ── 단위: 카드 실적 마감 ──────────────────────────────────────────────────────
def test_card_deadline_levels_scores_and_conditions():
    for days, level, score in ((7, 7, 58), (3, 3, 70), (1, 1, 84)):
        cards = daily_digest.card_summary(_cards(NOW, deadline_days=days), NOW)
        trig = proactive.card_deadline_triggers(cards, NOW)
        assert len(trig) == 1
        t = trig[0]
        assert t["id"] == f"card:예시카드A:{(NOW.date() + timedelta(days=days)).isoformat()}:{level}"
        assert t["score"] == score and t["cooldown_hours"] == (12 if level == 1 else 24)
        assert "마감 D-" in t["message"] or "오늘 마감" in t["message"]
        assert "88,000원" in t["message"] and t["expires"].endswith("00:00:00+09:00")
    # 마감 지남 · 8일 뒤 · 실적 이미 달성 → 트리거 없음
    assert proactive.card_deadline_triggers(daily_digest.card_summary(_cards(NOW, deadline_days=-1), NOW), NOW) == []
    assert proactive.card_deadline_triggers(daily_digest.card_summary(_cards(NOW, deadline_days=8), NOW), NOW) == []
    done = daily_digest.card_summary(_cards(NOW, deadline_days=2, spend=600000), NOW)
    assert proactive.card_deadline_triggers(done, NOW) == []
    # 마감일 없는 스냅샷(기존) → 트리거 없음
    legacy = dict(daily_digest.SAMPLE_CARDS, as_of=NOW.isoformat())
    assert proactive.card_deadline_triggers(daily_digest.card_summary(legacy, NOW), NOW) == []


def test_card_deadline_d7_d3_d1_are_separate_keys_so_reminders_progress():
    deadline = NOW.date() + timedelta(days=7)
    keys = []
    for days_left in (7, 6, 3, 2, 1, 0):
        now = datetime(deadline.year, deadline.month, deadline.day, 7, 0, tzinfo=KST) - timedelta(days=days_left)
        snap = {"as_of": NOW.isoformat(), "fixed_costs": [], "cards": [{
            "name": "예시카드A", "spend": 412000, "target": 500000, "rate": 0.05, "cap": 30000,
            "cashback_so_far": 12000, "deadline": deadline.isoformat()}]}
        trig = proactive.card_deadline_triggers(daily_digest.card_summary(snap, now), now)
        keys.append(trig[0]["id"])
    assert keys[0] == keys[1] and keys[2] == keys[3] and keys[4] == keys[5]
    assert len({keys[0], keys[2], keys[4]}) == 3


# ── 단위: 고정비 ──────────────────────────────────────────────────────────────
def test_fixed_cost_overdue_and_soon_autopay_vs_manual():
    snapshot = {"as_of": NOW.isoformat(), "cards": [], "fixed_costs": [
        {"name": "전기(별칭)", "amount": 43000, "due": (NOW.date() + timedelta(days=1)).isoformat(), "autopay": False},
        {"name": "통신(별칭)", "amount": 55000, "due": (NOW.date() + timedelta(days=2)).isoformat(), "autopay": True},
        {"name": "미납(별칭)", "amount": 12000, "due": (NOW.date() - timedelta(days=1)).isoformat(), "autopay": False},
        {"name": "먼것(별칭)", "amount": 99000, "due": (NOW.date() + timedelta(days=9)).isoformat(), "autopay": False},
    ]}
    trig = proactive.fixed_cost_triggers(daily_digest.card_summary(snapshot, NOW), NOW)
    by_id = {t["id"]: t for t in trig}
    assert set(by_id) == {
        f"fixed:전기(별칭):{(NOW.date() + timedelta(days=1)).isoformat()}:1",
        f"fixed:통신(별칭):{(NOW.date() + timedelta(days=2)).isoformat()}:3",
        f"fixed:미납(별칭):{(NOW.date() - timedelta(days=1)).isoformat()}:overdue",
    }
    manual = by_id[f"fixed:전기(별칭):{(NOW.date() + timedelta(days=1)).isoformat()}:1"]
    auto = by_id[f"fixed:통신(별칭):{(NOW.date() + timedelta(days=2)).isoformat()}:3"]
    overdue = by_id[f"fixed:미납(별칭):{(NOW.date() - timedelta(days=1)).isoformat()}:overdue"]
    assert "자동납부가 아니에요" in manual["message"] and manual["score"] > auto["score"]
    assert "자동납부 예정" in auto["message"]
    assert "지났어요" in overdue["message"] and overdue["score"] == 82


# ── 단위: 예산 ────────────────────────────────────────────────────────────────
def test_budget_triggers_thresholds_paused_stale_and_dedupe_keys():
    low = proactive.budget_triggers(_budget(tokens=1000), NOW, thresholds=(50, 80))
    assert low == []
    t50 = proactive.budget_triggers(_budget(tokens=10000), NOW, thresholds=(50, 80))
    assert len(t50) == 1 and t50[0]["id"] == "budget:2026-12-28:50"
    assert t50[0]["dedupe_keys"] == ["budget:2026-12-28:50"] and t50[0]["score"] == 60
    t80 = proactive.budget_triggers(_budget(tokens=16000), NOW, thresholds=(50, 80))
    assert [t["id"] for t in t80] == ["budget:2026-12-28:80"] and t80[0]["score"] == 78
    usd = proactive.budget_triggers(_budget(tokens=0, usd="0.85"), NOW)
    assert [t["id"] for t in usd] == ["budget:2026-12-28:80"]
    paused = proactive.budget_triggers(_budget(tokens=16000, paused=True), NOW)
    assert paused[0]["id"] == "budget:2026-12-28:paused" and paused[0]["score"] == 90
    assert paused[0]["dedupe_keys"] == ["daily-cap:2026-12-28"]
    # 어제 예산 스냅샷 → 오래된 데이터라 아무것도 내지 않는다
    assert proactive.budget_triggers(_budget(day="2026-12-27", tokens=19000), NOW) == []
    # 잘못된 예산은 조용히 넘기지 않는다
    with pytest.raises(daily_digest.DigestInputError):
        proactive.budget_triggers({"day": "2026-12-28"}, NOW)


# ── 단위: 신호 임계치 ──────────────────────────────────────────────────────────
def test_signal_thresholds_direction_units_stale_and_invalid():
    raw = [
        {"id": "fx_usd_krw", "label": "원/달러 환율", "value": 1485, "threshold": 1450, "direction": "above",
         "unit": "원", "note": "환전 참고", "as_of": NOW.isoformat()},
        {"id": "kospi", "label": "코스피", "value": 2310, "threshold": 2450, "direction": "below",
         "as_of": NOW.isoformat()},
        {"id": "not_hit", "label": "금리", "value": 3.0, "threshold": 5.0, "direction": "above"},
        {"id": "stale", "label": "옛 환율", "value": 1500, "threshold": 1450, "direction": "above",
         "as_of": (NOW - timedelta(hours=30)).isoformat()},
    ]
    trig = proactive.threshold_triggers(raw, NOW)
    assert [t["id"] for t in trig] == ["signal:fx_usd_krw", "signal:kospi"]
    fx = trig[0]
    assert "1485원" in fx["message"] and "1450원을 넘었어요" in fx["message"] and "환전 참고" in fx["message"]
    assert "아래로 내려왔어요" in trig[1]["message"] and fx["score"] >= 55
    # as_of 가 없거나 미래 시각인 신호는 최신성을 확인할 수 없어 건넌다
    no_as_of = [{"id": "fx", "label": "환율", "value": 1500, "threshold": 1450}]
    assert proactive.threshold_triggers(no_as_of, NOW) == []
    future = [{"id": "fx", "label": "환율", "value": 1500, "threshold": 1450,
               "as_of": (NOW + timedelta(minutes=30)).isoformat()}]
    assert proactive.threshold_triggers(future, NOW) == []
    # dict 모양도 받는다
    dict_form = proactive.normalize_signals({"signals": {"oil": {"label": "유가", "value": 90, "threshold": 80}}})
    assert dict_form[0]["id"] == "oil" and dict_form[0]["direction"] == "above"
    with pytest.raises(proactive.ProactiveInputError):
        proactive.normalize_signals({"signals": [{"id": "x", "value": "많음", "threshold": 1}]})
    with pytest.raises(proactive.ProactiveInputError):
        proactive.normalize_signals({"signals": [{"id": "x", "value": 1, "threshold": 1, "direction": "sideways"}]})
    with pytest.raises(proactive.ProactiveInputError):
        proactive.normalize_signals("nope")


# ── 단위: 피로도 · 출근 준비 ───────────────────────────────────────────────────
def test_fatigue_and_pre_shift_triggers_wording_without_sleep_claims():
    plan = {"provided": True, "fatigue": {
        "available": True, "weekly_ready": False, "weekly_hours": None, "weekly_note": "부족",
        "consecutive": 3, "min_rest_hours": 2.0,
        "hints": [{"kind": "short_rest", "severity": "warn", "text": "x"},
                  {"kind": "consecutive", "severity": "warn", "text": "x"},
                  {"kind": "weekly_high", "severity": "warn", "text": "x"}],
    }}
    trig = proactive.fatigue_triggers(plan, NOW)
    ids = [t["id"] for t in trig]
    assert f"fatigue:short_rest:{NOW.date().isoformat()}" in ids
    assert f"fatigue:consecutive:{NOW.date().isoformat()}" in ids
    # weekly_ready False(주간 근무시간 미검증)면 weekly_high 문장을 만들지 않는다
    assert not any(i.startswith("fatigue:weekly_high") for i in ids)
    for t in trig:
        assert "잤" not in t["message"] and "수면 기록" not in t["message"]
    assert any("권장 수면 시간대" in t["message"] for t in trig if t["id"].startswith("fatigue:short_rest"))
    # 출근 준비 창: 19:00 나이트(20:00 출근) → pre_shift 트리거 + 같은 근무의 브리핑 키로 억제
    night_rows = [_row("나이트", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 24)]
    at_1900 = datetime(2026, 12, 28, 19, 0, tzinfo=KST)
    night_plan = shifts.plan(night_rows, at_1900)
    pre = proactive.pre_shift_triggers(night_plan, at_1900)
    assert len(pre) == 1 and pre[0]["dedupe_keys"] == ["briefing:2026-12-28:나이트"]
    assert "나이트 출근" in pre[0]["message"] and "20:00 출근" in pre[0]["message"]
    at_1800 = datetime(2026, 12, 28, 18, 0, tzinfo=KST)
    assert proactive.pre_shift_triggers(shifts.plan(night_rows, at_1800), at_1800) == []


def test_evaluate_sorts_by_score_and_escapes_html():
    cards = _cards(NOW, deadline_days=1, name="<b>카드</b>")
    cards["fixed_costs"] = [{"name": "전기<script>", "amount": 43000, "due": NOW.date().isoformat(), "autopay": False}]
    trig = proactive.evaluate(
        NOW, calendar_rows=None, cards_snapshot=cards, budget=_budget(tokens=19000),
        signals=[{"id": "fx", "label": "환율<", "value": 1500, "threshold": 1450, "as_of": NOW.isoformat()}],
    )
    scores = [t["score"] for t in trig]
    assert scores == sorted(scores, reverse=True)
    ids = [t["id"] for t in trig]
    assert any(i.startswith("card:") for i in ids) and any(i.startswith("fixed:") for i in ids)
    assert "budget:2026-12-28:80" in ids and "signal:fx" in ids
    for t in trig:
        assert "<script>" not in t["message"] and "<b>" not in t["message"] and "환율<" not in t["message"]
        assert t["priority"] == "P1"


# ── 단위: 알림 상태 통합 · 쿨다운 ───────────────────────────────────────────────
def _trig(tid="card:예시카드A:2026-12-31:3", **kw):
    base = {"id": tid, "type": "card_deadline", "score": 70, "priority": "P1", "title": "t",
            "message": "m", "cooldown_hours": 24, "expires": None, "dedupe_keys": [], "source": "cards"}
    base.update(kw)
    return base


def test_evaluate_rejects_future_cards_as_of_and_unvalidated_fields():
    future = _cards(NOW, deadline_days=3, as_of=NOW + timedelta(hours=2))
    with pytest.raises(proactive.ProactiveInputError):
        proactive.evaluate(NOW, cards_snapshot=future)
    dirty = _cards(NOW, deadline_days=3)
    dirty["cards"][0]["card_number"] = "0000-****-****-0000"
    with pytest.raises(snapshots.SnapshotError):
        proactive.evaluate(NOW, cards_snapshot=dirty)


def test_notification_view_collects_states_from_jobs_done_and_fallback_queue():
    key = "proactive:card:a:3"
    empty = {"jobs": {}, "done": [], "alert_keys": {}}
    assert proactive.notification_view(key, empty)["status"] == "none"
    assert proactive.notification_view(key, {"jobs": {key: {}}, "done": []})["status"] == "pending"
    assert proactive.notification_view(key, {"jobs": {key: {"deferred": True}}, "done": []})["status"] == "deferred"
    for status in ("queued", "ambiguous", "delivered", "expired", "dead"):
        view = proactive.notification_view(key, empty, entries=[{"id": "x", "key": key, "status": status, "ts": "1.1"}])
        assert view["status"] == status and view["entry_id"] == "x"
    assert proactive.notification_view(key, {"jobs": {}, "done": [key]})["status"] == "delivered"
    # 다른 키는 섞지 않는다
    assert proactive.notification_view(
        key, empty, entries=[{"id": "y", "key": "proactive:other", "status": "queued"}])["status"] == "none"
    # 회차별 키(접두사#회차)도 같은 논리 키로 모은다
    prefix = proactive.job_prefix(_trig("card:a:3"))
    round_key = proactive.job_key(_trig("card:a:3"), NOW)
    assert round_key.startswith(prefix) and round_key != prefix
    assert proactive.notification_view(prefix, {"jobs": {round_key: {"deferred": True}}, "done": []})["status"] == "deferred"
    assert proactive.notification_view(prefix, {"jobs": {}, "done": [round_key]})["status"] == "delivered"


def test_should_fire_respects_active_states_dedupe_and_cooldown():
    round_key = proactive.job_key(_trig(), NOW)
    assert round_key.startswith(proactive.job_prefix(_trig()))
    state = {"jobs": {}, "done": [], "alert_keys": {}}
    assert proactive.should_fire(_trig(), state=state, now=NOW, existing_keys=set()) == (True, "ok")
    # 활성 상태면 다시 넣지 않는다
    for jobs_job, expected in (({}, "pending"), ({"deferred": True}, "deferred")):
        s = {"jobs": {round_key: jobs_job}, "done": []}
        assert proactive.should_fire(_trig(), state=s, now=NOW, existing_keys=set()) == (False, expected)
    for status in ("queued", "ambiguous"):
        entries = [{"id": "e1", "key": round_key, "status": status}]
        assert proactive.should_fire(_trig(), state=state, entries=entries, now=NOW, existing_keys=set())[0] is False
    # dedupe_keys 가 이미 알림 이력에 있으면 억제(예: v5 예산 경고)
    budget_trig = _trig("budget:2026-12-28:80", dedupe_keys=["budget:2026-12-28:80"])
    assert proactive.should_fire(budget_trig, state=state, now=NOW,
                                 existing_keys={"budget:2026-12-28:80"}) == (False, "dedupe")
    # delivered 뒤 쿨다운: 기록상 23시간 전이면 skip, 25시간 전이면 다시 가능
    delivered = {"jobs": {}, "done": [round_key], "proactive": {"records": {_trig()["id"]: {
        "last_attempt": (NOW - timedelta(hours=23)).isoformat()}}}}
    assert proactive.should_fire(_trig(), state=delivered, now=NOW, existing_keys=set()) == (False, "cooldown")
    old = {"jobs": {}, "done": [round_key], "proactive": {"records": {_trig()["id"]: {
        "last_attempt": (NOW - timedelta(hours=25)).isoformat()}}}}
    assert proactive.should_fire(_trig(), state=old, now=NOW, existing_keys=set()) == (True, "ok")
    # 쿨다운은 큐에 넣은 시각이 아니라 **실제 전달 시각** 기준: 25시간 전에 큐에 넣었어도 1초 전 전달됐으면 skip
    just_delivered = {"jobs": {}, "done": [round_key], "proactive": {"records": {_trig()["id"]: {
        "last_attempt": (NOW - timedelta(hours=25)).isoformat(),
        "last_delivered": (NOW - timedelta(seconds=1)).isoformat()}}}}
    assert proactive.should_fire(_trig(), state=just_delivered, now=NOW, existing_keys=set()) == (False, "cooldown")
    # 폴백 엔트리의 실제 delivered_at 도 기준으로 쓴다
    entry_delivered = [{"id": "e1", "key": round_key, "status": "delivered",
                        "delivered_at": (NOW - timedelta(minutes=5)).isoformat()}]
    assert proactive.should_fire(_trig(), state=state, entries=entry_delivered, now=NOW,
                                 existing_keys=set()) == (False, "cooldown")
    # D-1 은 12시간 쿨다운
    d1 = _trig("card:예시카드A:2026-12-29:1", cooldown_hours=12)
    d1_state = {"jobs": {}, "done": [proactive.job_key(d1, NOW)], "proactive": {"records": {d1["id"]: {
        "last_attempt": (NOW - timedelta(hours=13)).isoformat()}}}}
    assert proactive.should_fire(d1, state=d1_state, now=NOW, existing_keys=set()) == (True, "ok")


def test_queue_triggers_writes_p1_jobs_and_prunes_old_records():
    state = {"jobs": {}, "done": [], "alert_keys": {}}
    old_id = "card:old:2026-01-01:7"
    state["proactive"] = {"records": {old_id: {"last_attempt": (NOW - timedelta(days=40)).isoformat(), "score": 1}}}
    fired = proactive.queue_triggers([_trig(), _trig("fixed:x:3", score=50)], state=state, now=NOW)
    assert [t["id"] for t in fired] == ["card:예시카드A:2026-12-31:3", "fixed:x:3"]      # 점수 내림차순
    job = state["jobs"][_job_key("card:예시카드A:2026-12-31:3", NOW)]
    assert job["notice"] == "proactive" and job["body"] == "m" and notify.priority(job) == "P1"
    assert old_id not in state["proactive"]["records"]
    # 같은 트리거를 다시 넣지 않는다(pending)
    assert proactive.queue_triggers([_trig()], state=state, now=NOW) == []


# ── weekly_brief ─────────────────────────────────────────────────────────────
def test_weekly_due_key_only_sunday_21_window():
    assert weekly_brief.due_key(SUNDAY_2100) == "weekly:2026-12-27"
    assert weekly_brief.due_key(SUNDAY_2100 + timedelta(minutes=59)) == "weekly:2026-12-27"
    assert weekly_brief.due_key(datetime(2026, 12, 27, 20, 59, tzinfo=KST)) is None
    assert weekly_brief.due_key(datetime(2026, 12, 27, 22, 0, tzinfo=KST)) is None
    assert weekly_brief.due_key(datetime(2026, 12, 26, 21, 0, tzinfo=KST)) is None      # 토요일


def test_weekly_does_not_claim_past_card_performance_and_uses_logs_only():
    now = SUNDAY_2100
    usage = [
        {"at": (now - timedelta(days=2)).isoformat(), "model": "provider-a", "input": 1000, "output": 500, "usd": "0"},
        {"at": (now - timedelta(days=9)).isoformat(), "model": "provider-a", "input": 9999, "output": 1, "usd": "0"},
    ]
    cards = _cards(now, deadline_days=2)
    rows = [_row("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 12)]
    weekly = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=cards,
                                       budget=_budget(day="2026-12-27", tokens=1000),
                                       usage_rows=usage)
    md = weekly_brief.render_markdown(weekly)
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    assert "지난주 카드" not in text and "지난주 실적" not in text
    assert "현재 스냅샷 기준" in text and "as_of 12/27 21:00" in text
    # 지난 7일 사용량은 로그에서만: 9일 전 행(9999)은 빠진다
    assert "토큰 사용 로그 1회 · 1,500 tok · USD 0" in text and "9,999" not in text
    # coverage 없는 주간 근무시간은 숫자를 지어내지 않는다
    assert "지난 7일 근무시간: " in text and "계산 불가" in text
    # 다음 주 3교대 나열 + 마감 D-2 + blocks
    assert "다음 주 3교대" in md and "데이 12/29 08:00~12/29 20:00 KST" in md
    assert "실적 마감 12/29 (D-2)" in text
    blocks = weekly_brief.render_slack_blocks(weekly)
    assert blocks["blocks"][0]["type"] == "header" and "주간 브리핑" in blocks["blocks"][0]["text"]["text"]
    assert all(len(b["text"]["text"]) <= weekly_brief.SLACK_SECTION_LIMIT for b in blocks["blocks"])
    assert "# 주간 브리핑" not in blocks["text"]


def test_weekly_with_coverage_reports_hours_and_escapes_html():
    now = SUNDAY_2100
    rows = [_row("데이", now - timedelta(days=d) + timedelta(hours=8), 12) for d in range(1, 9)]
    rows.append(_row("나이트", datetime(2026, 12, 30, 8, 0, tzinfo=KST), 24))
    cards = _cards(now, deadline_days=3, name="<img src=x>")
    weekly = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=cards,
                                       budget=_budget(day="2026-12-27", tokens=1000), usage_rows=[],
                                       coverage=(now - timedelta(days=8), now))
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    assert "지난 7일 근무 84.0시간" in text
    assert "<img" not in weekly_brief.render_markdown(weekly) and "&lt;img" in weekly_brief.render_markdown(weekly)
    assert "나이트 12/30 20:00~12/31 08:00 KST" in weekly_brief.render_markdown(weekly)
    assert "로깅 12/30 08:00 → 실제 12/30 20:00 보정" in weekly_brief.render_markdown(weekly)


def test_snapshot_card_deadline_field_is_optional_and_validated():
    raw = {"cards": [{"name": "예시카드A", "spend": 1000, "target": 300000, "deadline": "2027-01-05"}],
           "fixed_costs": []}
    data, _dropped = snapshots.sanitize_cards(raw)
    assert data["cards"][0]["deadline"] == "2027-01-05"
    assert snapshots.validate_cards(data, now=NOW)["cards"] == 1
    with pytest.raises(snapshots.SnapshotError):
        snapshots.sanitize_cards({"cards": [{"name": "예시카드A", "spend": 1, "deadline": "5일"}], "fixed_costs": []})
    with pytest.raises(snapshots.SnapshotError):
        snapshots.validate_cards({"cards": [{"name": "예시카드A", "spend": 1, "deadline": 20270105}],
                                  "fixed_costs": []}, now=NOW)
    # 기존 스냅샷(deadline 없음)도 그대로 통과
    legacy = json.loads((Path(__file__).resolve().parents[1] / "examples" / "snapshots" / "cards.example.json")
                        .read_text(encoding="utf8"))
    assert snapshots.validate_cards(legacy, now=datetime(2027, 2, 1, 7, 0, tzinfo=KST))["cards"] == 2


# ── 데몬 배선 ────────────────────────────────────────────────────────────────
async def test_proactive_default_off_queues_nothing(tmp_path):
    _write_cards(tmp_path, _cards(NOW, deadline_days=3))
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=Calendar([]), clock=Clock(NOW))
    await app.tick()
    assert web.posts == [] and not any(k.startswith("proactive:") for k in app.state["jobs"])
    assert app.state["proactive"]["records"] == {}


async def test_proactive_posts_once_and_survives_retick_and_restart(tmp_path):
    _write_cards(tmp_path, _cards(NOW, deadline_days=3))
    web = RecordingWeb()
    clock = Clock(NOW)
    env = _env(PROACTIVE="1")
    tid = "card:예시카드A:2026-12-31:3"
    key = _job_key(tid, NOW)
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=Calendar([]), clock=clock)
    await app.tick()
    posts = _posts_for(web, key)
    assert len(posts) == 1 and "예시카드A 실적 마감 D-3" in posts[0]["text"] and "88,000원 남았어요" in posts[0]["text"]
    assert posts[0]["blocks"] is None and key in app.state["done"] and app.state["jobs"] == {}
    rec = app.state["proactive"]["records"][tid]
    assert rec["last_attempt"] == NOW.isoformat() and rec["last_delivered"] == NOW.isoformat()
    # 같은 창 재틱 → 추가 게시 없음
    clock.now = NOW + timedelta(minutes=10)
    await app.tick()
    assert len(_posts_for(web, key)) == 1 and len(web.attempts) == 1
    # 재시작(같은 state) → 추가 게시 없음
    clock.now = NOW + timedelta(minutes=20)
    app2 = Daemon(tmp_path, web, Demo(), env, True, calendar_source=Calendar([]), clock=clock)
    await app2.tick()
    assert len(_posts_for(web, key)) == 1 and len(web.attempts) == 1


async def test_proactive_respects_quiet_hours_then_sends_after(tmp_path):
    night = datetime(2026, 12, 28, 23, 30, tzinfo=KST)
    _write_cards(tmp_path, _cards(night, deadline_days=1))            # D-1 → cooldown 12h · expires 자정
    web = RecordingWeb()
    clock = Clock(night)
    env = _env(PROACTIVE="1", QUIET_AUTO="1")
    tid = f"card:예시카드A:{(night.date() + timedelta(days=1)).isoformat()}:1"
    key = _job_key(tid, night)
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=Calendar([]), clock=clock)
    await app.tick()
    assert web.posts == [] and app.state["jobs"][key]["deferred"] is True
    assert "last_delivered" not in app.state["proactive"]["records"][tid]
    # 조용한 시간이 끝나면(다음 날 07:05) — v22: 내용이 바뀐(D-1 → 마감 당일) 옛 작업은 취소하고 같은 트리거 ID 의 새 회차로 보낸다
    clock.now = datetime(2026, 12, 29, 7, 5, tzinfo=KST)
    await app.tick()
    new_key = _job_key(tid, clock.now)
    assert key in app.state["done"] and _posts_for(web, key) == []       # 옛 본문(1430/ D-1)은 취소
    assert len(_posts_for(web, new_key)) == 1 and new_key in app.state["done"]
    assert app.state["proactive"]["records"][tid]["last_delivered"] == "2026-12-29T07:05:00+09:00"


async def test_proactive_ignores_stale_and_broken_cards_snapshot(tmp_path):
    stale = _cards(NOW, deadline_days=3, as_of=NOW - timedelta(hours=130))
    _write_cards(tmp_path, stale)
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1"), True, calendar_source=Calendar([]), clock=Clock(NOW))
    await app.tick()
    assert web.posts == [] and "오래됨" in (app.proactive_last_error or "")
    # 깨진 스냅샷도 틱을 죽이지 않고 조용히 건넌다
    root2 = tmp_path / "broken"
    (root2 / "state" / "snapshots").mkdir(parents=True)
    (root2 / "state" / "snapshots" / "cards.json").write_text(
        '{"cards": [{"name": "C", "spend": "많음"}]}', encoding="utf8")
    web2 = RecordingWeb()
    app2 = Daemon(root2, web2, Demo(), _env(PROACTIVE="1"), True, calendar_source=Calendar([]), clock=Clock(NOW))
    await app2.tick()
    assert web2.posts == [] and "cards" in (app2.proactive_last_error or "")


async def test_proactive_budget_does_not_duplicate_v5_budget_alert(tmp_path):
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "budget.json").write_text(json.dumps(
        {"day": "2026-12-28", "tokens": 850, "usd": "0", "paused": False, "warned": False}), encoding="utf8")
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1", DAILY_TOKENS="1000"), True,
                 calendar_source=Calendar([]), clock=Clock(NOW))
    await app.tick()
    # v5 예산 경고가 먼저 큐·이력에 들어가고, 능동 엔진은 같은 키로 억제된다
    assert any(k.startswith("budget:2026-12-28:") for k in app.state["done"]) or "budget:2026-12-28:80" in app.state["jobs"]
    assert "budget:2026-12-28:80" in app.state["alert_keys"]
    assert not any(k.startswith("proactive:budget:") for k in list(app.state["jobs"]) + app.state["done"])
    budget_posts = [p for p in web.posts if "예산" in p["text"]]
    assert len([p for p in budget_posts if "예산 알림" in p["text"]]) == 2        # v5 50%·80% 두 건
    assert len([p for p in budget_posts if "오늘 무료 API 예산 80%" in p["text"]]) == 0   # 능동 엔진은 같은 말 안 함


async def test_proactive_goes_through_fallback_queue_and_recovers_once(tmp_path):
    _write_cards(tmp_path, _cards(NOW, deadline_days=3))
    web = RecordingWeb(fail=True)
    clock = Clock(NOW)
    env = _env(PROACTIVE="1")
    key = _job_key("card:예시카드A:2026-12-31:3", NOW)
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=Calendar([]), clock=clock)
    await app.tick()
    entries = [e for e in app.notifier.entries if e.get("key") == key]
    assert len(entries) == 1 and entries[0]["status"] == "queued" and _posts_for(web, key) == []
    attempts_after_fail = len(web.attempts)
    # 다음 틱: 같은 키를 다시 큐에 넣지 않고(활성 상태 queued) 프로브 시각(300초) 뒤 flush_pending 이 복구 → 1건 전달
    clock.now = NOW + timedelta(minutes=6)
    web.fail = False
    await app.tick()
    assert len(_posts_for(web, key)) == 1 and app.notifier.status()["queued"] == 0
    # 복구된 항목 1건 + 'Slack 연결 복구' 안내 1건 = 시도 2회 추가
    assert len(web.attempts) == attempts_after_fail + 2
    # 그 뒤 재틱: 전달 완료 + 쿨다운 → 추가 게시 없음
    clock.now = NOW + timedelta(minutes=12)
    await app.tick()
    assert len(_posts_for(web, key)) == 1


async def test_proactive_expired_deferred_job_is_not_sent(tmp_path):
    night = datetime(2026, 12, 28, 23, 30, tzinfo=KST)
    _write_cards(tmp_path, _cards(night, deadline_days=0))            # 오늘 마감 → expires 오늘 24:00
    web = RecordingWeb()
    clock = Clock(night)
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1", QUIET_AUTO="1"), True,
                 calendar_source=Calendar([]), clock=clock)
    await app.tick()
    key = _job_key(f"card:예시카드A:{night.date().isoformat()}:1", night)
    assert app.state["jobs"][key]["deferred"] is True and web.posts == []
    # 만료 시각(자정)이 지난 뒤 조용한 시간이 끝나면: 보내지 않고 버린다
    clock.now = datetime(2026, 12, 29, 7, 5, tzinfo=KST)
    await app.tick()
    assert _posts_for(web, key) == [] and key in app.state["done"] and key not in app.state["jobs"]


async def test_proactive_signals_file_threshold_and_stale_as_of(tmp_path):
    sig = tmp_path / "signals.json"
    sig.write_text(json.dumps({"signals": [
        {"id": "fx_usd_krw", "label": "원/달러 환율", "value": 1485, "threshold": 1450, "direction": "above",
         "unit": "원", "as_of": NOW.isoformat()}]}, ensure_ascii=False), encoding="utf8")
    web = RecordingWeb()
    key = _job_key("signal:fx_usd_krw", NOW)
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1", PROACTIVE_SIGNALS=str(sig)), True,
                 calendar_source=Calendar([]), clock=Clock(NOW))
    await app.tick()
    posts = _posts_for(web, key)
    assert len(posts) == 1 and "원/달러 환율 1485원" in posts[0]["text"] and "1450원을 넘었어요" in posts[0]["text"]
    # 오래된 신호(as_of 30시간 전)는 건넌다
    sig.write_text(json.dumps({"signals": [
        {"id": "fx_usd_krw", "label": "원/달러 환율", "value": 1485, "threshold": 1450,
         "as_of": (NOW - timedelta(hours=30)).isoformat()}]}), encoding="utf8")
    root2 = tmp_path / "stale"
    web2 = RecordingWeb()
    app2 = Daemon(root2, web2, Demo(), _env(PROACTIVE="1", PROACTIVE_SIGNALS=str(sig)), True,
                  calendar_source=Calendar([]), clock=Clock(NOW))
    await app2.tick()
    assert _posts_for(web2, key) == []


async def test_proactive_pre_shift_is_suppressed_when_briefing_key_exists(tmp_path):
    night = _row("나이트", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 24)      # 실제 20:00~익일 08:00
    at_1900 = datetime(2026, 12, 28, 19, 0, tzinfo=KST)
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1"), True, calendar_source=Calendar([night]),
                 clock=Clock(at_1900))
    await app.tick()
    # 기본 브리핑(v3)이 같은 시각 같은 근무로 나갔고, pre_shift 는 같은 브리핑 키로 억제된다
    assert not any(k.startswith("proactive:pre_shift:") for k in list(app.state["jobs"]) + app.state["done"])
    assert any(p["text"].startswith("*출근 브리핑*") for p in web.posts)
    # 브리핑이 꺼져 같은 근무 브리핑 키가 없는 경우엔 pre_shift 트리거가 말을 건다
    root2 = tmp_path / "nobrief"
    web2 = RecordingWeb()

    def no_briefing_events(events, now, minutes):
        return iter(())

    app2 = Daemon(root2, web2, Demo(), _env(PROACTIVE="1"), True, calendar_source=Calendar([night]),
                  clock=Clock(at_1900))
    original = calendar_fn = None
    from debate import briefing as briefing_mod
    original = briefing_mod.due
    briefing_mod.due = no_briefing_events
    try:
        await app2.tick()
    finally:
        briefing_mod.due = original
    assert any(k.startswith("proactive:pre_shift:") for k in list(app2.state["jobs"]) + app2.state["done"])
    assert calendar_fn is None


async def test_weekly_brief_default_off_and_sunday_2100_once(tmp_path):
    night = _row("나이트", datetime(2026, 12, 27, 8, 0, tzinfo=KST), 24)     # 12/27 20:00~12/28 08:00
    _write_cards(tmp_path, _cards(SUNDAY_2100, deadline_days=3))
    # 기본 OFF → 일요일 21:00 에도 주간 브리핑 없음
    web = RecordingWeb()
    clock = Clock(SUNDAY_2100)
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=Calendar([night]), clock=clock)
    await app.tick()
    assert not any("주간 브리핑" in p["text"] for p in web.posts)
    # WEEKLY_BRIEF=1 → 일요일 21:00 한 번만
    root2 = tmp_path / "on"
    _write_cards(root2, _cards(SUNDAY_2100, deadline_days=3))
    (root2 / "logs").mkdir(parents=True, exist_ok=True)
    (root2 / "logs" / "token_usage.jsonl").write_text(
        json.dumps({"at": (SUNDAY_2100 - timedelta(days=1)).isoformat(), "model": "fake/gemini",
                    "input": 5000, "output": 100, "usd": "0"}) + "\n", encoding="utf8")
    web2 = RecordingWeb()
    app2 = Daemon(root2, web2, Demo(), _env(WEEKLY_BRIEF="1"), True, calendar_source=Calendar([night]), clock=clock)
    await app2.tick()
    posts = [p for p in web2.posts if "주간 브리핑" in p["text"]]
    assert len(posts) == 1 and posts[0]["blocks"] and posts[0]["blocks"][0]["type"] == "header"
    assert "weekly:2026-12-27" in app2.state["done"]
    blocks_text = "\n".join(b["text"]["text"] for b in posts[0]["blocks"][1:])
    assert "현재 스냅샷 기준" in blocks_text and "다음 주 3교대" in blocks_text
    # v17 — 데몬 캘린더 조회 창이 7일(168시간)이라 다음 주 3교대를 전체 합계로 낸다(예전 48시간 부분 표시 없음)
    assert "합계 1교대" in blocks_text and "일부만 보일 수 있음" not in blocks_text
    # 모의(fake) 사용 로그는 합계에서 제외한다
    assert "모의 호출 1회 제외" in blocks_text and "5,100" not in blocks_text
    # 같은 창 재틱 · 재시작 → 추가 없음
    clock.now = SUNDAY_2100 + timedelta(minutes=10)
    await app2.tick()
    app3 = Daemon(root2, web2, Demo(), _env(WEEKLY_BRIEF="1"), True, calendar_source=Calendar([night]), clock=clock)
    await app3.tick()
    assert len([p for p in web2.posts if "주간 브리핑" in p["text"]]) == 1


async def test_deferred_proactive_cancelled_when_condition_resolves(tmp_path):
    # ① 카드: 밤사이 보류됐는데 아침에 실적을 이미 채웠다 → 보내지 않고 취소
    night = datetime(2026, 12, 28, 23, 30, tzinfo=KST)
    deadline = (night.date() + timedelta(days=1)).isoformat()
    _write_cards(tmp_path, _cards(night, deadline_days=1))
    web = RecordingWeb()
    clock = Clock(night)
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1", QUIET_AUTO="1"), True,
                 calendar_source=Calendar([]), clock=clock)
    await app.tick()
    key = _job_key(f"card:예시카드A:{deadline}:1", night)
    assert app.state["jobs"][key]["deferred"] is True
    morning = datetime(2026, 12, 29, 7, 5, tzinfo=KST)
    clock.now = morning
    resolved = {"as_of": morning.isoformat(), "fixed_costs": [], "cards": [{
        "name": "예시카드A", "spend": 600000, "target": 500000, "rate": 0.05, "cap": 30000,
        "cashback_so_far": 12000, "deadline": deadline}]}
    _write_cards(tmp_path, resolved)
    await app.tick()
    assert web.posts == [] and key not in app.state["jobs"] and key in app.state["done"]
    assert app.state["proactive"]["records"][f"card:예시카드A:{deadline}:1"].get("cancelled_at") == morning.isoformat()
    # ② 신호: 밤사이 보류됐는데 아침에 기준선 아래로 내려왔다 → 취소
    sig = tmp_path / "signals.json"
    sig.write_text(json.dumps({"signals": [{"id": "fx_usd_krw", "label": "원/달러 환율", "value": 1485,
                                            "threshold": 1450, "as_of": night.isoformat()}]}), encoding="utf8")
    root2 = tmp_path / "signal"
    web2 = RecordingWeb()
    clock2 = Clock(night)
    app2 = Daemon(root2, web2, Demo(), _env(PROACTIVE="1", QUIET_AUTO="1", PROACTIVE_SIGNALS=str(sig)), True,
                  calendar_source=Calendar([]), clock=clock2)
    await app2.tick()
    key2 = _job_key("signal:fx_usd_krw", night)
    assert app2.state["jobs"][key2]["deferred"] is True
    clock2.now = datetime(2026, 12, 29, 7, 5, tzinfo=KST)
    sig.write_text(json.dumps({"signals": [{"id": "fx_usd_krw", "label": "원/달러 환율", "value": 1400,
                                            "threshold": 1450, "as_of": clock2.now.isoformat()}]}), encoding="utf8")
    await app2.tick()
    assert _posts_for(web2, key2) == [] and key2 not in app2.state["jobs"] and key2 in app2.state["done"]


async def test_proactive_cooldown_uses_delivered_time_and_round_keys_change_message_id(tmp_path):
    deadline = NOW.date() + timedelta(days=1)
    snap = {"as_of": NOW.isoformat(), "fixed_costs": [], "cards": [{
        "name": "예시카드A", "spend": 412000, "target": 500000, "rate": 0.05, "cap": 30000,
        "cashback_so_far": 12000, "deadline": deadline.isoformat()}]}
    _write_cards(tmp_path, snap)
    web = RecordingWeb()
    clock = Clock(NOW)
    env = _env(PROACTIVE="1")
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=Calendar([]), clock=clock)
    await app.tick()
    tid = f"card:예시카드A:{deadline.isoformat()}:1"
    first_key = _job_key(tid, NOW)
    assert len(_posts_for(web, first_key)) == 1
    # 13시간 뒤(같은 D-1, 쿨다운 12시간 경과): 다시 나가되 **회차 키가 달라 메시지 ID 도 달라야** 한다
    later = NOW + timedelta(hours=13)
    clock.now = later
    _write_cards(tmp_path, dict(snap, as_of=later.isoformat()))
    await app.tick()
    second_key = _job_key(tid, later)
    assert second_key != first_key
    first_posts = _posts_for(web, first_key)
    second_posts = _posts_for(web, second_key)
    assert len(first_posts) == 1 and len(second_posts) == 1
    assert first_posts[0]["client_msg_id"] != second_posts[0]["client_msg_id"]
    assert (first_posts[0]["metadata"]["event_payload"]["id"]
            != second_posts[0]["metadata"]["event_payload"]["id"])
    # 1시간 뒤(쿨다운 12시간 안): 전달 시각 기준이라 다시 나가지 않는다
    clock.now = later + timedelta(hours=1)
    _write_cards(tmp_path, dict(snap, as_of=(later + timedelta(hours=1)).isoformat()))
    await app.tick()
    assert len(web.posts) == 2


async def test_kill_switch_daily_cap_dedupes_proactive_paused_warning(tmp_path):
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "budget.json").write_text(json.dumps(
        {"day": "2026-12-28", "tokens": 1000, "usd": "0", "paused": True, "warned": False}), encoding="utf8")
    web = RecordingWeb()
    clock = Clock(NOW)
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1", DAILY_TOKENS="1000"), True,
                 calendar_source=Calendar([]), clock=clock)
    await app.tick()
    cap_posts = [p for p in web.posts if "Daily Cap" in p["text"]]
    assert len(cap_posts) == 1
    assert "daily-cap:2026-12-28" in app.state["alert_keys"]
    assert not any(k.startswith("proactive:budget:") for k in list(app.state["jobs"]) + app.state["done"])
    assert [p for p in web.posts if "예산 한도에 닿아" in p["text"]] == []
    # 다음 틱: warned=True + alert_keys → 다시 안 나간다
    clock.now = NOW + timedelta(minutes=5)
    await app.tick()
    assert len([p for p in web.posts if "Daily Cap" in p["text"]]) == 1


def test_weekly_brief_coverage_log_absence_and_mock_exclusion():
    now = SUNDAY_2100
    cards = _cards(now, deadline_days=3)
    rows = [_row("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 12)]
    # ① 로그 파일 없음(None) + 조회 범위가 48시간만 앞을 덮음
    weekly = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=cards,
                                       budget=_budget(day="2026-12-27", tokens=100), usage_rows=None,
                                       coverage=(now - timedelta(days=1), now + timedelta(hours=48)))
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    assert "토큰 사용 로그 파일 없음" in text and "토큰 사용 로그 0회" not in text
    assert "앞으로 48시간까지만 덮어요" in text and "일부만 보일 수 있음" in text and "합계 1교대" not in text
    # ② 모의(fake/mock) 로그는 합계에서 빠진다
    usage = [{"at": (now - timedelta(days=1)).isoformat(), "model": "fake/gemini", "input": 5000,
              "output": 100, "usd": "0"},
             {"at": (now - timedelta(days=1)).isoformat(), "model": "mock/x", "input": 10, "output": 10, "usd": "0"},
             {"at": (now - timedelta(days=1)).isoformat(), "model": "real-model", "input": 100, "output": 50,
              "usd": "0"}]
    w2 = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=cards,
                                   budget=_budget(day="2026-12-27", tokens=100), usage_rows=usage,
                                   coverage=(now - timedelta(days=8), now + timedelta(days=8)))
    text2 = "\n".join(line for sec in w2["sections"] for line in sec["lines"])
    assert "토큰 사용 로그 1회 · 150 tok" in text2 and "모의 호출 2회 제외" in text2
    assert "5,100" not in text2 and "합계 1교대 · 12.0시간" in text2         # 범위가 7일을 덮으면 합계
    # ③ 샘플 표시는 Slack blocks 에도 넣는다
    w3 = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=cards,
                                   budget=_budget(day="2026-12-27", tokens=100), usage_rows=[],
                                   coverage=(now - timedelta(days=8), now + timedelta(days=8)),
                                   sample_sources=["calendar", "cards"])
    blocks = weekly_brief.render_slack_blocks(w3)
    assert blocks["blocks"][1]["type"] == "context" and "샘플 데이터 사용" in blocks["blocks"][1]["elements"][0]["text"]
    assert "[샘플 데이터]" in blocks["text"]


async def test_queued_fallback_proactive_cancelled_when_condition_resolves(tmp_path):
    _write_cards(tmp_path, _cards(NOW, deadline_days=3))
    web = RecordingWeb(fail=True)
    clock = Clock(NOW)
    env = _env(PROACTIVE="1", FALLBACK_AFTER="2", FALLBACK_COOLDOWN_S="300")
    key = _job_key("card:예시카드A:2026-12-31:3", NOW)
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=Calendar([]), clock=clock)
    await app.tick()
    entries = [e for e in app.notifier.entries if e.get("key") == key]
    assert len(entries) == 1 and entries[0]["status"] == "queued"
    # 아침에 실적을 이미 채웠고 Slack 도 살아났다 → 폴백 큐의 queued 항목은 전달하지 않고 취소된다
    later = NOW + timedelta(minutes=6)
    clock.now = later
    resolved = {"as_of": later.isoformat(), "fixed_costs": [], "cards": [{
        "name": "예시카드A", "spend": 600000, "target": 500000, "rate": 0.05, "cap": 30000,
        "cashback_so_far": 12000, "deadline": "2026-12-31"}]}
    _write_cards(tmp_path, resolved)
    web.fail = False
    await app.tick()
    assert _posts_for(web, key) == []
    entry = next(e for e in app.notifier.entries if e.get("key") == key)
    assert entry["status"] == "cancelled" and entry["cancel_reason"] == "condition_resolved"
    assert app.notifier.status()["queued"] == 0


async def test_proactive_fail_closed_when_reevaluation_fails(tmp_path, monkeypatch):
    night = datetime(2026, 12, 28, 23, 30, tzinfo=KST)
    deadline = (night.date() + timedelta(days=1)).isoformat()
    _write_cards(tmp_path, _cards(night, deadline_days=1))
    web = RecordingWeb()
    clock = Clock(night)
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1", QUIET_AUTO="1"), True,
                 calendar_source=Calendar([]), clock=clock)
    await app.tick()
    key = _job_key(f"card:예시카드A:{deadline}:1", night)
    assert app.state["jobs"][key]["deferred"] is True

    def boom(*args, **kwargs):
        raise proactive.ProactiveInputError("evaluate 실패")

    monkeypatch.setattr(proactive, "evaluate", boom)
    clock.now = datetime(2026, 12, 29, 7, 5, tzinfo=KST)
    _write_cards(tmp_path, _cards(clock.now, deadline_days=0))   # 같은 마감일(12/29) 유지
    await app.tick()
    # 재검증에 실패한 틱은 fail-closed: 보내지도, 취소하지도 않고 다음 틱으로 미룬다
    assert _posts_for(web, key) == [] and key in app.state["jobs"] and key not in app.state["done"]
    monkeypatch.undo()
    clock.now = clock.now + timedelta(minutes=5)
    _write_cards(tmp_path, _cards(clock.now, deadline_days=0))
    await app.tick()
    # v22 — 내용이 바뀐 옛 작업은 취소되고 같은 트리거 ID 의 새 회차가 나간다
    new_key = _job_key(f"card:예시카드A:{deadline}:1", clock.now)
    assert key in app.state["done"] and _posts_for(web, key) == []
    assert len(_posts_for(web, new_key)) == 1 and new_key in app.state["done"]


def test_weekly_coverage_future_start_boundary():
    now = SUNDAY_2100
    cards = _cards(now, deadline_days=3)
    rows = [_row("데이", now + timedelta(days=4), 12)]
    weekly = weekly_brief.build_weekly(now, calendar_rows=rows, cards_snapshot=cards,
                                       budget=_budget(day="2026-12-27", tokens=100), usage_rows=[],
                                       coverage=(now + timedelta(days=3), now + timedelta(days=10)))
    text = "\n".join(line for sec in weekly["sections"] for line in sec["lines"])
    assert "일부만 보일 수 있음" in text and "향후 7일 예정된 근무 없음" not in text
    assert "합계 1교대" not in text


async def test_sending_proactive_job_is_not_cancelled_and_off_blocks_fallback_queue(tmp_path):
    web = RecordingWeb()
    app = Daemon(tmp_path, web, Demo(), _env(PROACTIVE="1"), True, calendar_source=Calendar([]), clock=Clock(NOW))
    sending_key = _job_key("card:예시카드A:2026-12-31:3", NOW)
    stale_key = _job_key("card:예시카드B:2026-12-31:3", NOW)
    app.state["jobs"][sending_key] = {"notice": "proactive", "body": "x", "proactive_id": "card:예시카드A:2026-12-31:3",
                                      "sending": True}
    app.state["jobs"][stale_key] = {"notice": "proactive", "body": "y", "proactive_id": "card:예시카드B:2026-12-31:3"}
    app._proactive_valid = set()                       # 지금 유효한 트리거 없음
    app._proactive_shift_checked = True
    app.cancel_invalid_proactive(NOW)
    assert sending_key in app.state["jobs"]            # 게시 중(불명) 작업은 삭제하지 않는다
    assert stale_key not in app.state["jobs"] and stale_key in app.state["done"]
    # PROACTIVE=0 이면 남아 있던 능동 폴백 큐 항목도 내보내지 않는다
    off = Daemon(tmp_path / "off", web, Demo(), _env(), True, calendar_source=Calendar([]), clock=Clock(NOW))
    entry = {"id": "e1", "key": sending_key, "status": "queued", "text": "proactive", "priority": "P1"}
    assert off._proactive_entry_allowed(entry) is False
    assert off._proactive_entry_allowed({"key": "budget:2026-12-28:80", "text": "x"}) is True
    assert app._proactive_entry_allowed(entry) is False          # ON 이라도 재검증 전(hold)이면 차단


# ── CLI ───────────────────────────────────────────────────────────────────────
def test_cli_proactive_and_weekly(tmp_path):
    # --proactive (Mock 커넥터 — 가짜라고 표시)
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--proactive", "--connectors-mock",
                           "--proactive-now", "2026-12-28T07:00:00+09:00"], cwd=tmp_path, capture_output=True,
                          text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "능동 트리거 후보" in proc.stdout and "Mock 커넥터" in proc.stdout and "외부 호출 0회" in proc.stdout
    # 신호 파일 + 커넥터 폴더(신선한 카드)
    conn = tmp_path / "conn"
    conn.mkdir()
    (conn / "cards.json").write_text(json.dumps(_cards(NOW, deadline_days=1), ensure_ascii=False), encoding="utf8")
    sig = tmp_path / "signals.json"
    sig.write_text(json.dumps({"signals": [{"id": "fx", "label": "환율", "value": 1500, "threshold": 1450,
                                            "as_of": NOW.isoformat()}]}, ensure_ascii=False), encoding="utf8")
    p2 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--proactive", "--connectors-dir", str(conn),
                         "--proactive-signals", str(sig), "--proactive-now", NOW.isoformat()],
                        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert p2.returncode == 0, p2.stderr[-500:]
    assert "예시카드A 실적 마감 D-1" in p2.stdout and "환율 1500" in p2.stdout and "Mock 커넥터" not in p2.stdout
    # 잘못된 신호 파일 → 종료 코드 2
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"signals": [{"id": "x", "value": "많음", "threshold": 1}]}), encoding="utf8")
    p3 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--proactive", "--proactive-signals", str(bad),
                         "--proactive-now", NOW.isoformat()], cwd=tmp_path, capture_output=True, text=True,
                        encoding="utf8", timeout=120)
    assert p3.returncode == 2 and "신호 오류" in p3.stderr
    # --weekly 샘플 dry-run
    w = subprocess.run([sys.executable, "-m", "debate.jarvis", "--weekly", "--dry-run", "--weekly-now",
                        "2026-12-27T21:00:00+09:00"], cwd=tmp_path, capture_output=True, text=True,
                       encoding="utf8", timeout=120)
    assert w.returncode == 0, w.stderr[-500:]
    assert "# 주간 브리핑 · 12/27 21:00 KST" in w.stdout and "샘플 데이터 사용" in w.stdout
    assert "일요일 21:00 창 맞음 → weekly:2026-12-27" in w.stdout and "외부 호출 0회" in w.stdout
    assert "지난주 카드" not in w.stdout and "현재 스냅샷 기준" in w.stdout
    # --weekly 파일 입력(실데이터 형식)
    cal = tmp_path / "calendar.json"
    cal.write_text(json.dumps([{"summary": "데이", "start": {"dateTime": "2026-12-29T08:00:00+09:00"},
                                "end": {"dateTime": "2026-12-29T20:00:00+09:00"}}], ensure_ascii=False),
                   encoding="utf8")
    (tmp_path / "budget.json").write_text(json.dumps(_budget(day="2026-12-27", tokens=100), ensure_ascii=False),
                                          encoding="utf8")
    w2 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--weekly", "--dry-run", "--weekly-now",
                         "2026-12-27T21:00:00+09:00", "--weekly-calendar", str(cal),
                         "--weekly-cards", str(conn / "cards.json"), "--weekly-budget", str(tmp_path / "budget.json")],
                        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert w2.returncode == 0, w2.stderr[-500:]
    assert "샘플 데이터 사용" not in w2.stdout and "데이 12/29 08:00~12/29 20:00 KST" in w2.stdout
    # 파일 없음 → 종료 코드 2
    w3 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--weekly", "--dry-run",
                         "--weekly-calendar", str(tmp_path / "nope.json")], cwd=tmp_path, capture_output=True,
                        text=True, encoding="utf8", timeout=120)
    assert w3.returncode == 2 and "캘린더 파일이 없습니다" in w3.stderr
