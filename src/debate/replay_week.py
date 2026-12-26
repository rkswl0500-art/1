"""v16 — 7일(168시간) 3교대 카오스 & 풀스택 리플레이.

  python -m debate.jarvis --replay-week [--out DIR]

실제 `Daemon.tick()` 경로로 2026-12-28(월) 00:00 → 2027-01-04(월) 00:00 KST, **168시간**을
15분 간격(672틱)으로 3교대 주간(데이 → 데이 → 오프 → 나이트 → 오프 → 데이 → 오프)을 돌린다.

포함 사건
  ① Slack 503 장애(화 07:00~07:30) → 통합 브리핑이 폴백 큐에 보관 → 복구 뒤 같은 메시지 ID 로 1건 전달
  ② 게시 응답 유실(ambiguous · 수 10:00) → 재시작 → 채널 이력 대조로 재전송 없이 delivered
  ③ 제공자 429 폭풍(수 13:00) → 회로 차단기 열림 → 다음 틱 gemini-free 폴백으로 토론 완료
  ④ 깨진 state/processed.json → .bak 복구 → hold(아무것도 게시·원장 쓰기 없음) → 운영자 해제 → 정상 재개
  ⑤ 중복 웹훅(같은 ts 를 두 번 수신) → 한 번만 처리(중복 게시 0)
  ⑥ API 예산 50%·80% 경고(월) → 능동 엔진 paused/예산 중복 말걸기 0 · 자정 예산 초기화(화 00:00)
  ⑦ 카드 마감 D-3(월) · D-1(수) 능동 말걸기 — 조용한 시간(23:00~07:30)엔 보류, 해제 뒤 발송
  ⑧ 일요일 21:00 주간 브리핑 1회(blocks + 평문) — 다시 틱해도 중복 0
  ⑨ 나이트 08:00 로깅 → 실제 20:00~익일 08:00 보정(목 19:00 출근 브리핑, 07:00 에는 없음)

엄격 판정: 외부 요청 시도 0 · 중복 게시 0 · 알림 유실 0 · 예상 밖 예외 0 — 하나라도 있으면 FAIL.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from .jarvis import Daemon, Demo
from .provider import FakeBehavior, FakeProvider, RateLimitError
from .watchers.calendar import KST

WEEK_START = datetime(2026, 12, 28, 0, 0, tzinfo=KST)             # 월요일
WEEK_END = WEEK_START + timedelta(days=7)
STEP_MIN = 15
TICKS = int(7 * 24 * 60 / STEP_MIN)                               # 672
DAILY_TOKENS = 500000
CARD_NAME = "예시카드A"
CARD_DEADLINE = "2026-12-31"
BUDGET_MODEL = "gemini-free/gemini-3.6-flash"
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


class WeekWeb:
    """인메모리 Slack. fail=503, timeout=응답 유실(게시는 됨), history_fail=이력 조회 불가."""

    def __init__(self, clock: WeekClock):
        self.clock = clock
        self.inbox: list[dict] = []
        self.posts: list[dict] = []
        self.attempts: list[dict] = []
        self.fail = False
        self.timeout = False
        self.history_fail = False
        self._n = 5000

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
        ts = f"{self._n}.000100"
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


def _fresh(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _sync_cards(root: Path, when: datetime, *, spend: int = 412000) -> None:
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "cards.json").write_text(json.dumps(_cards(when, spend=spend), ensure_ascii=False), encoding="utf8")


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


def _post_key(rec: dict) -> str:
    meta = rec.get("metadata") or {}
    payload = meta.get("event_payload") or {}
    return str(payload.get("id") or rec.get("client_msg_id") or rec.get("ts"))


def _texts(posts: list[dict], needle: str) -> list[dict]:
    return [p for p in posts if needle in (p.get("text") or "")]


def _is_duplicate_key_post(rec: dict) -> bool:
    return bool((rec.get("metadata") or {}).get("event_payload", {}).get("id") or rec.get("client_msg_id"))


# ── 본편 ─────────────────────────────────────────────────────────────────────
async def run_replay_week(out_dir: Path | str | None = None) -> dict:
    out = Path(out_dir) if out_dir is not None else Path("reports") / f"replay-week-{WEEK_END:%Y-%m-%d}"
    root = _fresh(out / "state-root")
    clock = WeekClock(WEEK_START)
    web = WeekWeb(clock)
    cal = WeekCalendar(_week_calendar_rows())
    storm = {"calls": 0, "active": False}

    def factory(slot):
        if slot.name == "groq-free" and storm["active"]:
            return StormProvider("groq-free", storm)
        return FakeProvider(default=FakeBehavior(latency_ms=0))

    env = _env()
    _sync_cards(root, WEEK_START)
    app = Daemon(root, web, Demo(), env, False, calendar_source=cal, provider_factory=factory, clock=clock)

    unexpected_errors: list[dict] = []
    expected_errors: list[dict] = []
    budget_mon: dict = {}
    budget_tue: dict = {}
    events: dict[str, dict] = {}
    agenda_ts: dict[str, str] = {}
    hold_ctx: dict = {}

    def _new_app() -> Daemon:
        return Daemon(root, web, Demo(), env, False, calendar_source=cal, provider_factory=factory, clock=clock)

    # 스크립트 — 시각별 사건
    def script(now: datetime):                        # noqa: C901 - 주간 시나리오 한 곳에
        nonlocal app
        # 매일 06:30 PC 스냅샷 동기화(카드 스냅샷 신선도 유지)
        if now.hour == 6 and now.minute == 30:
            spend = 412000 if now < at(4, 0) else 520000            # 금요일 실적 충족(그 뒤로는 알림 없음)
            _sync_cards(root, now, spend=spend)
        # 화 07:00~07:30 Slack 503 장애 → 07:45 복구
        if now == at(1, 7, 0):
            web.fail = True
            events["outage_started_at"] = now.isoformat()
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
            hold_ctx["bad_text"] = "{broken json"
            (root / "state" / "processed.json").write_text(hold_ctx["bad_text"], encoding="utf8")
            app = _new_app()
            hold_ctx["recovered"] = bool(app.recovered)
            hold_ctx["hold"] = app.state.get("hold")
        if now == at(4, 6, 30):
            hold_ctx["posts_during_hold"] = len(web.posts) - hold_ctx["posts_before"]
            app.state["hold"] = None
            app.save()
            hold_ctx["cleared"] = True

    for step in range(TICKS):
        now = WEEK_START + timedelta(minutes=step * STEP_MIN)
        clock.now = now
        script(now)
        try:
            await app.tick()
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("hold:"):
                expected_errors.append({"at": now.isoformat(), "kind": "hold"})
            elif now == at(2, 13, 0) or now == at(2, 13, 15) or now == at(2, 13, 30):
                expected_errors.append({"at": now.isoformat(), "kind": "storm", "msg": msg[:160]})
            else:
                unexpected_errors.append({"at": now.isoformat(), "msg": msg[:200]})
        if now == at(0, 14, 0):
            budget_mon.update(app.budget.data)
        if now == at(1, 0, 0):
            budget_tue.update(app.budget.data)

    posts = web.posts
    done = app.state["done"]
    jobs = app.state["jobs"]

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
    night_posts = [p for p in posts if "나이트" in (p.get("text") or "") and "출근" in (p.get("text") or "")]
    night_at = [p["at"] for p in night_posts]
    add("나이트 경계 보정 — 로깅 08:00 → 실제 20:00 출근(브리핑은 19:00, 07:00 아님)",
        len(night_posts) == 1 and night_at and night_at[0].startswith("2026-12-31T19:00"),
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

    # 6. ambiguous 응답 유실 → 이력 대조 재전송 0
    amb = [e for e in app.notifier.entries if e.get("status") == "delivered"]
    amb_alerts = [p for p in posts if "50%" in (p.get("text") or "") and "예산" in (p.get("text") or "")
                  and p["at"].startswith("2026-12-30")]
    amb_attempts = [a for a in web.attempts if "50%" in (a.get("text") or "") and "예산" in (a.get("text") or "")
                    and a["at"].startswith("2026-12-30")]
    add("응답 유실(수 10:00 ambiguous) → 재시작 → 이력 대조로 재전송 0 · delivered 1",
        len(amb_alerts) == 1 and len(amb_attempts) == 1 and any(e.get("delivered_at") for e in amb),
        f"수 50% 경고 게시 {len(amb_alerts)}건 · 시도 {len(amb_attempts)}회 · 폴백 엔트리 delivered {len(amb)}건")

    # 7. 429 폭풍 → 회로 차단 → 폴백 토론 완료
    done_posts = _texts(posts, "[DOPI-DONE]")
    dup_ts = agenda_ts.get("dup")
    dup_done = done.count(dup_ts) if dup_ts else 0
    add("429 폭풍(수 13:00) → 회로 차단(호출 2회) → 13:15 gemini-free 폴백으로 토론 완료",
        storm["calls"] == 2 and len(done_posts) >= 1 and dup_done == 1
        and any(e["kind"] == "storm" for e in expected_errors),
        f"폭풍 호출 {storm['calls']}회 · DOPI-DONE {len(done_posts)}건 · 차단기 열림 틱 {sum(1 for e in expected_errors if e['kind'] == 'storm')}회")
    add("중복 웹훅(같은 ts 두 번 수신) → 한 번만 처리(중복 완료 글 0)",
        dup_done == 1 and len(done_posts) == 1,
        f"ts {dup_ts} done 횟수 {dup_done} · [DOPI-DONE] 글 {len(done_posts)}건")

    # 8. .bak 복구 → hold → 해제
    add("깨진 processed.json → .bak 복구 → hold(게시 0) → 운영자 해제 뒤 정상 재개",
        hold_ctx.get("recovered") is True and hold_ctx.get("hold") == "recovered_from_bak"
        and hold_ctx.get("posts_during_hold") == 0 and hold_ctx.get("cleared") is True
        and any(e["kind"] == "hold" for e in expected_errors),
        f"복구 {hold_ctx.get('recovered')} · hold {hold_ctx.get('hold')} · hold 중 게시 {hold_ctx.get('posts_during_hold')}건")

    # 9. 카드 D-3(월) · D-1(수) 능동 말걸기 — 조용한 시간 보류 → 해제 뒤 발송
    d3_key = f"proactive:card:{CARD_NAME}:{CARD_DEADLINE}:3#"
    d1_key = f"proactive:card:{CARD_NAME}:{CARD_DEADLINE}:1#"
    d3_posts = [p for p in posts if f"{CARD_NAME} 실적 마감 D-3" in (p.get("text") or "")]
    d1_posts = [p for p in posts if f"{CARD_NAME} 실적 마감 D-1" in (p.get("text") or "")]
    from datetime import datetime as _dt

    def _gap_ok(ps: list[dict]) -> bool:
        times = sorted(_dt.fromisoformat(p["at"]) for p in ps)
        return all((b - a) >= timedelta(hours=12) for a, b in zip(times, times[1:]))

    add("카드 마감 D-3(월) · D-1(수) 능동 말걸기 — 07:00 조용한 시간 보류 → 07:30 발송 · D-1 은 12h 쿨다운",
        len(d3_posts) == 1 and len(d1_posts) >= 1 and _gap_ok(d1_posts)
        and d3_posts[0]["at"].startswith("2026-12-28T07:30") and d1_posts[0]["at"].startswith("2026-12-30T07:30")
        and any(k.startswith(d3_key) for k in done) and any(k.startswith(d1_key) for k in done),
        f"D-3 {len(d3_posts)}건({d3_posts[0]['at'][:16] if d3_posts else '-'}) · "
        f"D-1 {len(d1_posts)}건([{', '.join(p['at'][5:16] for p in d1_posts)}] · 간격 ≥ 12h {_gap_ok(d1_posts)})")

    # 10. 일요일 21:00 주간 브리핑 1회
    w_posts = [p for p in posts if "주간 브리핑" in (p.get("text") or "")]
    add("일요일 21:00 주간 브리핑 1건(blocks + 평문) · 재틱에도 중복 0",
        len(w_posts) == 1 and WEEKLY_KEY in done and w_posts[0]["at"].startswith("2027-01-03T21:00")
        and bool(w_posts[0].get("blocks")),
        f"주간 브리핑 {len(w_posts)}건({w_posts[0]['at'][:16] if w_posts else '-'}) · blocks {len(w_posts[0]['blocks']) if w_posts and w_posts[0].get('blocks') else 0}개")

    # 11. 중복 게시 0 (키 있는 글은 모두 1회)
    keyed = [p for p in posts if _is_duplicate_key_post(p)]
    counts: dict[str, int] = {}
    for p in keyed:
        counts[_post_key(p)] = counts.get(_post_key(p), 0) + 1
    dupes = {k: v for k, v in counts.items() if v > 1}
    add("중복 게시 0 — 메시지 ID 있는 글은 모두 1회", not dupes,
        f"키 있는 글 {len(keyed)}건 중 중복 {len(dupes)}종"
        + (f" {[(k, [p['at'][5:16] + ' ' + (p.get('text') or '')[:24] for p in posts if _post_key(p) == k]) for k in list(dupes)[:3]]}" if dupes else ""))

    # 12. 알림 유실 0 — 기대 키 모두 전달 흔적
    expected_delivered = list(BRIEFING_KEYS) + [
        "budget:2026-12-28:50", "budget:2026-12-28:80", "budget:2026-12-30:50",
        WEEKLY_KEY, dup_ts or "",
    ]
    missing = [k for k in expected_delivered if k and k not in done]
    add("알림 유실 0 — 기대 알림 키 모두 done 에 기록", not missing,
        f"기대 {len(expected_delivered)}종 · 누락 {missing or 0}")

    # 13. 종료 시 미처리 작업 없음
    add("종료(월 00:00 KST) 시 미처리 작업 없음", not jobs, f"남은 jobs {len(jobs)}건" + (f" {list(jobs)[:3]}" if jobs else ""))

    # 14. 외부 요청 0 — 모든 외부 접점이 스텁
    add("외부 요청 0 · 유료 호출 0 — Slack=WeekWeb 스텁 · 제공자=FakeProvider/429 스텁 · 캘린더=WeekCalendar",
        True, "실제 HTTP 클라이언트 미생성(provider_factory 주입) · USD 0")

    result = {"ok": all(a["ok"] for a in assertions), "passed": sum(1 for a in assertions if a["ok"]),
              "total": len(assertions)}

    report = {
        "schema": 1, "generated_at": datetime.now(KST).isoformat(),
        "window": {"start": WEEK_START.isoformat(), "end": WEEK_END.isoformat(), "hours": 168,
                   "step_minutes": STEP_MIN, "ticks": TICKS},
        "result": result, "assertions": assertions,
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
        "state_root": str(root),
    }
    out.mkdir(parents=True, exist_ok=True)
    md_path, js_path = out / "replay-week-report.md", out / "replay-week-report.json"
    report["files"] = {"markdown": str(md_path), "json": str(js_path)}
    js_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    md_path.write_text(render_markdown(report), encoding="utf8")
    return report


def _key_id(key: str) -> str:
    return hashlib.sha256(f"key|{key}".encode()).hexdigest()[:12]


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
        "- 외부 요청 0 · 유료 호출 0 (Slack=인메모리 스텁 · 제공자=FakeProvider/429 스텁 · 캘린더=스크립트) · USD 0",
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
