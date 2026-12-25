import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from debate import doctor
from debate.budget import Budget, atomic, load_json
from debate.breaker import Breaker, BreakerGuard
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


async def test_cloud_falls_back_when_provider_breaker_opens(tmp_path):
    web = Web()
    env = {
        "WATCH_SLACK": "0", "WATCH_CALENDAR": "0", "WATCH_GMAIL": "0", "EXECUTION_MODE": "cloud",
        "GROQ_API_KEY": "k1", "GEMINI_API_KEY": "k2", "MODELS": "groq-free/openai/gpt-oss-120b",
        "DAILY_TOKENS": "500000",
    }
    app = Daemon(tmp_path, web, None, env, True)
    await app.tick(NOW)
    # 설정한 groq 이 먼저, 키가 있는 다른 무료 프리셋(gemini)이 폴백 후보
    assert [s.provider for s in app.specs] == ["groq-free", "gemini-free"] and app.fallback == "없음"

    for _ in range(3):
        app.breaker.record_failure("groq-free", NOW, "RateLimitError")
    await app.tick(NOW + timedelta(minutes=5))
    assert [s.provider for s in app.specs] == ["gemini-free", "gemini-free"]
    assert "groq-free 회로 열림" in app.fallback and "gemini-free" in app.fallback

    app.breaker.record_failure("gemini-free", NOW, "FatalError: 401", fatal=True)
    await app.tick(NOW + timedelta(minutes=9))            # groq cooldown(10분) 안 · gemini fatal(1시간) 안
    assert app.specs == [] and "전 제공자 회로 열림" in app.fallback

    # cooldown 이 지나면 groq-free 반열림 시험 허용 → 다시 후보에 든다(gemini 는 아직 차단)
    later = NOW + timedelta(minutes=11)
    await app.tick(later)
    assert [s.provider for s in app.specs] == ["groq-free", "groq-free"]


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


def test_budget_state_recovers_from_bak(tmp_path):
    for d in ("state", "logs"):
        (tmp_path / d).mkdir()
    b = Budget(tmp_path, 100000, "1", {"x": [1, 2]})
    b.data["tokens"] = 500
    atomic(b.state, b.data)                    # 1차: 원본만
    b.data["tokens"] = 900
    atomic(b.state, b.data)                    # 2차: .bak = 500
    b.state.write_text("{broken", encoding="utf8")
    b2 = Budget(tmp_path, 100000, "1", {"x": [1, 2]})
    assert b2.recovered is True and b2.data["tokens"] == 500


async def test_daemon_recovers_processed_json_from_bak(tmp_path):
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
    assert "recovery:boot" in app2.state["jobs"]
    await app2.tick(NOW)
    assert any("상태 복구" in text for text, _ in web.posts)
    assert "recovery:boot" in app2.state["done"]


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
    await app.tick(NOW)
    hist = [p for m, p in web.calls if m == "conversations.history"]
    cutoff = f"{(NOW - timedelta(days=90)).timestamp():.6f}"
    assert hist[0]["oldest"] == cutoff
    assert app.state["clamped_ranges"][-1]["reason"] == "free_plan_90d_limit"
    assert float(app.state["cursors"]["slack"]) >= float(cutoff)

    web2 = Web()
    (tmp_path / "off").mkdir()
    app2 = Daemon(tmp_path / "off", web2, None, {"OLDEST": "0", "WATCH_SLACK": "1"}, True)
    await app2.tick(NOW)
    hist2 = [p for m, p in web2.calls if m == "conversations.history"]
    assert hist2[0]["oldest"] == "0" and "clamped_ranges" not in app2.state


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


def test_doctor_cli_runs_without_env(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--doctor"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 1
    assert "[✗]" in proc.stdout and "유료 모델 호출 0회" in proc.stdout
    assert "Traceback" not in proc.stdout + proc.stderr
    assert os.path.isdir(tmp_path / "state")
