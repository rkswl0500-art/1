"""v16 — 7일(168시간) 3교대 카오스 & 풀스택 리플레이.

  python -m debate.jarvis --replay-week [--out DIR]

실제 `Daemon.tick()` 경로로 2026-12-28(월) 00:00 → 2027-01-04(월) 00:00 KST, **168시간**을
15분 간격(672틱)으로 3교대 주간(데이 → 데이 → 오프 → 나이트 → 오프 → 데이 → 오프)을 돌린다.

포함 사건
  ① Slack 503 장애(화 07:00~07:30) → 통합 브리핑이 폴백 큐에 보관 → 복구 뒤 같은 메시지 ID 로 1건 전달
  ② 게시 응답 유실(ambiguous · 수 10:00) → 재시작 → 채널 이력 대조로 재전송 없이 그 항목 자체가 delivered
  ③ 제공자 429 폭풍(수 13:00) → 회로 차단기 열림 → 다음 틱 gemini-free 폴백으로 토론 완료
  ④ 깨진 state/processed.json → .bak 복구 → hold(아무것도 게시·원장 쓰기 없음) → 운영자 해제 → 정상 재개
  ⑤ 중복 웹훅(같은 ts 를 두 번 수신) → 한 번만 처리(중복 게시 0)
  ⑥ API 예산 50%·80% 경고(월) → 능동 엔진 paused/예산 중복 말걸기 0 · 자정 예산 초기화(화 00:00)
  ⑦ 카드 마감 D-3(월) · D-1(수) 능동 말걸기 — 조용한 시간(23:00~07:30)엔 보류, 해제 뒤 발송
  ⑧ 일요일 21:00 주간 브리핑 1회(blocks + 평문) — 다시 틱해도 중복 0
  ⑨ 나이트 08:00 로깅 → 실제 20:00~익일 08:00 보정(목 19:00 출근 브리핑, 07:00 에는 없음)

엄격 판정(모두 실측): 외부 HTTP 차단 횟수 0 · 유료 호출 0(사용 로그 USD 합계 0) · 원장 호출 0 ·
중복 게시 0 · 알림 유실 0 · 예상 밖 예외 0 — 하나라도 있으면 FAIL.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

from . import archive
from .jarvis import Daemon
from .provider import FakeBehavior, FakeProvider, RateLimitError
from .watchers.calendar import KST

WEEK_START = datetime(2026, 12, 28, 0, 0, tzinfo=KST)             # 월요일
WEEK_END = WEEK_START + timedelta(days=7)
STEP_MIN = 15
TICKS = int(7 * 24 * 60 / STEP_MIN)                               # 672
DAILY_TOKENS = 500000
CARD_NAME = "예시카드A"
CARD_DEADLINE = "2026-12-31"
WEEKLY_KEY = "weekly:2027-01-03"
BRIEFING_KEYS = ("briefing:2026-12-28:데이", "briefing:2026-12-29:데이",
                 "briefing:2026-12-31:나이트", "briefing:2027-01-02:데이")
SLACK_CHANNEL = "C0CPX0X7BAL"


# ── 시각·스텁 ─────────────────────────────────────────────────────────────────
def at(day_offset: int, hour: int, minute: int = 0) -> datetime:
    """WEEK_START(월 00:00) 기준 day_offset 일 뒤 hour:minute (KST)."""
    return WEEK_START + timedelta(days=day_offset, hours=hour, minutes=minute)


def _ts(when: datetime) -> str:
    return f"{when.timestamp():.6f}"


class WeekClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class LedgerSpy:
    """원장(Google 시트) 스텁 — sync 호출 횟수만 센다(실제 쓰기 0)."""

    def __init__(self):
        self.calls = 0

    def sync(self, channel, job):
        self.calls += 1


class WeekWeb:
    """인메모리 Slack. fail=503, timeout=응답 유실(게시는 됨), history_fail=이력 조회 불가(notifier 대조만).

    ts 는 **가상 시계의 epoch 기반** — notifier 의 이력 대조(`oldest=실패 시각`)가 실제로 찾을 수 있는 형식이어야 한다.
    """

    def __init__(self, clock: WeekClock):
        self.clock = clock
        self.inbox: list[dict] = []
        self.posts: list[dict] = []
        self.attempts: list[dict] = []
        self.fail = False
        self.timeout = False
        self.history_fail = False
        self._n = 0

    def say(self, when: datetime, text: str, user: str = "U1", ts: str | None = None,
            thread_ts: str | None = None) -> str:
        ts = ts or _ts(when)
        self.inbox.append({"ts": ts, "text": text, "user": user, **({"thread_ts": thread_ts} if thread_ts else {})})
        return ts

    async def _call(self, method, params):
        if method == "auth.test":
            return {"ok": True, "team_id": "T-WEEK"}
        if method == "conversations.history":
            # 주의: history_fail 은 notifier 의 이력 대조(history())에만 적용한다 — watcher 조회는 계속 동작해야 한다
            oldest = float(params.get("oldest", "0"))
            inclusive = bool(params.get("inclusive"))
            served = [m for m in self.inbox if float(m["ts"]) > oldest or (inclusive and float(m["ts"]) == oldest)]
            limit = int(params.get("limit") or 100)
            return {"ok": True, "messages": served[-limit:], "has_more": False,
                    "response_metadata": {"next_cursor": ""}}
        raise AssertionError(f"unexpected Slack method {method}")

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, blocks=None):
        self.attempts.append({"at": self.clock.now.isoformat(), "text": text, "thread_ts": thread_ts,
                              "client_msg_id": client_msg_id, "metadata": metadata, "blocks": blocks})
        if self.fail:
            raise RuntimeError("Slack 503 service unavailable")
        self._n += 1
        # epoch 기반 ts (+1ms 씩) — 이력 대조의 oldest(실패 시각 epoch)보다 크거나 같아야 찾힌다
        ts = f"{self.clock.now.timestamp() + self._n * 0.001:.6f}"
        rec = {"ts": ts, "channel": channel, "text": text, "thread_ts": thread_ts,
               "client_msg_id": client_msg_id, "metadata": metadata, "blocks": blocks,
               "at": self.clock.now.isoformat()}
        self.posts.append(rec)
        if self.timeout:
            raise TimeoutError("read timed out")
        return {"ok": True, "ts": ts}

    async def history(self, channel, *, limit=50, oldest=None):
        if self.history_fail:
            raise RuntimeError("history lookup unavailable")
        msgs = [{"ts": p["ts"], "text": p["text"], "metadata": p["metadata"]}
                for p in self.posts if p["channel"] == channel and p.get("thread_ts") is None]
        if oldest is not None:
            msgs = [m for m in msgs if float(m["ts"]) >= float(oldest)]
        return msgs[-limit:]


class WeekCalendar:
    """스크립트된 주간 3교대 캘린더 — 조회 범위 [start, end) 안의 행만 돌려준다(실제 watcher 처럼)."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    @staticmethod
    def _dt(value: str) -> datetime:
        return datetime.fromisoformat(value)

    async def events(self, start, end):
        out = []
        for r in self.rows:
            s, e = self._dt(r["start"]["dateTime"]), self._dt(r["end"]["dateTime"])
            if s < end and e > start:
                out.append(dict(r))
        return out


class StormProvider:
    """429 예외를 내는 가짜 제공자 — 실제 회로 차단기 경로를 태운다."""

    def __init__(self, name: str, counter: dict):
        self.name = name
        self.counter = counter

    async def chat(self, req):
        self.counter["calls"] += 1
        raise RateLimitError(f"{self.name}: 429 rate limited", retry_after_s=1)

    async def list_models(self):
        return []

    async def aclose(self):
        pass


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"id": summary, "updated": "v1", "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _week_calendar_rows() -> list[dict]:
    return [
        _row("데이", at(0, 8), 12),            # 12/28 월 데이 (로깅 08:00 → 08:00~20:00)
        _row("데이", at(1, 8), 12),            # 12/29 화 데이
        # 12/30 수 — 오프
        _row("나이트", at(3, 8), 24),          # 12/31 목 나이트 (로깅 08:00 → 실제 20:00~1/1 08:00)
        # 1/1 금 — 오프
        _row("데이", at(5, 8), 12),            # 1/2 토 데이
        # 1/3 일 — 오프
        _row("나이트", at(7, 8), 24),          # 1/4 월 나이트 (다음 주 — 주간 브리핑 '다음 주' 목록)
    ]


def _cards(as_of: datetime, *, spend: int = 412000) -> dict:
    return {"as_of": as_of.isoformat(), "fixed_costs": [], "cards": [{
        "name": CARD_NAME, "spend": spend, "target": 500000, "rate": 0.05, "cap": 30000,
        "cashback_so_far": 12000, "deadline": CARD_DEADLINE}]}


def _env() -> dict:
    return {
        "OLDEST": "0", "WATCH_SLACK": "1", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
        "EXECUTION_MODE": "cloud", "MODELS": "groq-free/openai/gpt-oss-120b",
        "GROQ_API_KEY": "replay-groq-key", "GEMINI_API_KEY": "replay-gemini-key",
        "DAILY_TOKENS": str(DAILY_TOKENS), "DAILY_USD": "1", "ALERT_THRESHOLDS": "50,80",
        "BREAKER_THRESHOLD": "2", "BREAKER_COOLDOWN_S": "3600", "BREAKER_MAX_COOLDOWN_S": "3600",
        "FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300",
        "DIGEST_BRIEFING": "1", "BRIEFING_MINUTES": "60",
        "PROACTIVE": "1", "WEEKLY_BRIEF": "1",
        "QUIET_START": "23:00", "QUIET_END": "07:30", "QUIET_AUTO": "0",
        "SLACK_FREE_PLAN_DATE": "2027-01-02",
    }


def _new_run_dir(out: Path) -> Path:
    """실행마다 **새** 폴더를 만든다 — 리포트(json·md)와 작업 state-root 가 그 안에 들어간다.

    기존 폴더·파일은 절대 지우거나 덮어쓰지 않는다(고정 경로 write_text·심볼릭 링크 덮어쓰기 방지).
    """
    for _ in range(50):
        candidate = out / f"run-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        if not candidate.exists() and not candidate.is_symlink():
            candidate.mkdir(parents=True)
            return candidate
    raise RuntimeError("실행 폴더 이름을 만들지 못했습니다")


def _sync_cards(root: Path, when: datetime, *, spend: int = 412000) -> None:
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "cards.json").write_text(json.dumps(_cards(when, spend=spend), ensure_ascii=False), encoding="utf8")


def _usage_path(root: Path) -> Path:
    return root / "logs" / "token_usage.jsonl"


def _usage_line_count(root: Path) -> int:
    path = _usage_path(root)
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf8").splitlines() if line.strip())


def _retime_usage_rows(root: Path, when: datetime, before_count: int) -> int:
    """이번 틱에 새로 쓰인 사용 로그 행의 `at` 을 가상 시계 시각으로 맞춘다.

    Budget.reserve() 는 실제 벽시계(now)로 `at` 을 적는다 — 그대로 두면 주간 브리핑의 '지난 7일' 집계가
    리플레이 기간 밖으로 빠진다. 로그 내용(모델·토큰·비용·call_id)은 그대로, 시각만 가상 시계로 옮긴다.
    """
    path = _usage_path(root)
    if not path.is_file():
        return 0
    lines = [line for line in path.read_text(encoding="utf8").splitlines() if line.strip()]
    if len(lines) <= before_count:
        return 0
    changed = 0
    for i in range(before_count, len(lines)):
        try:
            row = json.loads(lines[i])
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        row["at"] = when.astimezone(timezone.utc).isoformat()
        lines[i] = json.dumps(row, ensure_ascii=False)
        changed += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return changed


def _charge_to(app: Daemon, when: datetime, target_tokens: int) -> int:
    """무료 모델 사용량을 실제 Budget.reserve/finish 경로로 target_tokens 까지 채운다(외부 호출 0)."""
    now_tokens = int(app.budget.data.get("tokens") or 0)
    delta = int(target_tokens) - now_tokens
    if delta <= 0:
        return 0
    model = next((m for m in app.budget.rates if m.startswith("gemini-free/")), None)
    if model is None:
        model = next(iter(app.budget.rates))
    req = SimpleNamespace(messages=[SimpleNamespace(content="replay-week 예산 사용 시뮬레이션")],
                          max_tokens=1024, purpose="replay")
    app.budget.reserve(model, _ts(when), req)
    app.budget.finish(SimpleNamespace(prompt_tokens=delta - 400, completion_tokens=400))
    return delta


def _usage_summary(root: Path) -> dict:
    """사용 로그를 **엄격히** 읽는다 — 빈 객체·손상 JSON·필수 필드 누락·잘못된 USD 는 corrupt_rows 로 센다."""
    path = _usage_path(root)
    lines: list[str] = []
    if path.is_file():
        lines = [line for line in path.read_text(encoding="utf8").splitlines() if line.strip()]
    rows: list[tuple[dict, Decimal]] = []
    corrupt = 0
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            corrupt += 1
            continue
        if not isinstance(row, dict):
            corrupt += 1
            continue
        model = row.get("model")
        inp, out = row.get("input"), row.get("output")
        timestamp = row.get("at")
        valid = (isinstance(model, str) and bool(model.strip())
                 and isinstance(inp, int) and not isinstance(inp, bool) and inp >= 0
                 and isinstance(out, int) and not isinstance(out, bool) and out >= 0
                 and isinstance(timestamp, str) and bool(timestamp.strip()))
        usd = None
        if valid:
            try:
                usd = Decimal(str(row.get("usd")))
                if not usd.is_finite() or usd < 0:
                    valid = False
            except (InvalidOperation, ValueError):
                valid = False
        if valid:
            try:
                datetime.fromisoformat(timestamp.strip().replace("Z", "+00:00"))
            except ValueError:
                valid = False
        if not valid:
            corrupt += 1
            continue
        rows.append((row, usd))
    paid = sum(1 for _r, u in rows if u > 0)
    total_usd = sum((u for _r, u in rows), Decimal(0))
    return {"rows": len(rows), "paid_rows": paid, "usd": str(total_usd), "corrupt_rows": corrupt}


def _post_key(rec: dict) -> str:
    meta = rec.get("metadata") or {}
    payload = meta.get("event_payload") or {}
    return str(payload.get("id") or rec.get("client_msg_id") or rec.get("ts"))


def _texts(posts: list[dict], needle: str) -> list[dict]:
    return [p for p in posts if needle in (p.get("text") or "")]


def _key_id(key: str) -> str:
    return hashlib.sha256(f"key|{key}".encode()).hexdigest()[:12]


def _has_key_id(rec: dict) -> bool:
    return bool((rec.get("metadata") or {}).get("event_payload", {}).get("id") or rec.get("client_msg_id"))


# ── 본편 ─────────────────────────────────────────────────────────────────────
async def run_replay_week(out_dir: Path | str | None = None) -> dict:
    """외부 HTTP 를 차단한 채 168시간 리플레이를 돌린다 — 차단 횟수를 실측해 리포트에 싣는다."""
    import httpx

    net = {"blocked": 0}
    original_send = httpx.AsyncClient.send

    async def blocked_send(self, request, *args, **kwargs):
        net["blocked"] += 1
        raise RuntimeError(f"external network call blocked in replay-week: {request.method} {request.url}")

    httpx.AsyncClient.send = blocked_send
    try:
        return await _run_week(out_dir, net)
    finally:
        httpx.AsyncClient.send = original_send


async def _run_week(out_dir: Path | str | None, net: dict) -> dict:  # noqa: C901 - 주간 카오스 시나리오 한 곳에
    out = Path(out_dir) if out_dir is not None else Path("reports") / f"replay-week-{WEEK_END:%Y-%m-%d}"
    if out.is_symlink():
        raise ValueError(f"출력 경로가 심볼릭 링크입니다: {out}")
    archive.ensure_safe_out(out)                      # 디렉터리 생성 전에 경로 검증 — Git 저장소 안이면 무시된 경로에만
    out.mkdir(parents=True, exist_ok=True)
    run_dir = _new_run_dir(out)                       # 실행마다 새 폴더 — 기존 리포트·폴더 덮어쓰기/삭제 없음
    root = run_dir / "state-root"
    root.mkdir(parents=True)

    clock = WeekClock(WEEK_START)
    web = WeekWeb(clock)
    cal = WeekCalendar(_week_calendar_rows())
    ledger = LedgerSpy()
    storm = {"calls": 0, "active": False}

    def factory(slot):
        if slot.name == "groq-free" and storm["active"]:
            return StormProvider("groq-free", storm)
        return FakeProvider(default=FakeBehavior(latency_ms=0))

    env = _env()
    _sync_cards(root, WEEK_START)
    app = Daemon(root, web, ledger, env, False, calendar_source=cal, provider_factory=factory, clock=clock)

    unexpected_errors: list[dict] = []
    expected_errors: list[dict] = []
    budget_mon: dict = {}
    budget_tue: dict = {}
    amb_ctx: dict = {}
    storm_ctx: dict = {}
    hold_ctx: dict = {}
    agenda_ts: dict[str, str] = {}
    real_now = datetime.now().astimezone()

    def _new_app() -> Daemon:
        return Daemon(root, web, ledger, env, False, calendar_source=cal, provider_factory=factory, clock=clock)

    # 스크립트 — 시각별 사건
    def script(now: datetime):
        nonlocal app
        # 매일 06:30 PC 스냅샷 동기화(카드 스냅샷 신선도 유지)
        if now.hour == 6 and now.minute == 30:
            spend = 412000 if now < at(4, 0) else 520000            # 금요일 실적 충족(그 뒤로는 알림 없음)
            _sync_cards(root, now, spend=spend)
        # 화 07:00~07:30 Slack 503 장애 → 07:45 복구
        if now == at(1, 7, 0):
            web.fail = True
        if now == at(1, 7, 45):
            web.fail = False
        # 수 10:00 게시 응답 유실(ambiguous) — 예산 50% 경고 → 10:15 재시작 후 이력 대조
        if now == at(2, 9, 45):
            _charge_to(app, now, int(DAILY_TOKENS * 0.55))
            web.timeout = True
            web.history_fail = True
        if now == at(2, 10, 0):
            web.timeout = False
            web.history_fail = False
            app = _new_app()                                       # 데몬 재시작
        # 수 13:00 429 폭풍 + 같은 ts 중복 웹훅(두 번 수신) → 13:15 폴백
        if now == at(2, 13, 0):
            storm["active"] = True
            ts = web.say(now, "[안건] 장애 대응 주간 점검")
            web.say(now, "[안건] 장애 대응 주간 점검", ts=ts)       # 같은 ts 중복 수신
            agenda_ts["dup"] = ts
        if now == at(2, 13, 45):
            storm["active"] = False
        # 월 10:00 예산 55% · 14:00 예산 85% (50%·80% 경고)
        if now == at(0, 9, 45):
            _charge_to(app, now, int(DAILY_TOKENS * 0.55))
        if now == at(0, 13, 45):
            _charge_to(app, now, int(DAILY_TOKENS * 0.85))
        # 금 06:00 processed.json 손상(.bak 살아 있음) → 재시작 → hold → 06:30 운영자 해제
        if now == at(4, 6, 0):
            hold_ctx["posts_before"] = len(web.posts)
            hold_ctx["ledger_before"] = ledger.calls
            (root / "state" / "processed.json").write_text("{broken json", encoding="utf8")
            app = _new_app()
            hold_ctx["recovered"] = bool(app.recovered)
            hold_ctx["hold"] = app.state.get("hold")
        if now == at(4, 6, 30):
            hold_ctx["posts_during_hold"] = len(web.posts) - hold_ctx["posts_before"]
            hold_ctx["ledger_during_hold"] = ledger.calls - hold_ctx["ledger_before"]
            app.state["hold"] = None
            app.save()
            hold_ctx["cleared"] = True

    for step in range(TICKS):
        now = WEEK_START + timedelta(minutes=step * STEP_MIN)
        clock.now = now
        rows_before = _usage_line_count(root)
        script(now)
        try:
            await app.tick()
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("hold:"):
                expected_errors.append({"at": now.isoformat(), "kind": "hold"})
            elif (now == at(2, 13, 0) and "RuntimeError" in msg and agenda_ts.get("dup", "\0") in msg):
                # 429 폭풍 틱: 제공자 호출 실패로 그 작업(ts)만 오류로 남는 것이 예상 범위다
                expected_errors.append({"at": now.isoformat(), "kind": "storm", "msg": msg[:160]})
            else:
                unexpected_errors.append({"at": now.isoformat(), "msg": msg[:200]})
        _retime_usage_rows(root, now, rows_before)       # 새 사용 로그의 at 을 가상 시계로
        if now == at(0, 14, 0):
            budget_mon.update(app.budget.data)
        if now == at(1, 0, 0):
            budget_tue.update(app.budget.data)
        if now == at(2, 9, 45):
            amb_ctx["at_timeout"] = [e.get("status") for e in app.notifier.entries]
        if now == at(2, 10, 0):
            amb_ctx["after_restart"] = [(e.get("status"), e.get("delivered_at")) for e in app.notifier.entries]
        if now == at(2, 13, 0):
            storm_ctx["breaker_open"] = app.breaker.is_open("groq-free", now)
            storm_ctx["failures"] = (app.breaker.data.get("providers", {}).get("groq-free", {}) or {}).get("failures")
            storm_ctx["calls_at_trip"] = storm["calls"]
        if now == at(2, 13, 15):
            storm_ctx["specs"] = [s.provider for s in app.specs]
            storm_ctx["fallback_note"] = app.fallback
        if now == at(2, 13, 30):
            storm_ctx["done_posts"] = len(_texts(web.posts, "[DOPI-DONE]"))
            storm_ctx["ts_done"] = bool(agenda_ts.get("dup") and agenda_ts["dup"] in app.state["done"])

    posts = web.posts
    done = app.state["done"]
    jobs = app.state["jobs"]
    usage = _usage_summary(root)

    # ── 판정 ────────────────────────────────────────────────────────────────
    assertions: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        assertions.append({"name": name, "ok": bool(ok), "detail": detail})

    # 0. 168시간 무사고
    add("168시간(672틱) 연속 실행 — 예상 밖 예외 0",
        not unexpected_errors,
        f"틱 {TICKS}회 · 예상 예외 {[e['kind'] for e in expected_errors]} · 예상 밖 예외 {len(unexpected_errors)}"
        + (f" ({unexpected_errors[0]})" if unexpected_errors else ""))

    # 1. 출근 브리핑 4회(데이 3 · 나이트 1) 각 1건
    briefing_counts = {k: sum(1 for p in posts if _post_key(p) == _key_id(k)) for k in BRIEFING_KEYS}
    add("출근 브리핑 — 데이 3회 · 나이트 1회(목 19:00) 각 1건",
        all(k in done and briefing_counts[k] == 1 for k in BRIEFING_KEYS),
        " · ".join(f"{k.split(':')[1]} {k.split(':')[2]} {briefing_counts[k]}건" for k in BRIEFING_KEYS))

    # 2. 나이트 08:00 로깅 → 20:00 보정(07:00엔 브리핑 없음, 19:00 브리핑)
    # v17 — 7일 조회 창으로 데이 브리핑 본문에도 '예정 나이트'가 실리므로, 본문 단어가 아니라
    # 나이트 브리핑의 메시지 키로 고른다.
    night_key = _key_id("briefing:2026-12-31:나이트")
    night_posts = [p for p in posts if _post_key(p) == night_key]
    night_at = [p["at"] for p in night_posts]
    add("나이트 경계 보정 — 로깅 08:00 → 실제 20:00 출근(브리핑은 19:00, 07:00 아님)",
        len(night_posts) == 1 and night_at and night_at[0].startswith("2026-12-31T19:00")
        and "20:00" in (night_posts[0].get("text") or ""),
        f"나이트 출근 글 {len(night_posts)}건 · 시각 {night_at}")

    # 3. 예산 50%·80% 경고(월) 1건씩 + 능동 엔진 중복 0
    b50 = [p for p in posts if "50%" in (p.get("text") or "") and "예산" in (p.get("text") or "")
           and p["at"].startswith("2026-12-28")]
    b80 = [p for p in posts if "80%" in (p.get("text") or "") and "예산" in (p.get("text") or "")
           and p["at"].startswith("2026-12-28")]
    proactive_budget = [k for k in list(jobs) + done if k.startswith("proactive:budget:")]
    add("API 예산 50%·80% 경고 — 월 1건씩 · 능동 엔진 중복 말걸기 0",
        len(b50) == 1 and len(b80) == 1 and not proactive_budget
        and "budget:2026-12-28:50" in done and "budget:2026-12-28:80" in done,
        f"50% {len(b50)}건 · 80% {len(b80)}건 · proactive:budget {len(proactive_budget)}건")

    # 4. 자정 예산 초기화(화 00:00)
    add("자정 예산 초기화 — 월 85% 사용 뒤 화 00:00 KST 에 tokens 0 · paused False 로 새 날 시작",
        budget_mon.get("day") == "2026-12-28" and budget_mon.get("tokens") == int(DAILY_TOKENS * 0.85)
        and budget_tue.get("day") == "2026-12-29" and budget_tue.get("tokens") == 0
        and budget_tue.get("paused") is False,
        f"월 14:00 예산 {budget_mon.get('tokens')} / {DAILY_TOKENS} ({budget_mon.get('day')}) → "
        f"화 00:00 예산 {budget_tue.get('tokens')} · paused {budget_tue.get('paused')} ({budget_tue.get('day')})")

    # 5. Slack 503 장애 → 폴백 보관 → 복구 1건
    recovered_posts = [p for p in posts if "Slack 연결 복구" in (p.get("text") or "")
                       and p["at"].startswith("2026-12-29T07:45")]
    tue_key = "briefing:2026-12-29:데이"
    tue_posts = [p for p in posts if _post_key(p) == _key_id(tue_key)]
    add("Slack 503 장애(화 07:00~07:30) → 폴백 보관 → 복구(07:45) 1건 전달 · 중복 0",
        len(tue_posts) == 1 and len(recovered_posts) == 1
        and tue_posts[0]["at"].startswith("2026-12-29T07:45"),
        f"화 브리핑 게시 {len(tue_posts)}건({tue_posts[0]['at'][:16] if tue_posts else '-'}) · 복구 안내 {len(recovered_posts)}건")

    # 6. ambiguous 응답 유실 → 이력 대조 재전송 0 · 그 항목 자체가 delivered
    wed_alert_key = "budget:2026-12-30:50"
    amb_entries = [e for e in app.notifier.entries if e.get("key") == wed_alert_key]
    amb_entry = amb_entries[0] if amb_entries else {}
    amb_alerts = [p for p in posts if "50%" in (p.get("text") or "") and "예산" in (p.get("text") or "")
                  and p["at"].startswith("2026-12-30")]
    amb_attempts = [a for a in web.attempts if "50%" in (a.get("text") or "") and "예산" in (a.get("text") or "")
                    and a["at"].startswith("2026-12-30")]
    add("응답 유실(수 10:00 ambiguous) → 재시작 → 이력 대조로 재전송 0 · 그 항목 자체가 delivered",
        "ambiguous" in (amb_ctx.get("at_timeout") or []) and len(amb_alerts) == 1 and len(amb_attempts) == 1
        and amb_entry.get("status") == "delivered" and str(amb_entry.get("delivered_at") or "").startswith("2026-12-30T10:00")
        and str(amb_entry.get("id")) == _key_id(wed_alert_key),
        f"유실 직후 큐 상태 {amb_ctx.get('at_timeout')} → 재시작 뒤 항목 {amb_entry.get('status')} "
        f"(delivered_at {str(amb_entry.get('delivered_at'))[:16]} · 키 일치 {str(amb_entry.get('id')) == _key_id(wed_alert_key)}) · "
        f"Wed 50% 게시 {len(amb_alerts)}건 · 시도 {len(amb_attempts)}회")

    # 7. 429 폭풍 → 회로 차단 → 폴백 토론 완료
    done_posts = _texts(posts, "[DOPI-DONE]")
    dup_ts = agenda_ts.get("dup")
    dup_done = done.count(dup_ts) if dup_ts else 0
    storm_ok = (
        storm_ctx.get("calls_at_trip") == 2 and storm_ctx.get("breaker_open") is True
        and storm_ctx.get("failures") == 2
        and set(storm_ctx.get("specs") or []) == {"gemini-free"}
        and "groq-free 회로 열림" in str(storm_ctx.get("fallback_note") or "")
        and storm_ctx.get("done_posts") == 1 and storm_ctx.get("ts_done") is True
        and any(e["kind"] == "storm" and "RuntimeError" in (e.get("msg") or "") for e in expected_errors)
    )
    add("429 폭풍(수 13:00) → 회로 차단(호출 2·실패 2) → 13:15 gemini-free 폴백 토론 완료",
        storm_ok,
        f"호출 {storm_ctx.get('calls_at_trip')}회 · 회로 열림 {storm_ctx.get('breaker_open')} · 실패 {storm_ctx.get('failures')}회 · "
        f"13:15 경로 {storm_ctx.get('specs')} ({storm_ctx.get('fallback_note')}) · "
        f"13:30 DOPI-DONE {storm_ctx.get('done_posts')}건 · 완료 키 {storm_ctx.get('ts_done')}")
    add("중복 웹훅(같은 ts 두 번 수신) → 한 번만 처리(중복 완료 글 0)",
        dup_done == 1 and len(done_posts) == 1,
        f"ts {dup_ts} done 횟수 {dup_done} · [DOPI-DONE] 글 {len(done_posts)}건")

    # 8. .bak 복구 → hold → 해제
    add("깨진 processed.json → .bak 복구 → hold(게시 0 · 원장 0) → 운영자 해제 뒤 정상 재개",
        hold_ctx.get("recovered") is True and hold_ctx.get("hold") == "recovered_from_bak"
        and hold_ctx.get("posts_during_hold") == 0 and hold_ctx.get("ledger_during_hold") == 0
        and hold_ctx.get("cleared") is True and any(e["kind"] == "hold" for e in expected_errors),
        f"복구 {hold_ctx.get('recovered')} · hold {hold_ctx.get('hold')} · hold 중 게시 {hold_ctx.get('posts_during_hold')}건 · "
        f"원장 {hold_ctx.get('ledger_during_hold')}회")

    # 9. 카드 D-3(월) · D-1(수) 능동 말걸기 — 조용한 시간 보류 → 해제 뒤 발송
    d3_key = f"proactive:card:{CARD_NAME}:{CARD_DEADLINE}:3#"
    d1_key = f"proactive:card:{CARD_NAME}:{CARD_DEADLINE}:1#"
    d3_posts = [p for p in posts if f"{CARD_NAME} 실적 마감 D-3" in (p.get("text") or "")]
    d1_posts = [p for p in posts if f"{CARD_NAME} 실적 마감 D-1" in (p.get("text") or "")]

    def _gap_ok(ps: list[dict]) -> bool:
        times = sorted(datetime.fromisoformat(p["at"]) for p in ps)
        return all((b - a) >= timedelta(hours=12) for a, b in zip(times, times[1:]))

    add("카드 마감 D-3(월) · D-1(수) 능동 말걸기 — 07:00 조용한 시간 보류 → 07:30 발송 · D-1 은 12h 쿨다운",
        len(d3_posts) == 1 and len(d1_posts) >= 1 and _gap_ok(d1_posts)
        and d3_posts[0]["at"].startswith("2026-12-28T07:30") and d1_posts[0]["at"].startswith("2026-12-30T07:30")
        and any(k.startswith(d3_key) for k in done) and any(k.startswith(d1_key) for k in done),
        f"D-3 {len(d3_posts)}건({d3_posts[0]['at'][:16] if d3_posts else '-'}) · "
        f"D-1 {len(d1_posts)}건([{', '.join(p['at'][5:16] for p in d1_posts)}] · 간격 ≥ 12h {_gap_ok(d1_posts)})")

    # 10. 일요일 21:00 주간 브리핑 1회 + 지난 7일 사용량이 실제 리플레이 기간에서 집계됨
    w_posts = [p for p in posts if "주간 브리핑" in (p.get("text") or "")]
    w_blocks_text = "\n".join(b.get("text", {}).get("text", "") for b in (w_posts[0].get("blocks") or [])) if w_posts else ""
    add("일요일 21:00 주간 브리핑 1건(blocks + 평문) · 재틱에도 중복 0 · 지난 7일 사용 로그 집계 · 다음 주 7일 전체 합계",
        len(w_posts) == 1 and WEEKLY_KEY in done and w_posts[0]["at"].startswith("2027-01-03T21:00")
        and bool(w_posts[0].get("blocks"))
        and "토큰 사용 로그" in w_blocks_text and "토큰 사용 로그 0회" not in w_blocks_text
        and "실제(비모의) 호출 기록 없음" not in w_blocks_text
        and "합계 1교대 · 12.0시간" in w_blocks_text and "일부만 보일 수 있음" not in w_blocks_text,
        f"주간 브리핑 {len(w_posts)}건({w_posts[0]['at'][:16] if w_posts else '-'}) · "
        f"blocks {len(w_posts[0]['blocks']) if w_posts and w_posts[0].get('blocks') else 0}개 · "
        f"사용 로그 행 {usage['rows']}개")

    # 11. 중복 게시 0 (키 있는 글은 모두 1회)
    keyed = [p for p in posts if _has_key_id(p)]
    counts: dict[str, int] = {}
    for p in keyed:
        counts[_post_key(p)] = counts.get(_post_key(p), 0) + 1
    dupes = {k: v for k, v in counts.items() if v > 1}
    add("중복 게시 0 — 메시지 ID 있는 글은 모두 1회", not dupes,
        f"키 있는 글 {len(keyed)}건 중 중복 {len(dupes)}종"
        + (f" {[(k, [p['at'][5:16] + ' ' + (p.get('text') or '')[:24] for p in posts if _post_key(p) == k]) for k in list(dupes)[:3]]}" if dupes else ""))

    # 12. 알림 유실 0 — 기대 알림의 **실제 게시 ID** 대조 + 종료 시 폴백 큐 잔존(queued·ambiguous·dead) 0
    expected_delivered = list(BRIEFING_KEYS) + [
        "budget:2026-12-28:50", "budget:2026-12-28:80", "budget:2026-12-30:50",
        WEEKLY_KEY, dup_ts or "",
    ]
    expected_ids = {k: _key_id(k) for k in expected_delivered if k}
    posted_ids = {_post_key(p) for p in posts}
    delivered_entry_ids = {e.get("id") for e in app.notifier.entries if e.get("status") == "delivered"}
    missing_posts = [k for k, i in expected_ids.items() if i not in posted_ids]
    lost = [k for k in missing_posts if expected_ids[k] not in delivered_entry_ids]
    queue_residue = [e.get("id") for e in app.notifier.entries
                     if e.get("status") in {"queued", "ambiguous", "dead"}]
    add("알림 유실 0 — 기대 알림의 실제 게시 ID 대조 일치 · 종료 시 폴백 큐 잔존(queued/ambiguous/dead) 0",
        not lost and not missing_posts and not queue_residue and not jobs,
        f"기대 {len(expected_ids)}종 · 게시 ID 일치 {len(expected_ids) - len(missing_posts)}종"
        + (f" · 미게시(폴백 delivered) {missing_posts}" if missing_posts else "")
        + f" · 유실 {lost or 0} · 폴백 큐 잔존 {len(queue_residue)}건 · 남은 jobs {len(jobs)}건")

    # 13. 종료 시 미처리 작업 없음
    add("종료(월 00:00 KST) 시 미처리 작업 없음", not jobs, f"남은 jobs {len(jobs)}건" + (f" {list(jobs)[:3]}" if jobs else ""))

    # 14. 외부 요청·유료 호출 0 · 실제 원장 쓰기 0 — 실측
    add("외부 요청 0 · 유료 호출 0 — 실측(외부 HTTP 차단 0회 · 사용 로그 유효 행만 · 유료 0행 · USD 0 · 실제 시트 쓰기 0)",
        net["blocked"] == 0 and usage["paid_rows"] == 0 and Decimal(usage["usd"]) == 0
        and usage["rows"] > 0 and usage["corrupt_rows"] == 0,
        f"차단된 외부 HTTP {net['blocked']}회 · 사용 로그 유효 {usage['rows']}행 · 손상 {usage['corrupt_rows']}행 · "
        f"유료 {usage['paid_rows']}행 · USD {usage['usd']} · 원장 sync 스텁 호출 {ledger.calls}회"
        f"(LedgerSpy 카운터만 — 실제 Google 시트 쓰기 0)")

    result = {"ok": all(a["ok"] for a in assertions), "passed": sum(1 for a in assertions if a["ok"]),
              "total": len(assertions)}

    report = {
        "schema": 1, "generated_at": datetime.now(KST).isoformat(),
        "window": {"start": WEEK_START.isoformat(), "end": WEEK_END.isoformat(), "hours": 168,
                   "step_minutes": STEP_MIN, "ticks": TICKS},
        "result": result, "assertions": assertions,
        "external_requests_blocked": net["blocked"],
        "paid_model_calls": usage["paid_rows"], "total_usd": usage["usd"], "usage_log_rows": usage["rows"],
        "ledger_calls": ledger.calls,
        "counts": {"posts": len(posts), "attempts": len(web.attempts), "done_keys": len(done),
                   "fallback_entries": len(app.notifier.entries), "storm_provider_calls": storm["calls"]},
        "expected_errors": expected_errors, "unexpected_errors": unexpected_errors,
        "budget_final": {"day": app.budget.data.get("day"), "tokens": app.budget.data.get("tokens"),
                         "limit_tokens": DAILY_TOKENS, "usd": app.budget.data.get("usd"),
                         "paused": app.budget.data.get("paused")},
        "posts": [{"at": p["at"][:16], "kind": (p.get("metadata") or {}).get("event_type") or "notice",
                   "pid": _post_key(p), "head": (p.get("text") or "").splitlines()[0][:80],
                   "blocks": bool(p.get("blocks"))}
                  for p in posts],
        "state_root": str(root), "ran_at_real": real_now.isoformat(),
    }
    md_path, js_path = run_dir / "replay-week-report.md", run_dir / "replay-week-report.json"
    report["files"] = {"markdown": str(md_path), "json": str(js_path)}
    report["run_dir"] = str(run_dir)
    archive._atomic_text(js_path, json.dumps(report, ensure_ascii=False, indent=2))
    archive._atomic_text(md_path, render_markdown(report))
    return report


def render_markdown(report: dict) -> str:
    r = report["result"]
    w = report["window"]
    lines = [
        "# jarvis-daemon v16 — 7일 3교대 카오스 & 풀스택 리플레이 리포트",
        "",
        f"- 기간: {w['start'][:16]} → {w['end'][:16]} KST ({w['hours']}시간 · {w['step_minutes']}분 간격 {w['ticks']}틱)",
        f"- 결과: **{'PASS' if r['ok'] else 'FAIL'}** — {r['passed']} / {r['total']} 항목 통과",
        f"- 게시 {report['counts']['posts']}건 · 시도 {report['counts']['attempts']}회 · 완료 키 {report['counts']['done_keys']}개 · "
        f"폴백 엔트리 {report['counts']['fallback_entries']}건",
        f"- 외부 HTTP 차단 {report.get('external_requests_blocked', 0)}회 · 유료 호출 {report.get('paid_model_calls', 0)}회 · "
        f"USD {report.get('total_usd', '0')} · 원장 sync {report.get('ledger_calls', 0)}회 · "
        f"사용 로그 {report.get('usage_log_rows', 0)}행",
        f"- 작업 폴더: `{report.get('state_root', '')}`",
        "",
        "## 판정표",
        "",
    ]
    for a in report["assertions"]:
        lines.append(f"- [{'✓' if a['ok'] else '✗'}] {a['name']}")
        lines.append(f"      {a['detail']}")
    lines += ["", "## 게시된 알림(시각순)", ""]
    for p in report["posts"]:
        lines.append(f"- {p['at']} · {p['kind']} · {p['head']}" + (" · blocks" if p["blocks"] else ""))
    lines += ["", "## 예상한 예외(장애 시나리오)", ""]
    for e in report["expected_errors"]:
        lines.append(f"- {e['at'][:16]} [{e['kind']}] " + (e.get("msg", "")[:100]))
    if report["unexpected_errors"]:
        lines += ["", "## 예상 밖 예외", ""]
        for e in report["unexpected_errors"]:
            lines.append(f"- {e['at'][:16]} {e['msg']}")
    lines += ["", f"리포트: {report['files']['json']}", ""]
    return "\n".join(lines)
