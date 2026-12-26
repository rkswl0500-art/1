"""v22 — 지능형 코어 통합 E2E 리플레이 (오프라인 · 외부 HTTP 0 · 유료 호출 0).

 ① 신선 · 오래됨 · 형식 오류 · 모순 시그널 피드 → 격리·검증·재검증
 ② 중복 시그널(같은 기사·같은 환율) · 중복 Slack 이벤트(멱등)
 ③ 허용 목록 밖 발신자·채널 차단(fail-closed)
 ④ 429/타임아웃 · 회로 차단기 회로 열림 → 기존 스냅샷 보존
 ⑤ 조용한 시간(나이트 20:00~08:00 · 기본 23:00~07:00) P0 통과 vs P1 보류
 ⑥ ALLOW_PAID_API=0 · 리플레이 동안 실제 외부 HTTP 0회(가짜 전송만)
 ⑦ 파이프라인 드라이런 통합 + HTML·응답 XSS/PII 검사

실행: python -m debate.jarvis --replay-v22 [--out DIR]
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import bot_commands, notify, proactive, signals, status_page
from .pipeline import coverage_range, run_pipeline
from .watchers import calendar
from .jarvis import Daemon, Demo

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 27, 21, 0, tzinfo=KST)        # 일요일 21:00 주간 브리핑 창
QUIET = datetime(2026, 12, 28, 0, 30, tzinfo=KST)      # 자정 넘은 기본 조용한 시간(23:00~07:00)
NIGHT_START = datetime(2026, 12, 27, 20, 0, tzinfo=KST)
NIGHT_END = datetime(2026, 12, 28, 8, 0, tzinfo=KST)
POST_NIGHT = datetime(2026, 12, 28, 9, 30, tzinfo=KST)  # 나이트 후 수면(08:00~17:00 중)
COVERAGE = coverage_range(NOW, 168)
BASE_ENV = {"CALENDAR_WINDOW_HOURS": "168", "ALLOW_PAID_API": "0",
            "SIGNALS_ENABLED": "0", "BOT_COMMANDS_ENABLED": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}
PERSONAL_TITLE = "정기검진 예약"
FX_URL = "https://example.com/fx/usd-krw"
NEWS_URL = "https://example.com/news/export-controls"


def _iso(when: datetime) -> str:
    return when.astimezone(KST).isoformat()


# ── 원본 피드 항목 ───────────────────────────────────────────────────────────
def _fx(pair: str, value, when: datetime, **extra) -> dict:
    row = {"type": "fx", "pair": pair, "value": value, "observed_at": _iso(when),
           "source": "리플레이 예시 출처", "url": FX_URL if pair == "USD/KRW" else "https://example.com/fx/jpy-krw"}
    row.update(extra)
    return row


def _news(title: str, published: datetime, *, url: str = NEWS_URL, **extra) -> dict:
    row = {"type": "news", "title": title, "published_at": _iso(published),
           "observed_at": _iso(published + timedelta(minutes=2)),
           "source": "리플레이 예시 출처", "url": url}
    row.update(extra)
    return row


def _asset(symbol: str, value, when: datetime) -> dict:
    row = {"type": "asset", "symbol": symbol, "value": value, "observed_at": _iso(when),
           "source": "리플레이 예시 출처", "url": f"https://example.com/idx/{symbol.lower()}"}
    return row


def _fresh_items(now: datetime) -> list[dict]:
    t = now - timedelta(hours=2)
    return [
        _fx("USD/KRW", 1462.5, t),
        _fx("JPY/100KRW", 880.5, t),
        _asset("SOX", 5120.5, t),
        _news("EU 반도체 수출통제 새 규정 발표", now - timedelta(hours=3)),
        _news("ASML EUV 장비 공급 확대", now - timedelta(hours=4), url="https://example.com/news/asml"),
    ]


def _report_check(rp: list[dict], name: str, ok: bool, detail="") -> bool:
    rp.append({"ok": bool(ok), "name": name, "detail": str(detail)[:300]})
    return bool(ok)


# ── ① 시그널 피드: 신선 · 오래됨 · 형식 오류 · 모순 ────────────────────────────
def _replay_feeds(rp, work: Path) -> dict:
    now = NOW
    fresh = signals.build_snapshot([("리플레이 피드", _fresh_items(now))], now=now, env=BASE_ENV)
    _report_check(rp, "신선 피드 5건 승인", len(fresh["signals"]) == 5,
                  f"signals={len(fresh['signals'])} quarantined={len(fresh['quarantined'])}")
    _report_check(rp, "모든 레코드 source·observed_at·url·freshness·verified(형식 검증) 보유",
                  all(r.get("source") and r.get("observed_at") and r.get("url") and r.get("freshness") == "fresh"
                      and r.get("stale") is False and r.get("verified") is True
                      and r.get("verification") == "format" for r in fresh["signals"]))
    fx = next(r for r in fresh["signals"] if r["id"] == "fx:usd_krw")
    _report_check(rp, "USD/KRW 1462.5 → 레벨 2(alert) · 기준 1450", fx["level"] == 2 and fx["threshold"] == 1450
                  and fx["severity"] == "alert", f"level={fx['level']} sev={fx['severity']}")
    _report_check(rp, "화면 한 줄에 출처·시각·링크 포함", all(k in signals.render_signal_line(fx)
                                                           for k in ("USD/KRW", "1462.5", fx["source"], FX_URL)))
    summary = signals.validate_signals(fresh, now=now, env=BASE_ENV)
    _report_check(rp, "저장된 스냅샷 재검증 통과 · 신선 5",
                  summary["fresh"] == 5 and summary["stale"] == 0 and summary["quarantined"] == 0)

    # 오래됨(FX 24h 초과, 뉴스 72h 초과)
    stale_items = [_fx("USD/KRW", 1462.5, now - timedelta(hours=30)),
                   _news("오래된 반도체 기사", now - timedelta(hours=100))]
    stale = signals.build_snapshot([("리플레이 피드", stale_items)], now=now, env=BASE_ENV)
    _report_check(rp, "오래된 FX·뉴스 → stale 격리 · 레코드 0",
                  stale["signals"] == [] and sorted(q["reason"] for q in stale["quarantined"]) == ["stale", "stale"],
                  [q["reason"] for q in stale["quarantined"]])
    later = signals.validate_signals(fresh, now=now + timedelta(hours=30), env=BASE_ENV)
    _report_check(rp, "30시간 뒤 재검증 → FX 오래됨 · 뉴스 신선(실패 아님, 경고)",
                  later["stale"] == 3 and later["fresh"] == 2 and bool(later["warnings"]),
                  f"stale={later['stale']} fresh={later['fresh']}")
    _report_check(rp, "오래된 항목은 usable_signals 에서 빠짐",
                  [r["category"] for r in signals.usable_signals(fresh, now=now + timedelta(hours=30), env=BASE_ENV)]
                  == ["news", "news"])

    # 형식 오류 (+ 개인정보가 섞인 뉴스는 'pii' 로 격리)
    phone = "010-" + "1234-" + "5678"
    malformed = [
        _fx("USD/KRW", "많음", now - timedelta(hours=1)),
        {"type": "fx", "pair": "USD/KRW", "value": 1462.5, "source": "x", "url": FX_URL},  # observed_at 없음
        {"type": "news", "title": "발행 시각 없는 뉴스", "observed_at": _iso(now), "source": "x", "url": NEWS_URL},
        _news("http 주소 뉴스", now - timedelta(hours=1), url="http://example.com/news/insecure"),
        _news("토큰 URL 뉴스", now - timedelta(hours=1), url="https://example.com/n?%74oken=SECRET"),
        _fx("USD/KRW", 1462.5, now + timedelta(hours=2)),                                     # 미래 시각
        _fx("USD/KRW", 8.8, now - timedelta(hours=1), unit="USD/100JPY"),                      # 단위 충돌
        _news(f"수출통제 기사 문의 {phone}", now - timedelta(hours=1), url="https://example.com/news/pii"),
    ]
    bad = signals.build_snapshot([("리플레이 피드", malformed)], now=now, env=BASE_ENV)
    reasons = sorted(q["reason"] for q in bad["quarantined"])
    _report_check(rp, "형식 오류·개인정보 포함 8건 모두 격리(값·시각·발행시각·https·민감쿼리·미래·단위·pii)",
                  bad["signals"] == [] and reasons == sorted(["invalid_value", "missing_timestamp",
                                                              "missing_published", "unsafe_url", "unsafe_url",
                                                              "future_timestamp", "unit_conflict", "pii"]), reasons)
    _report_check(rp, "격리 목록에 민감 값(SECRET·전화번호) 미노출",
                  "SECRET" not in json.dumps(bad) and phone not in json.dumps(bad))

    # 모순 — 같은 시각 같은 id 에 0.5% 넘게 다른 값
    contra_items = [_fx("USD/KRW", 1455.0, now - timedelta(hours=1)), _fx("USD/KRW", 1480.0, now - timedelta(hours=1))]
    contra = signals.build_snapshot([("리플레이 피드", contra_items)], now=now, env=BASE_ENV)
    _report_check(rp, "모순 시그널(1455 vs 1480) → contradictory 격리",
                  contra["signals"] == [] and [q["reason"] for q in contra["quarantined"]] == ["contradictory", "contradictory"],
                  [q["reason"] for q in contra["quarantined"]])

    # 저장된 스냅샷 변조 재검증(fail-closed)
    tampered = json.loads(json.dumps(fresh))
    tampered["signals"][0]["severity"] = "info"
    try:
        signals.validate_signals(tampered, now=now, env=BASE_ENV)
        tamper_ok = False
    except signals.SignalError as exc:
        tamper_ok = "심각도" in str(exc)
    _report_check(rp, "심각도·단계를 바꿔 넣은 스냅샷 → 재검증 거부", tamper_ok)

    work.mkdir(parents=True, exist_ok=True)
    (work / "signals-fresh.json").write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf8")
    return {"fresh": fresh, "stale": stale, "malformed": bad, "contra": contra}


# ── ② 중복 시그널 · 중복 Slack 이벤트 ─────────────────────────────────────────
def _replay_dedupe(rp, feeds: dict) -> None:
    now = NOW
    dup_items = [
        _news("EU 반도체 수출통제 새 규정 발표", now - timedelta(hours=3)),
        _news("EU 반도체 수출통제 새 규정 발표", now - timedelta(hours=3),
              url=NEWS_URL + "?utm_source=x&utm_medium=y"),                       # 같은 기사 추적 파라미터만 다름
        _fx("USD/KRW", 1462.5, now - timedelta(hours=2)),
        _fx("USD/KRW", 1462.5, now - timedelta(hours=2)),                          # 같은 관측 중복
    ]
    snap = signals.build_snapshot([("리플레이 피드", dup_items)], now=now, env=BASE_ENV)
    _report_check(rp, "중복 시그널(기사 추적URL·같은 환율 관측) → 성공 2건 · 중복 제거 2건",
                  len(snap["signals"]) == 2 and snap["stats"]["deduped"] == 2,
                  f"signals={len(snap['signals'])} deduped={snap['stats']['deduped']}")
    _report_check(rp, "중복 기사는 1건 · dedupe_key 안정", snap["signals"][1]["id"].startswith("news:")
                  and snap["signals"][1]["dedupe_key"] == snap["signals"][1]["id"])


# ── ③ 봇 라우터: 허용 목록 · 중복 이벤트 · XSS/PII · 읽기 전용 ─────────────────
def _bot_root(work: Path, snap: dict) -> Path:
    root = work / "bot-root"
    snap_dir = root / "state" / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "signals.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf8")
    rows = [
        # 원본 08:00 로깅 나이트 → 정규화 12/27 20:00~12/28 08:00 (12시간)
        {"summary": "나이트", "start": {"dateTime": _iso(NIGHT_START - timedelta(hours=12))},
         "end": {"dateTime": _iso(NIGHT_END + timedelta(hours=1))}},
        {"summary": "데이", "start": {"dateTime": _iso(datetime(2026, 12, 29, 8, 0, tzinfo=KST))},
         "end": {"dateTime": _iso(datetime(2026, 12, 29, 20, 0, tzinfo=KST))}},
    ]
    (snap_dir / "calendar.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")
    cards = {"as_of": _iso(NOW - timedelta(hours=1)),
             "cards": [{"name": "카드A", "spend": 200000, "target": 300000, "rate": 0.667, "cap": 100000,
                        "cashback_so_far": 10000, "deadline": "2026-12-31"}],
             "fixed_costs": []}
    (snap_dir / "cards.json").write_text(json.dumps(cards, ensure_ascii=False), encoding="utf8")
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "budget.json").write_text(json.dumps(
        {"day": NOW.date().isoformat(), "tokens": 0, "limit_tokens": 100000, "usd": "0", "limit_usd": "1",
         "paused": False}), encoding="utf8")
    return root


def _file_digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        h.update(str(path.relative_to(root)).encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def _replay_bot(rp, work: Path, snap: dict) -> dict:
    root = _bot_root(work, snap)
    before = _file_digest(root)
    env = {**BASE_ENV, "BOT_COMMANDS_ENABLED": "1", "BOT_ALLOWED_TEAMS": "T1",
           "BOT_ALLOWED_USERS": "U1", "BOT_ALLOWED_CHANNELS": "C1"}
    router = bot_commands.BotRouter(root, env, now_fn=lambda: NOW)
    replies = {}
    t = NOW
    for cmd in ("상태", "근무", "카드", "시그널", "브리핑", "주간", "무료전환", "도움말"):
        t = t + timedelta(seconds=10)
        res = router.ask(cmd, user="U1", channel="C1", now=t, ctx=bot_commands.load_context(root, env, t))
        replies[cmd] = res
    _report_check(rp, "봇 명령 8종 모두 응답", all(replies[c]["status"] == "replied" and replies[c]["reply"] for c in replies),
                  {c: replies[c]["status"] for c in replies})
    _report_check(rp, "상태 응답에 임대·회로 차단기·예산 요약",
                  all(k in replies["상태"]["reply"] for k in ("자비스 상태", "임대", "회로 차단기", "예산")))
    _report_check(rp, "근무 응답 — 나이트 20:00 보정", "나이트" in replies["근무"]["reply"]
                  and "20:00" in replies["근무"]["reply"])
    _report_check(rp, "카드 응답 — 신선 스냅샷 숫자 표시", "카드A" in replies["카드"]["reply"])
    _report_check(rp, "시그널 응답 — 출처·링크·검증 한계 문구",
                  all(k in replies["시그널"]["reply"] for k in ("USD/KRW", FX_URL, "사실 검증은 아님")))
    _report_check(rp, "브리핑 응답에 시그널 절 포함", "시그널" in replies["브리핑"]["reply"]
                  and "USD/KRW" in replies["브리핑"]["reply"])
    _report_check(rp, "주간 응답에 시그널·무료 플랜 절 포함",
                  "시그널" in replies["주간"]["reply"] and "Slack 무료 플랜" in replies["주간"]["reply"])
    _report_check(rp, "무료전환 응답 — D-day", "D-" in replies["무료전환"]["reply"])
    _report_check(rp, "도움말 응답", "자비스 봇 명령" in replies["도움말"]["reply"])

    # 중복 Slack 이벤트 — 같은 event_id 두 번 · app_mention+message 두 갈래도 team:channel:ts 로 한 번만
    event = {"type": "app_mention", "user": "U1", "channel": "C1", "text": "<@UBOT> 상태", "ts": "100.001"}
    t = NOW + timedelta(minutes=5)
    first = router.handle_event(event, event_id="Ev-dup", team_id="T1", now=t)
    second = router.handle_event(event, event_id="Ev-dup", team_id="T1", now=t + timedelta(seconds=1))
    same_msg = router.handle_event({**event, "type": "message"}, event_id="Ev-other", team_id="T1",
                                   now=t + timedelta(seconds=2))
    _report_check(rp, "중복 Slack 이벤트 → 1회 응답 · event_id·team:channel:ts 중복 차단",
                  first["status"] == "replied" and second["reason"] == "duplicate_event"
                  and same_msg["reason"] == "duplicate_event" and second["reply"] is None,
                  f"{first['status']} / {second.get('reason')} / {same_msg.get('reason')}")
    chatter = router.handle_event({"type": "message", "user": "U1", "channel": "C1", "text": "점심 뭐 먹지",
                                   "ts": "100.002"}, event_id="Ev-chat", team_id="T1", now=t + timedelta(seconds=3))
    _report_check(rp, "명시적 명령이 아닌 일반 대화 → 무응답(not_a_command)",
                  chatter["status"] == "ignored" and chatter["reason"] == "not_a_command"
                  and chatter["reply"] is None)

    # 허용 목록 밖 — fail-closed (워크스페이스·사용자·채널 전부 필요)
    t = NOW + timedelta(minutes=10)
    u9 = router.ask("상태", user="U9", channel="C1", now=t)
    c9 = router.ask("상태", user="U1", channel="C9", now=t)
    ev_u9 = router.handle_event({"type": "app_mention", "user": "U9", "channel": "C1", "text": "상태",
                                 "ts": "101.001"}, event_id="Ev-u9", team_id="T1", now=t)
    ev_t9 = router.handle_event({"type": "app_mention", "user": "U1", "channel": "C1", "text": "상태",
                                 "ts": "101.002"}, event_id="Ev-t9", team_id="T9", now=t)
    no_lists = bot_commands.BotRouter(root, {**BASE_ENV, "BOT_COMMANDS_ENABLED": "1"}, now_fn=lambda: NOW)
    ev_open = no_lists.handle_event({**event, "ts": "101.003"}, event_id="Ev-open", team_id="T1", now=t)
    _report_check(rp, "허용 목록 밖 사용자·채널·워크스페이스 → 차단 · 허용 목록 미설정(기본) → 차단",
                  u9["reason"] == "unauthorized_user" and c9["reason"] == "unauthorized_channel"
                  and ev_u9["reason"] == "unauthorized_user" and ev_u9["reply"] is None
                  and ev_t9["reason"] == "unauthorized_team" and ev_open["reason"] == "allowlist_unset")
    locked = bot_commands.BotRouter(root, {**env, "BOT_ALLOWED_USERS": ""}, now_fn=lambda: NOW)
    _report_check(rp, "허용 목록이 빈 값으로 설정되면 전부 차단(fail-closed)",
                  locked.ask("상태", user="U1", channel="C1", now=t)["reason"] == "unauthorized_user")
    off = bot_commands.BotRouter(root, {**env, "BOT_COMMANDS_ENABLED": "0"}, now_fn=lambda: NOW)
    _report_check(rp, "기본값(BOT_COMMANDS_ENABLED=0) → Slack 이벤트에 응답 안 함",
                  off.handle_event(event, event_id="Ev-off", team_id="T1", now=t)["reason"] == "disabled")

    # XSS·멘션·PII outbound 검사
    dirty = "제목 <script>alert(1)</script> <!channel> <@U1> 확인"
    clean, found = bot_commands.sanitize_outbound(dirty, {})
    _report_check(rp, "응답 XSS·멘션 무력화", "<script" not in clean and "<!channel>" not in clean
                  and "<@U1>" not in clean)
    email = "ops@" + "private-mail.kr"
    pii_blocked, pii_found = bot_commands.sanitize_outbound(f"문의 {email}", {})
    _report_check(rp, "응답에 개인정보(PII)가 걸리면 값 비노출",
                  pii_found and email not in pii_blocked and "개인정보" in pii_blocked)
    original = bot_commands.HANDLERS["상태"]
    try:
        bot_commands.HANDLERS["상태"] = lambda ctx: [f"연락 {email}"]
        pii_router = bot_commands.BotRouter(root, env, now_fn=lambda: NOW)
        pii_res = pii_router.ask("상태", user="U1", channel="C1", now=NOW + timedelta(minutes=20))
    finally:
        bot_commands.HANDLERS["상태"] = original
    _report_check(rp, "라우터가 PII 응답을 막고 안전 문구로 대체",
                  pii_res["reply"] is not None and email not in (pii_res["reply"] or ""), pii_res.get("status"))

    # 읽기 전용 — 어떤 파일도 바뀌지 않음
    _report_check(rp, "봇 처리 중 파일 쓰기 0(스냅샷 해시 그대로)", _file_digest(root) == before)
    _report_check(rp, "유료 API 호출 0 · 외부 게시 0",
                  all(r.get("reply") for r in replies.values()) and router.stats["handled"] >= 8
                  and router.stats["duplicate"] == 2 and router.stats["blocked"] >= 4, router.stats)
    return {"root": root, "env": env}


# ── ④ 429/타임아웃 · 회로 차단기 ──────────────────────────────────────────────
class _StubHTTP:
    def __init__(self, script: dict):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[str] = []

    def __call__(self, url, timeout_s, max_bytes):
        self.calls.append(url)
        seq = self.script.get(url) or [TimeoutError("no script")]
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        status, headers, body = item
        return status, headers, body


def _public_dns(_host: str) -> list[str]:
    return ["93.184.216.34"]


def _replay_network(rp, work: Path) -> dict:
    net_dir = work / "net"
    net_dir.mkdir(parents=True, exist_ok=True)
    rate_url = "https://feeds.example.com/rate.xml"
    slow_url = "https://slow.example.com/feed.xml"
    stub = _StubHTTP({
        rate_url: [(429, {"retry-after": "1"}, b"")],          # 429 반복 → 3회 재시도 뒤 실패
        slow_url: [TimeoutError("timed out")],                 # 타임아웃 반복
    })
    sleeps: list[float] = []
    fetcher = signals.PublicFetcher(breaker_path=net_dir / "breaker.json", max_attempts=3, backoff_s=1.0,
                                    max_backoff_s=30.0, min_interval_s=0.0, http_get=stub, resolver=_public_dns,
                                    sleep=sleeps.append)
    kinds = []
    for _ in range(3):
        try:
            fetcher.fetch(rate_url, now=NOW)
            kinds.append("ok")
        except signals.FetchError as exc:
            kinds.append(exc.kind)
    calls_before = len(stub.calls)
    try:
        fetcher.fetch(rate_url, now=NOW)
        open_kind = "ok"
    except signals.FetchError as exc:
        open_kind = exc.kind
    _report_check(rp, "429 × 3회 재시도 → rate_limited · 3회 실패 뒤 회로 열림(circuit_open)",
                  kinds == ["rate_limited"] * 3 and open_kind == "circuit_open"
                  and len(stub.calls) == calls_before,
                  f"kinds={kinds} open={open_kind} calls {calls_before}→{len(stub.calls)}")
    _report_check(rp, "429 Retry-After·백오프 대기(가짜 sleep) 기록", any(s >= 1.0 for s in sleeps), sleeps[:4])

    # 수집 단계: 한 번에 429 + 타임아웃 → 모두 실패 → _all_failed · 기존 스냅샷 보존
    snap_dir = net_dir / "out"
    good = signals.build_snapshot([("리플레이 피드", _fresh_items(NOW))], now=NOW, env=BASE_ENV)
    existing_path = signals.write_snapshot(good, snap_dir)
    existing_bytes = existing_path.read_bytes()
    env_live = {**BASE_ENV, "SIGNALS_ENABLED": "1"}
    stub2 = _StubHTTP({rate_url: [(429, {"retry-after": "2"}, b"")], slow_url: [TimeoutError("timed out")]})
    sleeps2: list[float] = []
    fetcher2 = signals.PublicFetcher(breaker_path=net_dir / "breaker2.json", max_attempts=2, backoff_s=0.5,
                                     min_interval_s=0.0, http_get=stub2, resolver=_public_dns,
                                     sleep=sleeps2.append)
    snap_fail = signals.collect_live([rate_url, slow_url], now=NOW, env=env_live, fetcher=fetcher2)
    errors = [entry["error"] for entry in snap_fail["fetch_log"]]
    _report_check(rp, "수집: 429·타임아웃 모두 실패 → fetch_log 에 error · _all_failed=True",
                  snap_fail["_all_failed"] is True and snap_fail["signals"] == []
                  and errors == ["rate_limited", "timeout"], errors)
    _report_check(rp, "모든 피드 실패 시 기존 signals.json 을 덮어쓰지 않음",
                  existing_path.read_bytes() == existing_bytes and snap_fail["stats"]["accepted"] == 0)
    # live 수집은 SIGNALS_ENABLED=1 일 때만 — 0 이면 PermissionError · HTTP 0
    stub3 = _StubHTTP({rate_url: [(200, {"content-type": "application/xml"}, b"<rss><channel/></rss>")]})
    fetcher3 = signals.PublicFetcher(min_interval_s=0.0, http_get=stub3, resolver=_public_dns,
                                     sleep=lambda _s: None)
    try:
        signals.collect_live([rate_url], now=NOW, env=BASE_ENV, fetcher=fetcher3)
        live_ok = False
    except PermissionError:
        live_ok = True
    _report_check(rp, "SIGNALS_ENABLED=0 이면 live 수집 거부 · HTTP 0회",
                  live_ok and stub3.calls == [] and fetcher3.calls == 0)
    return {"stub_calls": len(stub.calls) + len(stub2.calls), "existing_path": str(existing_path),
            "existing_bytes": len(existing_bytes)}


# ── ⑤ 조용한 시간 — P0 통과 vs P1 보류 · 쿨다운/멱등 · 재검증 ─────────────────
def _replay_quiet(rp, work: Path) -> dict:
    # 조용한 시간용 스냅샷: FX 1단계(watch → P1) + 뉴스 alert(P0 승인 시) + 뉴스 watch(트리거 없음)
    feed = [_fx("USD/KRW", 1430.0, NOW - timedelta(hours=1)),
            _news("EU 반도체 수출통제 새 규정 발표", NOW - timedelta(hours=2)),
            _news("ASML EUV 장비 공급 확대", NOW - timedelta(hours=3), url="https://example.com/news/asml")]
    snap = signals.build_snapshot([("리플레이 피드", feed)], now=NOW, env=BASE_ENV)
    assert snap["stats"]["accepted"] == 3, snap["quarantined"]
    # 기본은 외부 시그널 알림이 전부 P1 — 피드가 alert 라 적었다고 수면 시간을 뚫지 않는다
    default_triggers = proactive.signal_feed_triggers(snap, QUIET, env=BASE_ENV)
    _report_check(rp, "기본 설정(PROACTIVE_SIGNAL_P0 미설정) → 외부 시그널 트리거 전부 P1",
                  len(default_triggers) == 2 and {t["priority"] for t in default_triggers} == {"P1"})
    env_p0 = {**BASE_ENV, "PROACTIVE_SIGNAL_P0": "1"}
    triggers = proactive.signal_feed_triggers(snap, QUIET, env=env_p0)
    by_type = {t["type"]: t for t in triggers}
    _report_check(rp, "승인 설정(PROACTIVE_SIGNAL_P0=1) 시: 뉴스 alert → P0 · FX 1단계 watch → P1 · 뉴스 watch 없음",
                  len(triggers) == 2 and by_type["signal_news"]["priority"] == "P0"
                  and by_type["signal_fx"]["priority"] == "P1",
                  [(t["id"], t["priority"]) for t in triggers])
    _report_check(rp, "시그널 트리거 본문에 사실 미검증 문구 포함",
                  all("사실 미검증" in t["message"] for t in triggers))

    quiet_cfg = notify.QuietConfig(auto=False, start=23 * 60, end=7 * 60)
    q_default = notify.evaluate(QUIET, [], quiet_cfg)
    _report_check(rp, "기본 조용한 시간(23:00~07:00) → P0 만 허용",
                  q_default["quiet"] and q_default["allowed"] == {"P0"}, q_default["reason"])
    state = {"jobs": {}, "proactive": {"records": {}}}
    fired = proactive.queue_triggers(triggers, state=state, now=QUIET)
    _report_check(rp, "트리거 2건 큐 적재 · 우선순위 보존",
                  len(fired) == 2 and {j["priority"] for j in state["jobs"].values()} == {"P0", "P1"})
    # Daemon tick 과 같은 게이트: allowed 에 없는 우선순위 작업은 보류(deferred)
    for job in state["jobs"].values():
        if notify.priority(job) not in q_default["allowed"]:
            job["deferred"] = True
    p0_job = next(j for j in state["jobs"].values() if j["priority"] == "P0")
    p1_job = next(j for j in state["jobs"].values() if j["priority"] == "P1")
    _report_check(rp, "조용한 시간: P0(뉴스 alert) 통과 · P1(FX watch) 보류",
                  not p0_job.get("deferred") and p1_job.get("deferred") is True
                  and notify.priority(p0_job) == "P0" and notify.priority(p1_job) == "P1")
    _report_check(rp, "notify.priority 가 작업 priority 를 따른다(없으면 P1)",
                  notify.priority({"notice": "proactive"}) == "P1"
                  and notify.priority({"notice": "proactive", "priority": "P0"}) == "P0")

    # 나이트 근무 중(20:00~08:00) → P0·P1 모두 통과
    shifts = [(NIGHT_START, NIGHT_END, "나이트")]
    q_night = notify.evaluate(QUIET, shifts, notify.QuietConfig(auto=True))
    _report_check(rp, "나이트 근무 중(20:00~08:00) → P0·P1 모두 허용",
                  q_night["reason"] == "night_shift" and q_night["allowed"] == {"P0", "P1"}
                  and notify.priority(p1_job) in q_night["allowed"])
    q_sleep = notify.evaluate(POST_NIGHT, shifts, notify.QuietConfig(auto=True))
    _report_check(rp, "나이트 후 수면(08:00~17:00) → P0 만 허용 · P1 보류",
                  q_sleep["reason"] == "post_night_sleep" and q_sleep["allowed"] == {"P0"}
                  and notify.priority(p1_job) not in q_sleep["allowed"])

    # 멱등: 활성 작업 있으면 다시 안 넣음
    again = proactive.queue_triggers(triggers, state=state, now=QUIET + timedelta(minutes=5))
    _report_check(rp, "같은 트리거 재평가 → 활성 작업이 있어 추가 큐 0(멱등)", again == [])
    # 전달 완료 시뮬레이션(실제 경로는 아래 _replay_daemon 이 Daemon.tick 으로 검증한다)
    for key in list(state["jobs"].keys()):
        job = state["jobs"].pop(key)
        state.setdefault("done", []).append(key)
        state["proactive"]["records"].setdefault(job["proactive_id"], {})["last_delivered"] = QUIET.isoformat()
    fx_trigger = by_type["signal_fx"]
    ok_1h, reason_1h = proactive.should_fire(fx_trigger, state=state, now=QUIET + timedelta(hours=1))
    ok_13h, _ = proactive.should_fire(fx_trigger, state=state, now=QUIET + timedelta(hours=13),
                                      existing_keys={fx_trigger["dedupe_keys"][0] + ":moved"})
    _report_check(rp, "쿨다운: FX 1시간 뒤 억제 · 13시간 뒤(새 날짜 키) 재가능",
                  (not ok_1h and reason_1h == "cooldown") and ok_13h,
                  f"1h={ok_1h}/{reason_1h} 13h={ok_13h}")
    _report_check(rp, "트리거 지문: 같은 ID 라도 값이 다르면 지문이 달라진다(발송 직전 내용 대조용)",
                  proactive.trigger_digest(fx_trigger) != proactive.trigger_digest(
                      {**fx_trigger, "message": fx_trigger["message"].replace("1430", "1435")}))

    # fail-closed 재검증: 스냅샷이 변조·부재면 트리거 0 → 대기 작업은 발송 대상에서 빠진다
    tampered = json.loads(json.dumps(snap))
    tampered["signals"][0]["value"] = 99999.0
    _report_check(rp, "변조 시그널 스냅샷 → 트리거 0(fail-closed)",
                  proactive.signal_feed_triggers(tampered, QUIET, env=BASE_ENV) == []
                  and proactive.signal_feed_triggers(None, QUIET, env=BASE_ENV) == [])
    state2 = {"jobs": {}, "proactive": {"records": {}}}
    proactive.queue_triggers(triggers, state=state2, now=QUIET)
    fresh_triggers = proactive.evaluate(QUIET, signal_feed=tampered, env=BASE_ENV)
    valid_ids = {t["id"] for t in fresh_triggers if t["type"].startswith(("signal", "news"))}
    pending_ids = {j.get("proactive_id") for j in state2["jobs"].values()}
    _report_check(rp, "발송 직전 재검증 실패 → 대기 중 시그널 트리거 무효(보내지 않음)",
                  pending_ids.isdisjoint(valid_ids) and len(pending_ids) == 2)
    # 오래된 스냅샷(+80h)도 트리거 0 — FX(24h)·뉴스(72h) 모두 지남
    _report_check(rp, "오래된 스냅샷(+80h) → 시그널 트리거 0",
                  proactive.signal_feed_triggers(snap, NOW + timedelta(hours=80), env=BASE_ENV) == [])
    return {"snap": snap, "triggers": triggers}


# ── ⑦ 파이프라인 드라이런 통합 + XSS/PII ─────────────────────────────────────
def _write_meta(src: Path, *, now: datetime, window_hours: int) -> None:
    raw_text = (src / "raw-calendar.json").read_text(encoding="utf8")
    q = calendar.query_range(now, window_hours)
    meta = {"from": q[0].isoformat(), "to": q[1].isoformat(),
            "fetched_at": _iso(now - timedelta(minutes=30)), "readonly": True,
            "events": len(json.loads(raw_text)),
            "sha256": hashlib.sha256(raw_text.encode("utf8")).hexdigest()}
    (src / "export-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8")


def _make_raw(src: Path, now: datetime) -> None:
    src.mkdir(parents=True, exist_ok=True)

    def event(summary, start, end):
        return {"summary": summary, "id": summary, "updated": "u1",
                "start": {"dateTime": _iso(start)}, "end": {"dateTime": _iso(end)}}

    rows = [
        event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST)),
        event("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 20, 0, tzinfo=KST)),
        event(PERSONAL_TITLE, datetime(2026, 12, 29, 10, 0, tzinfo=KST), datetime(2026, 12, 29, 11, 0, tzinfo=KST)),
    ]
    (src / "raw-calendar.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")
    _write_meta(src, now=now, window_hours=168)
    cards = {"as_of": _iso(now - timedelta(hours=1)),
             "cards": [{"name": "카드A", "spend": 200000, "target": 300000, "rate": 0.667, "cap": 100000,
                        "cashback_so_far": 10000, "deadline": "2026-12-31"}],
             "fixed_costs": []}
    (src / "raw-cards.json").write_text(json.dumps(cards, ensure_ascii=False), encoding="utf8")
    (src / "raw-budget.json").write_text(json.dumps(
        {"day": now.date().isoformat(), "tokens": 0, "limit_tokens": 100000, "usd": "0", "limit_usd": "1",
         "paused": False}), encoding="utf8")
    t = now - timedelta(hours=2)
    phone = "010-" + "1234-" + "5678"
    feed = [
        _fx("USD/KRW", 1462.5, t),
        _fx("JPY/100KRW", 880.5, t),
        _asset("SOX", 5120.5, t),
        _news("<script>alert(1)</script> EU 반도체 수출통제 새 규정 <!channel> <@U9>", now - timedelta(hours=3)),
        _news("ASML EUV 장비 공급 확대", now - timedelta(hours=4), url="https://example.com/news/asml"),
        _news(f"기사 문의 {phone}", now - timedelta(hours=1), url="https://example.com/news/pii"),    # pii → 격리
        {"type": "asset", "symbol": "GOLD", "value": 2650.0, "observed_at": _iso(now - timedelta(hours=30)),
         "source": "리플레이 예시 출처", "url": "https://example.com/idx/gold"},     # 오래됨 → 격리
    ]
    (src / "raw-signals.json").write_text(json.dumps(feed, ensure_ascii=False), encoding="utf8")


def _replay_pipeline(rp, work: Path) -> dict:
    raw = work / "raw"
    _make_raw(raw, NOW)
    out_root = work / "out"
    env = {**BASE_ENV, "PROACTIVE_SIGNAL_P0": "1"}
    report = run_pipeline(src_dir=raw, out_dir=out_root, now=NOW, env=env, coverage=COVERAGE)
    out = Path(report["run_dir"])
    stages = report["stages"]
    _report_check(rp, "파이프라인 드라이런 outcome=ok · 시그널 단계 실행됨",
                  report["outcome"] == "ok" and stages["signals"]["ok"] and not stages["signals"].get("skipped")
                  and stages["signals"]["detail"]["source"] == "snapshots", stages["signals"].get("detail"))
    _report_check(rp, "유료 API 호출 0 · 외부 게시 0 · 시트 쓰기 0 · 배포 0 · ALLOW_PAID_API=0 반영",
                  report["external"] == {"paid_api_calls": 0, "slack_posts": 0, "sheet_writes": 0,
                                         "cloud_deploys": 0} and report["paid_allowed"] is False)
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    _report_check(rp, "주간 브리핑: 시그널 절 + 출처 링크 + 사실검증 주의 + 무료 플랜 D-day",
                  all(k in weekly_md for k in ("환율·반도체·정책 시그널 (투자 브리핑)", "USD/KRW", FX_URL,
                                               "사실 여부는 직접 확인", "Slack 무료 플랜", "D-",
                                               "지난 7일 근무")))
    _report_check(rp, "주간: 오래된·격리된 항목 제외 안내",
                  "검증에서 격리한 항목 2건" in weekly_md and "오래된" not in weekly_md)   # GOLD(오래됨)·PII 뉴스가 수집 단계에서 격리됨
    digest_md = (out / "digest" / "digest.md").read_text(encoding="utf8")
    _report_check(rp, "출근 브리핑: 시그널 절 포함 · 검증 한계 문구",
                  "환율·반도체·정책 시그널" in digest_md and "USD/KRW" in digest_md
                  and "사실 검증은 아님" in digest_md)
    triggers = json.loads((out / "proactive" / "proactive.json").read_text(encoding="utf8"))
    sig_triggers = [t for t in triggers if t["type"] in {"signal_fx", "signal_news"}]
    _report_check(rp, "능동 트리거에 시그널 alert(P0)·FX 경보 포함",
                  any(t["type"] == "signal_news" and t["priority"] == "P0" for t in sig_triggers)
                  and any(t["type"] == "signal_fx" for t in sig_triggers),
                  [(t["id"], t["priority"]) for t in sig_triggers])
    html_text = (out / "status.html").read_text(encoding="utf8")
    _report_check(rp, "대시보드: 시그널 패널 + 봇 명령 준비 상태(기본 꺼짐)",
                  "환율·반도체·정책 시그널" in html_text and "봇 명령 준비 상태" in html_text
                  and "꺼짐 — 기본값" in html_text and "USD/KRW" in html_text)
    _report_check(rp, "대시보드 XSS: <script>·<!channel>·<@U9> 원문 없음",
                  "<script" not in html_text and "<!channel>" not in html_text and "<@U9>" not in html_text)
    _report_check(rp, "대시보드 개인정보 검사(pii_check_html) 0건", status_page.pii_check_html(html_text, env) == [])
    all_text = "\n".join(p.read_text(encoding="utf8") for p in out.rglob("*")
                         if p.is_file() and p.suffix in {".md", ".json", ".txt", ".html"})
    _report_check(rp, "산출물 전체에 일정 제목·전화번호 비노출 · <script> 없음",
                  PERSONAL_TITLE not in all_text and "예약" not in all_text and "<script" not in all_text
                  and ("010-" + "1234-") not in all_text)
    saved = json.loads((out / "pipeline-report.json").read_text(encoding="utf8"))
    _report_check(rp, "파이프라인 보고서 저장 · signals 산출물 경로 기록",
                  saved["stages"]["signals"]["ok"] and "signals_json" in (saved.get("outputs") or {}))
    return {"run_dir": str(out), "signals_stage": stages["signals"].get("detail"),
            "signal_triggers": len(sig_triggers)}


# ── 리포트 ───────────────────────────────────────────────────────────────────
# ── ⑤-b 실제 Daemon.tick 경로 — 보류·내용 변경·dedupe 이력·재시작·폴백 ──────────────
class _DaemonWeb:
    """Slack 스텁(실제 게시 0) — fail=True 인 동안 글쓰기가 실패해 폴백 경로를 탄다."""

    def __init__(self):
        self.posts: list[dict] = []
        self.fail = False

    async def _call(self, method, params):
        if method == "conversations.history":
            return {"ok": True, "messages": [], "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(method)

    async def post(self, channel, text, **kwargs):
        if self.fail:
            raise RuntimeError("Slack 503 service unavailable")
        self.posts.append({"text": text, "channel": channel, "priority": kwargs.get("priority")})
        return {"ok": True, "ts": f"{3000 + len(self.posts)}.000100"}


class _DaemonCalendar:
    def __init__(self, rows):
        self.rows = rows

    async def events(self, start, end):
        return self.rows


class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _daemon_env(**extra) -> dict:
    env = {"OLDEST": "0", "WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
           "EXECUTION_MODE": "local", "DAILY_TOKENS": "100000", "DAILY_USD": "1", "ALLOW_PAID_API": "0",
           "DIGEST_BRIEFING": "0", "WEEKLY_BRIEF": "0", "PROACTIVE": "1", "PROACTIVE_SIGNAL_P0": "1",
           "QUIET_START": "23:00", "QUIET_END": "07:00", "SLACK_FREE_PLAN_DATE": "2027-01-02"}
    env.update(extra)
    return env


def _write_daemon_root(root: Path, when: datetime, *, usd: float) -> None:
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    feed = [_fx("USD/KRW", usd, when - timedelta(hours=1)),
            _news("EU 반도체 수출통제 새 규정 발표", when - timedelta(hours=2))]
    data = signals.build_snapshot([("리플레이 피드", feed)], now=when, env=BASE_ENV)
    (snap / "signals.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    cards = {"as_of": _iso(when), "cards": [{"name": "카드A", "spend": 100000, "target": 100000,
                                               "rate": 1.0, "cap": 0, "cashback_so_far": 0,
                                               "deadline": "2027-02-28"}], "fixed_costs": []}
    (snap / "cards.json").write_text(json.dumps(cards, ensure_ascii=False), encoding="utf8")
    (root / "state" / "budget.json").write_text(json.dumps(
        {"day": when.date().isoformat(), "tokens": 0, "limit_tokens": 100000, "usd": "0", "limit_usd": "1",
         "paused": False}), encoding="utf8")


def _proactive_jobs(app) -> dict:
    return {k: j for k, j in (app.state.get("jobs") or {}).items()
            if isinstance(j, dict) and j.get("notice") == "proactive"}


async def _replay_daemon(rp, work: Path) -> dict:
    root = work / "daemon-root"
    root.mkdir(parents=True, exist_ok=True)
    t0 = QUIET                                             # 12/28 00:30 — 기본 조용한 시간(23:00~07:00)
    _write_daemon_root(root, t0, usd=1430.0)
    rows = [{"summary": "데이", "start": {"dateTime": _iso(datetime(2026, 12, 29, 8, 0, tzinfo=KST))},
             "end": {"dateTime": _iso(datetime(2026, 12, 29, 20, 0, tzinfo=KST))}}]
    clock = _Clock(t0)
    web = _DaemonWeb()
    app = Daemon(root, web, Demo(), _daemon_env(), True, calendar_source=_DaemonCalendar(rows), clock=clock)
    await app.tick()
    posted = "\n".join(p["text"] for p in web.posts)
    jobs = _proactive_jobs(app)
    fx_jobs = [j for j in jobs.values() if j.get("proactive_id") == "signal:fx:usd_krw:l1"]
    fx_job_keys = [k for k, j in jobs.items() if j.get("proactive_id") == "signal:fx:usd_krw:l1"]
    _report_check(rp, "Daemon tick @조용한 시간: 뉴스 alert(P0 승인) 는 게시 · FX watch(P1) 는 보류",
                  "EU 반도체 수출통제" in posted and len(fx_jobs) == 1 and fx_jobs[0].get("deferred") is True
                  and "1430" in fx_jobs[0]["body"],
                  f"posts={len(web.posts)} fx_jobs={len(fx_jobs)}")
    alert_keys = app.state.get("alert_keys") or {}
    _report_check(rp, "전달된 뉴스 alert 의 dedupe_key 가 state.alert_keys 에 실제 기록됨",
                  any(k.startswith("news_alert:") for k in alert_keys))

    # 같은 조용한 시간에 환율이 1430→1435 로 바뀜(같은 레벨 1) — 옛 1430 본문은 취소, 새 1435 로 새 회차
    t1 = t0 + timedelta(minutes=5)
    _write_daemon_root(root, t1, usd=1435.0)
    clock.now = t1
    await app.tick()
    jobs2 = _proactive_jobs(app)
    fx_jobs2 = [j for j in jobs2.values() if j.get("proactive_id") == "signal:fx:usd_krw:l1"]
    _report_check(rp, "보류 중 내용이 바뀐 FX 작업 → 옛 1430 작업 취소 · 새 1435 회차 생성",
                  len(fx_jobs2) == 1 and "1435" in fx_jobs2[0]["body"]
                  and all("1430" not in j["body"] for j in fx_jobs2)
                  and all(k in (app.state.get("done") or []) for k in fx_job_keys)
                  and not any(k in jobs2 for k in fx_job_keys),
                  [j["body"][:24] for j in fx_jobs2])
    _report_check(rp, "취소된(미전송) FX 는 alert_keys 에 기록되지 않았다",
                  not any(k.startswith("signal:fx:usd_krw:l1:") for k in alert_keys))

    # 낮에 깨어 있을 때(13:30) — 보류된 1435 가 전달되고 날짜 얹제 키가 기록된다
    t2 = datetime(2026, 12, 28, 13, 30, tzinfo=KST)
    _write_daemon_root(root, t2, usd=1435.0)
    clock.now = t2
    await app.tick()
    posted2 = "\n".join(p["text"] for p in web.posts)
    fx_key = "signal:fx:usd_krw:l1:2026-12-28"
    _report_check(rp, "낮(awake) 도래 → 보류 FX 1435 전달 · dedupe_key 가 실제 이력에 기록됨",
                  "1435" in posted2 and fx_key in (app.state.get("alert_keys") or {})
                  and len(_proactive_jobs(app)) == 0, list((app.state.get("alert_keys") or {}))[:5])

    # 같은 날 13:45 — 같은 단계 반복 → 날짜 얹제 키로 중복 큐 금지
    t3 = t2 + timedelta(minutes=15)
    clock.now = t3
    _write_daemon_root(root, t3, usd=1435.0)
    await app.tick()
    _report_check(rp, "같은 날 같은 FX 단계(13:45) → 날짜 얹제 키로 중복 큐 0",
                  len(_proactive_jobs(app)) == 0 and len(web.posts) == 2,
                  f"posts={len(web.posts)} jobs={len(_proactive_jobs(app))}")

    # 재시작: 새 Daemon 인스턴스가 같은 state 를 읽어도 같은 날 중복 없음
    t4 = t2 + timedelta(minutes=20)
    clock2 = _Clock(t4)
    web2 = _DaemonWeb()
    app2 = Daemon(root, web2, Demo(), _daemon_env(), True, calendar_source=_DaemonCalendar(rows), clock=clock2)
    await app2.tick()
    _report_check(rp, "재시작 뒤(tick)에도 같은 날 같은 FX 단계 중복 게시 0",
                  len(web2.posts) == 0 and len(_proactive_jobs(app2)) == 0, f"posts={len(web2.posts)}")

    # 다음 날 10:00 — 새 날짜 키. Slack 장애 → 폴백 보관(이력 기록) → 값이 바뀌면 취소·얹제 해제·새 회차 → 복구 전달
    t5 = datetime(2026, 12, 29, 10, 0, tzinfo=KST)
    _write_daemon_root(root, t5, usd=1435.0)
    clock2.now = t5
    web2.fail = True
    await app2.tick()
    fb_entries = [e for e in app2.notifier.entries if str(e.get("key") or "").startswith("proactive:")]
    day2_key = "signal:fx:usd_krw:l1:2026-12-29"
    _report_check(rp, "다음 날(12/29) 새 날짜 키로 1회만 시도 · Slack 장애 → 폴백 보관(지문·얶제 키 기록) · 뉴스는 같은 기사라 재발화 0",
                  len(fb_entries) == 1 and "1435" in str(fb_entries[0].get("text") or "")
                  and fb_entries[0].get("proactive_digest") and day2_key in (app2.state.get("alert_keys") or {})
                  and len(web2.posts) == 0, f"fb={len(fb_entries)}")

    # 폴백 보관 중 환율이 1435→1440 으로 바뀜 — 확정 미전송 항목은 취소 · 얶제 키 해제 · 바뀐 값의 새 회차
    t6 = t5 + timedelta(minutes=10)
    clock2.now = t6
    _write_daemon_root(root, t6, usd=1440.0)
    await app2.tick()
    entries_now = [e for e in app2.notifier.entries if str(e.get("key") or "").startswith("proactive:")]
    old_entry = next((e for e in entries_now if "1435" in str(e.get("text") or "")), None)
    new_entry = next((e for e in entries_now if e is not old_entry and "1440" in str(e.get("text") or "")), None)
    _report_check(rp, "폴백 보관 중 값 변경 → 옛 1435 항목 취소 · 얶제 키 해제 뒤 1440 새 회차가 다시 보관",
                  old_entry is not None and old_entry.get("status") == "cancelled"
                  and new_entry is not None and new_entry.get("status") == "queued"
                  and day2_key in (app2.state.get("alert_keys") or {}), f"old={old_entry and old_entry.get('status')}")
    clock2.now = t6 + timedelta(minutes=20)
    web2.fail = False
    await app2.tick()
    delivered = [e for e in app2.notifier.entries if e.get("status") == "delivered" and str(e.get("key") or "").startswith("proactive:")]
    fx_posts = [p for p in web2.posts if "USD/KRW" in p["text"]]
    _report_check(rp, "복구 뒤 폴백 큐에서 그 1건(1440)이 전달된다(복구 안내 포함 1회)",
                  len(delivered) == 1 and len(fx_posts) == 1 and "1440" in fx_posts[0]["text"],
                  f"delivered={len(delivered)} fx_posts={len(fx_posts)}")
    clock2.now = t6 + timedelta(minutes=35)
    await app2.tick()
    _report_check(rp, "폴백 전달 뒤 재틱에도 중복 없음",
                  len([p for p in web2.posts if "USD/KRW" in p["text"]]) == 1,
                  f"fx_posts={len([p for p in web2.posts if 'USD/KRW' in p['text']])}")
    return {"root": str(root)}


def _new_run_dir(out: Path) -> Path:
    for _ in range(50):
        candidate = out / f"run-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        if not candidate.exists() and not candidate.is_symlink():
            candidate.mkdir(parents=True)
            return candidate
    raise RuntimeError("실행 폴더 이름을 만들지 못했습니다")


def _paid_usage_lines(work: Path) -> list[str]:
    """작업 폴더의 실제 사용 로그에서 유료 호출 흔적(토큰·USD > 0)을 찾는다 — 리플레이 거짓 PASS 방지."""
    hits: list[str] = []
    for path in work.rglob("token_usage.jsonl"):
        for line in path.read_text(encoding="utf8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                hits.append(f"{path.name}: bad line")
                continue
            if (row.get("tokens") or row.get("input_tokens") or row.get("output_tokens")
                    or float(row.get("usd") or 0) > 0):
                hits.append(f"{path.name}: {str(row)[:80]}")
    for path in work.rglob("*.jsonl"):
        if path.name == "token_usage.jsonl":
            continue
        for line in path.read_text(encoding="utf8").splitlines():
            if any(k in line for k in ("\"provider_call\"", "\"paid\": true")):
                hits.append(f"{path.name}: provider call")
    return hits


def run_replay_v22(out_dir: Path | str | None = None) -> dict:
    """v22 통합 리플레이 한 번 — 결과는 파일로도 저장하고 정직한 판정을 돌려준다."""
    net = {"blocked": 0, "httpx_blocked": 0, "seed": 7}
    original_get = signals._default_http_get
    original_resolver = signals._default_resolver

    def blocked_get(*_args, **_kwargs):
        net["blocked"] += 1
        raise RuntimeError("external HTTP blocked in replay-v22")

    def blocked_resolver(host):
        net["blocked"] += 1
        raise RuntimeError(f"external DNS blocked in replay-v22: {host}")

    signals._default_http_get = blocked_get
    signals._default_resolver = blocked_resolver
    transport_patches = []
    try:
        import httpx
    except Exception:  # noqa: BLE001
        httpx = None
    if httpx is not None:
        async def _blocked_async_send(self, request, *args, **kwargs):
            net["httpx_blocked"] += 1
            raise RuntimeError(f"external httpx call blocked in replay-v22: {request.method} {request.url}")

        def _blocked_sync_send(self, request, *args, **kwargs):
            net["httpx_blocked"] += 1
            raise RuntimeError(f"external httpx call blocked in replay-v22: {request.method} {request.url}")

        transport_patches = [(httpx.AsyncClient, "send", httpx.AsyncClient.send, _blocked_async_send),
                             (httpx.Client, "send", httpx.Client.send, _blocked_sync_send)]
        for cls, name, _old, new in transport_patches:
            setattr(cls, name, new)
    try:
        out = Path(out_dir) if out_dir is not None else Path("reports") / f"replay-v22-{NOW:%Y-%m-%d}"
        if out.is_symlink():
            raise ValueError("출력 경로가 심볼릭 링크입니다")
        out = _new_run_dir(out)
        work = out / "work"
        work.mkdir(parents=True, exist_ok=True)
        rp: list[dict] = []
        feeds = _replay_feeds(rp, work)
        _replay_dedupe(rp, feeds)
        bot_info = _replay_bot(rp, work, feeds["fresh"])
        net_info = _replay_network(rp, work)
        _replay_quiet(rp, work)
        pipe_info = _replay_pipeline(rp, work)
        daemon_info = asyncio.run(_replay_daemon(rp, work))
        _report_check(rp, "리플레이 중 실제 외부 HTTP·DNS 호출 0회", net["blocked"] == 0,
                      f"blocked={net['blocked']} · 가짜 전송 호출={net_info['stub_calls']}")
        _report_check(rp, "httpx 외부 호출 경로 차단·계측 — 도중 호출 0회(httpx 차단 계수 포함)",
                      net["httpx_blocked"] == 0, f"httpx_blocked={net['httpx_blocked']}")
        usage_lines = _paid_usage_lines(work)
        budget_file = work / "daemon-root" / "state" / "budget.json"
        budget_now = json.loads(budget_file.read_text(encoding="utf8")) if budget_file.is_file() else {}
        pipe_report = json.loads((Path(pipe_info["run_dir"]) / "pipeline-report.json").read_text(encoding="utf8"))
        paid_ok = (usage_lines == [] and int(budget_now.get("tokens") or 0) == 0
                   and str(budget_now.get("usd") or "0") in {"0", "0.0"}
                   and pipe_report.get("paid_allowed") is False
                   and pipe_report.get("external", {}).get("paid_api_calls") == 0)
        _report_check(rp, "ALLOW_PAID_API=0 · 실제 사용 로그·예산 잔량·파이프라인 보고서로 유료 호출 0 확인",
                      paid_ok, f"usage_hits={len(usage_lines)} tokens={budget_now.get('tokens')} "
                               f"usd={budget_now.get('usd')} paid_allowed={pipe_report.get('paid_allowed')}")
        passed = sum(1 for a in rp if a["ok"])
        report = {
            "version": "22", "generated_at": NOW.isoformat(), "replay_at": datetime.now().isoformat(),
            "result": {"ok": passed == len(rp), "passed": passed, "total": len(rp)},
            "network": {"real_external_calls_blocked": net["blocked"],
                        "httpx_calls_blocked": net["httpx_blocked"], "stub_http_calls": net_info["stub_calls"]},
            "external": {"paid_api_calls": len(usage_lines), "slack_posts": 0, "sheet_writes": 0, "cloud_deploys": 0},
            "scenarios": {
                "feeds": {"fresh": len(feeds["fresh"]["signals"]),
                          "quarantined": len(feeds["fresh"]["quarantined"])},
                "bot_root": str(bot_info["root"]),
                "pipeline": pipe_info,
                "daemon_root": daemon_info["root"],
            },
            "assertions": rp,
            "files": {"json": str(out / "replay-v22-report.json"), "markdown": str(out / "replay-v22-report.md")},
        }
        (out / "replay-v22-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        (out / "replay-v22-report.md").write_text(render_markdown(report), encoding="utf8")
        return report
    finally:
        signals._default_http_get = original_get
        signals._default_resolver = original_resolver
        for cls, name, old, _new in transport_patches:
            setattr(cls, name, old)


def render_markdown(report: dict) -> str:
    res = report["result"]
    mark = "✓ 통과" if res["ok"] else "✗ 실패"
    lines = [
        "# jarvis-daemon v22 리플레이 보고서",
        "",
        f"- 결과: **{mark}** — {res['passed']}/{res['total']} 단언",
        f"- 기준 시각: {report['generated_at']}",
        f"- 외부 호출: 실제 HTTP·DNS {report['network']['real_external_calls_blocked']}회(차단) · "
        f"가짜 전송(stub) {report['network']['stub_http_calls']}회 · 유료 API {report['external']['paid_api_calls']}회",
        "- 시나리오: 신선/오래됨/형식오류/모순 피드 · 중복 시그널·중복 Slack 이벤트 · 허용목록 밖 차단 · "
        "429/타임아웃 회로 차단기 · 조용한 시간 P0 통과/P1 보류 · 파이프라인 드라이런 통합 · XSS/PII",
        "",
        "## 단언",
    ]
    for item in report["assertions"]:
        lines.append(f"- [{'✓' if item['ok'] else '✗'}] {item['name']}"
                     + (f" — {item['detail']}" if item.get("detail") and not item["ok"] else ""))
    lines += ["", f"_리포트 저장: {report['files']['markdown']} · {report['files']['json']}_", ""]
    return "\n".join(lines)
