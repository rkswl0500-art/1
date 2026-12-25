"""v9 — Slack 장애 폴백 알림(fallback_notifier), 배포 전 점검(preflight), 실행 임대(lease)."""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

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
    assert texts[3].startswith("↪ (원래 thread 1.0 회신)") and texts[3].endswith("알림 C")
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
        "SLACK_CHANNEL=C0CPX0X7BAL\nGEMINI_API_KEY=AIza" + "b" * 35 + "\nSLACK_FREE_PLAN_DATE=2027-01-02\n",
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
    assert lease.acquire(tmp_path, "pc:1", 600, now_epoch=1000) is True
    # 다른 주인은 살아 있는 동안 거부
    assert lease.acquire(tmp_path, "cloud:9", 600, now_epoch=1100) is False
    assert "owner=pc:1" in lease.describe(tmp_path)
    assert lease.renew(tmp_path, "cloud:9", 600, now_epoch=1100) is False
    assert lease.renew(tmp_path, "pc:1", 600, now_epoch=1200) is True
    # heartbeat 가 ttl 을 넘기면 죽은 임대로 보고 넘겨받는다
    assert lease.acquire(tmp_path, "cloud:9", 600, now_epoch=1200 + 601) is True
    assert lease.release(tmp_path, "pc:1") is False          # 남의 임대는 못 지운다
    assert lease.release(tmp_path, "cloud:9") is True
    assert lease.describe(tmp_path) == "임대 없음"
    assert lease.acquire(tmp_path, "pc:1", 600, now_epoch=2000) is True   # 임대 없으면 누구나
