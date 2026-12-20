from unittest.mock import AsyncMock

import pytest

from debate import status
from debate.config import FREE_TIER_PRESETS, execution_mode
from debate.jarvis import Daemon
from debate.models import ChatResponse, Usage
from debate.watchers import gmail


def test_mode():
    assert execution_mode({}) == "local"
    with pytest.raises(ValueError):
        execution_mode({"EXECUTION_MODE": "mixed"})


@pytest.mark.parametrize("preset", FREE_TIER_PRESETS)
async def test_cloud(tmp_path, monkeypatch, preset):
    probe = AsyncMock()
    monkeypatch.setattr(status, "ollama_health", probe)
    web = AsyncMock()
    web._call.return_value = {"messages": [dict(ts="1.0", text="[상태]")]}
    web.post.return_value = {"ts": "2.0"}
    app = Daemon(tmp_path, web, None, {"EXECUTION_MODE": "cloud", preset.api_key_env: "secret", "OLDEST": "0"})
    await app.tick()
    probe.assert_not_called()
    body = web.post.await_args.args[1]
    assert all(x in body for x in ("cloud", preset.name, "미사용", "폴백 · 없음"))
    assert "secret" not in body
    assert [s.provider for s in app.specs] == [preset.name] * 2


async def test_hybrid_recovery(tmp_path, monkeypatch):
    probe = AsyncMock(side_effect=["정상 (2개 모델)", "확인 실패", "정상 (2개 모델)"])
    monkeypatch.setattr(status, "ollama_health", probe)
    app = Daemon(tmp_path, None, None, {"EXECUTION_MODE": "hybrid", "WATCH_SLACK": "0", "GROQ_API_KEY": "key"})
    for provider in ("ollama", "groq-free", "ollama"):
        await app.tick()
        assert app.specs[0].provider == provider
        assert (app.fallback == "없음") == (provider == "ollama")


async def test_no_key(tmp_path):
    source = gmail.MockGmail([dict(id="1", subject="API 한도"), dict(id="2", subject="광고")])
    env = {"EXECUTION_MODE": "cloud", "WATCH_SLACK": "0", "WATCH_GMAIL": "1"}
    for _ in range(2):
        app = Daemon(tmp_path, None, None, env, gmail_source=source)
        await app.tick()
        assert app.state["done"] == ["gmail:2"]
        assert list(app.state["jobs"]) == ["gmail:1"]
        assert "규칙" in app.fallback


async def test_cloud_filter(tmp_path):
    provider = AsyncMock()
    provider.chat.return_value = ChatResponse("PERSON", "mock", Usage(10, 1), 0)
    env = {"EXECUTION_MODE": "cloud", "GROQ_API_KEY": "mock", "WATCH_GMAIL": "1"}
    app = Daemon(tmp_path, None, None, env, True, local_filter=provider)
    mail = dict(subject="안녕하세요", labels=[], snippet="PRIVATE", **{"from": "PRIVATE"})
    assert await app.filter_mail("1", dict(mail, labels=["CATEGORY_PROMOTIONS"])) is None
    provider.chat.assert_not_called()
    assert "개인 메일" in await app.filter_mail("2", mail)
    assert "PRIVATE" not in provider.chat.await_args.args[0].messages[-1].content
    assert app.budget.data["tokens"] == 11
