import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from debate import doctor, monitor
from debate.budget import Budget, Guard, atomic, load_json
from debate.breaker import Breaker, BreakerGate, BreakerGuard, CircuitOpenError
from debate.jarvis import Daemon
from debate.models import ChatRequest
from debate.provider import FatalError, RateLimitError

KST = doctor.notify.KST
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=KST)


class Web:
    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self.posts: list[tuple[str, dict]] = []
        self.calls: list[tuple[str, dict]] = []

    async def _call(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "conversations.history":
            msgs = self.messages
            self.messages = []
            return {"messages": msgs}
        raise AssertionError(method)

    async def post(self, channel, text, **kwargs):
        self.posts.append((text, kwargs))
        return {"ts": str(1000 + len(self.posts))}


# ── 회로 차단기 ──────────────────────────────────────────────────────────────


def test_breaker_trip_cooldown_half_open_and_recovery(tmp_path):
    b = Breaker(tmp_path / "breaker.json", threshold=3, cooldown_s=600, max_cooldown_s=3600)
    for i in range(2):
        assert b.record_failure("groq-free", NOW + timedelta(seconds=i), "RateLimitError") is False
    assert not b.is_open("groq-free", NOW)
    # 3번째 실패 → 회로가 새로 열림(tripped=True)
    assert b.record_failure("groq-free", NOW + timedelta(seconds=3), "RateLimitError") is True
    assert b.is_open("groq-free", NOW + timedelta(seconds=10))
    assert b.open_providers(NOW + timedelta(seconds=10)) == {"groq-free"}
    assert not b.is_open("groq-free", NOW + timedelta(seconds=604))      # 10분 뒤 반열림 시험 허용

    # 반열림 시험 실패 → cooldown 두 배(1200초)로 다시 열림, 새 알림은 아님(tripped=False)
    assert b.record_failure("groq-free", NOW + timedelta(seconds=604), "RateLimitError") is False
    assert b.is_open("groq-free", NOW + timedelta(seconds=700))
    assert not b.is_open("groq-free", NOW + timedelta(seconds=604 + 1201))

    # 성공하면 기록 삭제 → 닫힘
    assert b.record_success("groq-free") is True
    assert "groq-free" not in b.data["providers"]
    assert b.record_success("groq-free") is False

    # 401/403 같은 FatalError → 즉시 열림, 최소 1시간
    assert b.record_failure("gemini-free", NOW, "FatalError: 401", fatal=True) is True
    assert b.is_open("gemini-free", NOW + timedelta(seconds=3500))
    assert not b.is_open("gemini-free", NOW + timedelta(hours=1, seconds=1))


def test_breaker_persists_and_recovers_from_bak(tmp_path):
    path = tmp_path / "breaker.json"
    b = Breaker(path, threshold=3, cooldown_s=600)
    b.record_failure("groq-free", NOW, "FatalError: 401", fatal=True)     # 첫 저장
    b.record_failure("groq-free", NOW + timedelta(seconds=1), "late")     # .bak 에 열린 상태가 남는다
    b2 = Breaker(path)
    assert b2.recovered is False and b2.is_open("groq-free", NOW + timedelta(minutes=5))
    path.write_text("{broken", encoding="utf8")
    b3 = Breaker(path)
    assert b3.recovered is True and b3.is_open("groq-free", NOW + timedelta(minutes=5))


async def test_breaker_guard_records_failures_and_trips_once(tmp_path):
    class Boom:
        name = "groq-free"

        async def chat(self, req):
            raise RateLimitError("429 rate limited", retry_after_s=1)

        async def aclose(self):
            pass

    b = Breaker(tmp_path / "b.json", threshold=3, cooldown_s=600)
    trips = []
    guard = BreakerGuard(Boom(), b, "groq-free", lambda: NOW, on_trip=lambda *a: trips.append(a))
    req = ChatRequest("m", ())
    for _ in range(3):
        with pytest.raises(RateLimitError):
            await guard.chat(req)
    assert len(trips) == 1 and trips[0][0] == "groq-free" and trips[0][3] is False
    assert b.is_open("groq-free", NOW)

    class Bad:
        name = "groq-free"

        async def chat(self, req):
            raise FatalError("401 invalid api key")

        async def aclose(self):
            pass

    b2 = Breaker(tmp_path / "b2.json", threshold=3, cooldown_s=600)
    g2 = BreakerGuard(Bad(), b2, "groq-free", lambda: NOW, on_trip=lambda *a: trips.append(a))
    with pytest.raises(FatalError):
        await g2.chat(req)                     # 한 번의 401 로 바로 열린다
    assert b2.is_open("groq-free", NOW + timedelta(minutes=30))
    assert len(trips) == 2 and trips[1][3] is True
    # 오류 메시지에 섞인 키 모양 문자열은 지운다
    b2.record_failure("groq-free", NOW, "401 key sk-proj-ABCDEF123456789 xoxb-1234567890-abcdef", fatal=True)
    assert "sk-proj" not in b2.data["providers"]["groq-free"]["last_error"]
    assert "xoxb-" not in b2.data["providers"]["groq-free"]["last_error"]


async def test_breaker_gate_rejects_before_budget_and_does_not_count_failure(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    clock = {"now": NOW}
    b = Breaker(tmp_path / "b.json", threshold=3, cooldown_s=600)
    b.record_failure("x", NOW, "FatalError", fatal=True)
    budget = Budget(tmp_path, 100000, "1", {"x/m": [0, 0]}, clock=lambda: clock["now"])
    calls = {"n": 0}

    class Inner:
        name = "x"

        async def chat(self, req):
            calls["n"] += 1
            raise RateLimitError("429")

        async def aclose(self):
            pass

    rows: list = []
    guard = Guard("x", Inner(), budget, "1", rows)
    gate = BreakerGate(guard, b, "x", lambda: clock["now"])
    req = ChatRequest("m", (), max_tokens=10)
    with pytest.raises(CircuitOpenError):
        await gate.chat(req)
    # 회로가 거부한 호출은 실행도, 예산 예약·차감도, 실패 횟수 증가도 없다
    assert calls["n"] == 0
    assert budget.data["tokens"] == 0 and "pending" not in budget.data
    assert b.data["providers"]["x"]["failures"] == 1


async def test_half_open_allows_one_trial_then_reopens(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    clock = {"now": NOW}
    b = Breaker(tmp_path / "b.json", threshold=1, cooldown_s=600, max_cooldown_s=3600)
    budget = Budget(tmp_path, 100000, "1", {"x/m": [0, 0]}, clock=lambda: clock["now"])
    calls = {"n": 0}
    trips = []

    class Inner:
        name = "x"

        async def chat(self, req):
            calls["n"] += 1
            raise RateLimitError("429")

        async def aclose(self):
            pass

    now_fn = lambda: clock["now"]  # noqa: E731
    rows: list = []
    inner = BreakerGuard(Inner(), b, "x", now_fn=now_fn, on_trip=lambda *a: trips.append(a))
    gate = BreakerGate(Guard("x", inner, budget, "1", rows), b, "x", now_fn)
    req = ChatRequest("m", (), max_tokens=10)
    with pytest.raises(RateLimitError):
        await gate.chat(req)                     # 1번째 실패 → threshold 1 → 열림
    assert b.is_open("x", clock["now"]) and len(trips) == 1
    with pytest.raises(CircuitOpenError):
        await gate.chat(req)                     # 같은 시각: 거부, 호출 없음
    assert calls["n"] == 1
    tokens_after_first = budget.data["tokens"]

    clock["now"] = NOW + timedelta(seconds=601)  # cooldown 경과 → 반열림 시험 1회
    with pytest.raises(RateLimitError):
        await gate.chat(req)
    assert calls["n"] == 2
    assert b.is_open("x", clock["now"])         # 실패 → cooldown 2배(1200초)로 재개방
    assert b.data["providers"]["x"]["cooldown_s"] == 1200
    assert len(trips) == 1                       # 재개방은 새 알림 아님
    tokens_before_reject = budget.data["tokens"]
    with pytest.raises(CircuitOpenError):
        await gate.chat(req)
    assert calls["n"] == 2 and budget.data["tokens"] == tokens_before_reject
    assert tokens_before_reject >= tokens_after_first


async def test_cloud_falls_back_when_provider_breaker_opens(tmp_path):
    web = Web()
    env = {
        "WATCH_SLACK": "0", "WATCH_CALENDAR": "0", "WATCH_GMAIL": "0", "EXECUTION_MODE": "cloud",
        "GROQ_API_KEY": "k1", "GEMINI_API_KEY": "k2", "MODELS": "groq-free/openai/gpt-oss-120b",
        "DAILY_TOKENS": "500000",
    }
    app = Daemon(tmp_path, web, None, env, True)
    await app.tick(NOW)
    # 정상일 때는 primary 팀만 — 설정한 groq 하나로 두 역할.
    assert [s.provider for s in app.specs] == ["groq-free", "groq-free"] and app.fallback == "없음"

    for _ in range(3):
        app.breaker.record_failure("groq-free", NOW, "RateLimitError")
    await app.tick(NOW + timedelta(minutes=5))
    # groq 이 열리면 예비 후보(gemini)로 폴백
    assert [s.provider for s in app.specs] == ["gemini-free", "gemini-free"]
    assert "groq-free 회로 열림" in app.fallback and "gemini-free" in app.fallback

    app.breaker.record_failure("gemini-free", NOW, "FatalError: 401", fatal=True)
    await app.tick(NOW + timedelta(minutes=9))            # groq cooldown(10분) 안 · gemini fatal(1시간) 안
    assert app.specs == [] and "전 제공자 회로 열림" in app.fallback

    # cooldown 이 지나면 groq-free 반열림 시험 허용 → 다시 primary 팀으로 돌아온다(gemini 는 아직 차단)
    later = NOW + timedelta(minutes=11)
    await app.tick(later)
    assert [s.provider for s in app.specs] == ["groq-free", "groq-free"]
    assert app.fallback == "없음"


async def test_local_specs_restored_after_breaker_closes(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    await app.tick(NOW)
    assert app.specs is app.local_team and app.fallback == "없음"
    for _ in range(3):
        app.breaker.record_failure("ollama", NOW, "TimeoutError")
    await app.tick(NOW + timedelta(minutes=1))
    assert app.specs == [] and "Ollama 회로 열림" in app.fallback
    await app.tick(NOW + timedelta(minutes=11))            # cooldown(10분) 지남 → 자동 복귀
    assert app.specs is app.local_team and app.fallback == "없음"


async def test_provider_failed_queues_one_breaker_notice(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    app.provider_failed("groq-free", NOW, RateLimitError("429"), False)
    app.provider_failed("groq-free", NOW, RateLimitError("429"), False)   # 같은 시간 구간 → 한 번만
    assert [k for k in app.state["jobs"] if k.startswith("breaker:")] == ["breaker:groq-free:2026-01-10T12"]
    await app.tick(NOW)
    assert any("회로 차단" in text and "groq-free" in text for text, _ in web.posts)
    assert "breaker:groq-free:2026-01-10T12" in app.state["done"]


# ── 원자적 저장·복구 ─────────────────────────────────────────────────────────


def test_atomic_keeps_bak_and_load_json_recovers(tmp_path):
    path = tmp_path / "data.json"
    atomic(path, {"v": 1})
    assert not (tmp_path / "data.json.bak").exists()
    atomic(path, {"v": 2})
    assert json.loads((tmp_path / "data.json.bak").read_text(encoding="utf8")) == {"v": 1}
    assert json.loads(path.read_text(encoding="utf8")) == {"v": 2}

    path.write_text("{oops", encoding="utf8")
    data, recovered = load_json(path, None)
    assert recovered is True and data == {"v": 1}
    # 손상된 원본으로 저장해도 .bak 은 덮어쓰지 않는다
    atomic(path, {"v": 3})
    assert json.loads((tmp_path / "data.json.bak").read_text(encoding="utf8")) == {"v": 1}
    assert json.loads(path.read_text(encoding="utf8")) == {"v": 3}

    path.write_text("oops", encoding="utf8")
    (tmp_path / "data.json.bak").write_text("oops", encoding="utf8")
    assert load_json(path, {"d": 1}) == ({"d": 1}, False)
    assert load_json(tmp_path / "missing.json", {"d": 2}) == ({"d": 2}, False)


def test_budget_recovery_does_not_double_charge_when_log_row_exists(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    (tmp_path / "logs/token_usage.jsonl").write_text("", encoding="utf8")
    b = Budget(tmp_path, 100000, "1", {"x": [1, 2]})
    req = ChatRequest("x", (), max_tokens=10)
    b.reserve("x", "1", req)
    pending = dict(b.data["pending"])
    assert pending["call_id"]
    # 로그에는 행이 써졌는데 상태 반영 전에 죽었다고 가정
    row = dict(pending, input=120, output=10, usd=str(b.charge("x", 120, 10)), estimated=False)
    with (tmp_path / "logs/token_usage.jsonl").open("a", encoding="utf8") as f:
        f.write(json.dumps(row) + "\n")
    b2 = Budget(tmp_path, 100000, "1", {"x": [1, 2]})
    assert "pending" not in b2.data
    assert b2.data["tokens"] == 130
    lines = (tmp_path / "logs/token_usage.jsonl").read_text(encoding="utf8").splitlines()
    assert len(lines) == 1                                     # 다시 쓰지 않는다

    # 로그에도 없으면 예약량 전액을 추정치로 청구한다
    b2.reserve("x", "2", req)
    b3 = Budget(tmp_path, 100000, "1", {"x": [1, 2]})
    lines = (tmp_path / "logs/token_usage.jsonl").read_text(encoding="utf8").splitlines()
    assert len(lines) == 2 and json.loads(lines[-1])["estimated"] is True
    assert b3.data["tokens"] == 130 + 138


def test_budget_state_recovers_from_bak_and_reconciles_usage_log(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    today = monitor.today_kst()
    rows = [
        {"at": datetime.now(monitor.KST).astimezone(monitor.KST).isoformat(), "day": today,
         "ts": "x", "model": "x", "input": 800, "output": 100, "usd": "0", "estimated": False}
    ]
    (tmp_path / "logs/token_usage.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf8"
    )
    state = tmp_path / "state/budget.json"
    atomic(state, {"day": today, "tokens": 400, "usd": "0", "paused": False, "warned": False})
    atomic(state, {"day": today, "tokens": 500, "usd": "0", "paused": False, "warned": False})  # .bak = 400
    state.write_text("{broken", encoding="utf8")
    b = Budget(tmp_path, 100000, "1", {"x": [0, 0]})
    assert b.recovered is True
    assert b.data["tokens"] == 900             # .bak(400)이 아니라 로그 합계(900) 이상을 유지
    assert not b.data["paused"]


def test_budget_both_corrupt_uses_log_or_pauses(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    state = tmp_path / "state/budget.json"
    state.write_text("{broken", encoding="utf8")
    (tmp_path / "state/budget.json.bak").write_text("also broken", encoding="utf8")
    # 로그도 없으면 조용히 0으로 초기화하지 않고 호출 중지
    b = Budget(tmp_path, 100000, "1", {"x": [0, 0]})
    assert b.rebuilt is True and b.data["paused"] is True and b.data.get("corrupt") is True
    req = ChatRequest("x", (), max_tokens=10)
    with pytest.raises(FatalError):
        b.reserve("x", "1", req)

    # 로그가 있으면 사용량은 그 합계로 복구하되, 완전성 확인 전까지 호출 중지(paused)를 유지한다
    today = monitor.today_kst()
    row = {"at": datetime.now(monitor.KST).astimezone(monitor.KST).isoformat(), "day": today,
           "ts": "x", "model": "x", "input": 300, "output": 50, "usd": "0", "estimated": False}
    (tmp_path / "logs/token_usage.jsonl").write_text(json.dumps(row) + "\n", encoding="utf8")
    b2 = Budget(tmp_path, 100000, "1", {"x": [0, 0]})
    state = json.loads((tmp_path / "state/budget.json").read_text(encoding="utf8"))
    # 앞서 저장된 corrupt 상태에 로그 350 을 더하지 않고: 손상 저장본으로 로드되면 로그로 올라간다
    assert b2.data["tokens"] >= 350
    assert b2.data["paused"] is True and state.get("corrupt") is True


def test_budget_state_missing_field_is_treated_as_corrupt(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    state = tmp_path / "state/budget.json"
    state.write_text(json.dumps({"day": "x", "tokens": 10}), encoding="utf8")   # usd·paused 없음
    b = Budget(tmp_path, 100000, "1", {"x": [0, 0]})
    assert b.rebuilt is True and b.data["paused"] is True and b.data.get("corrupt") is True


def test_budget_first_run_creates_empty_log_but_lost_log_is_not_recreated(tmp_path):
    Budget(tmp_path, 100000, "1", {"x": [0, 0]})
    log = tmp_path / "logs/token_usage.jsonl"
    assert log.exists() and log.read_text(encoding="utf8") == ""
    # 상태는 있는데 로그만 사라진 경우: 빈 로그를 만들지 않는다
    (tmp_path / "run2").mkdir()
    for d in ("state", "logs"):
        (tmp_path / "run2" / d).mkdir()
    st = tmp_path / "run2/state/budget.json"
    st.write_text(json.dumps({"day": monitor.today_kst(), "tokens": 500, "usd": "0", "paused": False,
                              "warned": False}), encoding="utf8")
    b2 = Budget(tmp_path / "run2", 100000, "1", {"x": [0, 0]})
    assert not (tmp_path / "run2/logs/token_usage.jsonl").exists()
    assert b2.data["tokens"] == 500


async def test_daemon_recovers_processed_json_from_bak_with_hold(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    app.state["done"] = ["x:1"]
    app.save()
    app.state["done"] = ["x:1", "x:2"]
    app.save()
    (tmp_path / "state/processed.json").write_text("{broken", encoding="utf8")

    app2 = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    assert app2.recovered is True
    assert app2.state["done"] == ["x:1"]                 # .bak 으로 복구
    assert app2.state["hold"] == "recovered_from_bak"    # 대조 전까지 외부 게시·원장 쓰기 보류
    with pytest.raises(RuntimeError, match="hold"):
        await app2.tick(NOW)
    assert not web.posts
    # Slack을 대조한 뒤 hold 를 지우면 이어서 동작한다
    del app2.state["hold"]
    app2.save()
    await app2.tick(NOW)
    assert not web.posts
    assert "x:1" in app2.state["done"]


async def test_daemon_recovers_processed_from_bak_when_primary_missing(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    app.state["done"] = ["y:1"]
    app.save()
    app.state["done"] = ["y:1", "y:2"]
    app.save()                      # .bak = [y:1]
    (tmp_path / "state/processed.json").unlink()          # 원본만 사라짐
    app2 = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    assert app2.recovered is True
    assert app2.state["done"] == ["y:1"]
    assert app2.state["hold"] == "recovered_from_bak"


async def test_call_now_uses_clock_not_tick_start(tmp_path):
    virtual = {"now": NOW}
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True,
                 clock=lambda: virtual["now"])
    await app.tick()
    assert app._now is None
    virtual["now"] = NOW + timedelta(minutes=30)
    assert app.call_now() == NOW + timedelta(minutes=30)   # 회로 기준 시각은 호출 순간
    # 시각을 지정한 테스트는 그 시각을 그대로 쓴다
    (tmp_path / "b").mkdir()
    app2 = Daemon(tmp_path / "b", web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    await app2.tick(NOW + timedelta(minutes=5))
    assert app2.call_now() == NOW + timedelta(minutes=5)


async def test_daemon_rejects_double_corrupted_state(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "state/processed.json").write_text("{broken", encoding="utf8")
    with pytest.raises(ValueError, match="corrupted"):
        Daemon(tmp_path, Web(), None, {"WATCH_SLACK": "0"}, True)


# ── 무료 플랜 가드 ───────────────────────────────────────────────────────────


async def test_free_plan_clamps_old_slack_cursor(tmp_path):
    web = Web()
    env = {"OLDEST": "0", "WATCH_SLACK": "1", "SLACK_FREE_PLAN": "1", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, None, env, True)
    cutoff = f"{(NOW - timedelta(days=90)).timestamp():.6f}"
    web.messages = [dict(ts=cutoff, text="[상태]", user="U1")]     # 90일 경계에 정확히 걸친 메시지
    await app.tick(NOW)
    hist = [p for m, p in web.calls if m == "conversations.history"]
    assert hist[0]["oldest"] == cutoff and hist[0].get("inclusive") is True
    assert app.state["clamped_ranges"][-1]["reason"] == "free_plan_90d_limit"
    assert float(app.state["cursors"]["slack"]) >= float(cutoff)
    # 경계에 정확히 걸친 메시지도 받았다
    assert f"status:{cutoff}" in app.state["done"]
    assert any("*Jarvis 상태*" in text for text, _ in web.posts)

    web2 = Web()
    (tmp_path / "off").mkdir()
    app2 = Daemon(tmp_path / "off", web2, None, {"OLDEST": "0", "WATCH_SLACK": "1"}, True)
    await app2.tick(NOW)
    hist2 = [p for m, p in web2.calls if m == "conversations.history"]
    assert hist2[0]["oldest"] == "0" and "inclusive" not in hist2[0]
    assert "clamped_ranges" not in app2.state


# ── jarvis doctor ────────────────────────────────────────────────────────────


async def test_doctor_reports_korean_checklist_for_empty_dir(tmp_path):
    checks = await doctor.diagnose(tmp_path, {}, online=False)
    by = {c["name"]: c for c in checks}
    assert by[".env"]["status"] == "warn"
    assert by["SLACK_BOT_TOKEN"]["status"] == "fail"
    assert by["Slack 연결"]["status"] == "warn"
    text = doctor.render(checks)
    assert "[✗] SLACK_BOT_TOKEN" in text and "유료 모델 호출 0회" in text
    assert doctor.main_checks_summary(checks) is False


async def test_doctor_passes_for_ready_environment_without_leaking_token(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_node_version", lambda: ("/usr/bin/node", "v22.1.0"))
    (tmp_path / ".env").write_text("SLACK_BOT_TOKEN=xoxb-test\n", encoding="utf8")
    (tmp_path / "dobby").mkdir()
    for n in ("runner.cjs", "dopi-bridge.cjs", "ledger.gs"):
        (tmp_path / "dobby" / n).write_text("x", encoding="utf8")
    env = {
        "SLACK_BOT_TOKEN": "xoxb-1234567890abcdef", "SLACK_CHANNEL": "C0CPX0X7BAL", "SHEET_ID": "S1",
        "EXECUTION_MODE": "local", "INTERVAL": "300", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
        "QUIET_START": "23:00", "QUIET_END": "07:00", "ARCHIVE_DIR": "archive/slack",
    }
    checks = await doctor.diagnose(tmp_path, env, online=False)
    by = {c["name"]: c for c in checks}
    assert by["EXECUTION_MODE"]["status"] == "ok"
    assert by["SLACK_BOT_TOKEN"]["status"] == "ok"
    assert by["무료 API 키"]["status"] == "ok"
    assert by["dobby 스크립트"]["status"] == "ok"
    assert by["state/ 쓰기"]["status"] == "ok" and by["logs/ 쓰기"]["status"] == "ok"
    assert doctor.main_checks_summary(checks) is True
    text = doctor.render(checks)
    assert "xoxb-1234567890abcdef" not in text        # 비밀값은 찍지 않는다

    class FakeWeb:
        async def _call(self, method, payload):
            assert method == "auth.test"
            return {"ok": True, "team_id": "T1", "user_id": "U1"}

        async def aclose(self):
            pass

    checks2 = await doctor.diagnose(
        tmp_path, env, online=True, web=FakeWeb(), ollama_check=AsyncMock(return_value="정상 (2개 모델)")
    )
    by2 = {c["name"]: c for c in checks2}
    assert by2["Slack 연결"]["status"] == "ok" and "T1" in by2["Slack 연결"]["detail"]
    assert by2["Ollama"]["status"] == "ok"


async def test_doctor_detects_corrupt_state_with_bak_and_paused_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_node_version", lambda: ("/usr/bin/node", "v22.1.0"))
    (tmp_path / "state").mkdir()
    (tmp_path / "state/processed.json").write_text("{bad", encoding="utf8")
    (tmp_path / "state/processed.json.bak").write_text(
        json.dumps({"channel": "C", "done": [], "jobs": {}}), encoding="utf8"
    )
    (tmp_path / "state/budget.json").write_text(
        json.dumps({"day": "2026-01-10", "tokens": 99999, "usd": "0.5", "paused": True, "warned": True}),
        encoding="utf8",
    )
    env = {"SLACK_BOT_TOKEN": "xoxb-1234567890", "SLACK_CHANNEL": "C1", "EXECUTION_MODE": "local"}
    checks = await doctor.diagnose(tmp_path, env, online=False)
    by = {c["name"]: c for c in checks}
    assert by["state/processed.json"]["status"] == "warn" and "복구" in by["state/processed.json"]["detail"]
    assert by["오늘 예산"]["status"] == "warn" and "호출 중지" in by["오늘 예산"]["detail"]


async def test_doctor_checks_state_fields_hold_breaker_config_and_redacts(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_node_version", lambda: ("/usr/bin/node", "v22.1.0"))
    (tmp_path / "state").mkdir()
    (tmp_path / "state/processed.json").write_text(json.dumps({"channel": "C", "jobs": {}}), encoding="utf8")
    (tmp_path / "state/breaker.json").write_text(json.dumps({"schema": 1}), encoding="utf8")
    env = {"SLACK_BOT_TOKEN": "xoxb-1234567890", "SLACK_CHANNEL": "C1", "EXECUTION_MODE": "local",
           "BREAKER_THRESHOLD": "3", "BREAKER_COOLDOWN_S": "600"}
    checks = await doctor.diagnose(tmp_path, env, online=False)
    by = {c["name"]: c for c in checks}
    assert by["state/processed.json"]["status"] == "fail" and "필수 필드" in by["state/processed.json"]["detail"]
    assert by["state/breaker.json"]["status"] == "fail"
    assert by["회로 차단기 설정"]["status"] == "ok"

    # hold 가 있으면 경고
    (tmp_path / "state/processed.json").write_text(
        json.dumps({"channel": "C", "done": [], "jobs": {}, "hold": "recovered_from_bak"}), encoding="utf8"
    )
    checks2 = await doctor.diagnose(tmp_path, env, online=False)
    assert any(c["name"] == "상태 복구 보류(hold)" and c["status"] == "warn" for c in checks2)

    # 잘못된 breaker 설정은 실패
    bad = dict(env, BREAKER_COOLDOWN_S="5000", BREAKER_MAX_COOLDOWN_S="3600")
    checks3 = await doctor.diagnose(tmp_path, bad, online=False)
    assert any(c["name"] == "회로 차단기 설정" and c["status"] == "fail" for c in checks3)

    # 온라인 오류 메시지에 섞인 비밀값은 지운다
    class LeakyWeb:
        async def _call(self, method, payload):
            raise RuntimeError("auth failed with token xoxb-SECRETSECRET123 and sk-proj-LEAKLEAK123456")

        async def aclose(self):
            pass

    checks4 = await doctor.diagnose(tmp_path, env, online=True, web=LeakyWeb())
    text4 = doctor.render(checks4)
    assert "xoxb-SECRETSECRET123" not in text4 and "sk-proj-LEAKLEAK123456" not in text4
    assert "***" in text4


def test_doctor_cli_runs_without_env(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--doctor"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 1
    assert "[✗]" in proc.stdout and "유료 모델 호출 0회" in proc.stdout
    assert "Traceback" not in proc.stdout + proc.stderr
    assert os.path.isdir(tmp_path / "state")
