"""24시간 리플레이 — 하루 전체를 모의 소스로 돌려 증거 리포트(Markdown/JSON)를 만든다.

외부 요청 0회: Slack 은 인메모리, Calendar·Gmail 은 시각에 맞춰 공개되는 모의 소스,
모델은 FakeProvider(결정론적) 또는 장애 시험용 가짜 제공자, 원장은 DryRun Ledger 다.
시계는 가상(Daemon(clock=...))로 주입해 2026-12-27 하루를 KST 기준으로 진행하고,
익일 00:00 예산 초기화·재시작 복구·나이트 종료 경계까지 확인한다.

다루는 일: 조용한 시간(나이트 근무 자동 모드)·보류 요약·[비용] 응답·[안건]/[실행] 토론과
DOPI-REQ·API 경고 메일·일일 토큰 상한 Kill-switch·실제 429 예외로 인한 제공자 회로 차단
폴백·[상태]·출근 브리핑·임박 일정 규칙 알림·Slack 아카이브·데몬 재시작.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import archive, notify
from .breaker import redact
from .jarvis import Daemon, Demo
from .models import ChatResponse, Usage
from .provider import FakeBehavior, FakeProvider, RateLimitError
from .watchers import calendar

KST = calendar.KST
DAY = datetime(2026, 12, 27, 0, 0, tzinfo=KST)
#: 실측: FakeProvider 결정론 토큰으로 3번째 토론까지 끝나고(16,282) 4번째 첫 예약(16,282+2,889)이 막히는 값.
DAILY_TOKENS = 19167
EXPECTED_ASSERTIONS = 24


def _at(hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
    return (DAY + timedelta(days=day_offset)).replace(hour=hour, minute=minute)


def _ts(hour: int, minute: int = 0) -> str:
    return f"{DAY.timestamp() + hour * 3600 + minute * 60:.6f}"


def _cal(name: str, hour: int, minute: int, hours: float) -> dict:
    start = _at(hour, minute)
    return {
        "summary": name, "id": name, "updated": "v1",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()},
    }


class Clock:
    def __init__(self):
        self.now = DAY

    def __call__(self) -> datetime:
        return self.now

    def set(self, hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
        self.now = _at(hour, minute, day_offset)
        return self.now


class ReplayWeb:
    """인메모리 Slack. say() 로 채널에 메시지를 넣고, post() 는 게시 기록만 남긴다."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self.inbox: list[dict] = []
        self.posts: list[dict] = []
        self._counter = 1000

    def say(self, hour: int, minute: int, text: str, user: str = "U1", thread_ts: str | None = None):
        self.inbox.append(dict(ts=_ts(hour, minute), text=text, user=user, **({"thread_ts": thread_ts} if thread_ts else {})))

    async def _call(self, method, params):
        if method == "conversations.history":
            oldest = float(params.get("oldest", "0"))
            inclusive = bool(params.get("inclusive"))
            served = [m for m in self.inbox if float(m["ts"]) > oldest or (inclusive and float(m["ts"]) == oldest)]
            return {"ok": True, "messages": served, "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(f"unexpected Slack method {method}")

    async def post(self, channel, text, *, thread_ts=None):
        self._counter += 1
        ts = f"{self._counter}.000100"
        self.posts.append({"ts": ts, "thread_ts": thread_ts, "text": text, "at": self.clock.now.isoformat()})
        return {"ts": ts}

    def texts(self, needle: str) -> list[dict]:
        return [p for p in self.posts if needle in p["text"]]


class TimedGmail:
    def __init__(self, clock: Clock, rows):
        self.clock = clock
        self.rows = rows             # [(공개 시각, mail dict)]

    async def recent(self):
        return [row for at, row in self.rows if at <= self.clock.now]


class TimedCalendar:
    def __init__(self, clock: Clock, rows):
        self.clock = clock
        self.rows = rows             # [(공개 시각 or None, calendar event dict)]

    async def events(self, start, end):
        return [row for at, row in self.rows if at is None or at <= self.clock.now]


class ArchiveWeb:
    """리플레이에서 오간 모든 메시지(사용자 + 봇 최상위 글 + 스레드 답글)를 아카이브용 Slack 으로."""

    def __init__(self, inbox: list[dict], posts: list[dict]):
        replies: dict[str, list[dict]] = {}
        top: list[dict] = []
        for m in inbox:
            if m.get("thread_ts"):
                continue
            items = [p for p in posts if p.get("thread_ts") == m["ts"]]
            top.append(dict(ts=m["ts"], user=m.get("user", "U1"), text=m["text"],
                            reply_count=len(items), **({"thread_ts": m["ts"]} if items else {})))
            replies[m["ts"]] = [dict(ts=p["ts"], user="U-DOPI", thread_ts=m["ts"], text=p["text"]) for p in items]
        inbox_ts = {m["ts"] for m in inbox}
        for p in posts:
            if p.get("thread_ts") is None and p["ts"] not in inbox_ts:
                top.append(dict(ts=p["ts"], user="U-DOPI", text=p["text"]))
        self.top = sorted(top, key=lambda m: float(m["ts"]))
        self.replies = replies

    async def _call(self, method, params):
        if method == "auth.test":
            return {"ok": True, "team_id": "T-REPLAY"}
        if method == "conversations.history":
            return {"ok": True, "messages": list(self.top), "has_more": False,
                    "response_metadata": {"next_cursor": ""}}
        if method == "conversations.replies":
            root = params["ts"]
            parent = next((m for m in self.top if m["ts"] == root), {"ts": root, "text": ""})
            return {"ok": True, "messages": [parent] + list(self.replies.get(root, [])),
                    "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(method)


class _Filter:
    async def chat(self, req):
        return ChatResponse("DROP", req.model, Usage(10, 1), 0)


class _FlakyProvider:
    """429 예외를 내는 가짜 제공자 — 회로 차단기의 실제 호출 경로를 검증한다."""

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


async def _breaker_scenario(root: Path) -> tuple[list[dict], dict]:
    """실제 429 예외 → BreakerGuard 실패 집계 → 회로 열림 → 같은 틱의 다음 작업은 게이트가 막음
    → 다음 틱 gemini 폴백 토론 완료·예산 정산."""
    b_clock = Clock()
    b_clock.set(12, 0)
    root.mkdir(parents=True, exist_ok=True)
    web = ReplayWeb(b_clock)
    web.say(11, 55, "[안건] 장애 대응 점검")
    web.say(11, 56, "[안건] 후속 점검")
    ts, ts2 = _ts(11, 55), _ts(11, 56)
    counter = {"calls": 0}

    def factory(slot):
        if slot.name == "groq-free":
            return _FlakyProvider("groq-free", counter)
        return FakeProvider(default=FakeBehavior(latency_ms=0))

    env = {
        "OLDEST": "0", "WATCH_SLACK": "1", "EXECUTION_MODE": "cloud",
        "MODELS": "groq-free/openai/gpt-oss-120b", "GROQ_API_KEY": "replay-groq-key",
        "GEMINI_API_KEY": "replay-gemini-key", "DAILY_TOKENS": "500000", "DAILY_USD": "1",
        "BREAKER_THRESHOLD": "2", "BREAKER_COOLDOWN_S": "3600",
    }
    app = Daemon(root, web, Demo(), env, False, provider_factory=factory, clock=b_clock)
    first_error = None
    try:
        await app.tick()
    except RuntimeError as exc:
        first_error = str(exc)
    log_path = root / "logs/token_usage.jsonl"
    rows1 = [json.loads(line) for line in log_path.read_text(encoding="utf8").splitlines() if line.strip()]
    groq_rows = [r for r in rows1 if str(r.get("model", "")).startswith("groq-free/")]
    tripped = app.breaker.is_open("groq-free", b_clock.now)
    failures = app.breaker.data.get("providers", {}).get("groq-free", {}).get("failures")
    tokens_after_fail = app.budget.data.get("tokens", 0)
    a1 = (
        first_error is not None and tripped and failures == 2 and counter["calls"] == 2
        and ts in app.state["jobs"] and ts2 in app.state["jobs"]
        and len(groq_rows) == 2 and all(r.get("estimated") for r in groq_rows)
        and "pending" not in app.budget.data
    )
    a1_detail = (f"제공자 호출 {counter['calls']}회(둘째 작업은 게이트가 거부) · 회로 열림 {tripped} · 실패 {failures}회 · "
                 f"추정 청구 {len(groq_rows)}건 · 토큰 {tokens_after_fail} · pending 없음 {'pending' not in app.budget.data}")

    b_clock.set(12, 5)
    second_error = None
    try:
        await app.tick()
    except RuntimeError as exc:
        second_error = str(exc)
    b_clock.set(12, 10)
    third_error = None
    try:
        await app.tick()
    except RuntimeError as exc:
        third_error = str(exc)
    rows2 = [json.loads(line) for line in log_path.read_text(encoding="utf8").splitlines() if line.strip()]
    gemini_rows = [r for r in rows2 if str(r.get("model", "")).startswith("gemini-free/")]
    specs2 = [s.provider for s in app.specs] if second_error is None else []
    done_posts = [p for p in web.posts if "[DOPI-DONE]" in p["text"]]
    a2 = (
        second_error is None and third_error is None and specs2 == ["gemini-free", "gemini-free"]
        and "groq-free 회로 열림" in app.fallback and ts in app.state["done"] and ts2 in app.state["done"]
        and len(done_posts) >= 2
    )
    a2_detail = (f"폴백 {specs2} · {app.fallback} · 완료 {ts in app.state['done']}/{ts2 in app.state['done']} · "
                 f"DOPI-DONE {len(done_posts)}건 · 오류 {second_error}/{third_error}")

    a3 = (
        len(gemini_rows) >= 12 and app.budget.data.get("usd") == "0"
        and app.budget.data.get("tokens", 0) > tokens_after_fail and "pending" not in app.budget.data
    )
    a3_detail = (f"gemini 기록 {len(gemini_rows)}건 · 토큰 {tokens_after_fail}→{app.budget.data.get('tokens')} · "
                 f"USD {app.budget.data.get('usd')}")
    assertions = [
        {"name": "회로 시나리오 — 실제 429 예외로 회로 차단, 같은 틱의 다음 작업은 게이트가 막음(제공자 호출 2회)",
         "ok": a1, "detail": a1_detail},
        {"name": "회로 시나리오 — 다음 틱 gemini-free 폴백으로 대기 토론 완료(DOPI-DONE)",
         "ok": a2, "detail": a2_detail},
        {"name": "회로 시나리오 — 예산 정산(실패 예약 추정 청구 + 폴백 호출 기록, USD 0)",
         "ok": a3, "detail": a3_detail},
    ]
    detail = {"groq_calls": counter["calls"], "specs_after": specs2, "fallback": app.fallback,
              "tokens": app.budget.data.get("tokens"), "usd": app.budget.data.get("usd"),
              "breaker": app.breaker.summary(b_clock.now)}
    return assertions, detail


class _NetworkBlocked(RuntimeError):
    pass


async def run_replay(out_dir: Path | str | None = None, *, keep_state: Path | str | None = None) -> dict:
    """하루를 돌리고 리포트를 out_dir 에 쓴다(기본 reports/replay-<날짜>). report dict 를 돌려준다."""
    import tempfile

    import httpx

    tmp = None
    if keep_state is None:
        tmp = tempfile.TemporaryDirectory()
        state_root = Path(tmp.name)
    else:
        state_root = Path(keep_state)
        state_root.mkdir(parents=True, exist_ok=True)
    report_dir = Path(out_dir) if out_dir else Path("reports") / f"replay-{DAY.date().isoformat()}"
    report_dir.mkdir(parents=True, exist_ok=True)

    # 외부 HTTP 요청을 실제로 막고 횟수를 센다 — "외부 요청 0회"를 증거로 만든다.
    net = {"blocked": 0}
    original_send = httpx.AsyncClient.send

    async def blocked_send(self, request, *args, **kwargs):
        net["blocked"] += 1
        raise _NetworkBlocked(f"external network call blocked in replay: {request.method} {request.url}")

    httpx.AsyncClient.send = blocked_send
    try:
        return await _run_guarded(state_root, report_dir, net, tmp)
    finally:
        httpx.AsyncClient.send = original_send
        if tmp is not None:
            tmp.cleanup()


async def _run_guarded(state_root: Path, report_dir: Path, net: dict, tmp) -> dict:
    clock = Clock()
    web = ReplayWeb(clock)
    cal_rows = [
        (None, _cal("나이트", 8, 0, 24)),                   # 로깅 08:00 → 정규화 20:00~익일 08:00
        (None, _cal("주간 회의", 21, 0, 1)),                # 나이트 근무와 충돌(21:00~22:00)
        (_at(20, 20), _cal("긴급 통화", 22, 30, 0.5)),      # 20:20 에 추가된 22:30 일정 → 20:30 에 임박 P0
    ]
    mail_rows = [
        (_at(1, 25), dict(id="api-openrouter", **{"from": "alerts@openrouter.ai"},
                          subject="Rate limit approaching on your OpenRouter API key", snippet="", labels=[])),
        (_at(9, 25), dict(id="promo", **{"from": "shop@example.com"}, subject="광고메일 — 주간 할인",
                          snippet="", labels=["CATEGORY_PROMOTIONS"])),
        (_at(9, 25), dict(id="friend", **{"from": "friend@example.com"}, subject="주말에 시간 돼?",
                          snippet="", labels=["IMPORTANT"])),
    ]
    env = {
        "OLDEST": "0", "WATCH_SLACK": "1", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "1",
        "EXECUTION_MODE": "cloud", "MODELS": "groq-free/openai/gpt-oss-120b",
        "GROQ_API_KEY": "replay-groq-key", "GEMINI_API_KEY": "replay-gemini-key",
        "QUIET_AUTO": "1", "BRIEFING_MINUTES": "60",
        "DAILY_TOKENS": str(DAILY_TOKENS), "DAILY_USD": "1", "EXEC_USERS": "U1",
        "API_ALERT_BUCKET_HOURS": "6",
    }
    sources = dict(calendar_source=TimedCalendar(clock, cal_rows), gmail_source=TimedGmail(clock, mail_rows),
                   local_filter=_Filter(), clock=clock)
    app = Daemon(state_root, web, Demo(), env, True, **sources)

    steps: list[dict] = []
    unexpected_errors: list[str] = []
    expected_hits: dict[str, int] = {}

    async def step(hour: int, minute: int, event: str, *, expect_error: str | None = None, day_offset: int = 0,
                   when: datetime | None = None):
        if when is not None:
            clock.now = when
        else:
            clock.set(hour, minute, day_offset)
        label = when.strftime("%m-%d %H:%M") if when is not None else (
            f"{hour:02d}:{minute:02d}" if day_offset == 0 else f"익일 {hour:02d}:{minute:02d}")
        note = ""
        try:
            await app.tick()
        except RuntimeError as exc:
            text = str(exc)
            if expect_error and expect_error in text:
                expected_hits[expect_error] = expected_hits.get(expect_error, 0) + 1
                note = f"예상된 오류({expect_error}): {text[:100]}"
            else:
                unexpected_errors.append(f"{label} {text[:160]}")
                note = f"예상 밖 오류: {text[:160]}"
        steps.append({"at": label, "event": event, "detail": note})

    # 00:05 조용한 시간(나이트 전 휴식 23:00~07:00): P2 안건은 보류
    web.say(0, 0, "[안건] 주간 정리 자동화 방안")
    await step(0, 5, "조용한 시간 — [안건] P2 도착(보류 예상)")
    quiet_deferred_005 = bool(app.state["jobs"].get(_ts(0, 0), {}).get("deferred")) and _ts(0, 0) not in app.state["done"]
    # 01:30 OpenRouter 한도 경고 메일 → P1 보류
    await step(1, 30, "OpenRouter 한도 경고 메일 공개 → API 경고 P1 보류 예상")
    # 05:59 [비용] 명령 → P0 즉시 응답
    web.say(5, 59, "[비용]")
    await step(6, 0, "조용한 시간 중 [비용] 명령 → 즉시 응답")
    report_post = [p for p in web.posts if "*토큰·비용 리포트*" in p["text"]]
    # 07:00 조용한 시간 종료 → 보류 알림 1건 요약 + 보류된 토론 두 건 처리
    await step(7, 0, "조용한 시간 종료 → 보류 알림 요약 + [안건]·주간 회의 토론")
    digest_posts = [p for p in web.posts if "조용한 시간 보류 알림" in p["text"]]
    agenda_done_0700 = any(p.get("thread_ts") == _ts(0, 0) and "[DOPI-DONE]" in p["text"] for p in web.posts)
    meeting_done = "calendar:주간 회의:v1" in app.state["done"]
    # 09:00 [실행] 안건(허용 사용자 U1) → 합의 → DOPI-REQ
    web.say(9, 0, "[안건] [실행] 주간 보고서 초안 확인")
    await step(9, 0, "[실행] 안건(허용 사용자) → 토론 → DOPI-REQ 예상")
    req_posts = [p for p in web.posts if "[DOPI-REQ]" in p["text"]]
    # 09:30 중요 메일 → 토론 시도 → 일일 토큰 상한에서 Kill-switch (이 틱의 오류는 예상된 것)
    await step(9, 30, "중요 메일(IMPORTANT) → 토론 → 일일 토큰 상한 Kill-switch 예상", expect_error="gmail:friend")
    cap_posts = [p for p in web.posts if "Daily Cap" in p["text"]]
    paused_after_cap = bool(app.budget.data.get("paused"))
    friend_pending = "gmail:friend" in app.state["jobs"]
    # 12:00 무료 API 429 장애 → 회로 차단 → gemini 폴백
    clock.set(12, 0)
    for _ in range(3):
        tripped = app.breaker.record_failure("groq-free", clock.now, "RateLimitError: 429 rate limited")
    if tripped:
        app.provider_failed("groq-free", clock.now, RateLimitError("429 rate limited"), False)
    await step(12, 5, "groq-free 429 ×3 → 회로 차단 → gemini-free 폴백 예상")
    fallback_specs = [s.provider for s in app.specs]
    fallback_reason = app.fallback
    breaker_posts = [p for p in web.posts if "회로 차단" in p["text"]]
    web.say(12, 6, "[상태]")
    await step(12, 7, "[상태] 명령 → 폴백 사유 표시")
    status_posts = [p for p in web.posts if "*Jarvis 상태*" in p["text"]]
    # 19:00 나이트 출근 60분 전 → 출근 브리핑
    await step(19, 0, "나이트 출근 60분 전 → 출근 브리핑")
    brief_posts = [p for p in web.posts if "*출근 브리핑*" in p["text"]]
    # 20:30 근무 중(20:00~08:00): 22:30 긴급 일정 공개 → 규칙 알림 P0, 토론 작업은 대기
    await step(20, 30, "나이트 근무 중 22:30 일정 임박 → 규칙 알림 P0(예산 중지와 무관)")
    urgent_posts = [p for p in web.posts if "임박 일정 알림" in p["text"]]
    urgent_debate_pending = "debate:calendar:긴급 통화:v1" in app.state["jobs"]
    # 20:35 나이트 근무 중 P2 안건 → 보류(근무 중 P0·P1만)
    web.say(20, 35, "[안건] 야간 정리 메모")
    await step(20, 35, "나이트 근무 중 [안건] P2 → 보류 예상")
    night_agenda = _ts(20, 35)
    night_agenda_deferred = bool(app.state["jobs"].get(night_agenda, {}).get("deferred"))
    await step(23, 40, "나이트 근무 계속(익일 08:00까지) — 보류 유지")
    night_agenda_still_deferred = night_agenda in app.state["jobs"] and night_agenda not in app.state["done"]

    # 23:59 데몬 재시작(같은 state) → 대기 작업·완료 목록 복구, 같은 틱에 새 게시 없음
    clock.set(23, 59)
    posts_before_restart = len(web.posts)
    app = Daemon(state_root, web, Demo(), env, True, **sources)
    restart_state_ok = set(app.state["jobs"]) == set(json.loads((state_root / "state/processed.json").read_text(encoding="utf8"))["jobs"])
    await step(23, 59, "23:59 — 데몬 재시작(같은 state) → 대기 작업 복구 확인")
    restart_no_dup = len(web.posts) == posts_before_restart
    restart_ok = restart_state_ok and restart_no_dup and night_agenda == _ts(20, 35)

    # 익일 00:00 자정 — 예산 초기화 + 밤 근무 중이라 P1 작업(중요 메일·긴급 일정 토론) 재개, P2 는 계속 보류
    budget_eod = dict(app.budget.data)
    next_day = _at(0, 0, 1)
    await step(0, 0, "익일 00:00 — 예산 자정 초기화 → 중지 해제, 대기 P1 토론 재개", day_offset=1)
    next_budget = dict(app.budget.data)
    midnight_ok = (
        budget_eod.get("paused") is True and budget_eod.get("day") == "2026-12-27"
        and next_budget.get("day") == "2026-12-28" and not next_budget.get("paused")
        and next_budget.get("tokens", 0) > 0 and next_budget.get("tokens", 0) < DAILY_TOKENS
        and "gmail:friend" in app.state["done"] and "debate:calendar:긴급 통화:v1" in app.state["done"]
        and night_agenda in app.state["jobs"]
    )
    midnight_detail = (f"27일 {budget_eod.get('tokens')} 토큰 중지 → 28일 {next_budget.get('tokens')} 토큰 "
                       f"paused={next_budget.get('paused')} · 재개 완료 "
                       f"{'gmail:friend' in app.state['done']}/{'debate:calendar:긴급 통화:v1' in app.state['done']} · "
                       f"야간 P2 대기 {night_agenda in app.state['jobs']}")

    # 나이트 종료 08:00 · 수면창 09:00~17:00 경계 (같은 정규화 근무로 quiet 판정)
    shifts = notify.normalize_shifts(notify.shifts_from_state(app.state))
    cfg = notify.quiet_config(env)

    def q(hour: int, minute: int, day_offset: int = 1):
        return notify.evaluate(_at(hour, minute, day_offset), shifts, cfg)

    boundary_checks = {
        "07:59 나이트 근무 중(P0·P1 허용)": q(7, 59)["quiet"] and q(7, 59)["allowed"] == {"P0", "P1"},
        "08:00 나이트 종료 → 조용한 시간 아님": not q(8, 0)["quiet"],
        "08:30 낮 깨어 있음": not q(8, 30)["quiet"],
        "09:00 퇴근 수면(P0만)": q(9, 0)["quiet"] and q(9, 0)["allowed"] == {"P0"},
        "16:59 퇴근 수면(P0만)": q(16, 59)["quiet"] and q(16, 59)["allowed"] == {"P0"},
        "17:00 수면 끝 → 조용한 시간 아님": not q(17, 0)["quiet"],
    }
    boundary_ok = all(boundary_checks.values())
    boundary_detail = ", ".join(f"{k}={v}" for k, v in boundary_checks.items())

    # Slack 아카이브 — 하루 동안 오간 모든 메시지(사용자 + 봇 최상위 + 스레드 답글)
    manifest = await archive.export(
        ArchiveWeb(web.inbox, web.posts), "CDEMO-REPLAY", out_root=report_dir / "archive" / "slack",
        team="T-REPLAY", now=_at(23, 50, 1),
    )
    archived_ts: set[str] = set()
    arc_dir = Path(manifest["dir"])
    payload = json.loads((arc_dir / "messages.json").read_text(encoding="utf8"))

    def collect(obj):
        if isinstance(obj, dict):
            if isinstance(obj.get("ts"), (str, int, float)):
                archived_ts.add(str(obj["ts"]))
            for value in obj.values():
                collect(value)
        elif isinstance(obj, list):
            for value in obj:
                collect(value)

    collect(payload.get("messages"))
    collect(payload.get("threads"))
    expected_ts = {m["ts"] for m in web.inbox} | {p["ts"] for p in web.posts}
    archive_ts_ok = archived_ts == expected_ts and manifest["complete"] and not manifest["missing_ranges"]
    archive_detail = (f"기대 {len(expected_ts)}건 · 보관 {len(archived_ts)}건 · 누락 {len(expected_ts - archived_ts)} · "
                      f"여분 {len(archived_ts - expected_ts)} · complete={manifest['complete']} · "
                      f"signals={manifest['counts'].get('signals')}")

    # 회로 차단기 실제 경로 시나리오 (별도 상태 폴더, 예산 소진과 분리)
    breaker_assertions, breaker_detail = await _breaker_scenario(state_root / "breaker-scenario")

    total_usd = sum((Decimal(str(r.get("usd") or "0"))
                     for r in [json.loads(x) for x in (state_root / "logs/token_usage.jsonl").read_text(encoding="utf8").splitlines() if x.strip()]),
                    Decimal(0))
    no_external_ok = net["blocked"] == 0 and total_usd == 0 and app.fake is True

    assertions = [
        {"name": "조용한 시간 00:05 — P2 [안건] 보류", "ok": quiet_deferred_005,
         "detail": "00:05 시점 jobs 에 deferred 작업 존재"},
        {"name": "조용한 시간 06:00 — [비용] 명령 즉시 응답(P0)", "ok": len(report_post) == 1,
         "detail": f"[토큰·비용 리포트] 게시 {len(report_post)}건"},
        {"name": "조용한 시간 06:00 — 보류 알림이 07:00 전에 나가지 않음",
         "ok": not [p for p in web.posts if "조용한 시간 보류 알림" in p["text"] and p["at"] < _at(7, 0).isoformat()],
         "detail": "07:00 이전 보류 요약 게시 없음"},
        {"name": "07:00 — 보류 알림 요약 정확히 1건(API 경고 포함)",
         "ok": len(digest_posts) == 1 and "API 경고" in digest_posts[0]["text"],
         "detail": f"요약 {len(digest_posts)}건"},
        {"name": "07:00 — 보류된 [안건] 토론 완료(DOPI-DONE 스레드)", "ok": agenda_done_0700, "detail": ""},
        {"name": "07:00 — 주간 회의(근무 충돌) 토론 완료", "ok": meeting_done, "detail": ""},
        {"name": "09:00 — [실행] 안건(허용 사용자) DOPI-REQ 게시", "ok": len(req_posts) >= 1, "detail": f"{len(req_posts)}건"},
        {"name": "09:30 — 일일 토큰 상한 Kill-switch + 중요 메일 작업 대기",
         "ok": len(cap_posts) == 1 and paused_after_cap and friend_pending and expected_hits.get("gmail:friend") == 1,
         "detail": f"Daily Cap 게시 {len(cap_posts)}건 · paused={paused_after_cap} · friend pending={friend_pending} · "
                   f"예상 오류 {expected_hits.get('gmail:friend', 0)}회"},
        {"name": "12:05 — groq-free 회로 차단 → gemini-free 폴백",
         "ok": fallback_specs == ["gemini-free", "gemini-free"] and "groq-free 회로 열림" in fallback_reason,
         "detail": f"{fallback_specs} · {fallback_reason}"},
        {"name": "12:05 — 회로 차단 알림 게시", "ok": len(breaker_posts) == 1, "detail": f"{len(breaker_posts)}건"},
        {"name": "12:07 — [상태] 응답에 폴백 사유 표시",
         "ok": bool(status_posts) and "groq-free 회로 열림 → gemini-free" in status_posts[-1]["text"], "detail": ""},
        {"name": "19:00 — 나이트 출근 브리핑(20:00 KST·근무 충돌·근무 일정)",
         "ok": bool(brief_posts) and all(x in brief_posts[-1]["text"] for x in ("나이트 12/27 20:00 KST", "⚠ 근무 충돌", "근무 일정")),
         "detail": ""},
        {"name": "20:30 — 22:30 긴급 일정 규칙 알림(P0) + 토론은 별도 대기",
         "ok": bool(urgent_posts) and urgent_debate_pending and "긴급 통화" in urgent_posts[-1]["text"], "detail": ""},
        {"name": "20:35 — 나이트 근무 중 P2 [안건] 보류", "ok": night_agenda_deferred, "detail": ""},
        {"name": "23:40 — 보류된 야간 P2 여전히 대기(미완료)", "ok": night_agenda_still_deferred, "detail": ""},
        {"name": "23:59 — 데몬 재시작 후 대기 작업 복구·중복 게시 없음",
         "ok": restart_ok, "detail": f"상태 일치 {restart_state_ok} · 새 게시 없음 {restart_no_dup}"},
        {"name": "익일 00:00 — 예산 자정 초기화로 중지 해제·대기 P1 작업 재개",
         "ok": midnight_ok, "detail": midnight_detail},
        {"name": "익일 경계 — 나이트 08:00 종료·수면창 09:00~17:00",
         "ok": boundary_ok, "detail": boundary_detail},
        {"name": "Slack 아카이브 — 모든 메시지 ts 집합 일치(누락 0, complete)",
         "ok": archive_ts_ok, "detail": archive_detail},
        {"name": "예상 밖 tick 예외 없음",
         "ok": not unexpected_errors, "detail": "; ".join(unexpected_errors) or "없음(예상된 Daily Cap 오류 1회만)"},
        {"name": "외부 요청 0 · 유료 모델 호출 0",
         "ok": no_external_ok,
         "detail": f"차단된 외부 HTTP {net['blocked']}회 · 토큰 로그 USD 합계 {total_usd} · fake={app.fake}"},
    ] + breaker_assertions
    passed = sum(1 for a in assertions if a["ok"])
    all_ok = passed == len(assertions)

    report = {
        "schema": 1,
        "day": DAY.date().isoformat(),
        "generated_at": datetime.now(KST).isoformat(),
        "virtual_day": {"start": DAY.isoformat(), "end": next_day.isoformat()},
        "result": {"ok": all_ok, "passed": passed, "total": len(assertions)},
        "external_requests_blocked": net["blocked"],
        "paid_model_calls": 0,
        "total_usd": str(total_usd),
        "counts": {
            "posts": len(web.posts),
            "debates": sum(1 for p in web.posts if "[DOPI-DONE]" in p["text"] or "[DOPI-REQ]" in p["text"]),
            "done": len(app.state["done"]),
            "pending": len(app.state["jobs"]),
            "unexpected_tick_errors": len(unexpected_errors),
        },
        "budget": {
            "tokens": budget_eod.get("tokens"), "limit_tokens": DAILY_TOKENS,
            "usd": budget_eod.get("usd"), "limit_usd": "1",
            "paused": bool(budget_eod.get("paused")),
        },
        "next_day_budget": {
            "day": next_budget.get("day"), "tokens": next_budget.get("tokens"),
            "usd": next_budget.get("usd"), "paused": bool(next_budget.get("paused")),
        },
        "breaker": app.breaker.summary(clock.now),
        "breaker_scenario": breaker_detail,
        "archive": {
            "dir": manifest["dir"], "complete": manifest["complete"],
            "counts": manifest["counts"], "missing_ranges": manifest["missing_ranges"],
            "expected_ts": len(expected_ts), "archived_ts": len(archived_ts),
        },
        "assertions": assertions,
        "steps": steps,
        "posts": [{"at": p["at"], "thread_ts": p["thread_ts"], "text": redact(p["text"])[:400]} for p in web.posts],
    }
    json_path = report_dir / "replay-report.json"
    md_path = report_dir / "replay-report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    md_path.write_text(render_markdown(report), encoding="utf8")
    report["files"] = {"json": str(json_path), "markdown": str(md_path)}
    report["_state_root"] = str(state_root) if tmp is None else None
    return report


def render_markdown(report: dict) -> str:
    res = report["result"]
    lines = [
        f"# Jarvis 24시간 리플레이 리포트 — {report['day']} (KST)",
        "",
        f"- 생성: {report['generated_at']}",
        f"- 결과: **{'통과' if res['ok'] else '실패'} {res['passed']} / {res['total']}**",
        "- 모의 Slack · Mock 캘린더 · TimedGmail · FakeProvider(장애 시험은 429 가짜 제공자) · DryRun 원장",
        f"- 차단된 외부 HTTP {report['external_requests_blocked']}회 · 유료 모델 호출 0회 · USD {report['total_usd']}",
        f"- 게시 {report['counts']['posts']}건 · 처리 완료 {report['counts']['done']}건 · 대기 {report['counts']['pending']}건 · "
        f"토론 결과물 {report['counts']['debates']}건 · 예상 밖 오류 {report['counts']['unexpected_tick_errors']}건",
        f"- 27일 예산: {report['budget']['tokens']} / {report['budget']['limit_tokens']} 토큰 · "
        f"USD {report['budget']['usd']} / {report['budget']['limit_usd']} · 호출 중지 {'예' if report['budget']['paused'] else '아니오'}",
        f"- 28일 예산: {report['next_day_budget']['tokens']} 토큰 · paused {report['next_day_budget']['paused']}",
        f"- 회로 차단기: {json.dumps(report['breaker'], ensure_ascii=False)}",
        f"- Slack 아카이브: complete={report['archive']['complete']} · ts 기대 {report['archive']['expected_ts']} / 보관 {report['archive']['archived_ts']} · "
        f"{json.dumps(report['archive']['counts'], ensure_ascii=False)}",
        "",
        "## 검증 항목",
    ]
    for a in report["assertions"]:
        mark = "✓" if a["ok"] else "✗"
        extra = f" — {a['detail']}" if a["detail"] else ""
        lines.append(f"- [{mark}] {a['name']}{extra}")
    lines += ["", "## 하루 타임라인"]
    for s in report["steps"]:
        detail = f" · {s['detail']}" if s["detail"] else ""
        lines.append(f"- **{s['at']}** {s['event']}{detail}")
    lines += ["", "## 게시된 메시지 (요약)"]
    for p in report["posts"]:
        where = f"thread {p['thread_ts']}" if p["thread_ts"] else "채널"
        first = " ".join(p["text"].split())[:140]
        lines.append(f"- {p['at'][11:16]} · {where} — {first}")
    return "\n".join(lines) + "\n"
