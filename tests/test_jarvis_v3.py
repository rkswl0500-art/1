from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from debate import briefing, status
from debate.jarvis import Daemon
from debate.watchers import calendar, gmail

NOW = datetime(2026, 1, 1, 19, tzinfo=calendar.KST)


def event(name, hour=8, length=8):
    start = NOW.replace(hour=0) + timedelta(hours=hour)
    return dict(
        summary=name,
        id=name,
        updated="v1",
        start={"dateTime": start.isoformat()},
        end={"dateTime": (start + timedelta(hours=length)).isoformat()},
    )


@pytest.mark.parametrize("command", ["[상태]", " [STATUS] "])
async def test_status_restart(tmp_path, command):
    web = AsyncMock()
    web._call.return_value = {
        "messages": [
            dict(ts="1.0", text=command),
            dict(ts="2.0", text=command, bot_id="bot"),
            dict(ts="3.0", text=command, thread_ts="1.0"),
            dict(ts="4.0", text="[상태] extra"),
        ]
    }
    web.post.return_value = {"ts": "5.0"}
    for _ in range(2):
        app = Daemon(tmp_path, web, None, {"OLDEST": "0"}, True)
        app.brain = AsyncMock()
        app.budget.data.update(paused=True, warned=True, tokens=123, usd="0.25")
        await app.tick()
        app.brain.assert_not_called()
        assert app.state["done"] == ["status:1.0"]
    web.post.assert_awaited_once()
    call = web.post.await_args
    # v9: 게시마다 고유 메시지 ID(중복 게시 방지용 client_msg_id·metadata)가 함께 간다
    assert call.kwargs["thread_ts"] == "1.0"
    assert set(call.kwargs) == {"thread_ts", "client_msg_id", "metadata"}
    assert call.kwargs["metadata"]["event_payload"]["id"]
    assert all(x in call.args[1] for x in ["WATCH_SLACK=ON", "WATCH_GMAIL=OFF", "99,877", "0.75", "123", "0.25"])


@pytest.mark.parametrize("code", [200, 503])
async def test_health(code):
    def respond(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/tags"
        assert request.method == "GET" and "authorization" not in request.headers
        return httpx.Response(code, json={"models": [{}]})

    health = await status.ollama_health(httpx.MockTransport(respond))
    assert ("정상" if code == 200 else "실패") in health


@pytest.mark.parametrize("name,hour", [("오피스", 8), ("데이", 8), ("나이트", 20)])
def test_window(name, hour):
    events = briefing.schedule([event(name), event(name) | {"status": "cancelled"}])
    start = NOW.replace(hour=hour)
    assert not list(briefing.due(events, start, 60))
    assert not list(briefing.due(events, start - timedelta(minutes=31), 30))
    key, work = list(briefing.due(events, (start - timedelta(minutes=30)).astimezone(timezone.utc), 30))[0]
    assert key == f"briefing:2026-01-01:{name}"
    assert work[0] == start


async def test_night_restart(tmp_path):
    web = AsyncMock()
    web.post.return_value = {"ts": "9.0"}
    source = AsyncMock()
    source.events.return_value = [event("[나이트]")] * 2 + [
        event("회의", 25, 1),
        event("경계", 28, 1),
        event("제외", 43, 1),
    ]
    mailbox = gmail.MockGmail(
        [
            dict(id="1", labelIds=["IMPORTANT"], subject="<@ABC>"),
            dict(id="2", labels=["IMPORTANT", "CATEGORY_PROMOTIONS"], subject="광고"),
        ]
    )
    for _ in range(2):
        app = Daemon(
            tmp_path,
            web,
            None,
            {"WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "1"},
            True,
            calendar_source=source,
            gmail_source=mailbox,
        )
        app.budget.data.update(paused=True, warned=True)
        await app.tick(NOW)
        assert app.state["done"] == ["briefing:2026-01-01:나이트"]
        assert app.budget.data["tokens"] == 0
    assert source.events.await_args.args[0] <= NOW.replace(hour=8)
    web.post.assert_awaited_once()
    body = web.post.await_args.args[1]
    assert "20:00 KST" in body and "회의" in body and "경계" in body
    assert body.count("충돌") == 1 and "제외" not in body
    assert "&lt;@ABC&gt;" in body and "광고" not in body
