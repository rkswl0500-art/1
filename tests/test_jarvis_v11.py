"""v11 — daily_digest 통합 출근 브리핑 자동 배선(기본 off·P0·blocks 폴백·중복 방지·조용한 시간·lease)."""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from debate import daily_digest, lease, notify
from debate.fallback import FallbackNotifier
from debate.jarvis import Daemon, Demo
from debate.slack_bridge import SlackWeb

KST = daily_digest.KST


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class RecordingWeb:
    """Slack 스텁 — blocks·client_msg_id·metadata 를 기록한다(실제 네트워크 0)."""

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
        post = {"ts": f"{1000 + len(self.posts)}.000100", "channel": channel, "text": text,
                "blocks": blocks, "client_msg_id": client_msg_id, "metadata": metadata}
        self.posts.append(post)
        return {"ok": True, "ts": post["ts"]}


class FlakyBlockWeb(RecordingWeb):
    """fail=True 인 동안 예외를 낸다. 실패 시도에서도 받은 인자를 기록한다."""

    def __init__(self, error="Slack 503 service unavailable"):
        super().__init__()
        self.fail = True
        self.error = error

    async def post(self, channel, text, **kwargs):
        self.attempts.append({"text": text, **kwargs})
        if self.fail:
            raise RuntimeError(self.error)
        self.posts.append({"ts": f"{1000 + len(self.posts)}.000100", "channel": channel, "text": text, **kwargs})
        return {"ok": True, "ts": self.posts[-1]["ts"]}


class TimeoutAfterPostWeb(RecordingWeb):
    """게시는 기록되지만 응답이 유실(시간 초과)되는 Slack."""

    def __init__(self):
        super().__init__()
        self.timeout = True

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, blocks=None):
        self.attempts.append({"text": text, "blocks": blocks, "client_msg_id": client_msg_id,
                              "metadata": metadata, "thread_ts": thread_ts})
        ts = f"{9500 + len(self.posts)}.{len(self.attempts)}"
        self.posts.append({"ts": ts, "channel": channel, "text": text, "blocks": blocks,
                           "client_msg_id": client_msg_id, "metadata": metadata, "thread_ts": thread_ts})
        if self.timeout:
            raise TimeoutError("read timed out")
        return {"ok": True, "ts": ts}

    async def history(self, channel, *, limit=50, oldest=None):
        return [{"ts": p["ts"], "text": p["text"], "metadata": p["metadata"]}
                for p in self.posts if p["channel"] == channel][-limit:]


class FailingCalendar:
    async def events(self, start, end):
        raise RuntimeError("gog calendar timeout")


def _row(summary, start: datetime, hours: float) -> dict:
    return {"id": summary, "updated": "v1", "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _night_rows(day: int = 27) -> list[dict]:
    start = datetime(2026, 12, day, 8, 0, tzinfo=KST)       # 로깅용 08:00 표기
    return [_row("나이트", start, 24)]


def _day_rows(day: int = 28) -> list[dict]:
    start = datetime(2026, 12, day, 8, 0, tzinfo=KST)
    return [_row("데이", start, 1)]


def _env(**extra) -> dict:
    env = {"OLDEST": "0", "WATCH_SLACK": "1", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
           "EXECUTION_MODE": "local", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
           "DIGEST_BRIEFING": "1", "BRIEFING_MINUTES": "60"}
    env.update(extra)
    return env


def _write_snapshots(root: Path, *, cards=True, budget=None, calendar=None) -> None:
    d = root / "state" / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    if cards:
        (d / "cards.json").write_text(json.dumps(daily_digest.SAMPLE_CARDS, ensure_ascii=False), encoding="utf8")
    if budget is not None:
        (d / "budget.json").write_text(json.dumps(budget, ensure_ascii=False), encoding="utf8")
    if calendar is not None:
        (d / "calendar.json").write_text(json.dumps(calendar, ensure_ascii=False), encoding="utf8")


class _Calendar:
    def __init__(self, rows):
        self.rows = rows

    async def events(self, start, end):
        return self.rows


def _digest_posts(web) -> list[dict]:
    return [p for p in web.posts if "출근 60분 전 통합 브리핑" in p["text"]]


# ── 단위 ──────────────────────────────────────────────────────────────────────
def test_due_keys_match_legacy_briefing_key_and_shift():
    now = datetime(2026, 12, 27, 19, 0, tzinfo=KST)
    due = daily_digest.due_keys(_night_rows(), now, lead_minutes=60)
    assert [k for k, _ in due] == ["briefing:2026-12-27:나이트"]
    shift = due[0][1]
    assert shift["start"] == datetime(2026, 12, 27, 20, 0, tzinfo=KST)
    assert shift["start"].date().isoformat() == "2026-12-27"
    assert daily_digest.due_keys(_night_rows(), datetime(2026, 12, 27, 18, 0, tzinfo=KST), lead_minutes=60) == []
    assert daily_digest.due_keys([], now, lead_minutes=60) == []
    # 기존 v3 briefing.due 와 같은 키를 낸다
    from debate import briefing
    legacy = [k for k, _ in briefing.due(briefing.schedule(_night_rows()), now, 60)]
    assert legacy == ["briefing:2026-12-27:나이트"]


def test_digest_briefing_priority_is_p0():
    assert notify.priority({"notice": "digest_briefing"}) == "P0"


async def test_slackweb_post_passes_blocks_payload_only_when_given():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "ts": "1.1"})

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    try:
        blocks = [{"type": "header", "text": {"type": "plain_text", "text": "t"}}]
        await web.post("C1", "미리보기", blocks=blocks, client_msg_id="c1", metadata={"event_payload": {"id": "x"}})
        await web.post("C1", "블록 없음")
    finally:
        await web.aclose()
    assert seen[0]["blocks"] == blocks and seen[0]["text"] == "미리보기"
    assert seen[0]["client_msg_id"] == "c1" and seen[0]["metadata"]["event_payload"]["id"] == "x"
    assert "blocks" not in seen[1]


# ── 데몬 배선 ────────────────────────────────────────────────────────────────
async def test_default_off_keeps_legacy_briefing(tmp_path):
    web = RecordingWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path)                          # 스냅샷이 있어도 기본 off 면 기존 브리핑
    app = Daemon(tmp_path, web, Demo(), _env(DIGEST_BRIEFING="0"), True,
                 calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    assert len(web.posts) == 1 and web.posts[0]["text"].startswith("*출근 브리핑*")
    assert web.posts[0]["blocks"] is None
    assert f"briefing:{clock.now.date()}:나이트" in app.state["done"]


async def test_digest_briefing_wired_posts_blocks_and_markdown(tmp_path):
    web = RecordingWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path)
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    posts = _digest_posts(web)
    assert len(posts) == 1
    p = posts[0]
    assert p["text"].startswith("나이트 출근 60분 전 통합 브리핑 · 12/27 20:00 KST")
    assert p["blocks"][0]["type"] == "header"
    block_text = "\n".join(b["text"]["text"] for b in p["blocks"][1:])
    assert "나이트 12/27 20:00~12/28 08:00 KST" in block_text
    assert "샘플카드A · 412,000원 / 500,000원 (82.4%)" in block_text      # cards.json 입력이 실제로 반영
    assert "출근까지 1시간 0분" in block_text
    assert "로깅 08:00 → 실제 20:00 보정" in block_text
    import hashlib
    expected_id = hashlib.sha256("key|briefing:2026-12-27:나이트".encode()).hexdigest()[:12]
    assert p["metadata"]["event_payload"]["id"] == expected_id                 # 업무 키 기반 메시지 ID
    assert p["client_msg_id"] and p["metadata"]["event_type"] == "jarvis_alert"
    assert app.state["jobs"] == {} and "briefing:2026-12-27:나이트" in app.state["done"]
    # Slack 최상위 text 는 평문 미리보기(짧음) — Markdown 전문은 폴백용으로만 쓴다
    assert "# 나이트 출근 60분 전 통합 브리핑" not in p["text"] and len(p["text"]) <= daily_digest.SLACK_SECTION_LIMIT


async def test_digest_briefing_no_duplicate_on_retick_and_restart(tmp_path):
    web = RecordingWeb()
    now = datetime(2026, 12, 27, 19, 0, tzinfo=KST)
    clock = Clock(now)
    _write_snapshots(tmp_path)
    env = _env()
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    clock.now = now + timedelta(minutes=10)
    await app.tick()
    assert len(_digest_posts(web)) == 1 and len(web.attempts) == 1
    first = web.posts[0]
    # 재시작(같은 state) 뒤에도 같은 근무에 다시 게시하지 않는다
    clock.now = now + timedelta(minutes=20)
    app2 = Daemon(tmp_path, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app2.tick()
    assert len(_digest_posts(web)) == 1 and len(web.attempts) == 1
    assert app2.state["done"].count("briefing:2026-12-27:나이트") == 1
    assert first["metadata"]["event_payload"]["id"] == web.posts[0]["metadata"]["event_payload"]["id"]


async def test_digest_briefing_respects_quiet_hours_p0_through_p1_deferred(tmp_path):
    web = RecordingWeb()
    now = datetime(2026, 12, 28, 7, 0, tzinfo=KST)       # 데이 08:00 출근 60분 전, 23:00~07:30 조용한 시간 안
    clock = Clock(now)
    _write_snapshots(tmp_path)
    env = _env(QUIET_START="23:00", QUIET_END="07:30", QUIET_AUTO="0")
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=_Calendar(_day_rows()), clock=clock)
    shifts = [(datetime(2026, 12, 28, 8, 0, tzinfo=KST), datetime(2026, 12, 28, 9, 0, tzinfo=KST), "데이")]
    assert notify.evaluate(now, shifts, notify.quiet_config(env)) == {
        "quiet": True, "allowed": {"P0"}, "reason": "quiet 23:00-07:30"}
    app.state["jobs"]["api:test:quota:1"] = dict(notice="api_alert", thread=None, level="quota", body="P1 경고")
    app.save()
    await app.tick()
    posts = _digest_posts(web)
    assert len(posts) == 1 and posts[0]["text"].startswith("데이 출근 60분 전 통합 브리핑 · 12/28 08:00 KST")
    assert app.state["jobs"]["api:test:quota:1"].get("deferred") is True     # P1 은 조용한 시간이라 보류
    assert "briefing:2026-12-28:데이" in app.state["done"]


async def test_digest_budget_prefers_live_state_over_stale_snapshot(tmp_path):
    web = RecordingWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path, budget={"day": "2000-01-01", "tokens": 999999, "limit_tokens": 1000000,
                                       "usd": "0", "limit_usd": "1", "paused": False})
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    text = "\n".join(b["text"]["text"] for b in _digest_posts(web)[0]["blocks"][1:])
    assert "오늘 2026-12-27 KST" in text and "2000-01-01" not in text     # live 예산(오늘)을 쓴다
    budget_section = [b["text"]["text"] for b in _digest_posts(web)[0]["blocks"][1:] if "API 한도" in b["text"]["text"]]
    assert budget_section and "토큰 0 / 100,000 (0%)" in budget_section[0]


async def test_corrupt_cards_snapshot_falls_back_to_legacy_with_same_key(tmp_path):
    web = RecordingWeb()
    now = datetime(2026, 12, 27, 19, 0, tzinfo=KST)
    clock = Clock(now)
    d = tmp_path / "state" / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cards.json").write_text('{"cards": [{"name": "C", "spend": "많음"}]}', encoding="utf8")
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    assert len(web.posts) == 1
    text = web.posts[0]["text"]
    assert text.startswith("*출근 브리핑*") and "통합 브리핑 입력 오류" in text
    assert "cards[0].spend" in text and web.posts[0]["blocks"] is None
    assert "briefing:2026-12-27:나이트" in app.state["done"]
    assert app.digest_last_error and "cards[0].spend" in app.digest_last_error
    # 같은 키로 다시 틱해도 중복 게시 없음
    clock.now = now + timedelta(minutes=5)
    await app.tick()
    assert len(web.posts) == 1


async def test_calendar_fetch_failure_does_not_auto_send_from_stale_snapshot(tmp_path):
    web = RecordingWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path, calendar=_night_rows())              # 스냅샷에는 나이트가 있어도
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=FailingCalendar(), clock=clock)
    with pytest.raises(RuntimeError):
        await app.tick()
    assert web.posts == [] and app.state["done"] == []
    assert "briefing:2026-12-27:나이트" not in app.state["jobs"]


# ── 폴백·복구·불명·lease ─────────────────────────────────────────────────────
def _payload():
    digest = daily_digest.sample_digest(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    return daily_digest.render_markdown(digest), daily_digest.render_slack_blocks(digest)


async def test_fallback_keeps_blocks_and_message_id_through_recovery(tmp_path):
    markdown, payload = _payload()
    blocks = payload["blocks"]
    web = FlakyBlockWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}, clock=clock)
    reply = await notifier.post("C0CPX0X7BAL", payload["text"], key="briefing:2026-12-27:나이트",
                                blocks=blocks, fallback_text=markdown)
    assert reply["fallback"] is True and reply["ambiguous"] is False
    entry = notifier.entries[0]
    assert entry["blocks"] == blocks and entry["fallback_text"] == markdown and entry["text"] == payload["text"]
    # 로컬 요약·이메일 초안은 Markdown 전문을 쓴다
    summary = (tmp_path / "logs/fallback/fallback-2026-12-27.md").read_text(encoding="utf8")
    assert "나이트 출근 60분 전 통합 브리핑" in summary
    email = [p for p in (tmp_path / "logs/fallback").glob("email-*.eml")][0].read_text(encoding="utf8")
    assert "## 근무 (3교대)" in email and "## 카드·고정비" in email and "draft-not-sent" in email
    first_attempt = web.attempts[0]
    assert first_attempt["blocks"] == blocks and first_attempt["client_msg_id"] and first_attempt["metadata"]

    clock.now += timedelta(seconds=301)
    web.fail = False
    out = await notifier.flush_pending("C0CPX0X7BAL", clock.now)
    assert out is not None and out["delivered"] == 1 and notifier.status()["queued"] == 0
    sent = [p for p in web.posts if "출근 60분 전 통합 브리핑" in p["text"]]
    assert len(sent) == 1
    assert sent[0]["blocks"] == blocks                                     # 복구 뒤에도 같은 blocks
    assert sent[0]["client_msg_id"] == first_attempt["client_msg_id"]      # 같은 메시지 ID
    assert sent[0]["metadata"] == first_attempt["metadata"]
    # 복구 안내 1건이 뒤따르고, 그 안내도 같은 흐름으로 나간다
    assert len(web.posts) == 2 and "Slack 연결 복구" in web.posts[-1]["text"]


async def test_ambiguous_digest_post_after_restart_reconciles_without_duplicate(tmp_path):
    markdown, payload = _payload()
    blocks = payload["blocks"]
    web = TimeoutAfterPostWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    n1 = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "5"}, clock=clock)
    r = await n1.post("C0CPX0X7BAL", payload["text"], key="briefing:2026-12-27:나이트",
                      blocks=blocks, fallback_text=markdown)
    assert r["ambiguous"] is True and n1.status()["ambiguous"] == 1
    assert web.posts[0]["blocks"] == blocks and web.posts[0]["metadata"]["event_payload"]["id"]

    # 재시작 — 디스크의 큐에서 같은 불변 페이로드를 다시 읽는다(재렌더링 없음)
    clock.now += timedelta(minutes=5)
    web.timeout = False
    n2 = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "5"}, clock=clock)
    assert n2.entries[0]["blocks"] == blocks and n2.entries[0]["fallback_text"] == markdown
    out = await n2.flush_pending("C0CPX0X7BAL", clock.now)
    assert out is not None and out["delivered"] == 1 and n2.status()["ambiguous"] == 0
    assert len([p for p in web.posts if "출근 60분 전 통합 브리핑" in p["text"]]) == 1    # 이력 대조로 중복 0
    digest_attempts = [a for a in web.attempts if "출근 60분 전 통합 브리핑" in a["text"]]
    assert len(digest_attempts) == 1                                                       # 재전송 없음
    assert n2.entries[0]["blocks"] == blocks


async def test_ambiguous_unknown_never_resends_even_with_blocks(tmp_path):
    markdown, payload = _payload()
    blocks = payload["blocks"]
    web = FlakyBlockWeb(error="read timed out")          # 불명(시간 초과)이고 이력 조회도 없음 → unknown
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "5"}, clock=clock)
    await notifier.post("C0CPX0X7BAL", payload["text"], key="briefing:2026-12-27:나이트",
                        blocks=blocks, fallback_text=markdown)
    assert notifier.status()["ambiguous"] == 1
    web.fail = False
    clock.now += timedelta(minutes=5)
    out = await notifier.flush_pending("C0CPX0X7BAL", clock.now)
    assert notifier.status()["ambiguous"] == 1 and len(web.posts) == 0     # 확인 못 하면 재전송 금지
    assert out is None or out["delivered"] == 0


def test_lease_blocks_second_writer_during_digest_window(tmp_path):
    token = lease.acquire(tmp_path, "owner-a", 900, now_epoch=1000.0)
    assert token
    assert lease.acquire(tmp_path, "owner-b", 900, now_epoch=1001.0) is None      # 다른 주체는 건너뜀
    assert lease.renew(tmp_path, "owner-a", token, 900, now_epoch=1100.0) is True
    assert lease.release(tmp_path, "owner-a", token) is True
    token_b = lease.acquire(tmp_path, "owner-b", 900, now_epoch=1101.0)
    assert token_b                                                                 # 비운 뒤에야 새 주체가 잡는다


# ── CLI ──────────────────────────────────────────────────────────────────────
def test_digest_cli_digest_now_sets_reference_time(tmp_path):
    cal = tmp_path / "calendar.json"
    cal.write_text(json.dumps(_day_rows(28), ensure_ascii=False), encoding="utf8")
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--digest", "--dry-run", "--digest-now",
         "2026-12-28T07:00:00+09:00", "--digest-calendar", str(cal)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "데이 출근 60분 전 통합 브리핑 · 12/28 08:00 KST" in proc.stdout
    assert "출근까지 1시간 0분" in proc.stdout

    bad = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--digest", "--dry-run", "--digest-now", "not-a-time"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert bad.returncode != 0 and "--digest-now" in (bad.stdout + bad.stderr)


# ── 통합 E2E 리플레이 ─────────────────────────────────────────────────────────
async def test_replay_v11_runs_and_reports(tmp_path):
    from debate import replay_v11

    out = tmp_path / "v11"
    report = await replay_v11.run_replay_v11(out)
    assert report["result"]["ok"] is True
    assert report["base_v10"]["ok"] is True and report["base_v10"]["total"] == 39
    assert report["v11_result"]["ok"] is True and report["v11_result"]["total"] == 11
    assert report["result"]["passed"] == report["result"]["total"] == 50
    assert report["external_requests_blocked"] == 0 and report["paid_model_calls"] == 0
    assert report["usage_log_rows"] > 0 and report["total_usd"] in ("0", "0.0")
    md = Path(report["files"]["markdown"])
    js = Path(report["files"]["json"])
    assert md.is_file() and js.is_file()
    text = md.read_text(encoding="utf8")
    assert "v11 자동 배선 검증 항목" in text and "v10 통합 리포트 검증 항목" in text
    assert "통합 브리핑" in text and "lease" in text and "불명" in text
    saved = json.loads(js.read_text(encoding="utf8"))
    assert saved["v11_result"]["passed"] == 11 and saved["result"]["total"] == 50
    names = [a["name"] for a in report["assertions"]]
    assert sum(1 for n in names if n.startswith("v11 ")) == 11


async def test_replay_v11_fails_on_external_request_inside_v11_scenario(tmp_path, monkeypatch):
    from debate import replay_v11

    orig = replay_v11._wiring_scenario

    async def leaky(report_dir):
        out = await orig(report_dir)
        async with httpx.AsyncClient() as client:
            try:
                await client.get("https://example.invalid/leak")
            except RuntimeError:
                pass
        return out

    monkeypatch.setattr(replay_v11, "_wiring_scenario", leaky)
    report = await replay_v11.run_replay_v11(tmp_path / "leak")
    assert report["result"]["ok"] is False
    final = report["assertions"][-1]
    assert final["ok"] is False and "차단된 외부 HTTP 1회" in final["detail"]
    assert report["v11_result"]["ok"] is False


# ── v11 리뷰 지적 회귀 테스트 ──────────────────────────────────────────────────
class _ChannelWeb(FlakyBlockWeb):
    """실패 시도에서도 channel 을 기록하는 web."""

    async def post(self, channel, text, **kwargs):
        self.attempts.append({"channel": channel, "text": text, **kwargs})
        if self.fail:
            raise RuntimeError(self.error)
        self.posts.append({"ts": f"{1000 + len(self.posts)}.000100", "channel": channel, "text": text, **kwargs})
        return {"ok": True, "ts": self.posts[-1]["ts"]}


async def test_same_key_repost_reuses_first_payload_immutable(tmp_path):
    web = _ChannelWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "9", "FALLBACK_COOLDOWN_S": "300"}, clock=clock)
    b1 = [{"type": "section", "text": {"type": "mrkdwn", "text": "원본"}}]
    b2 = [{"type": "section", "text": {"type": "mrkdwn", "text": "바뀐 본문"}}]
    await notifier.post("C-ORIG", "원본 미리보기", key="job-1", blocks=b1, fallback_text="# 원본")
    await notifier.post("C-OTHER", "바뀐 미리보기", key="job-1", blocks=b2, fallback_text="# 바뀜")
    entry = notifier.entries[0]
    assert len(notifier.entries) == 1
    assert entry["channel"] == "C-ORIG" and entry["text"] == "원본 미리보기"
    assert entry["blocks"] == b1 and entry["fallback_text"] == "# 원본"
    # 두 번째 시도도 최초 payload 그대로 나갔다(새 인자로 바꾸지 않음)
    second = web.attempts[1]
    assert second["channel"] == "C-ORIG" and second["text"] == "원본 미리보기" and second["blocks"] == b1

    web.fail = False
    clock.now += timedelta(seconds=301)
    await notifier.flush_pending("C-ORIG", clock.now)
    sent = web.posts[0]
    assert sent["channel"] == "C-ORIG" and sent["text"] == "원본 미리보기" and sent["blocks"] == b1


async def test_different_keys_with_identical_preview_text_do_not_merge(tmp_path):
    web = _ChannelWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "9"}, clock=clock)
    await notifier.post("C1", "같은 미리보기", key="job-A")
    await notifier.post("C1", "같은 미리보기", key="job-B")
    assert len(notifier.entries) == 2 and notifier.status()["queued"] == 2
    web.fail = False
    clock.now += timedelta(minutes=5)
    await notifier.flush_pending("C1", clock.now)
    assert len([p for p in web.posts if p["text"] == "같은 미리보기"]) == 2
    # 키 없는 알림은 기존처럼 같은 내용끼리 하나로 합친다
    web.fail = True
    notifier2 = FallbackNotifier(_ChannelWeb(), tmp_path, {"FALLBACK_AFTER": "9"}, clock=clock)
    await notifier2.post("C2", "키 없는 알림")
    await notifier2.post("C2", "키 없는 알림")
    fresh = [e for e in notifier2.entries if e["text"] == "키 없는 알림"]
    assert len(fresh) == 1


async def test_slackweb_history_requests_include_all_metadata():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "messages": [
            {"ts": "1.1", "text": "t", "metadata": {"event_type": "jarvis_alert", "event_payload": {"id": "abc"}}},
        ]})

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    try:
        messages = await web.history("C1", limit=10, oldest="1.0")
    finally:
        await web.aclose()
    assert seen[0]["include_all_metadata"] is True and seen[0]["oldest"] == "1.0"
    assert messages[0]["metadata"]["event_payload"]["id"] == "abc"


async def test_malformed_calendar_rows_do_not_crash_digest_tick(tmp_path):
    web = RecordingWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path)
    rows = [{"summary": "나이트"}]                      # start/end 없는 깨진 행 → 정규화 단계에서 실패
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(rows), clock=clock)
    with pytest.raises(RuntimeError):
        await app.tick()
    assert web.posts == [] and app.state["done"] == [] and "briefing:2026-12-27:나이트" not in app.state["jobs"]
    # 다음 틱에 정상 캘린더가 오면 그때 브리핑이 정상 발행된다(오류가 상태에 남지 않는다)
    good = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await good.tick()
    assert len(_digest_posts(web)) == 1


async def test_fallback_recovery_respects_quiet_hours_and_priority(tmp_path):
    web = _ChannelWeb()
    clock = Clock(datetime(2026, 12, 28, 7, 0, tzinfo=KST))
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "9"}, clock=clock)
    await notifier.post("C1", "P0 브리핑", key="briefing:2026-12-28:데이", priority="P0")
    await notifier.post("C1", "P1 예산 경고", key="budget:2026-12-28:80", priority="P1")
    assert notifier.status()["queued"] == 2
    web.fail = False
    clock.now += timedelta(minutes=1)
    # 07:00 은 23:00~07:30 조용한 시간 — P0 만 허용
    notifier.set_policy(lambda entry: entry.get("priority") in {"P0"} or not entry.get("priority"))
    await notifier.flush_pending("C1", clock.now)
    texts = [p["text"] for p in web.posts if "복구" not in p["text"]]
    assert texts == ["P0 브리핑"] and notifier.status()["queued"] == 1
    entry_p1 = next(e for e in notifier.entries if e["text"] == "P1 예산 경고")
    assert entry_p1["status"] == "queued" and entry_p1["priority"] == "P1"
    # 조용한 시간이 끝나면(07:31) 이어서 전달된다
    clock.now = datetime(2026, 12, 28, 7, 31, tzinfo=KST)
    notifier.set_policy(lambda entry: True)
    await notifier.flush_pending("C1", clock.now)
    assert "P1 예산 경고" in [p["text"] for p in web.posts] and notifier.status()["queued"] == 0


async def test_fallback_expired_entry_is_not_sent(tmp_path):
    web = _ChannelWeb()
    clock = Clock(datetime(2026, 12, 27, 21, 0, tzinfo=KST))
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "9"}, clock=clock)
    await notifier.post("C1", "임박 일정 알림", key="urgent-1",
                        expires=datetime(2026, 12, 27, 22, 0, tzinfo=KST).isoformat())
    web.fail = False
    clock.now = datetime(2026, 12, 27, 22, 30, tzinfo=KST)       # 기한 지남
    out = await notifier.flush_pending("C1", clock.now)
    assert web.posts == [] and notifier.entries[0]["status"] == "expired"
    assert notifier.status()["queued"] == 0 and notifier.status()["expired"] == 1
    assert out is None or out["delivered"] == 0


async def test_digest_agenda_restores_shift_collision_warning_and_order(tmp_path):
    web = RecordingWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path)
    rows = _night_rows() + [
        _row("치과", datetime(2026, 12, 28, 10, 0, tzinfo=KST), 1),          # 충돌 없음
        _row("주간 회의", datetime(2026, 12, 27, 21, 0, tzinfo=KST), 1),     # 나이트 20:00~08:00 과 충돌
    ]
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(rows), clock=clock)
    await app.tick()
    posts = _digest_posts(web)
    assert len(posts) == 1
    agenda = [b["text"]["text"] for b in posts[0]["blocks"][1:] if "다음 일정" in b["text"]["text"]]
    assert agenda, "다음 일정 섹션이 있어야 한다"
    body = agenda[0]
    assert "⚠ 근무 충돌 12/27 21:00~12/27 22:00 주간 회의" in body
    assert body.index("근무 충돌") < body.index("치과")               # 충돌 일정이 앞에
    assert "나이트 12/27 20:00" not in body.split("다음 일정", 1)[1]   # 근무 블록은 일정 섹션에 중복하지 않는다


# ── v11 리뷰 2라운드 지적 회귀 테스트 ─────────────────────────────────────────
async def test_ambiguous_entry_reconciles_before_expiry(tmp_path):
    web = TimeoutAfterPostWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    expires = datetime(2026, 12, 27, 19, 0, 30, tzinfo=KST).isoformat()
    n1 = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "5"}, clock=clock)
    await n1.post("C0CPX0X7BAL", "브리핑", key="briefing:2026-12-27:나이트", expires=expires)
    assert n1.status()["ambiguous"] == 1
    # 응답만 유실됐지 실제 게시는 성공 — 만료 시각이 지난 뒤라도 이력 대조가 먼저라 delivered 로 넘어가야 한다
    web.timeout = False
    clock.now = datetime(2026, 12, 27, 19, 31, tzinfo=KST)
    out = await n1.flush_pending("C0CPX0X7BAL", clock.now)
    assert out is not None and out["delivered"] == 1
    assert n1.entries[0]["status"] == "delivered" and n1.status()["expired"] == 0


async def test_ambiguous_unknown_and_expired_stays_ambiguous_not_expired(tmp_path):
    web = FlakyBlockWeb(error="read timed out")            # 이력 조회 없음 → unknown
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    expires = datetime(2026, 12, 27, 19, 0, 30, tzinfo=KST).isoformat()
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "5"}, clock=clock)
    await notifier.post("C1", "브리핑", key="briefing:x", expires=expires)
    assert notifier.status()["ambiguous"] == 1
    web.fail = False
    clock.now = datetime(2026, 12, 27, 19, 31, tzinfo=KST)
    await notifier.flush_pending("C1", clock.now)
    assert notifier.entries[0]["status"] == "ambiguous" and notifier.status()["expired"] == 0
    assert notifier.status()["ambiguous"] == 1 and web.posts == []


async def test_digest_briefing_expires_at_shift_start(tmp_path):
    web = FlakyBlockWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    _write_snapshots(tmp_path)
    app = Daemon(tmp_path, web, Demo(), _env(), True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()                                           # Slack 503 → 폴백 큐로
    entry = next(e for e in app.notifier.entries if "출근 60분 전 통합 브리핑" in e["text"])
    assert entry["expires"] == datetime(2026, 12, 27, 20, 0, tzinfo=KST).isoformat()
    assert entry["priority"] == "P0" and entry["status"] == "queued"
    # 출근 시각(20:00)이 지난 뒤 Slack 이 살아나면 — 기한 지난 브리핑은 보내지 않는다
    web.fail = False
    clock.now = datetime(2026, 12, 27, 20, 5, tzinfo=KST)
    await app.tick()
    assert _digest_posts(web) == []
    assert app.notifier.status()["expired"] == 1 and app.notifier.status()["queued"] == 0


async def test_quiet_policy_applies_before_tick_alert_and_on_post_resend(tmp_path):
    # 이전 실행에서 P1 알림이 폴백 큐에 쌓여 있는 상태
    clock = Clock(datetime(2026, 12, 28, 7, 0, tzinfo=KST))
    seed_web = FlakyBlockWeb()
    seed = FallbackNotifier(seed_web, tmp_path, {"FALLBACK_AFTER": "9"}, clock=clock)
    await seed.post("C0CPX0X7BAL", "P1 예산 경고", key="budget:2026-12-28:80", priority="P1")
    assert seed.status()["queued"] == 1
    # 데몬이 허용 도달(paused·warned=False) 상태로 재시작 — 틱 시작 직후 alert() 가 P0 를 게시한다
    (tmp_path / "state" / "budget.json").write_text(json.dumps(
        {"day": "2026-12-28", "tokens": 100000, "usd": "0", "paused": True, "warned": False}),
        encoding="utf8")
    web = RecordingWeb()
    env = _env(DIGEST_BRIEFING="0", WATCH_SLACK="0", WATCH_CALENDAR="0",
               QUIET_START="23:00", QUIET_END="07:30", QUIET_AUTO="0", FALLBACK_AFTER="9")
    app = Daemon(tmp_path, web, Demo(), env, True, clock=clock)
    await app.tick()                                           # 07:00 — 23:00~07:30 조용한 시간
    texts = [p["text"] for p in web.posts]
    assert any("Daily Cap" in t for t in texts)                # P0 alert 는 게시
    assert "P1 예산 경고" not in texts                        # P1 은 alert 성공에 끌려 flush 되지 않는다
    assert app.notifier.status()["queued"] == 1
    # 조용한 시간이 끝나면 전달된다
    clock.now = datetime(2026, 12, 28, 7, 31, tzinfo=KST)
    await app.tick()
    assert "P1 예산 경고" in [p["text"] for p in web.posts] and app.notifier.status()["queued"] == 0


# ── v11 리뷰 3라운드 지적 회귀 테스트 ─────────────────────────────────────────
async def test_direct_repost_of_expired_queued_entry_is_not_sent_and_does_not_revive(tmp_path):
    web = _ChannelWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    expires = datetime(2026, 12, 27, 19, 0, 30, tzinfo=KST).isoformat()
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "9"}, clock=clock)
    await notifier.post("C1", "브리핑", key="briefing:2026-12-27:나이트", expires=expires, priority="P0")
    assert notifier.status()["queued"] == 1 and len(web.attempts) == 1
    # 기한이 지난 뒤 같은 키로 직접 다시 불러도 전송하지 않고, queued 항목은 expired 로 내린다
    web.fail = False
    clock.now = datetime(2026, 12, 27, 19, 31, tzinfo=KST)
    r = await notifier.post("C1", "브리핑", key="briefing:2026-12-27:나이트", expires=expires, priority="P0")
    assert r.get("skipped") is True and web.posts == [] and len(web.attempts) == 1
    assert notifier.entries[0]["status"] == "expired" and notifier.status()["queued"] == 0
    # 이미 expired 된 같은 업무 키는 재호출로 부활하지 않는다(새 큐 항목도 만들지 않는다)
    r2 = await notifier.post("C1", "브리핑", key="briefing:2026-12-27:나이트", expires=expires, priority="P0")
    assert r2.get("skipped") is True and web.posts == [] and len(notifier.entries) == 1
    assert notifier.status()["expired"] == 1


async def test_blocked_fallback_branch_does_not_revive_expired_key(tmp_path):
    web = _ChannelWeb()
    clock = Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    expires = datetime(2026, 12, 27, 19, 0, 30, tzinfo=KST).isoformat()
    notifier = FallbackNotifier(web, tmp_path, {"FALLBACK_AFTER": "1", "FALLBACK_COOLDOWN_S": "600"}, clock=clock)
    await notifier.post("C1", "브리핑", key="k-exp", expires=expires)
    web.fail = False
    clock.now = datetime(2026, 12, 27, 19, 31, tzinfo=KST)
    await notifier.post("C1", "브리핑", key="k-exp", expires=expires)       # → expired
    assert notifier.entries[0]["status"] == "expired"
    # 폴백 모드(쿨다운 중) 라서 blocked 분기로 가는 상황에서도 이미 expired 된 키는 되살아나지 않는다
    notifier.state["fallback_active"] = True
    notifier.state["next_probe_at"] = (clock.now + timedelta(seconds=600)).isoformat()
    notifier._save_state()
    r = await notifier.post("C1", "브리핑", key="k-exp", expires=expires)
    assert r.get("skipped") is True and len(notifier.entries) == 1 and web.posts == []
    assert notifier.entries[0]["status"] == "expired"
