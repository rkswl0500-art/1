import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from debate.jarvis import Daemon, Demo
from debate.models import ChatResponse, Usage
from debate.watchers import calendar, gmail, gog

NOW = datetime(2026, 1, 1, 21, tzinfo=calendar.KST)


def event(title, start, end):
    def point(hours):
        return {"dateTime": (NOW + timedelta(hours=hours)).isoformat()}

    return dict(summary=title, id=title, updated="v1", start=point(start), end=point(end))


@pytest.mark.parametrize("name", ["오피스", "데이 근무", "[나이트]"])
async def test_overlap(name):
    rows = [
        event(name, -1, 10),
        event("예약", 4, 5),
        event("경계", 10, 11),
        event("임박", 2, 3),
        event("다음", 48, 49),
        event("취소", 1, 2) | {"status": "cancelled"},
    ]
    items = await calendar.poll(calendar.MockCalendar(rows), NOW)
    assert set(items) == {"calendar:예약:v1", "calendar:임박:v1"}
    assert "충돌" in items["calendar:예약:v1"]["topic"]
    assert "임박" in items["calendar:임박:v1"]["topic"]


async def test_later_and_revision():
    row = event("회의", 3, 4)
    source = calendar.MockCalendar([row])
    assert not await calendar.poll(source, NOW)
    for version in ("1", "2"):
        row["updated"] = version
        assert f"calendar:회의:{version}" in await calendar.poll(source, NOW + timedelta(hours=1))


def model(label):
    return AsyncMock(chat=AsyncMock(return_value=ChatResponse(label, "qwen2.5:14b", Usage(20, 1), 0)))


@pytest.mark.parametrize("label", [*gmail.LABELS, "DROP"])
async def test_categories(label):
    result = await gmail.classify(model(label), "llama3.1:8b", dict(subject="test", labels=[]))
    assert (result is None) == (label == "DROP")


async def test_restart(tmp_path):
    provider = model("API")
    source = gmail.MockGmail(
        [dict(id="a", subject="[실행] x", snippet="PRIVATE"), dict(id="b", labels=["CATEGORY_PROMOTIONS"])]
    )
    web = AsyncMock()
    web.post.return_value = {"ts": "9.0"}
    for _ in range(2):
        app = Daemon(
            tmp_path,
            web,
            Demo(),
            {"WATCH_SLACK": "0", "WATCH_GMAIL": "1"},
            True,
            gmail_source=source,
            local_filter=provider,
        )
        await app.tick()
        assert sorted(app.state["done"]) == ["gmail:a", "gmail:b"]
        assert "PRIVATE" not in app.path.read_text(encoding="utf8")
    assert provider.chat.await_count == 2
    posts = [call.args[1] for call in web.post.await_args_list]
    assert sum(p.startswith("[DOPI-DONE]") for p in posts) == 1
    assert "gmail_filter" in posts[0] and "USD 0" in posts[0]
    web._call.assert_not_called()


@pytest.mark.parametrize("cap,label", [("1", "API"), ("10000", "unknown")])
async def test_no_fallback(tmp_path, cap, label):
    provider = model(label)
    app = Daemon(
        tmp_path,
        Demo(),
        Demo(),
        {"WATCH_SLACK": "0", "WATCH_GMAIL": "1", "DAILY_TOKENS": cap},
        True,
        gmail_source=gmail.MockGmail([dict(id="x")]),
        local_filter=provider,
    )
    with pytest.raises(RuntimeError):
        await app.tick()
    assert not app.state["done"] and not app.state["jobs"]
    assert app.budget.data["paused"] == (cap == "1")
    assert provider.chat.await_count == int(cap != "1")


async def test_gog(monkeypatch):
    def run(args, **kwargs):
        assert "--readonly" in args and "--json" in args
        field = "events" if "calendar" in args else "messages"
        return type("Response", (), {"stdout": json.dumps({"ok": True, "data": {field: [{"id": "1"}]}})})

    monkeypatch.setattr(gog.subprocess, "run", run)
    assert await calendar.GogCalendar().events(NOW, NOW) == await gmail.GogGmail().recent()


async def test_local_filter_http(tmp_path, monkeypatch):
    import httpx

    def respond(request):
        assert str(request.url) == "http://127.0.0.1:11434/v1/chat/completions"
        assert "authorization" not in request.headers
        assert json.loads(request.content)["model"] == "llama3.1:8b"
        return httpx.Response(
            200,
            json={
                "model": "llama3.1:8b",
                "choices": [{"message": {"content": "DROP"}}],
                "usage": {"prompt_tokens": 25, "completion_tokens": 1},
            },
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    app = Daemon(
        tmp_path,
        Demo(),
        Demo(),
        {"WATCH_SLACK": "0", "WATCH_GMAIL": "1", "GMAIL_MODEL": "llama3.1:8b"},
        gmail_source=gmail.MockGmail([dict(id="promo")]),
    )
    await app.tick()
    assert app.state["done"] == ["gmail:promo"]
    assert app.budget.data["tokens"] == 26
    assert float(app.budget.data["usd"]) == 0
