"""v9 — Slack 장애 폴백 알림(fallback_notifier), 배포 전 점검(preflight), 실행 임대(lease)."""

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from debate import fallback, lease, preflight
from debate.fallback import FallbackNotifier
from debate.jarvis import Daemon, Demo

KST = fallback.KST
NOW = datetime(2026, 12, 26, 3, 30, tzinfo=KST)


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now = self.now + timedelta(**kwargs)
        return self.now


class FlakyWeb:
    """fail=True 인 동안 post 가 예외를 낸다. slack_calls 로 실제 호출 횟수를 센다."""

    def __init__(self):
        self.fail = True
        self.posts: list[dict] = []
        self.attempts = 0

    async def post(self, channel, text, *, thread_ts=None):
        self.attempts += 1
        if self.fail:
            raise RuntimeError("slack is down: 503")
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ok": True, "ts": f"{2000 + len(self.posts)}.0001"}


def _env(**extra):
    env = {"SLACK_CHANNEL": "C0CPX0X7BAL", "FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}
    env.update(extra)
    return env


async def test_first_failure_queues_local_summary_and_email_draft_without_sending(tmp_path):
    web = FlakyWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(), clock=clock)

    reply = await notifier.post("C0CPX0X7BAL", "⚠ 예산 알림 80%\n• 사용 800/1000")
    assert reply["ts"] is None and reply["fallback"] is True
    # Slack 에서는 실패했지만 로컬에 보관됐다 — 예외를 던지지 않는다
    assert web.attempts == 1 and not web.posts
    st = notifier.status()
    assert st["consecutive_failures"] == 1 and st["fallback_active"] is False and st["queued"] == 1

    entry = notifier.entries[0]
    eml = tmp_path / entry["email_file"]
    payload = tmp_path / entry["payload_file"]
    assert eml.is_file() and payload.is_file()
    eml_text = eml.read_text(encoding="utf8")
    assert "To: owner@example.invalid" in eml_text
    assert "X-Jarvis-Fallback: draft-not-sent" in eml_text
    assert "예산 알림 80%" in eml_text and "실제로 발송되지 않았습니다" in eml_text
    data = json.loads(payload.read_text(encoding="utf8"))
    assert data["status"] == "queued" and "slack is down" in (entry["last_error"] or "")
    assert data["note"].startswith("draft only")

    summary = tmp_path / "logs/fallback/fallback-2026-12-26.md"
    assert summary.is_file()
    text = summary.read_text(encoding="utf8")
    assert "# Slack 폴백 요약 — 2026-12-26 (KST)" in text
    assert "게시 연속 실패 1회" in text and "대기 중인 알림 (1건)" in text
    assert "예산 알림 80%" in text
    if sys.platform != "win32":
        assert (eml.stat().st_mode & 0o777) == 0o600

    # 같은 알림이 또 실패해도 큐에 중복으로 쌓지 않는다
    await notifier.post("C0CPX0X7BAL", "⚠ 예산 알림 80%\n• 사용 800/1000")
    assert len(notifier.entries) == 1
    assert notifier.status()["consecutive_failures"] == 2


async def test_threshold_enters_fallback_mode_and_stops_calling_slack(tmp_path):
    web = FlakyWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(), clock=clock)

    await notifier.post("C1", "첫 번째 알림")
    assert notifier.state["fallback_active"] is False
    await notifier.post("C1", "두 번째 알림")
    assert notifier.state["fallback_active"] is True
    assert web.attempts == 2
    alerts = [a["text"] for a in notifier.state["alert_log"]]
    assert any("Slack 게시 연속 실패 2회" in a and "폴백 모드" in a for a in alerts)
    assert notifier.state["next_probe_at"] == (NOW + timedelta(seconds=300)).isoformat()

    # 폴백 모드에서는 쿨다운 전까지 Slack 을 부르지 않고 로컬에만 쌓는다
    clock.advance(seconds=60)
    reply = await notifier.post("C1", "세 번째 알림")
    assert reply.get("skipped") is True and web.attempts == 2
    assert notifier.status()["queued"] == 3
    # 쿨다운이 지나면 probe 를 한 번 시도하고, 또 실패하면 연속 실패가 이어진다
    clock.advance(seconds=300)
    await notifier.post("C1", "probe-1")
    assert web.attempts == 3 and notifier.status()["consecutive_failures"] == 3
    for i in range(7):
        clock.advance(seconds=301)
        await notifier.post("C1", f"probe-{i + 2}")
    assert web.attempts == 10 and notifier.status()["consecutive_failures"] == 10
    assert sum(1 for a in notifier.state["alert_log"] if "장애 지속" in a["text"]) == 1
    assert notifier.status()["queued"] == 11
    summary = (tmp_path / "logs/fallback/fallback-2026-12-26.md").read_text(encoding="utf8")
    assert "폴백 모드: 켜짐" in summary and "다음 시도" in summary


async def test_probe_success_recovers_and_flushes_queue_in_order(tmp_path):
    web = FlakyWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(), clock=clock)
    await notifier.post("C1", "알림 A")
    await notifier.post("C1", "알림 B")
    await notifier.post("C1", "알림 C", thread_ts="1.0")
    assert notifier.state["fallback_active"] is True and web.attempts == 2

    clock.advance(seconds=301)
    web.fail = False
    reply = await notifier.post("C1", "새 알림 D")
    assert reply["ts"] and reply.get("fallback") is None
    # 순서: 새 글(probe) → 대기 큐 A·B·C → 복구 안내
    texts = [p["text"] for p in web.posts]
    assert texts[0] == "새 알림 D"
    assert texts[1] == "알림 A" and texts[2] == "알림 B"
    # 원래 스레드 답글은 스레드를 유지해 다시 전달된다 (채널로 내려오지 않는다)
    assert texts[3] == "알림 C" and web.posts[3]["thread_ts"] == "1.0"
    assert "Slack 연결 복구" in texts[4] and "3건을 전달했습니다" in texts[4]
    st = notifier.status()
    assert st["fallback_active"] is False and st["consecutive_failures"] == 0
    assert st["queued"] == 0 and st["delivered"] == 3
    assert st["recovered_at"] == clock.now.isoformat()
    assert all(e["status"] == "delivered" for e in notifier.entries)
    assert "폴백 모드: 꺼짐" in (tmp_path / "logs/fallback/fallback-2026-12-26.md").read_text(encoding="utf8")
    # 복구 뒤에는 일반 Slack 게시로 돌아간다
    await notifier.post("C1", "알림 E")
    assert web.posts[-1]["text"] == "알림 E"


async def test_flush_failure_counts_retries_and_dead_letters(tmp_path):
    web = FlakyWeb()
    clock = Clock()

    class ProbeOnce(FlakyWeb):
        """probe 한 번만 성공하고 그 뒤 flush 는 다시 실패하게 만든다."""

        async def post(self, channel, text, *, thread_ts=None):
            self.attempts += 1
            if self.fail or text != "probe":
                raise RuntimeError("still down")
            self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
            return {"ok": True, "ts": "9.9"}

    web = ProbeOnce()
    env = _env(FALLBACK_AFTER="1", FALLBACK_COOLDOWN_S="60", FALLBACK_MAX_RETRIES="1")
    notifier = FallbackNotifier(web, tmp_path, env, clock=clock)
    await notifier.post("C1", "보관될 알림")
    assert notifier.state["fallback_active"] is True

    clock.advance(seconds=61)
    web.fail = False                                  # probe 한 번은 성공, flush 의 나머지는 계속 실패
    reply = await notifier.post("C1", "probe")       # probe 성공 → flush 시도 → 실패
    assert reply["ts"] == "9.9"
    entry = notifier.entries[0]
    assert entry["status"] == "dead" and entry["attempts"] == 1
    st = notifier.status()
    assert st["dead"] == 1 and st["fallback_active"] is True
    assert any("dead 처리" in a["text"] for a in notifier.state["alert_log"])
    summary = (tmp_path / "logs/fallback/fallback-2026-12-26.md").read_text(encoding="utf8")
    assert "실패(dead) 알림 (1건)" in summary


def test_poll_failures_alert_and_reset(tmp_path):
    notifier = FallbackNotifier(FlakyWeb(), tmp_path, _env(), clock=Clock())
    notifier.note_poll_failure("TimeoutError: read timeout")
    assert notifier.status()["poll_consecutive_failures"] == 1
    assert notifier.state["alert_log"] == []
    notifier.note_poll_failure("TimeoutError: read timeout")
    assert notifier.status()["poll_consecutive_failures"] == 2
    assert any("Slack 조회 연속 실패 2회" in a["text"] for a in notifier.state["alert_log"])
    # 조회가 되는 것만으로는 게시 폴백 모드를 풀지 않는다
    assert notifier.state["fallback_active"] is False
    notifier.note_poll_success()
    assert notifier.status()["poll_consecutive_failures"] == 0


class OutageWeb:
    """평소엔 Slack 처럼 동작하다가 fail=True 면 post 가 예외."""

    def __init__(self):
        self.fail = False
        self.posts: list[str] = []
        self.attempts = 0
        self.messages: list[dict] = []

    async def _call(self, method, params):
        if method == "conversations.history":
            msgs, self.messages = self.messages, []
            return {"messages": msgs}
        raise AssertionError(method)

    async def post(self, channel, text, **kwargs):
        self.attempts += 1
        if self.fail:
            raise RuntimeError("slack 503")
        self.posts.append(text)
        return {"ts": str(5000 + len(self.posts))}


async def test_daemon_falls_back_on_slack_outage_then_flushes_on_recovery(tmp_path):
    clock = Clock()
    web = OutageWeb()
    env = {"OLDEST": "0", "DAILY_TOKENS": "500000", "FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}
    app = Daemon(tmp_path, web, Demo(), env, True, clock=clock)

    web.messages = [dict(ts="10.0", text="[안건] 장애 대비 점검", user="U1")]
    web.fail = True
    await app.tick()                                   # 첫 틱: 토론(가상) 뒤 게시 실패 → 폴백 보관
    assert "10.0" in app.state["done"]                 # ambiguous post 로 막히지 않는다
    assert app.state.get("jobs", {}) == {}
    st = app.notifier.status()
    assert st["queued"] >= 1 and st["fallback_active"] is True
    assert (tmp_path / "logs/fallback/fallback-2026-12-26.md").is_file()
    assert web.posts == []
    calls_after_fallback = web.attempts

    # 폴백 모드 중 새 안건 → Slack 을 부르지 않는다
    clock.advance(seconds=60)
    web.messages = [dict(ts="20.0", text="[안건] 두 번째 점검", user="U1")]
    await app.tick()
    assert web.attempts == calls_after_fallback
    assert app.notifier.status()["queued"] >= 3

    # 쿨다운이 지나고 Slack 이 돌아오면 probe 성공 → 큐 전달 + 복구 안내
    clock.advance(seconds=300)
    web.fail = False
    web.messages = [dict(ts="30.0", text="[상태]", user="U1")]
    await app.tick()
    assert app.notifier.status()["fallback_active"] is False
    assert app.notifier.status()["queued"] == 0 and app.notifier.status()["delivered"] >= 3
    assert any("Slack 연결 복구" in p for p in web.posts)
    assert any("[DOPI-DONE]" in p for p in web.posts)
    assert "알림 경로 · 폴백 없음" in max(web.posts, key=len) or any("알림 경로" in p for p in web.posts)


# ── 배포 전 점검(preflight) ─────────────────────────────────────────────────


def _good_env(**extra):
    env = {
        "EXECUTION_MODE": "cloud", "SLACK_BOT_TOKEN": "xoxb-unittest-1234",
        "SLACK_CHANNEL": "C0CPX0X7BAL", "GEMINI_API_KEY": "AIza" + "b" * 35,
        "SHEET_ID": "sheet123", "STATE_PASSWORD": "pw", "GOG_URL": "https://e/x", "GOG_SHA256": "a" * 64,
        "GOG_CONFIG_B64": "e30=", "SLACK_FREE_PLAN_DATE": "2027-01-02",
    }
    env.update(extra)
    return env


def _prep_root(tmp_path):
    for rel in ("Dockerfile", "docker-compose.yml", "deploy/jarvis-cloud.yml", "deploy/check-env.py",
                "deploy/preflight.sh", "deploy/preflight.ps1"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf8")
    (tmp_path / ".gitignore").write_text(".env\nstate/\nlogs/\narchive/\n", encoding="utf8")
    return tmp_path


def test_preflight_passes_with_complete_env(tmp_path):
    root = _prep_root(tmp_path)
    checks = preflight.run_preflight(root, _good_env(), "cloud")
    fails = [c for c in checks if c["status"] == "fail"]
    assert fails == [], fails
    statuses = {c["name"]: c for c in checks}
    assert statuses["하드코딩 시크릿 스캔"]["status"] == "ok"
    assert statuses["EXECUTION_MODE"]["status"] == "ok"
    assert statuses["SLACK_CHANNEL (필수)"]["status"] == "ok"
    assert "배포 전 점검 결과" in preflight.render(checks)


def test_preflight_detects_missing_placeholder_and_bad_values(tmp_path):
    root = _prep_root(tmp_path)
    env = _good_env()
    del env["SLACK_BOT_TOKEN"]
    env["SLACK_CHANNEL"] = "general"
    env["GEMINI_API_KEY"] = "your-gemini-key-here"
    env["INTERVAL"] = "5"
    env["DAILY_USD"] = "-3"
    env["SLACK_FREE_PLAN_DATE"] = "2027/01/02"
    env["FALLBACK_COOLDOWN_S"] = "0"
    fails = {c["name"]: c for c in preflight.run_preflight(root, env, "cloud") if c["status"] == "fail"}
    assert "SLACK_BOT_TOKEN (필수)" in fails
    assert "SLACK_CHANNEL (필수)" in fails
    assert "무료 API 키" in fails and "GEMINI_API_KEY" in fails["무료 API 키"]["detail"]
    assert "INTERVAL" in fails and "DAILY_USD" in fails
    assert "SLACK_FREE_PLAN_DATE" in fails and "FALLBACK_COOLDOWN_S" in fails

    placeholder = _good_env(SLACK_BOT_TOKEN="xoxb-your-token-here")
    assert any(c["status"] == "fail" and "자리표시자" in c["detail"]
               for c in preflight.run_preflight(root, placeholder, "cloud"))
    # cloud 모드인데 무료 키가 하나도 없으면 실패, local 이면 괜찮다
    no_key = _good_env()
    del no_key["GEMINI_API_KEY"]
    assert any(c["name"] == "무료 API 키" and c["status"] == "fail" for c in preflight.run_preflight(root, no_key, "cloud"))
    assert not any(c["name"] == "무료 API 키" and c["status"] == "fail"
                   for c in preflight.run_preflight(root, dict(no_key, EXECUTION_MODE="local"), "local"))


def test_preflight_secret_scan_finds_planted_tokens_without_echoing_values(tmp_path):
    root = _prep_root(tmp_path)
    secret = "xoxb-" + "9" * 28
    (root / "notes.txt").write_text(f"slack token is {secret}\n", encoding="utf8")
    (root / ".env").write_text(f"SLACK_BOT_TOKEN={secret}\n", encoding="utf8")   # .env 는 정상 — 스캔 제외
    (root / "logs").mkdir()
    (root / "logs" / "copy.txt").write_text(secret, encoding="utf8")              # logs/ 도 제외
    scan = preflight.scan_secrets(root)
    assert scan["ok"] is False
    assert scan["findings"] == [{"file": "notes.txt", "line": 1, "kind": "Slack 토큰"}]
    assert secret not in json.dumps(scan, ensure_ascii=False)

    checks = preflight.run_preflight(root, _good_env(), "cloud")
    scan_check = next(c for c in checks if c["name"] == "하드코딩 시크릿 스캔")
    assert scan_check["status"] == "fail" and "notes.txt:1 (Slack 토큰)" in scan_check["detail"]
    assert secret not in preflight.render(checks)


def test_preflight_cli_check_deploy(tmp_path):
    root = _prep_root(tmp_path)
    (root / ".env").write_text(
        "EXECUTION_MODE=cloud\nSLACK_BOT_TOKEN=xoxb-unittest-1234\n"
        "SLACK_CHANNEL=C0CPX0X7BAL\nSHEET_ID=sheet123\nGEMINI_API_KEY=AIza" + "b" * 35
        + "\nSLACK_FREE_PLAN_DATE=2027-01-02\n",
        encoding="utf8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--check-deploy", "--deploy-mode", "cloud"],
        cwd=root, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "배포 전 점검 결과" in proc.stdout and "하드코딩 시크릿 스캔: 파일" in proc.stdout

    (root / "leak.txt").write_text("key: gsk_" + "a" * 40, encoding="utf8")
    bad = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--check-deploy", "--deploy-mode", "cloud"],
        cwd=root, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert bad.returncode == 1 and "leak.txt:1 (Groq 키)" in bad.stdout
    assert "a" * 40 not in bad.stdout


def test_deploy_preflight_wrapper_runs():
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(root / "deploy" / "check-env.py"), "--mode", "local"],
        cwd=root, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert "배포 전 점검 결과" in proc.stdout
    assert proc.returncode in (0, 1)


# ── 실행 임대(lease) ────────────────────────────────────────────────────────


def test_lease_single_writer_renew_expire_release(tmp_path):
    t1 = lease.acquire(tmp_path, "pc:1", 600, now_epoch=1000)
    assert t1
    # 다른 주인은 살아 있는 동안 거부
    assert lease.acquire(tmp_path, "cloud:9", 600, now_epoch=1100) is None
    assert "owner=pc:1" in lease.describe(tmp_path)
    assert lease.renew(tmp_path, "cloud:9", "wrong", 600, now_epoch=1100) is False
    assert lease.renew(tmp_path, "pc:1", t1, 600, now_epoch=1200) is True
    # 같은 owner 이름이라도 다른 실행(token)이 살아 있는 임대를 덮어쓰거나 지울 수 없다
    assert lease.acquire(tmp_path, "pc:1", 600, now_epoch=1200) is None
    assert lease.release(tmp_path, "pc:1", "other-run-token") is False
    assert "owner=pc:1" in lease.describe(tmp_path)
    # heartbeat 가 ttl 을 넘기면 죽은 임대로 보고 넘겨받는다
    t2 = lease.acquire(tmp_path, "cloud:9", 600, now_epoch=1200 + 601)
    assert t2 and t2 != t1
    assert lease.renew(tmp_path, "pc:1", t1, 600, now_epoch=1900) is False   # 밀려난 실행은 갱신 실패
    assert lease.release(tmp_path, "cloud:9", t2) is True
    assert lease.describe(tmp_path) == "임대 없음"
    # 같은 token 으로 다시 acquire 하면 같은 실행으로 보고 갱신을 허용한다
    assert lease.acquire(tmp_path, "pc:1", 600, now_epoch=2000, token="run-A") == "run-A"
    assert lease.acquire(tmp_path, "pc:1", 600, now_epoch=2050, token="run-A") == "run-A"
    assert lease.release(tmp_path, "pc:1", "run-A") is True


def test_owner_mode_requires_explicit_switch_and_running_daemon_blocks_it(tmp_path):
    ok, message = lease.ensure_mode(tmp_path, "pc", now=NOW)
    assert ok and lease.read_mode(tmp_path) == "pc"
    ok, message = lease.ensure_mode(tmp_path, "pc")
    assert ok
    # 반대 주체는 명시적 전환 없이는 거부된다
    ok, message = lease.ensure_mode(tmp_path, "cloud", now=NOW)
    assert ok is False and "pc" in message and "--set-owner-mode cloud" in message

    # 실행 중인 데몬(살아 있는 임대)이 있으면 전환을 거부한다
    import time as _time
    live = lease.acquire(tmp_path, "pc:1", 600, now_epoch=_time.time())
    assert live
    switched, msg = lease.switch_mode(tmp_path, "cloud", now=NOW)
    assert switched is False and "실행 중인 데몬" in msg
    assert lease.read_mode(tmp_path) == "pc"
    assert lease.release(tmp_path, "pc:1", live) is True

    # 데몬을 멈춘 뒤에는 명시적 전환만 가능하다
    switched, msg = lease.switch_mode(tmp_path, "cloud", now=NOW)
    assert switched is True and lease.read_mode(tmp_path) == "cloud"
    ok, message = lease.ensure_mode(tmp_path, "cloud")
    assert ok
    ok, message = lease.ensure_mode(tmp_path, "pc")
    assert ok is False and "--set-owner-mode pc" in message
    with pytest.raises(ValueError):
        lease.set_mode(tmp_path, "vm")


def test_owner_mode_set_cli_refuses_while_lease_alive(tmp_path):
    import time as _time
    cd_cwd = tmp_path
    token = lease.acquire(cd_cwd, "pc:1", 600, now_epoch=_time.time())
    assert token
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--set-owner-mode", "cloud"],
        cwd=cd_cwd, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 2 and "실행 중인 데몬" in proc.stdout
    lease.release(cd_cwd, "pc:1", token)
    proc2 = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--set-owner-mode", "cloud"],
        cwd=cd_cwd, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc2.returncode == 0 and "운영 주체 모드: cloud" in proc2.stdout
    assert lease.read_mode(cd_cwd) == "cloud"


class TimeoutAfterPostWeb:
    """Slack 은 메시지를 받았는데 응답이 유실된 상황(시간 초과)을 흉내낸다."""

    def __init__(self, record_on_timeout: bool):
        self.record_on_timeout = record_on_timeout
        self.posted: list[dict] = []
        self.attempts = 0
        self.down = False
        self.with_metadata = True

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None):
        self.attempts += 1
        if self.down:
            raise RuntimeError("slack 503")
        record = {"channel": channel, "text": text, "thread_ts": thread_ts, "ts": f"{7000 + self.attempts}.1"}
        if self.with_metadata and metadata:
            record["metadata"] = metadata
        if self.record_on_timeout:
            # 보냈지만 응답이 늦어 시간 초과
            self.posted.append(record)
            raise TimeoutError("read timed out")
        self.posted.append(record)
        return {"ok": True, "ts": record["ts"]}

    async def history(self, channel, *, limit=50, oldest=None):
        return [dict(m) for m in self.posted if m["channel"] == channel][-limit:]


async def test_ambiguous_timeout_is_reconciled_from_history_without_double_post(tmp_path):
    web = TimeoutAfterPostWeb(record_on_timeout=True)
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)

    reply = await notifier.post("C1", "중요 알림 — 게시됐는지 불명")
    assert reply["fallback"] is True and reply["ambiguous"] is True
    entry = notifier.entries[0]
    assert entry["status"] == "ambiguous"
    assert "게시 여부 불명" in (tmp_path / "logs/fallback/fallback-2026-12-26.md").read_text(encoding="utf8")
    assert len(web.posted) == 1                       # Slack 은 이미 받았다

    # Slack 복구: 새 글 게시 성공 → 대기 항목은 이력에서 같은 ID(metadata)를 찾아 재게시하지 않는다
    web.down = False
    web.record_on_timeout = False
    with_metadata_id = web.posted[0]["metadata"]["event_payload"]["id"]
    assert with_metadata_id == entry["id"]
    await notifier.post("C1", "복구 후 새 글")
    texts = [p["text"] for p in web.posted]
    assert texts[:2] == ["중요 알림 — 게시됐는지 불명", "복구 후 새 글"]
    assert "Slack 연결 복구" in texts[2] and "1건을 전달했습니다" in texts[2]
    assert notifier.entries[0]["status"] == "delivered" and notifier.entries[0]["ts"] == "7001.1"
    assert notifier.status()["queued"] == 0 and notifier.status()["delivered"] == 1


async def test_ambiguous_is_not_auto_resent_even_when_history_has_no_match(tmp_path):
    web = TimeoutAfterPostWeb(record_on_timeout=False)
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)

    async def timeout_post(channel, text, *, thread_ts=None, client_msg_id=None, metadata=None):
        web.attempts += 1
        raise TimeoutError("read timed out")

    web.post = timeout_post                        # type: ignore[method-assign]
    reply = await notifier.post("C1", "다시 보내야 할 알림")
    assert reply["ambiguous"] is True and notifier.entries[0]["status"] == "ambiguous"

    # 이력이 비어 있어도(확인 못 함) 불명 항목은 자동 재전송하지 않는다 — ambiguous 유지
    res = await notifier.flush_pending("C1", clock.now)
    assert res["delivered"] == 0 and res["failed"] is False
    assert web.attempts == 1 and notifier.entries[0]["status"] == "ambiguous"

    # 사람이 대조한 뒤 승인(--fallback-approve)하면 같은 client_msg_id·metadata ID 로 다시 보낸다
    eid = notifier.entries[0]["id"]
    assert "승인" in notifier.approve(eid)
    assert notifier.entries[0]["status"] == "queued"
    sent: list[dict] = []

    async def ok_post(channel, text, *, thread_ts=None, client_msg_id=None, metadata=None):
        sent.append({"text": text, "client_msg_id": client_msg_id, "metadata": metadata})
        return {"ok": True, "ts": "8888.1"}

    web.post = ok_post                             # type: ignore[method-assign]
    res2 = await notifier.flush_pending("C1", clock.now)
    assert res2["delivered"] == 1 and notifier.entries[0]["status"] == "delivered"
    target = next(k for k in sent if k["text"] == "다시 보내야 할 알림")
    assert target["client_msg_id"] == fallback.client_msg_id(eid)
    assert target["metadata"]["event_payload"]["id"] == eid


async def test_single_failure_then_success_flushes_the_queue(tmp_path):
    web = FlakyWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="2"), clock=clock)
    await notifier.post("C1", "한 번 실패한 알림")       # 1회 실패: 아직 폴백 모드는 아님
    assert notifier.status()["queued"] == 1 and notifier.state["fallback_active"] is False

    web.fail = False
    await notifier.post("C1", "다음 알림은 성공")
    assert notifier.status()["queued"] == 0 and notifier.status()["delivered"] == 1
    texts = [p["text"] for p in web.posts]
    assert texts[0] == "다음 알림은 성공"
    assert "한 번 실패한 알림" in texts and any("Slack 연결 복구" in t for t in texts)


async def test_flush_pending_without_new_messages_respects_cooldown(tmp_path):
    web = FlakyWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(), clock=clock)
    await notifier.post("C1", "알림 1")
    await notifier.post("C1", "알림 2")
    assert notifier.state["fallback_active"] is True

    # 쿨다운 전에는 새 알림이 없어도 아무것도 하지 않는다
    clock.advance(seconds=100)
    assert await notifier.flush_pending("C1", clock.now) is None
    assert web.attempts == 2

    # 쿨다운이 지나면 새 알림 없이도 전달을 시도한다
    web.fail = False
    clock.advance(seconds=250)
    res = await notifier.flush_pending("C1", clock.now)
    assert res and res["delivered"] == 2 and res["failed"] is False
    assert notifier.status()["queued"] == 0 and notifier.state["fallback_active"] is False
    assert [p["text"] for p in web.posts][:2] == ["알림 1", "알림 2"]
    assert any("Slack 연결 복구" in p["text"] for p in web.posts)
    assert await notifier.flush_pending("C1", clock.now) is None     # 남은 대기 없음


class RecordingLedger:
    def __init__(self):
        self.synced: list[dict] = []

    def sync(self, channel, job):
        if not job.get("posted"):
            raise AssertionError("posted ts 없이 원장 동기화")
        self.synced.append({"channel": channel, "task": job["task"], "posted": job["posted"]})


async def test_daemon_syncs_ledger_after_fallback_delivery(tmp_path):
    clock = Clock()
    web = OutageWeb()
    web.fail = True
    ledger = RecordingLedger()
    env = {"OLDEST": "0", "DAILY_TOKENS": "500000", "FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}
    app = Daemon(tmp_path, web, ledger, env, True, clock=clock)
    job = {"topic": "[실행] 확인", "user": "U1", "thread": "1.1", "body": "[DOPI-REQ] 업무",
           "task": "JARVIS-x", "marker": "JVx"}
    app.state["jobs"]["99.0"] = job
    app.save()
    await app.tick()                                  # 게시 실패 → 폴백 보관, 원장 동기화는 보류
    assert "99.0" in app.state["done"]
    assert ledger.synced == []
    pending = app.state.get("pending_ledger") or {}
    assert len(pending) == 1 and job["fallback_id"] in pending

    clock.advance(seconds=301)
    web.fail = False
    await app.tick()                                  # 새 글 없이 틱 끝의 flush_pending 이 전달
    assert len(ledger.synced) == 1
    assert ledger.synced[0]["task"] == "JARVIS-x" and ledger.synced[0]["posted"]
    assert app.state.get("pending_ledger") == {}
    assert app.notifier.status()["queued"] == 0


def test_preflight_blocks_paid_rates_unless_allowed_and_requires_sheet_id(tmp_path):
    root = _prep_root(tmp_path)
    paid = _good_env(RATES='{"groq-free/openai/gpt-oss-120b":[1.5,0]}')
    fails = {c["name"]: c for c in preflight.run_preflight(root, paid, "cloud") if c["status"] == "fail"}
    assert "유료 호출 차단(ALLOW_PAID_API)" in fails
    assert "groq-free/openai/gpt-oss-120b" in fails["유료 호출 차단(ALLOW_PAID_API)"]["detail"]
    allowed = preflight.run_preflight(root, dict(paid, ALLOW_PAID_API="1"), "cloud")
    assert not any(c["status"] == "fail" for c in allowed)
    assert any(c["name"] == "유료 호출 차단(ALLOW_PAID_API)" and c["status"] == "warn" for c in allowed)

    no_sheet = _good_env()
    del no_sheet["SHEET_ID"]
    sheet_fails = {c["name"]: c for c in preflight.run_preflight(root, no_sheet, "cloud") if c["status"] == "fail"}
    assert "SHEET_ID (필수)" in sheet_fails
    zero = preflight.run_preflight(root, _good_env(DAILY_TOKENS="0"), "cloud")
    assert any(c["name"] == "무료 사용량 상한(DAILY_TOKENS)" and c["status"] == "fail" for c in zero)


def test_preflight_scan_checks_git_tracked_env_and_eml_and_env_star(tmp_path):
    root = _prep_root(tmp_path)
    secret = "xoxb-" + "7" * 28
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "t"], check=True)
    (root / ".gitignore").write_text(".env\nstate/\nlogs/\narchive/\n", encoding="utf8")
    (root / ".env").write_text(f"SLACK_BOT_TOKEN={secret}\n", encoding="utf8")
    (root / "logs").mkdir()
    (root / "logs" / "tracked.log").write_text(secret, encoding="utf8")
    # .gitignore 에 있어도 강제로 추적된 파일은 반드시 검사돼야 한다
    subprocess.run(["git", "-C", str(root), "add", "-f", ".env", "logs/tracked.log"], check=True)
    (root / ".env.prod").write_text(f"TOKEN={secret}\n", encoding="utf8")           # 추적 안 됨 .env.* → 검사
    (root / "mail.eml").write_text(f"Subject: x\n\n{secret}\n", encoding="utf8")   # .eml → 검사
    scan = preflight.scan_secrets(root)
    files = {(f["file"], f["kind"]) for f in scan["findings"]}
    assert ("logs/tracked.log", "Slack 토큰") in files
    assert (".env", "Slack 토큰") in files
    assert (".env.prod", "Slack 토큰") in files
    assert ("mail.eml", "Slack 토큰") in files
    assert secret not in json.dumps(scan, ensure_ascii=False)
    # 패턴과 무관하게 추적 중인 민감 파일 자체를 실패로 잡는다
    tracked = preflight.tracked_sensitive(root)
    assert ".env" in tracked["files"] and "logs/tracked.log" in tracked["files"]
    checks = {c["name"]: c for c in preflight.run_preflight(root, _good_env(), "cloud")}
    assert checks["민감 파일 Git 추적"]["status"] == "fail"
    assert ".env" in checks["민감 파일 Git 추적"]["detail"]


def test_preflight_scan_limit_and_unreadable_are_not_silently_ok(tmp_path):
    root = tmp_path / "scan"
    root.mkdir()
    (root / "a.txt").write_text("clean\n", encoding="utf8")
    (root / "b.txt").write_text("clean\n", encoding="utf8")
    limited = preflight.scan_secrets(root, max_files=1)
    assert limited["ok"] is False and limited["limit_hit"] is True
    assert limited["scanned_files"] == 1
    # 너무 큰 파일은 조용히 건너뛰지 않고 errors 에 남긴다
    big = tmp_path / "big"
    _prep_root(big)
    (big / "huge.txt").write_text("x" * (preflight.MAX_SCAN_BYTES + 10), encoding="utf8")
    scan = preflight.scan_secrets(big)
    assert scan["ok"] is False and any(e["error"] == "too_large" for e in scan["errors"])


def test_daemon_blocks_paid_rates_without_allow_paid_api(tmp_path):
    env = {"OLDEST": "0", "WATCH_SLACK": "0", "EXECUTION_MODE": "cloud", "GROQ_API_KEY": "mock",
           "MODELS": "groq-free/openai/gpt-oss-120b", "DAILY_TOKENS": "500000",
           "RATES": '{"groq-free/openai/gpt-oss-120b":[2,0]}'}
    with pytest.raises(ValueError, match="ALLOW_PAID_API"):
        Daemon(tmp_path, FlakyWeb(), Demo(), env, True)
    app = Daemon(tmp_path, FlakyWeb(), Demo(), dict(env, ALLOW_PAID_API="1"), True)
    assert app.mode == "cloud"


def test_docker_and_deploy_files_are_consistent():
    root = Path(__file__).resolve().parents[1]
    dockerignore = (root / ".dockerignore").read_text(encoding="utf8").splitlines()
    assert "!deploy/" in dockerignore and "!deploy/**" in dockerignore
    dockerfile = (root / "Dockerfile").read_text(encoding="utf8")
    assert "COPY --chown=10001:10001 deploy ./deploy" in dockerfile and "HEALTHCHECK" in dockerfile
    compose = (root / "docker-compose.yml").read_text(encoding="utf8")
    assert "JARVIS_ROLE: cloud" in compose and "./state:/app/state" in compose
    cloud = (root / "deploy" / "jarvis-cloud.yml").read_text(encoding="utf8")
    assert "--check-deploy --deploy-mode cloud" in cloud and "JARVIS_ROLE: cloud" in cloud
    assert "state/owner-mode.json" in cloud and "logs/fallback/*" in cloud
    ps1 = (root / "deploy" / "preflight.ps1").read_bytes()
    assert ps1.startswith(b"\xef\xbb\xbf") and b"[string]$Mode" in ps1 and b"ValidateSet" in ps1


class NoHistoryWeb:
    """history 조회가 불가능한 web — 불명 항목은 재전송하면 안 된다."""

    def __init__(self):
        self.fail = True
        self.attempts = 0
        self.posted: list[dict] = []

    async def post(self, channel, text, *, thread_ts=None):
        self.attempts += 1
        if self.fail:
            raise TimeoutError("read timed out")
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ok": True, "ts": "1.1"}


async def test_ambiguous_stays_ambiguous_when_history_unknown_and_is_not_resent(tmp_path):
    web = NoHistoryWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)
    reply = await notifier.post("C1", "불명 알림")
    assert reply["ambiguous"] is True and notifier.entries[0]["status"] == "ambiguous"
    assert web.attempts == 1

    web.fail = False                     # Slack 은 살아났지만 이력 조회 방법이 없다 → 판단 불가 → 재전송 금지
    res = await notifier.flush_pending("C1", clock.now)
    assert res == {"delivered": 0, "dead": 0, "failed": False, "delivered_items": []}
    assert web.attempts == 1 and web.posted == []
    assert notifier.entries[0]["status"] == "ambiguous" and notifier.status()["ambiguous"] == 1
    assert "게시 여부 불명" in (tmp_path / "logs/fallback/fallback-2026-12-26.md").read_text(encoding="utf8")


async def test_ambiguous_stays_ambiguous_on_history_error_or_thread_reply(tmp_path):
    class ErrHistory(TimeoutAfterPostWeb):
        async def history(self, channel, *, limit=50, oldest=None):
            raise RuntimeError("missing_scope")

    web = ErrHistory(record_on_timeout=True)
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)
    await notifier.post("C1", "알림")
    assert notifier.entries[0]["status"] == "ambiguous"
    web.record_on_timeout = False
    res = await notifier.flush_pending("C1", clock.now)
    assert res["delivered"] == 0 and notifier.entries[0]["status"] == "ambiguous"
    assert len(web.posted) == 1          # 다시 보내지 않았다

    # 스레드 답글(thread_ts)은 최상위 history 로 확인할 수 없으니 재전송하지 않는다
    root = tmp_path / "thread"
    web2 = TimeoutAfterPostWeb(record_on_timeout=False)
    web2.posted.clear()

    async def timeout_thread(channel, text, *, thread_ts=None, client_msg_id=None, metadata=None):
        web2.attempts += 1
        raise TimeoutError("read timed out")

    web2.post = timeout_thread
    notifier2 = FallbackNotifier(web2, root, _env(FALLBACK_AFTER="5"), clock=Clock())
    await notifier2.post("C1", "스레드 답글", thread_ts="1.0")
    assert notifier2.entries[0]["status"] == "ambiguous"
    res2 = await notifier2.flush_pending("C1")
    assert res2["delivered"] == 0 and notifier2.entries[0]["status"] == "ambiguous"


async def test_business_key_gives_stable_message_id_and_reuses_pending_entry(tmp_path):
    web = FlakyWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)
    r1 = await notifier.post("C1", "본문 v1", key="10.0")
    r2 = await notifier.post("C1", "본문 v1", key="10.0")
    assert r1["queued_id"] == r2["queued_id"]
    expected = hashlib.sha256(b"key|10.0").hexdigest()[:12]
    assert r1["queued_id"] == expected and len(notifier.entries) == 1
    # 같은 키로 다시 성공하면 이미 대기 중이던 항목도 delivered 로 정리된다(중복 게시 없음)
    web.fail = False
    reply = await notifier.post("C1", "본문 v1", key="10.0")
    assert reply["ts"] and notifier.entries[0]["status"] == "delivered"
    assert [p["text"] for p in web.posts] == ["본문 v1"]


class FlakyLedger:
    def __init__(self):
        self.calls = 0
        self.synced: list[str] = []

    def sync(self, channel, job):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("sheet down")
        self.synced.append(job["task"])


async def test_daemon_retries_ledger_sync_on_later_ticks(tmp_path):
    clock = Clock()
    web = OutageWeb()
    web.fail = True
    ledger = FlakyLedger()
    env = {"OLDEST": "0", "DAILY_TOKENS": "500000", "FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}
    app = Daemon(tmp_path, web, ledger, env, True, clock=clock)
    app.state["jobs"]["99.0"] = {"topic": "[실행] 확인", "user": "U1", "thread": "1.1",
                                "body": "[DOPI-REQ] 업무", "task": "JARVIS-x", "marker": "JVx"}
    app.save()
    await app.tick()
    clock.advance(seconds=301)
    web.fail = False
    with pytest.raises(RuntimeError) as exc:      # 전달은 됐지만 원장 동기화가 실패 → 오류로 알림
        await app.tick()
    assert "ledger" in str(exc.value)
    assert len(app.state.get("pending_ledger") or {}) == 1    # 지워지지 않고 남아 있다
    await app.tick()                                # 다음 틱에 다시 시도 → 성공
    assert ledger.synced == ["JARVIS-x"] and ledger.calls == 2
    assert app.state.get("pending_ledger") == {}


def test_daemon_holds_models_with_unverified_rates(tmp_path):
    # RATES 에 없고 단가표에도 없는(0 이 아닌/미등재) 모델은 무료로 가정하지 않고 호출을 보류한다
    pricing = tmp_path / "pricing.yaml"
    pricing.write_text("models:\n  some-other-model:\n    input_per_1m: 0\n    output_per_1m: 0\n", encoding="utf8")
    pricing_env = {"EXECUTION_MODE": "cloud", "GROQ_API_KEY": "mock", "WATCH_SLACK": "0", "OLDEST": "0",
                   "DEBATE_PRICING_PATH": str(pricing)}
    app = Daemon(tmp_path, OutboxWeb(), Demo(), pricing_env, True)
    assert app.specs == [] and app.primary_models == []
    assert app.held_models and app.held_models[0].startswith("groq-free/")
    assert "단가 미확인 모델 보류" in app.choose_cloud(NOW)[1]
    # ALLOW_PAID_API=1 이면 미상 단가를 0 으로 보고 허용
    allowed = Daemon(tmp_path, OutboxWeb(), Demo(), dict(pricing_env, ALLOW_PAID_API="1"), True)
    assert [s.provider for s in allowed.specs] == ["groq-free", "groq-free"] and allowed.held_models == []


class OutboxWeb:
    def __init__(self):
        self.posts: list[str] = []

    async def _call(self, method, params):
        return {"messages": []}

    async def post(self, channel, text, **kwargs):
        self.posts.append(text)
        return {"ts": str(len(self.posts))}


async def test_repeat_post_same_key_with_ambiguous_prior_reconciles_first(tmp_path):
    web = TimeoutAfterPostWeb(record_on_timeout=True)
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)
    r1 = await notifier.post("C1", "같은 키 알림", key="k1")
    assert r1["ambiguous"] is True and len(web.posted) == 1

    # 같은 키로 다시 post — 이력에 있으므로 바로 _send 하지 않고 대조해서 delivered 로 정리한다
    r2 = await notifier.post("C1", "같은 키 알림", key="k1")
    assert len(web.posted) == 1                       # 두 번 보내지 않았다
    assert notifier.entries[0]["status"] == "delivered" and r2.get("ts") == "7001.1"


async def test_repeat_post_same_key_with_unknown_history_does_not_send(tmp_path):
    web = NoHistoryWeb()
    clock = Clock()
    notifier = FallbackNotifier(web, tmp_path, _env(FALLBACK_AFTER="5"), clock=clock)
    r1 = await notifier.post("C1", "같은 키 알림", key="k1")
    assert r1["ambiguous"] is True and web.attempts == 1
    web.fail = False
    r2 = await notifier.post("C1", "같은 키 알림", key="k1")
    assert web.attempts == 1                          # 대조 불가 → 재전송하지 않았다
    assert r2["fallback"] is True and r2["queued_id"] == r1["queued_id"]
    assert notifier.entries[0]["status"] == "ambiguous"


async def test_reconcile_unknown_when_history_truncated_or_metadata_missing(tmp_path):
    class TruncatedWeb(TimeoutAfterPostWeb):
        def __init__(self, mode):
            super().__init__(record_on_timeout=False)
            self.mode = mode

        async def history(self, channel, *, limit=50, oldest=None):
            if self.mode == "full":
                return [{"ts": f"{i}.0", "text": "x"} for i in range(limit)]
            return [{"ts": "1.0", "text": "다른 메시지"}]        # metadata 없는 서버

    for mode in ("full", "nometa"):
        root = tmp_path / mode
        web = TruncatedWeb(mode)

        async def timeout_post(channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, _web=web):
            _web.attempts += 1
            raise TimeoutError("read timed out")

        web.post = timeout_post
        notifier = FallbackNotifier(web, root, _env(FALLBACK_AFTER="5"), clock=Clock())
        await notifier.post("C1", "알림")
        assert notifier.entries[0]["status"] == "ambiguous"
        res = await notifier.flush_pending("C1")
        assert res["delivered"] == 0, mode
        assert notifier.entries[0]["status"] == "ambiguous", mode
        assert web.attempts == 1, mode
