from datetime import datetime, timedelta

import pytest

from debate import briefing, monitor, notify
from debate.jarvis import Daemon, Demo
from debate.watchers import calendar, gmail

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=calendar.KST)


class Web:
    """Slack mock: _call 은 conversations.history 로 messages 를 한 번 돌려주고 비운다."""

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


def cal_event(summary, start, hours, updated="v1"):
    return {
        "summary": summary,
        "id": summary,
        "updated": updated,
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()},
    }


def test_priority_levels():
    assert notify.priority({"notice": "status"}) == "P0"
    assert notify.priority({"notice": "tokens"}) == "P0"
    assert notify.priority({"notice": "briefing"}) == "P0"
    assert notify.priority({"notice": "api_alert", "level": "billing"}) == "P0"
    assert notify.priority({"notice": "api_alert", "level": "limit"}) == "P1"
    assert notify.priority({"notice": "budget"}) == "P1"
    assert notify.priority({"topic": "일정 충돌 · 대응안", "urgent": True}) == "P0"
    assert notify.priority({"topic": "일정 충돌 · 대응안", "urgent": False}) == "P1"
    assert notify.priority({"topic": "개인 메일 대응안 검토. 제목"}) == "P1"
    assert notify.priority({"topic": "회의록 자동화 방안"}) == "P2"
    assert notify.priority({"topic": "[실행] 배포 결과 조회"}) == "P1"


def test_quiet_config_validation_and_off_by_default():
    assert notify.quiet_config({}) == notify.QuietConfig(auto=False, start=None, end=None)
    assert notify.evaluate(NOW, [], notify.quiet_config({})) == {
        "quiet": False, "allowed": {"P0", "P1", "P2"}, "reason": "off",
    }
    cfg = notify.quiet_config({"QUIET_START": "23:00", "QUIET_END": "07:00"})
    assert notify.evaluate(NOW.replace(hour=2, minute=30), [], cfg)["allowed"] == {"P0"}
    assert notify.evaluate(NOW.replace(hour=7), [], cfg)["quiet"] is False
    assert notify.evaluate(NOW.replace(hour=23), [], cfg)["quiet"] is True
    for bad in ({"QUIET_START": "23:00"}, {"QUIET_END": "07:00"},
                {"QUIET_START": "24:00", "QUIET_END": "07:00"},
                {"QUIET_START": "23:00", "QUIET_END": "7"},
                {"QUIET_AUTO": "yes"}):
        with pytest.raises(ValueError):
            notify.quiet_config(bad)


def test_quiet_auto_follows_normalized_night_shift():
    # 캘린더에 24시간으로 길게 적어도 briefing.schedule 이 나이트를 20:00~익일 08:00으로 정규화한다
    rows = [cal_event("나이트", datetime(2026, 1, 9, 8, 0, tzinfo=calendar.KST), 24)]
    events = briefing.schedule(rows)
    start, end, _, shift, _ = events[0]
    assert (start, end, shift) == (
        datetime(2026, 1, 9, 20, 0, tzinfo=calendar.KST),
        datetime(2026, 1, 10, 8, 0, tzinfo=calendar.KST),
        "나이트",
    )
    shifts = notify.normalize_shifts([(a, b, sh) for a, b, _, sh, _ in events if sh])
    cfg = notify.quiet_config({"QUIET_AUTO": "1"})

    during = notify.evaluate(start + timedelta(hours=2), shifts, cfg)
    assert during["quiet"] and during["allowed"] == {"P0", "P1"} and during["reason"] == "night_shift"
    assert notify.evaluate(end + timedelta(minutes=30), shifts, cfg)["quiet"] is False
    sleep = notify.evaluate(end + timedelta(hours=3), shifts, cfg)
    assert sleep["quiet"] and sleep["allowed"] == {"P0"} and sleep["reason"] == "post_night_sleep"
    assert notify.evaluate(end + timedelta(hours=9), shifts, cfg)["quiet"] is False   # 17:00 해제
    late = notify.evaluate(datetime(2026, 1, 8, 23, 30, tzinfo=calendar.KST), shifts, cfg)
    assert late["quiet"] and late["allowed"] == {"P0"}


async def test_quiet_hours_defer_agenda_until_morning(tmp_path):
    web = Web([dict(ts="10.0", text="[안건] 회의록 자동화", user="U1")])
    env = {"OLDEST": "0", "QUIET_START": "23:00", "QUIET_END": "07:00", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, Demo(), env, True)
    await app.tick(NOW.replace(hour=2))
    assert not web.posts                                   # P2 는 보류
    assert app.state["jobs"]["10.0"].get("deferred") is True
    assert "10.0" not in app.state["done"]
    await app.tick(NOW.replace(hour=8))
    assert app.state["done"] == ["10.0"]
    assert len(web.posts) == 2                             # TOKEN-LOG + 합의안 본문
    assert all(kw.get("thread_ts") == "10.0" for _, kw in web.posts)
    assert "[DOPI-DONE]" in web.posts[1][0]


async def test_quiet_hours_still_answer_status_and_add_cost_line(tmp_path):
    web = Web([dict(ts="1.0", text="[상태]")])
    app = Daemon(tmp_path, web, None, {"OLDEST": "0", "QUIET_START": "23:00", "QUIET_END": "07:00"}, True)
    app.budget.data.update(paused=True, warned=True)
    await app.tick(NOW.replace(hour=2))
    assert app.state["done"] == ["status:1.0"]
    body = web.posts[0][0]
    assert "*Jarvis 상태*" in body and "오늘 호출 0회" in body and "WATCH_SLACK=ON" in body


async def test_quiet_auto_uses_calendar_shift_sleep_and_resume(tmp_path):
    shift_start = datetime(2026, 1, 9, 8, 0, tzinfo=calendar.KST)
    rows = [cal_event("나이트", shift_start, 24)]            # 로깅 08:00 → 정규화 20:00~익일 08:00
    web = Web([dict(ts="20.0", text="[안건] 점검", user="U1")])
    env = {"OLDEST": "0", "QUIET_AUTO": "1", "WATCH_CALENDAR": "1", "WATCH_SLACK": "1", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=calendar.MockCalendar(rows))
    await app.tick(datetime(2026, 1, 10, 11, 0, tzinfo=calendar.KST))   # 나이트 퇴근 후 수면(09~17)
    assert not web.posts
    assert app.state["jobs"]["20.0"]["deferred"] is True
    assert app.state["last_shifts"][0][2] == "나이트"
    await app.tick(datetime(2026, 1, 10, 18, 0, tzinfo=calendar.KST))
    assert "20.0" in app.state["done"] and len(web.posts) == 2


async def test_quiet_auto_falls_back_to_last_known_shifts(tmp_path):
    shift_start = datetime(2026, 1, 9, 8, 0, tzinfo=calendar.KST)

    class FlakyCalendar:
        def __init__(self, rows):
            self.rows = rows
            self.fail = False

        async def events(self, start, end):
            if self.fail:
                raise RuntimeError("calendar down")
            return self.rows

    source = FlakyCalendar([cal_event("나이트", shift_start, 24)])
    web = Web([dict(ts="21.0", text="[안건] 확인", user="U1")])
    env = {"OLDEST": "0", "QUIET_AUTO": "1", "WATCH_CALENDAR": "1", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=source)
    await app.tick(datetime(2026, 1, 10, 8, 30, tzinfo=calendar.KST))    # 아직 수면 전 → 깨어 있음
    assert "21.0" in app.state["done"]
    source.fail = True
    web2 = Web([dict(ts="22.0", text="[안건] 두번째", user="U1")])
    app2 = Daemon(tmp_path, web2, Demo(), env, True, calendar_source=source)
    with pytest.raises(RuntimeError):                       # 원천 오류는 tick 끝에서 알리지만
        await app2.tick(datetime(2026, 1, 10, 12, 0, tzinfo=calendar.KST))   # 처리·조용한 시간 판정은 계속된다
    assert app2.state["jobs"]["22.0"]["deferred"] is True
    assert not web2.posts
    assert app2.state["last_shifts"][0][2] == "나이트"


async def test_deferred_budget_and_api_alerts_become_one_digest(tmp_path):
    mailbox = gmail.MockGmail([
        dict(id="w1", **{"from": "alerts@openrouter.ai"}, subject="Rate limit approaching on your OpenRouter key",
             snippet="", labels=[]),
    ])
    web = Web()
    env = {
        "WATCH_SLACK": "0", "WATCH_GMAIL": "1", "OLDEST": "0",
        "QUIET_START": "23:00", "QUIET_END": "07:00", "DAILY_TOKENS": "100000", "DAILY_USD": "10",
    }
    app = Daemon(tmp_path, web, None, env, True, gmail_source=mailbox)
    app.budget.data.update(tokens=60000, usd="0")
    await app.tick(NOW.replace(hour=2))                # 조용한 시간: 둘 다 P1 → 보류
    assert not web.posts
    assert set(app.state["jobs"]) == {
        "api:OpenRouter:limit:2026-01-10T00",
        "budget:2026-01-10:50",
    }
    assert app.state["done"] == ["gmail:w1"]

    await app.tick(NOW.replace(hour=8))                # 조용한 시간 종료 → 한 건 요약
    assert len(web.posts) == 1
    body = web.posts[0][0]
    assert "조용한 시간 보류 알림" in body and "2건" in body
    assert "예산 알림" in body and "API 경고" in body and "OpenRouter" in body
    assert not app.state["jobs"]
    assert set(app.state["done"]) >= {"api:OpenRouter:limit:2026-01-10T00", "budget:2026-01-10:50"}

    await app.tick(NOW.replace(hour=9))                # 재시작·재폴링에도 다시 안 나간다
    assert len(web.posts) == 1


async def test_api_limit_warning_is_p1_and_billing_is_p0(tmp_path):
    mailbox = gmail.MockGmail([
        dict(id="w1", **{"from": "billing@groq.com"}, subject="Usage alert: spend limit approaching", snippet="", labels=[]),
    ])
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_GMAIL": "1", "QUIET_START": "23:00", "QUIET_END": "07:00"}
    app = Daemon(tmp_path, web, None, env, True, gmail_source=mailbox)
    app.budget.data.update(paused=True, warned=True)      # 예산이 멈춰 있어도 규칙 경고는 계속 잡는다
    await app.tick(NOW.replace(hour=2))
    assert not web.posts and app.state["jobs"]["api:Groq:limit:2026-01-10T00"]["deferred"] is True
    await app.tick(NOW.replace(hour=8))                   # 한도 경고는 P1 → 조용한 시간이 끝난 뒤 한 건 요약으로
    assert any("API 경고" in text and "Groq" in text for text, _ in web.posts)

    mailbox2 = gmail.MockGmail([
        dict(id="w2", **{"from": "billing@openai.com"}, subject="Payment failed on OpenAI account", snippet="", labels=[]),
    ])
    web2 = Web()
    (tmp_path / "b").mkdir()
    app2 = Daemon(tmp_path / "b", web2, None, env, True, gmail_source=mailbox2)
    await app2.tick(NOW.replace(hour=2))                  # 과금 의심은 P0 → 조용한 시간에도 즉시
    assert len(web2.posts) == 1
    assert "API 경고" in web2.posts[0][0] and "과금·결제 확인 필요" in web2.posts[0][0]


def test_api_warning_rules():
    def mail(sender, subject, snippet="", labels=()):
        return {"from": sender, "subject": subject, "snippet": snippet, "labels": list(labels)}

    assert monitor.api_warning(mail("noreply@openai.com", "OpenAI usage limit reached"))["kind"] == "limit"
    assert monitor.api_warning(mail("billing@openai.com", "Payment failed on your OpenAI account", "card declined"))["kind"] == "billing"
    g = monitor.api_warning(mail("no-reply@google.com", "Cloud Billing budget alert", "Gemini API quota"))
    assert g["provider"] == "Gemini" and g["kind"] == "limit"
    assert monitor.api_warning(mail("hello@openrouter.ai", "Insufficient credits"))["provider"] == "OpenRouter"
    assert monitor.api_warning(mail("alerts@groq.com", "Usage alert: spend limit", ""))["provider"] == "Groq"
    # 프로모션·스팸 라벨, 신뢰할 수 없는 도메인, 경고 문구 없음 → 잡지 않는다
    assert monitor.api_warning(mail("noreply@openai.com", "usage limit", labels=["CATEGORY_PROMOTIONS"])) is None
    assert monitor.api_warning(mail("noreply@openai.com", "usage limit", labels=["SPAM"])) is None
    assert monitor.api_warning(mail("promo@random.example", "OpenAI quota sale")) is None
    assert monitor.api_warning(mail("noreply@openai.com", "Welcome to ChatGPT")) is None
    # 표시 이름 위조·비슷한 도메인은 통과시키지 않는다 (실제 주소의 도메인을 정확히 비교)
    assert monitor.api_warning(mail("OpenAI Billing <attacker@evil-openai.example>", "usage limit")) is None
    assert monitor.api_warning(mail("billing@openai.com.evil.example", "usage limit")) is None
    assert monitor.api_warning(mail("billing@groq.com.attacker.example", "usage limit")) is None
    # 진짜 서브도메인은 허용
    assert monitor.api_warning(mail("노Reply <no-reply@mail.openai.com>", "usage limit"))["provider"] == "OpenAI"


def test_api_alert_dedupe_buckets(tmp_path):
    app = Daemon(tmp_path, Web(), None, {"WATCH_SLACK": "0"}, True)
    noon = datetime(2026, 1, 10, 12, 10, tzinfo=calendar.KST)
    mail = {"subject": "Usage alert", "from": "billing@groq.com", "snippet": "", "labels": []}
    warn = monitor.api_warning(mail)
    assert app.queue_api_alert(warn, mail, noon) == "api:Groq:limit:2026-01-10T12"
    assert app.queue_api_alert(warn, mail, noon + timedelta(hours=1)) is None      # 같은 6시간 구간
    assert app.queue_api_alert(warn, mail, noon + timedelta(hours=6)) is not None  # 다음 구간

    billing = {"subject": "Payment failed", "from": "billing@openai.com", "snippet": "", "labels": []}
    b = monitor.api_warning(billing)
    assert b["kind"] == "billing"
    assert app.queue_api_alert(b, billing, noon) == "api:OpenAI:billing:2026-01-10T12"
    assert app.queue_api_alert(b, billing, noon + timedelta(minutes=20)) is None   # 1시간 구간
    assert app.queue_api_alert(b, billing, noon + timedelta(hours=1)) == "api:OpenAI:billing:2026-01-10T13"


async def test_budget_threshold_alerts_once_per_day(tmp_path):
    web = Web()
    env = {"WATCH_SLACK": "0", "DAILY_TOKENS": "100000", "DAILY_USD": "10"}
    app = Daemon(tmp_path, web, None, env, True)
    app.budget.data.update(tokens=55000, usd="0")
    await app.tick(NOW)
    assert len(web.posts) == 1 and "50%" in web.posts[0][0]
    await app.tick(NOW + timedelta(minutes=5))
    assert len(web.posts) == 1
    app.budget.data.update(tokens=85000)
    await app.tick(NOW + timedelta(minutes=10))
    assert len(web.posts) == 2 and "80%" in web.posts[1][0]
    assert "budget:2026-01-10:50" in app.state["done"] and "budget:2026-01-10:80" in app.state["done"]


async def test_calendar_expired_alert_is_discarded_and_urgent_passes_quiet(tmp_path):
    quiet_now = datetime(2026, 1, 10, 2, 0, tzinfo=calendar.KST)
    shift_start = datetime(2026, 1, 9, 8, 0, tzinfo=calendar.KST)
    rows = [
        cal_event("나이트", shift_start, 10),                              # 정규화 1/9 20:00~1/10 06:00
        cal_event("늦은 회의", quiet_now + timedelta(hours=2, minutes=30), 1),   # 04:30~05:30, 충돌 P1 (임박 아님)
        cal_event("임박 미팅", quiet_now + timedelta(hours=1), 1),              # 03:00~04:00, 2시간 이내 P0
    ]
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "DAILY_TOKENS": "500000",
           "QUIET_START": "23:00", "QUIET_END": "07:00"}
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=calendar.MockCalendar(rows))
    await app.tick(quiet_now)
    # 급한 일정(P0)은 모델을 기다리지 않고 규칙 알림으로 조용한 시간에도 바로 나간다
    assert "calendar:임박 미팅:v1" in app.state["done"]
    assert app.state["jobs"]["calendar:늦은 회의:v1"]["deferred"] is True
    posts_before = len(web.posts)
    assert posts_before == 1 and "임박 일정 알림" in web.posts[0][0]
    # 보류 중에 일정이 지나가 버림 → 발송 없이 폐기(붙어 있던 토론 작업도 같이)
    await app.tick(quiet_now + timedelta(hours=4))        # 06:00, 여전히 조용한 시간, 늦은 회의는 05:30 종료
    assert "calendar:늦은 회의:v1" in app.state["done"]
    assert "calendar:늦은 회의:v1" not in app.state["jobs"]
    assert "debate:calendar:임박 미팅:v1" not in app.state["jobs"]
    assert len(web.posts) == posts_before
    await app.tick(quiet_now + timedelta(hours=6))        # 08:00, 조용한 시간 끝
    assert len(web.posts) == posts_before


async def test_token_report_command(tmp_path):
    web = Web([dict(ts="5.0", text="[비용]")])
    app = Daemon(tmp_path, web, None, {"OLDEST": "0"}, True)
    now = datetime.now(calendar.KST)
    row = {
        "at": now.astimezone(calendar.KST).astimezone(calendar.KST).isoformat(),
        "day": now.date().isoformat(), "ts": "x", "model": "groq-free/openai/gpt-oss-120b",
        "input": 100, "output": 20, "usd": "0", "estimated": False, "purpose": "debate",
    }
    with (tmp_path / "logs/token_usage.jsonl").open("a", encoding="utf8") as f:
        f.write(__import__("json").dumps(row) + "\n")
    await app.tick(now)
    assert app.state["done"] == ["tokens:5.0"]
    body = web.posts[0][0]
    assert "*토큰·비용 리포트*" in body and "groq-free/openai/gpt-oss-120b" in body
    assert "호출 1회" in body and "120 tok" in body and "예산 · 사용" in body
    assert web.posts[0][1].get("thread_ts") == "5.0"


def test_usage_summary_ignores_other_days_and_bad_lines(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    day = "2026-01-10"
    rows = [
        {"at": "2026-01-10T02:00:00+00:00", "model": "m1", "input": 10, "output": 5, "usd": "0.001"},   # KST 11:00 → 1/10
        {"at": "2026-01-09T14:00:00+00:00", "model": "m1", "input": 7, "output": 3, "usd": "0"},      # KST 23:00 → 1/9
        {"at": "2026-01-10T05:00:00+00:00", "model": "m2", "input": 1, "output": 1, "usd": "0"},      # KST 14:00 → 1/10
    ]
    (logs / "token_usage.jsonl").write_text("not json\n" + "\n".join(__import__("json").dumps(r) for r in rows) + "\n", encoding="utf8")
    usage = monitor.load_usage(tmp_path, day)
    assert len(usage) == 2
    summary = monitor.summarize(usage)
    assert summary["m1"] == {"calls": 1, "input": 10, "output": 5, "usd": summary["m1"]["usd"]}
    assert summary["m2"]["calls"] == 1


async def test_paused_budget_skips_plain_mail_but_still_catches_later_api_warning(tmp_path):
    mailbox = gmail.MockGmail([
        dict(id="plain", **{"from": "friend@example.com"}, subject="안녕", snippet="", labels=["IMPORTANT"]),
        dict(id="bill", **{"from": "billing@openai.com"}, subject="Payment failed on OpenAI account", snippet="", labels=[]),
    ])
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_GMAIL": "1", "EXECUTION_MODE": "cloud"}
    app = Daemon(tmp_path, web, None, env, True, gmail_source=mailbox)
    app.budget.data.update(paused=True, warned=True)
    app.fallback = ""
    await app.tick(NOW)
    # 일반 메일은 모델이 멈춰 있어 건너뛰지만, 뒤에 온 과금 경고는 그대로 잡힌다
    assert "gmail:plain" not in app.state["done"] and "gmail:plain" not in app.state["jobs"]
    assert "gmail:bill" in app.state["done"]
    assert any("API 경고" in text and "OpenAI" in text for text, _ in web.posts)


async def test_deferred_calendar_job_is_promoted_to_p0_when_imminent(tmp_path):
    quiet_now = datetime(2026, 1, 10, 2, 0, tzinfo=calendar.KST)
    shift_start = datetime(2026, 1, 9, 8, 0, tzinfo=calendar.KST)
    rows = [
        cal_event("나이트", shift_start, 10),                                        # 20:00~06:00
        cal_event("늦은 회의", quiet_now + timedelta(hours=2, minutes=50), 2.5),      # 04:50~07:20 → 처음엔 P1
    ]
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "DAILY_TOKENS": "500000",
           "QUIET_START": "23:00", "QUIET_END": "07:00"}
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=calendar.MockCalendar(rows))
    await app.tick(quiet_now)
    assert app.state["jobs"]["calendar:늦은 회의:v1"]["deferred"] is True and not web.posts
    # 02:55 가 되면 04:50 일정이 2시간 이내 → 같은 키의 우선순위가 P0 로 올라 조용한 시간에도 나간다
    await app.tick(quiet_now + timedelta(minutes=55))
    assert "calendar:늦은 회의:v1" in app.state["done"]
    assert len(web.posts) == 1 and "임박 일정 알림" in web.posts[0][0]
    # 대응안 토론(P1)은 별도 작업으로 붙어 조용한 시간이 끝난 뒤 알림 스레드에 달린다
    assert app.state["jobs"]["debate:calendar:늦은 회의:v1"]["thread"] == "1001"
    await app.tick(quiet_now + timedelta(hours=5, minutes=5))     # 07:05, 조용한 시간 끝·일정은 아직 진행 중
    assert "debate:calendar:늦은 회의:v1" in app.state["done"]
    assert len(web.posts) == 3
    assert all(kw.get("thread_ts") == "1001" for _, kw in web.posts[1:])


async def test_urgent_calendar_posts_without_model_when_no_specs(tmp_path):
    now = NOW.replace(hour=12)
    rows = [cal_event("임박 미팅", now + timedelta(hours=1), 1)]
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "EXECUTION_MODE": "cloud"}   # 무료 키 없음 → specs 빈 목록
    app = Daemon(tmp_path, web, None, env, True, calendar_source=calendar.MockCalendar(rows))
    await app.tick(now)
    assert "calendar:임박 미팅:v1" in app.state["done"]
    assert len(web.posts) == 1
    body = web.posts[0][0]
    assert "임박 일정 알림" in body and "모델 호출 없음" in body and "임박 미팅" in body
    # 토론은 별도 작업으로 남아 키·예산이 준비되면 그 스레드에 붙는다
    assert set(app.state["jobs"]) == {"debate:calendar:임박 미팅:v1"}
    assert app.state["jobs"]["debate:calendar:임박 미팅:v1"]["thread"] == "1001"


async def test_urgent_calendar_posts_rule_notice_when_budget_paused(tmp_path):
    now = NOW.replace(hour=12)
    rows = [cal_event("임박 미팅", now + timedelta(hours=1), 1)]
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=calendar.MockCalendar(rows))
    app.budget.data.update(paused=True, warned=True)
    await app.tick(now)
    assert "calendar:임박 미팅:v1" in app.state["done"]
    assert "임박 일정 알림" in web.posts[0][0]
    assert set(app.state["jobs"]) == {"debate:calendar:임박 미팅:v1"}


async def test_urgent_calendar_rule_notice_first_then_debate_in_thread(tmp_path):
    now = NOW.replace(hour=12)
    rows = [cal_event("임박 미팅", now + timedelta(hours=1), 1)]
    web = Web()
    env = {"WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, Demo(), env, True, calendar_source=calendar.MockCalendar(rows))
    await app.tick(now)
    # 모델과 예산이 정상이어도 첫 알림은 규칙 메시지로 즉시 나간다
    assert len(web.posts) == 1 and "임박 일정 알림" in web.posts[0][0]
    assert app.state["jobs"]["debate:calendar:임박 미팅:v1"]["thread"] == "1001"
    await app.tick(now + timedelta(minutes=5))
    assert "debate:calendar:임박 미팅:v1" in app.state["done"]
    assert len(web.posts) == 3
    assert all(kw.get("thread_ts") == "1001" for _, kw in web.posts[1:])


async def test_digest_ambiguous_state_blocks_repost(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    app.state["jobs"]["budget:2026-01-10:50"] = dict(
        notice="budget", thread=None, body="body", deferred=True
    )
    app.state["digest"] = {"keys": ["budget:2026-01-10:50"], "body": "sent?"}
    app.save()
    with pytest.raises(RuntimeError) as exc:
        await app.tick(NOW)
    assert "digest" in str(exc.value)
    assert not web.posts                       # 재게시하지 않고 보류
    assert "budget:2026-01-10:50" in app.state["jobs"]
    # 사람이 Slack 을 대조한 뒤 state.digest 를 지우면 이어서 나간다
    del app.state["digest"]
    app.save()
    await app.tick(NOW + timedelta(minutes=5))
    assert len(web.posts) == 1 and "조용한 시간 보류 알림" in web.posts[0][0]


async def test_digest_recovery_when_post_was_confirmed(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    key = "budget:2026-01-10:50"
    app.state["jobs"][key] = dict(notice="budget", thread=None, body="body", deferred=True)
    app.state["digest"] = {"keys": [key], "body": "sent"}
    app.save()
    # 게시 성공을 확인한 경우: 작업을 done 으로 옮기고 digest 만 지운다 → 다시 안 나간다
    app.state["done"].append(key)
    del app.state["jobs"][key]
    del app.state["digest"]
    app.save()
    await app.tick(NOW)
    assert not web.posts
    # 아직 안 지웠으면 그대로 보류
    app.state["digest"] = {"keys": [], "body": "sent"}
    app.save()
    with pytest.raises(RuntimeError):
        await app.tick(NOW + timedelta(minutes=5))
    assert not web.posts


async def test_digest_sends_in_batches_without_dropping_items(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {"WATCH_SLACK": "0", "DAILY_TOKENS": "500000"}, True)
    for i in range(12):
        app.state["jobs"][f"api:Groq:limit:2026-01-10T{i % 24:02d}:{i}"] = dict(
            notice="api_alert", level="limit", thread=None, body=f"API 경고 {i}", deferred=True
        )
    app.save()
    await app.tick(NOW)
    assert len(web.posts) == 1 and "10건" in web.posts[0][0]
    assert len([k for k in app.state["jobs"] if k.startswith("api:")]) == 2
    await app.tick(NOW + timedelta(minutes=5))
    assert len(web.posts) == 2 and "2건" in web.posts[1][0]
    assert not app.state["jobs"]


async def test_filter_logs_waits_until_quiet_ends(tmp_path):
    web = Web()
    env = {"WATCH_SLACK": "0", "QUIET_START": "23:00", "QUIET_END": "07:00", "DAILY_TOKENS": "500000"}
    app = Daemon(tmp_path, web, None, env, True)
    app.state["filter_logs"] = [{"model": "ollama/qwen2.5:14b", "purpose": "gmail_filter", "input": 1,
                                 "output": 1, "usd": "0", "estimated": False}]
    app.save()
    await app.tick(NOW.replace(hour=2))
    assert not web.posts and len(app.state["filter_logs"]) == 1
    await app.tick(NOW.replace(hour=8))
    assert len(web.posts) == 1 and "[TOKEN-LOG]" in web.posts[0][0]
    assert not app.state["filter_logs"]
