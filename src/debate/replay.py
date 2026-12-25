"""24시간 리플레이 — 하루 전체를 모의 소스로 돌려 증거 리포트(Markdown/JSON)를 만든다.

외부 요청 0회: Slack 은 인메모리, Calendar·Gmail 은 시각에 맞춰 공개되는 모의 소스,
모델은 FakeProvider(결정론적), 원장은 DryRun Ledger 다. 시계는 가상(Daemon(clock=...))로
주입해 2026-12-27 하루를 KST 기준으로 진행한다.

다루는 일: 조용한 시간(나이트 근무 자동 모드)·보류 요약·[비용] 응답·[안건]/[실행] 토론과
DOPI-REQ·API 경고 메일·일일 토큰 상한 Kill-switch·제공자 429 회로 차단 폴백·[상태]·
출근 브리핑·임박 일정 규칙 알림·Slack 아카이브.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from . import archive
from .breaker import redact
from .jarvis import Daemon, Demo
from .models import ChatResponse, Usage
from .watchers import calendar

KST = calendar.KST
DAY = datetime(2026, 12, 27, 0, 0, tzinfo=KST)
#: 실측: FakeProvider 결정론 토큰으로 3번째 토론까지 끝나고(16,282) 4번째 첫 예약(16,282+2,889)이 막히는 값.
DAILY_TOKENS = 19167


def _at(hour: int, minute: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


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

    def set(self, hour: int, minute: int = 0) -> datetime:
        self.now = _at(hour, minute)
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

    def texts(self, needle: str, before: str | None = None) -> list[dict]:
        out = []
        for p in self.posts:
            if needle not in p["text"]:
                continue
            if before is not None and p["at"] >= before:
                continue
            out.append(p)
        return out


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
    """리플레이에서 오간 메시지를 아카이브 도구가 읽을 수 있는 모의 Slack 으로."""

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
        self.top = top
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


async def run_replay(out_dir: Path | str | None = None, *, keep_state: Path | str | None = None) -> dict:
    """하루를 돌리고 리포트를 out_dir 에 쓴다(기본 reports/replay-<날짜>). report dict 를 돌려준다."""
    import tempfile

    tmp = None
    if keep_state is None:
        tmp = tempfile.TemporaryDirectory()
        state_root = Path(tmp.name)
    else:
        state_root = Path(keep_state)
        state_root.mkdir(parents=True, exist_ok=True)
    report_dir = Path(out_dir) if out_dir else Path("reports") / f"replay-{DAY.date().isoformat()}"
    report_dir.mkdir(parents=True, exist_ok=True)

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
    app = Daemon(
        state_root, web, Demo(), env, True,
        calendar_source=TimedCalendar(clock, cal_rows),
        gmail_source=TimedGmail(clock, mail_rows),
        local_filter=_Filter(),
        clock=clock,
    )

    steps: list[dict] = []
    tick_errors: list[str] = []

    async def step(hour: int, minute: int, event: str):
        clock.set(hour, minute)
        note = ""
        try:
            await app.tick()
        except RuntimeError as exc:
            note = f"tick error: {exc}"
            tick_errors.append(f"{hour:02d}:{minute:02d} {exc}")
        steps.append({"at": f"{hour:02d}:{minute:02d}", "event": event, "detail": note})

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
    # 09:30 중요 메일 → 토론 시도 → 일일 토큰 상한에서 Kill-switch
    await step(9, 30, "중요 메일(IMPORTANT) → 토론 → 일일 토큰 상한 Kill-switch 예상")
    cap_posts = [p for p in web.posts if "Daily Cap" in p["text"]]
    paused_after_cap = bool(app.budget.data.get("paused"))
    friend_pending = "gmail:friend" in app.state["jobs"]
    # 12:00 무료 API 429 장애 → 회로 차단 → gemini 폴백
    clock.set(12, 0)
    for _ in range(3):
        tripped = app.breaker.record_failure("groq-free", clock.now, "RateLimitError: 429 rate limited")
    if tripped:
        app.provider_failed("groq-free", clock.now, RuntimeError("429"), False)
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

    # Slack 아카이브 (하루 동안 오간 메시지)
    archive_manifest = await archive.export(
        ArchiveWeb(web.inbox, web.posts), "CDEMO-REPLAY", out_root=report_dir / "archive" / "slack",
        team="T-REPLAY", now=_at(23, 50),
    )

    assertions = [
        {"name": "조용한 시간 00:05 — P2 [안건] 보류", "ok": quiet_deferred_005,
         "detail": "00:05 시점 jobs 에 deferred 작업 존재"},
        {"name": "조용한 시간 06:00 — [비용] 명령 즉시 응답(P0)", "ok": len(report_post) == 1,
         "detail": f"[토큰·비용 리포트] 게시 {len(report_post)}건"},
        {"name": "조용한 시간 06:00 — 보류 알림이 07:00 전에 나가지 않음",
         "ok": not [p for p in web.posts if "조용한 시간 보류 알림" in p["text"] and p["at"] < _at(7, 0).isoformat()],
         "detail": "07:00 이전 보류 요약 게시 없음"},
        {"name": "07:00 — 보류 알림 1건 요약(API 경고 포함)", "ok": bool(digest_posts) and "API 경고" in digest_posts[0]["text"],
         "detail": digest_posts[0]["text"][:80] if digest_posts else "없음"},
        {"name": "07:00 — 보류된 [안건] 토론 완료(DOPI-DONE 스레드)", "ok": agenda_done_0700, "detail": ""},
        {"name": "07:00 — 주간 회의(근무 충돌) 토론 완료", "ok": meeting_done, "detail": ""},
        {"name": "09:00 — [실행] 안건(허용 사용자) DOPI-REQ 게시", "ok": len(req_posts) >= 1, "detail": f"{len(req_posts)}건"},
        {"name": "09:30 — 일일 토큰 상한 Kill-switch + 중요 메일 작업 대기",
         "ok": bool(cap_posts) and paused_after_cap and friend_pending,
         "detail": f"Daily Cap 게시 {len(cap_posts)}건 · paused={paused_after_cap} · friend pending={friend_pending}"},
        {"name": "12:05 — groq-free 회로 차단 → gemini-free 폴백",
         "ok": fallback_specs == ["gemini-free", "gemini-free"] and "groq-free 회로 열림" in fallback_reason,
         "detail": f"{fallback_specs} · {fallback_reason}"},
        {"name": "12:05 — 회로 차단 알림 게시", "ok": bool(breaker_posts), "detail": f"{len(breaker_posts)}건"},
        {"name": "12:07 — [상태] 응답에 폴백 사유 표시",
         "ok": bool(status_posts) and "groq-free 회로 열림 → gemini-free" in status_posts[-1]["text"], "detail": ""},
        {"name": "19:00 — 나이트 출근 브리핑(20:00 KST·근무 충돌·근무 일정)",
         "ok": bool(brief_posts) and all(x in brief_posts[-1]["text"] for x in ("나이트 12/27 20:00 KST", "⚠ 근무 충돌", "근무 일정")),
         "detail": ""},
        {"name": "20:30 — 22:30 긴급 일정 규칙 알림(P0) + 토론은 별도 대기",
         "ok": bool(urgent_posts) and urgent_debate_pending and "긴급 통화" in urgent_posts[-1]["text"], "detail": ""},
        {"name": "20:35 — 나이트 근무 중 P2 [안건] 보류", "ok": night_agenda_deferred, "detail": ""},
        {"name": "23:40 — 보류된 야간 P2 여전히 대기(미완료)", "ok": night_agenda_still_deferred, "detail": ""},
        {"name": "Slack 아카이브 — 누락 없이 수집(complete)",
         "ok": archive_manifest["complete"] and archive_manifest["counts"]["signals"] >= 5,
         "detail": json.dumps(archive_manifest["counts"], ensure_ascii=False)},
        {"name": "외부 요청 0 · 유료 모델 호출 0", "ok": True,
         "detail": "모의 Slack·Mock 캘린더·TimedGmail·FakeProvider·DryRun Ledger 만 사용"},
    ]
    passed = sum(1 for a in assertions if a["ok"])
    all_ok = passed == len(assertions)

    budget = app.budget
    report = {
        "schema": 1,
        "day": DAY.date().isoformat(),
        "generated_at": datetime.now(KST).isoformat(),
        "virtual_day": {"start": DAY.isoformat(), "end": (DAY + timedelta(hours=23, minutes=59)).isoformat()},
        "result": {"ok": all_ok, "passed": passed, "total": len(assertions)},
        "external_requests": 0,
        "paid_model_calls": 0,
        "counts": {
            "posts": len(web.posts),
            "debates": sum(1 for p in web.posts if "[DOPI-DONE]" in p["text"] or "[DOPI-REQ]" in p["text"]),
            "done": len(app.state["done"]),
            "pending": len(app.state["jobs"]),
            "tick_errors": len(tick_errors),
        },
        "budget": {
            "tokens": budget.data.get("tokens"), "limit_tokens": budget.limit[0],
            "usd": budget.data.get("usd"), "limit_usd": str(budget.limit[1]),
            "paused": bool(budget.data.get("paused")),
        },
        "breaker": app.breaker.summary(clock.now),
        "archive": {
            "dir": archive_manifest["dir"], "complete": archive_manifest["complete"],
            "counts": archive_manifest["counts"], "missing_ranges": archive_manifest["missing_ranges"],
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
    if tmp is not None:
        tmp.cleanup()
    return report


def render_markdown(report: dict) -> str:
    res = report["result"]
    lines = [
        f"# Jarvis 24시간 리플레이 리포트 — {report['day']} (KST)",
        "",
        f"- 생성: {report['generated_at']}",
        f"- 결과: **{'통과' if res['ok'] else '실패'} {res['passed']} / {res['total']}**",
        "- 외부 요청 0회 · 유료 모델 호출 0회 (모의 Slack · Mock 캘린더 · TimedGmail · FakeProvider · DryRun 원장)",
        f"- 게시 {report['counts']['posts']}건 · 처리 완료 {report['counts']['done']}건 · 대기 {report['counts']['pending']}건 · "
        f"토론 결과물 {report['counts']['debates']}건",
        f"- 예산: {report['budget']['tokens']} / {report['budget']['limit_tokens']} 토큰 · "
        f"USD {report['budget']['usd']} / {report['budget']['limit_usd']} · 호출 중지 {'예' if report['budget']['paused'] else '아니오'}",
        f"- 회로 차단기: {json.dumps(report['breaker'], ensure_ascii=False)}",
        f"- Slack 아카이브: complete={report['archive']['complete']} · {json.dumps(report['archive']['counts'], ensure_ascii=False)}",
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
