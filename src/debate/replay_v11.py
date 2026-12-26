"""v11 통합 E2E 리플레이 — v10 리포트(39항목) 위에 통합 출근 브리핑 자동 배선 검증을 얹는다.

  ① 자동 배선: DIGEST_BRIEFING=1 · 나이트 로깅 08:00(→실제 20:00) 출근 60분 전(19:00)에
     daily_digest 통합 브리핑이 Slack Block Kit blocks + 평문 text 로 한 번 게시되고,
     job key 는 기존과 같은 `briefing:날짜:교대`, 메시지 ID 는 키 해시(metadata/client_msg_id).
  ② 중복 방지: 같은 창에서 다시 틱, 데몬 재시작 뒤 틱 → 게시·시도 1회 그대로.
  ③ 조용한 시간(v5): 23:00~07:30 조용한 시간 안의 07:00 데이 출근 브리핑(P0)은 통과, P1 알림은 보류.
  ④ Slack 장애 폴백 → 복구: 실패한 통합 브리핑이 blocks·Markdown 폴백과 함께 로컬 보관되고,
     복구 뒤 같은 메시지 ID·같은 blocks 로 전달(중복 0).
  ⑤ 게시 응답 유실(불명) → 재시작 → 이력 대조: 재전송 없이 delivered(중복 0).
  ⑥ 스냅샷 손상 → 기존 출근 브리핑으로 안전 폴백, 같은 job key 유지·중복 0.
  ⑦ 캘린더 조회 실패 → 스냅샷이 있어도 자동 발송하지 않음(오래된 스냅샷으로 발송 금지).
  ⑧ lease(v9): 다른 주체가 살아 있는 임대를 쥐면 건너뛰고, 비운 뒤에만 잡힌다.
  ⑨ 기본값(DIGEST_BRIEFING 미설정)은 기존 `*출근 브리핑*` 그대로(하위 호환).

외부 요청 0회 · 유료 호출 0회. 결과는 replay-v11-report.json / .md 로 저장한다.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import daily_digest, lease, notify, replay_v10
from .jarvis import Daemon, Demo
from .replay import KST, _at

DAY = datetime(2026, 12, 27, 0, 0, tzinfo=KST)
NIGHT_KEY = "briefing:2026-12-27:나이트"
DAY_KEY = "briefing:2026-12-28:데이"
DIGEST_TITLE = "출근 60분 전 통합 브리핑"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _fresh(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    return path


class _Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _DigestWeb:
    """Slack 스텁 — blocks·client_msg_id·metadata 를 기록한다. fail=True 면 게시가 실패한다."""

    def __init__(self, *, fail: bool = False, timeout: bool = False, history_fail: bool = False):
        self.fail = fail
        self.timeout = timeout
        self.history_fail = history_fail
        self.attempts: list[dict] = []
        self.posts: list[dict] = []

    async def _call(self, method, params):
        if method == "conversations.history":
            return {"ok": True, "messages": [], "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(method)

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, blocks=None):
        self.attempts.append({"text": text, "thread_ts": thread_ts, "client_msg_id": client_msg_id,
                              "metadata": metadata, "blocks": blocks})
        if self.fail:
            raise RuntimeError("Slack 503 service unavailable")
        ts = f"{8000 + len(self.posts)}.{len(self.attempts)}"
        self.posts.append({"ts": ts, "channel": channel, "text": text, "thread_ts": thread_ts,
                           "client_msg_id": client_msg_id, "metadata": metadata, "blocks": blocks})
        if self.timeout:
            raise TimeoutError("read timed out")
        return {"ok": True, "ts": ts}

    async def history(self, channel, *, limit=50, oldest=None):
        if self.history_fail:
            raise RuntimeError("history lookup unavailable")
        return [{"ts": p["ts"], "text": p["text"], "metadata": p["metadata"]}
                for p in self.posts if p["channel"] == channel][-limit:]


class _Calendar:
    def __init__(self, rows=None, error: Exception | None = None):
        self.rows = rows or []
        self.error = error

    async def events(self, start, end):
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"id": summary, "updated": "v1", "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _night_rows() -> list[dict]:
    start = datetime(2026, 12, 27, 8, 0, tzinfo=KST)          # 로깅 08:00 → 실제 20:00
    return [_row("나이트", start, 24)]


def _day_28_rows() -> list[dict]:
    return [_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 1)]


def _env(**extra) -> dict:
    env = {"OLDEST": "0", "WATCH_SLACK": "1", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
           "EXECUTION_MODE": "local", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
           "DIGEST_BRIEFING": "1", "BRIEFING_MINUTES": "60", "FALLBACK_AFTER": "5",
           "FALLBACK_COOLDOWN_S": "300"}
    env.update(extra)
    return env


def _cards() -> dict:
    return dict(daily_digest.SAMPLE_CARDS, as_of=_at(7, 0).isoformat())


def _write_cards(root: Path) -> None:
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "cards.json").write_text(json.dumps(_cards(), ensure_ascii=False), encoding="utf8")


def _digest_posts(web: _DigestWeb) -> list[dict]:
    return [p for p in web.posts if DIGEST_TITLE in p["text"]]


def _digest_attempts(web: _DigestWeb) -> list[dict]:
    return [a for a in web.attempts if DIGEST_TITLE in a["text"]]


def _block_text(post: dict) -> str:
    return "\n".join(b.get("text", {}).get("text", "") for b in (post.get("blocks") or [])[1:])


async def _wiring_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    root = _fresh(report_dir / "wiring")
    _write_cards(root)
    web = _DigestWeb()
    now = _at(19, 0)
    clock = _Clock(now)
    env = _env(QUIET_AUTO="1")
    app = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()

    posts = _digest_posts(web)
    expected_id = hashlib.sha256(f"key|{NIGHT_KEY}".encode()).hexdigest()[:12]
    block_text = _block_text(posts[0]) if posts else ""
    wiring_ok = (
        len(posts) == 1 and len(web.attempts) == 1
        and posts[0]["text"].startswith("나이트 출근 60분 전 통합 브리핑 · 12/27 20:00 KST")
        and posts[0]["blocks"] and posts[0]["blocks"][0]["type"] == "header"
        and all(b["type"] == "section" and len(b["text"]["text"]) <= daily_digest.SLACK_SECTION_LIMIT
                for b in posts[0]["blocks"][1:])
        and "나이트 12/27 20:00~12/28 08:00 KST" in block_text
        and "출근까지 1시간 0분" in block_text
        and "로깅 08:00 → 실제 20:00 보정" in block_text
        and "샘플카드A · 412,000원 / 500,000원 (82.4%)" in block_text
        and "출근까지" in posts[0]["text"] and "# 나이트 출근 60분 전" not in posts[0]["text"]
        and (posts[0]["metadata"] or {}).get("event_payload", {}).get("id") == expected_id
        and bool(posts[0]["client_msg_id"])
        and NIGHT_KEY in app.state["done"] and app.state["jobs"] == {}
    )
    wiring_detail = (f"게시 {len(posts)}건 · blocks {len(posts[0]['blocks']) if posts else 0}개 · "
                     f"메시지 ID {expected_id} · key done {NIGHT_KEY in app.state['done']}")

    # ② 같은 창에서 다시 틱 → 0건 추가
    clock.now = now + timedelta(minutes=10)
    await app.tick()
    after_retick = (len(_digest_attempts(web)), len(_digest_posts(web)))
    # 재시작(같은 state) 뒤 틱 → 0건 추가
    clock.now = now + timedelta(minutes=20)
    app2 = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app2.tick()
    dedupe_ok = (
        after_retick == (1, 1) and len(_digest_attempts(web)) == 1 and len(_digest_posts(web)) == 1
        and app2.state["done"].count(NIGHT_KEY) == 1
        and posts[0]["metadata"] == web.posts[0]["metadata"]
    )
    dedupe_detail = (f"재틱 뒤 시도/게시 {after_retick[0]}/{after_retick[1]} · "
                     f"재시작 뒤 시도/게시 {len(_digest_attempts(web))}/{len(_digest_posts(web))} · "
                     f"done 횟수 {app2.state['done'].count(NIGHT_KEY)}")

    assertions = [
        {"name": "v11 자동 배선 — 19:00 나이트 출근 60분 전 통합 브리핑 1건(blocks + 평문 text · 키 해시 메시지 ID)",
         "ok": wiring_ok, "detail": wiring_detail},
        {"name": "v11 중복 방지 — 같은 창 재틱·데몬 재시작 뒤에도 시도 1·게시 1(같은 메시지 ID)",
         "ok": dedupe_ok, "detail": dedupe_detail},
    ]
    detail = {"posts": len(web.posts), "blocks": len(posts[0]["blocks"]) if posts else 0,
              "message_id": expected_id, "title": posts[0]["text"].splitlines()[0] if posts else None}
    return assertions, detail


async def _quiet_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """③ v5 조용한 시간(23:00~07:30) 안의 07:00 — 통합 브리핑 P0 는 통과, P1 은 보류."""
    root = _fresh(report_dir / "quiet")
    _write_cards(root)
    web = _DigestWeb()
    clock = _Clock(datetime(2026, 12, 28, 7, 0, tzinfo=KST))
    env = _env(QUIET_START="23:00", QUIET_END="07:30", QUIET_AUTO="0")
    app = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_day_28_rows()), clock=clock)
    shifts = [(datetime(2026, 12, 28, 8, 0, tzinfo=KST), datetime(2026, 12, 28, 9, 0, tzinfo=KST), "데이")]
    quiet = notify.evaluate(clock.now, shifts, notify.quiet_config(env))
    app.state["jobs"]["api:replay:quota:1"] = dict(notice="api_alert", thread=None, level="quota", body="P1 경고")
    app.save()
    await app.tick()
    posts = _digest_posts(web)
    ok = (
        quiet == {"quiet": True, "allowed": {"P0"}, "reason": "quiet 23:00-07:30"}
        and len(posts) == 1 and posts[0]["text"].startswith("데이 출근 60분 전 통합 브리핑 · 12/28 08:00 KST")
        and app.state["jobs"]["api:replay:quota:1"].get("deferred") is True
        and DAY_KEY in app.state["done"]
    )
    detail = {"quiet": {"flag": quiet["quiet"], "allowed": sorted(quiet["allowed"]), "reason": quiet["reason"]},
              "posts": len(posts),
              "p1_deferred": app.state["jobs"]["api:replay:quota:1"].get("deferred")}
    return [{"name": "v11 조용한 시간 — 07:00 데이 브리핑 P0 통과 · 같은 시각 P1 알림은 보류(v5)",
             "ok": ok, "detail": f"quiet={quiet['reason']} · 게시 {len(posts)}건 · P1 보류 "
                                 f"{detail['p1_deferred']}"}], detail


async def _fallback_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """④ Slack 장애 → blocks·Markdown 폴백 보관 → 복구 뒤 같은 ID·같은 blocks 로 전달."""
    root = _fresh(report_dir / "fallback")
    _write_cards(root)
    web = _DigestWeb(fail=True)
    clock = _Clock(_at(19, 0))
    env = _env(FALLBACK_AFTER="2")            # 기본값: 실패 2회(첫 실패 + 같은 틱 flush 재시도) → 폴백 모드
    app = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()

    entries = app.notifier.entries
    summary_dir = root / "logs" / "fallback"
    summary = (summary_dir / "fallback-2026-12-27.md").read_text(encoding="utf8") if summary_dir.is_dir() else ""
    emails = sorted(summary_dir.glob("email-*.eml"))
    email_text = emails[0].read_text(encoding="utf8") if emails else ""
    first = _digest_attempts(web)[0] if _digest_attempts(web) else {}
    queued_ok = (
        len(_digest_attempts(web)) == 2 and len(_digest_posts(web)) == 0 and app.notifier.status()["fallback_active"]
        and len(entries) == 1 and entries[0].get("status") == "queued"
        and bool(entries[0].get("blocks")) and entries[0]["blocks"] == first.get("blocks")
        and "## 카드·고정비" in (entries[0].get("fallback_text") or "")
        and "출근 60분 전 통합 브리핑" in summary and "## 카드·고정비" in email_text
        and NIGHT_KEY in app.state["done"]
    )
    queued_detail = (f"시도 {len(_digest_attempts(web))}회(첫 실패+같은 틱 재시도) · 큐 {len(entries)}건 · blocks 보관 "
                     f"{bool(entries[0].get('blocks')) if entries else False} · 이메일 초안 {len(emails)}건")

    web.fail = False
    clock.now = _at(19, 6)
    await app.tick()
    delivered = _digest_posts(web)
    recovered_ok = (
        len(delivered) == 1 and app.notifier.status()["queued"] == 0
        and delivered[0]["blocks"] == first.get("blocks")
        and delivered[0]["client_msg_id"] == first.get("client_msg_id")
        and delivered[0]["metadata"] == first.get("metadata")
        and len(_digest_attempts(web)) == 3
    )
    recovered_detail = (f"복구 뒤 게시 {len(delivered)}건 · blocks 일치 "
                        f"{bool(delivered) and delivered[0]['blocks'] == first.get('blocks')} · "
                        f"메시지 ID 일치 {bool(delivered) and delivered[0]['metadata'] == first.get('metadata')} · "
                        f"시도 합계 {len(_digest_attempts(web))}회")
    return [
        {"name": "v11 장애 폴백 — Slack 503 이어도 통합 브리핑이 blocks·Markdown 과 함께 로컬 보관",
         "ok": queued_ok, "detail": queued_detail},
        {"name": "v11 폴백 복구 — 같은 메시지 ID·같은 blocks 로 1건 전달(중복 0)",
         "ok": recovered_ok, "detail": recovered_detail},
    ], {"queued": len(entries), "emails": len(emails)}


async def _ambiguous_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """⑤ 게시 응답 유실(불명) → 재시작 → 채널 이력 대조 → 재전송 없이 delivered."""
    root = _fresh(report_dir / "ambiguous")
    _write_cards(root)
    web = _DigestWeb(timeout=True, history_fail=True)      # 응답 유실 + 그 순간 이력 조회도 불가 → unknown
    clock = _Clock(_at(19, 0))
    env = _env()
    app = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    st1 = app.notifier.status()
    first = _digest_attempts(web)[0] if _digest_attempts(web) else {}

    clock.now = _at(19, 10)
    web.timeout = False
    web.history_fail = False
    app2 = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    before = app2.notifier.entries[0].get("blocks") if app2.notifier.entries else None
    await app2.tick()
    st2 = app2.notifier.status()
    ok = (
        # 응답만 유실됐지 Slack 에는 글 1건이 들어갔다 — 불명으로 두고 바로 재전송하지 않는다.
        st1["ambiguous"] == 1 and len(_digest_attempts(web)) == 1 and len(_digest_posts(web)) == 1
        and st2["ambiguous"] == 0 and st2["delivered"] == 1
        and len(_digest_attempts(web)) == 1 and len(_digest_posts(web)) == 1
        and before == first.get("blocks") and _digest_posts(web)[0]["blocks"] == first.get("blocks")
    )
    detail = (f"불명 {st1['ambiguous']} → 재시작 뒤 ambiguous {st2['ambiguous']}·delivered {st2['delivered']} · "
              f"시도 {len(_digest_attempts(web))}회(재전송 0) · 게시 {len(_digest_posts(web))}건")
    return [{"name": "v11 불명 게시 — 응답 유실→재시작→이력 대조로 재전송 없이 delivered(중복 0, blocks 유지)",
             "ok": ok, "detail": detail}], {"attempts": len(_digest_attempts(web))}


async def _corrupt_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """⑥ 카드 스냅샷 손상 → 기존 출근 브리핑 폴백, 같은 job key·중복 0."""
    root = _fresh(report_dir / "corrupt-snapshot")
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "cards.json").write_text('{"cards": [{"name": "C", "spend": "많음"}]}', encoding="utf8")
    web = _DigestWeb()
    clock = _Clock(_at(19, 0))
    app = Daemon(root, web, Demo(), _env(), True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    clock.now = _at(19, 5)
    await app.tick()
    ok = (
        len(web.posts) == 1 and web.posts[0]["text"].startswith("*출근 브리핑*")
        and "통합 브리핑 입력 오류" in web.posts[0]["text"] and "cards[0].spend" in web.posts[0]["text"]
        and web.posts[0]["blocks"] is None and NIGHT_KEY in app.state["done"]
        and len(_digest_posts(web)) == 0
    )
    detail = f"게시 {len(web.posts)}건 · 폴백 {web.posts[0]['text'].startswith('*출근 브리핑*') if web.posts else False} · key {NIGHT_KEY}"
    return [{"name": "v11 스냅샷 손상 — 기존 출근 브리핑으로 안전 폴백 · 같은 job key 유지·중복 0",
             "ok": ok, "detail": detail}], {"posts": len(web.posts)}


async def _calendar_failure_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """⑦ 캘린더 조회 실패 → 스냅샷이 있어도 자동 발송하지 않는다."""
    root = _fresh(report_dir / "calendar-failure")
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "calendar.json").write_text(json.dumps(_night_rows(), ensure_ascii=False), encoding="utf8")
    web = _DigestWeb()
    clock = _Clock(_at(19, 0))
    app = Daemon(root, web, Demo(), _env(), True, calendar_source=_Calendar(error=RuntimeError("gog timeout")),
                 clock=clock)
    raised = False
    try:
        await app.tick()
    except RuntimeError:
        raised = True
    ok = raised and web.posts == [] and app.state["done"] == [] and NIGHT_KEY not in app.state["jobs"]
    detail = f"tick 오류 {raised} · 게시 {len(web.posts)}건 · done {len(app.state['done'])}건"
    return [{"name": "v11 캘린더 조회 실패 — 오래된 스냅샷으로 자동 발송하지 않음(기다렸다 다음 틱)",
             "ok": ok, "detail": detail}], {"posts": len(web.posts)}


def _lease_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """⑧ v9 lease — 다른 주체가 임대를 쥐고 있으면 skip, 비운 뒤에만 잡힌다."""
    root = _fresh(report_dir / "lease")
    root.mkdir(parents=True, exist_ok=True)
    token = lease.acquire(root, "pc", 900, now_epoch=1000.0)
    blocked = lease.acquire(root, "cloud", 900, now_epoch=1001.0)
    renewed = lease.renew(root, "pc", token, 900, now_epoch=1100.0) if token else False
    released = lease.release(root, "pc", token) if token else False
    token2 = lease.acquire(root, "cloud", 900, now_epoch=1101.0)
    ok = bool(token) and blocked is None and renewed and released and bool(token2)
    detail = f"pc 획득 {bool(token)} · cloud 차단 {blocked is None} · 갱신 {renewed} · 해제 {released} · cloud 획득 {bool(token2)}"
    return [{"name": "v11 lease 호환 — 살아 있는 임대 동안 다른 주체 skip · 해제 뒤에만 새 주체 획득",
             "ok": ok, "detail": detail}], {"blocked": blocked is None}


async def _default_off_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """⑨ DIGEST_BRIEFING 미설정(기본) → 기존 `*출근 브리핑*` 그대로."""
    root = _fresh(report_dir / "default-off")
    _write_cards(root)
    web = _DigestWeb()
    clock = _Clock(_at(19, 0))
    env = _env()
    env.pop("DIGEST_BRIEFING")
    app = Daemon(root, web, Demo(), env, True, calendar_source=_Calendar(_night_rows()), clock=clock)
    await app.tick()
    ok = (len(web.posts) == 1 and web.posts[0]["text"].startswith("*출근 브리핑*")
          and web.posts[0]["blocks"] is None and NIGHT_KEY in app.state["done"])
    return [{"name": "v11 기본 off 호환 — DIGEST_BRIEFING 미설정이면 기존 출근 브리핑 그대로",
             "ok": ok, "detail": f"게시 {len(web.posts)}건 · 기존 브리핑 {web.posts[0]['text'].startswith('*출근 브리핑*') if web.posts else False}"}], {}


def _usage_rows(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        if line.strip():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
    return rows


async def run_replay_v11(out_dir: Path | str | None = None) -> dict:
    """v11 통합 E2E — v10 리포트(39) + v11 자동 배선 검증. 리포트를 out_dir 에 쓰고 dict 를 돌려준다."""
    report_dir = Path(out_dir) if out_dir else Path("reports") / f"replay-v11-{DAY.date().isoformat()}"
    report_dir.mkdir(parents=True, exist_ok=True)

    import httpx

    net = {"blocked": 0}
    original_send = httpx.AsyncClient.send

    async def blocked_send(self, request, *args, **kwargs):
        net["blocked"] += 1
        raise RuntimeError(f"external network call blocked in replay-v11: {request.method} {request.url}")

    httpx.AsyncClient.send = blocked_send
    try:
        base = await replay_v10.run_replay_v10(_fresh(report_dir / "base-v10"))

        details: dict = {}
        v11_assertions: list[dict] = []
        for scenario in (_wiring_scenario, _quiet_scenario, _fallback_scenario, _ambiguous_scenario,
                         _corrupt_scenario, _calendar_failure_scenario, _default_off_scenario):
            asserts, detail = await scenario(report_dir)
            v11_assertions += asserts
            details[scenario.__name__.strip("_")] = detail
        assert_s, detail_l = _lease_scenario(report_dir)
        v11_assertions += assert_s
        details["lease_scenario"] = detail_l

        # 시나리오 로그(모델 호출이 있었다면 여기에 남는다)와 v10 실측값을 합쳐 최종 판정을 계산한다.
        scenario_rows: list[dict] = []
        for log_path in sorted(report_dir.glob("*/logs/token_usage.jsonl")):
            scenario_rows += _usage_rows(log_path)
        v11_paid = sum(1 for r in scenario_rows if Decimal(str(r.get("usd") or "0")) > 0)
        v11_usd = sum((Decimal(str(r.get("usd") or "0")) for r in scenario_rows), Decimal(0))
        v10_usage_rows = int(base.get("usage_log_rows") or 0)
        v10_paid = int(base.get("paid_model_calls") or 0)
        v10_usd = Decimal(str(base.get("total_usd") or "0"))
        v10_ok = bool(base["result"]["ok"])
        no_paid_ok = (
            net["blocked"] == 0 and v11_paid == 0 and v11_usd == 0
            and v10_paid == 0 and v10_usd == 0 and v10_usage_rows > 0 and v10_ok
        )
        v11_assertions.append({
            "name": "v11 전체 시나리오 종료 후 판정 — 외부 요청 0 · 유료 호출 0(사용 로그 실측)",
            "ok": no_paid_ok,
            "detail": (f"차단된 외부 HTTP {net['blocked']}회 · v11 시나리오 로그 {len(scenario_rows)}행(유료 {v11_paid}행, "
                       f"USD {v11_usd}) · v10 사용 로그 {v10_usage_rows}행(유료 {v10_paid}행, USD {v10_usd})"),
        })
    finally:
        httpx.AsyncClient.send = original_send

    v10_total = int(base["result"]["total"])
    v10_passed = int(base["result"]["passed"])
    passed = v10_passed + sum(1 for a in v11_assertions if a["ok"])
    total = v10_total + len(v11_assertions)
    report = {
        "schema": 1, "day": DAY.date().isoformat(), "generated_at": datetime.now(KST).isoformat(),
        "result": {"ok": passed == total and v10_ok, "passed": passed, "total": total},
        "base_v10": {"ok": v10_ok, "passed": v10_passed, "total": v10_total,
                     "files": base.get("files") or {}},
        "v11_result": {"ok": all(a["ok"] for a in v11_assertions),
                       "passed": sum(1 for a in v11_assertions if a["ok"]), "total": len(v11_assertions)},
        "external_requests_blocked": net["blocked"] + int(base.get("external_requests_blocked") or 0),
        "paid_model_calls": v11_paid + v10_paid,
        "usage_log_rows": len(scenario_rows) + v10_usage_rows,
        "total_usd": str(v11_usd + v10_usd),
        "assertions": v11_assertions,
        "base_v10_assertions": base.get("assertions") or [],
        "details": details,
        "files": {"json": str(report_dir / "replay-v11-report.json"),
                  "markdown": str(report_dir / "replay-v11-report.md")},
    }
    Path(report["files"]["json"]).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf8")
    Path(report["files"]["markdown"]).write_text(render_markdown(report), encoding="utf8")
    return report


def render_markdown(report: dict) -> str:
    res = report["result"]
    v11 = report["v11_result"]
    base = report["base_v10"]
    lines = [
        f"# Jarvis v11 통합 E2E 리플레이 리포트 — {report['day']} (KST)",
        "",
        f"- 생성: {report['generated_at']}",
        f"- 결과: **{'통과' if res['ok'] else '실패'} {res['passed']} / {res['total']}** "
        f"(v10 리포트 {base['passed']}/{base['total']} + v11 자동 배선 검증 {v11['passed']}/{v11['total']})",
        f"- 차단된 외부 HTTP {report['external_requests_blocked']}회 · 유료 모델 호출 {report['paid_model_calls']}회"
        f"(사용 로그 {report['usage_log_rows']}행 실측) · USD {report['total_usd']}",
        f"- v10 리포트: {base['files'].get('markdown')}",
        "",
        "## v11 자동 배선 검증 항목",
    ]
    for a in report["assertions"]:
        mark = "✓" if a["ok"] else "✗"
        extra = f" — {a['detail']}" if a.get("detail") else ""
        lines.append(f"- [{mark}] {a['name']}{extra}")
    lines += ["", "## v10 통합 리포트 검증 항목"]
    for a in report.get("base_v10_assertions") or []:
        mark = "✓" if a["ok"] else "✗"
        lines.append(f"- [{mark}] {a['name']}")
    if report.get("details"):
        lines += ["", "## 상세", "", f"- `{json.dumps(report['details'], ensure_ascii=False, default=str)}`"]
    return "\n".join(lines) + "\n"
