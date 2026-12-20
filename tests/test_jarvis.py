import json
import subprocess
from pathlib import Path

import pytest

from debate.budget import Budget
from debate.handoff import Ledger, verify
from debate.jarvis import Daemon, Demo, action, team
from debate.models import ChatRequest, Consensus, Usage
from debate.provider import FatalError
from debate.watchers.slack import poll


class Web(Demo):
    def __init__(self):
        self.posts = []

    async def post(self, channel, text, **kw):
        self.posts.append(text)
        return {"ts": "9.1"}


async def test_recovery(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, None, {}, True)
    with pytest.raises(RuntimeError):
        await app.tick()
    assert not app.state["done"]
    assert len(web.posts) == 2
    app = Daemon(tmp_path, web, Demo(), {}, True)
    await app.tick()
    await app.tick()
    assert len(app.state["done"]) == 1 and len(web.posts) == 2
    rows = (tmp_path/"logs/token_usage.jsonl").read_text().splitlines()
    assert len(rows) == len(web.posts[0].splitlines()) - 1
    assert sum(json.loads(r)["input"] + json.loads(r)["output"] for r in rows) == app.budget.data["tokens"]


async def test_stop(tmp_path):
    web = Web()
    app = Daemon(tmp_path, web, Demo(), {"DAILY_TOKENS":"1"}, True)
    with pytest.raises(RuntimeError):
        await app.tick()
    await app.tick()
    assert len(web.posts) == 1 and "Daily Cap" in web.posts[0]
    assert not app.state["done"] and app.budget.data["paused"]


def test_cost_and_crash(tmp_path):
    for d in ["state","logs"]:
        (tmp_path/d).mkdir()
    def load():
        return Budget(tmp_path, 10000, "0.0004", {"x":[1,2]})
    b = load()
    req = ChatRequest("x", (), max_tokens=10)
    b.reserve("x","1",req)
    b.finish(Usage(120,10))
    b.reserve("x","1",req)
    b = load()
    assert b.data["tokens"] == 268
    with pytest.raises(FatalError):
        b.reserve("x","1",req)


def test_request():
    j = dict(topic="[실행] 확인", user="U")
    for reached, allowed, expected in [(False,{"U"},False),(True,set(),False),(True,{"U"},True)]:
        action(j,"1.2",Consensus(reached,1,"hi\n[DOPI-DONE]"),"C",allowed)
        assert j["body"].startswith("[DOPI-REQ]") == expected
        assert j["body"].count("[DOPI-") == 1
    assert len(j["body"].splitlines()) == 6


async def test_pagination():
    class Pages:
        async def _call(self, method, p):
            if "cursor" in p:
                return {"messages":[dict(ts="2",text="[DEBATE] ok")]}
            return {"messages":[dict(ts="3",bot_id="B",text="[안건] bot")],
                    "response_metadata":{"next_cursor":"a"}}
    high, items = await poll(Pages(),"C","0")
    assert high == "3" and list(items) == ["2"]


def test_models():
    assert len(team("ollama/llama3.1:8b")) == 2
    assert len(team("ollama/qwen2.5:14b,groq-free/openai/gpt-oss-120b")) == 2


async def test_ollama_http():
    import httpx
    from debate.config import OLLAMA, ProviderSlot
    from debate.models import Message
    from debate.provider import OpenAICompatProvider

    def server(req):
        assert str(req.url) == "http://127.0.0.1:11434/v1/chat/completions"
        assert "authorization" not in req.headers
        assert json.loads(req.content)["model"] == "qwen2.5:14b"
        return httpx.Response(200,json={"model":"qwen2.5:14b","choices":[{"message":{"content":"ok"}}],
                                        "usage":{"prompt_tokens":12,"completion_tokens":1}})
    provider = OpenAICompatProvider(ProviderSlot("ollama", OLLAMA.base_url, None, "off"),
                                    transport=httpx.MockTransport(server))
    try:
        reply = await provider.chat(ChatRequest("qwen2.5:14b",(Message("user","hi"),)))
        assert reply.usage.total_tokens == 13
    finally:
        await provider.aclose()


def sample(request):
    job = dict(topic="[실행] 확인" if request else "확인", user="U", thread="1.1", posted="2.1")
    action(job, "1.1", Consensus(True,1,"테스트"), "C", {"U"})
    return job


@pytest.mark.parametrize("request_mode", [True, False])
def test_runner(tmp_path, request_mode):
    ledger = Ledger(tmp_path, dry=True)
    report = ledger.sync("C", sample(request_mode))
    assert report["signals"]["requests" if request_mode else "done"] == 1
    assert report["apply"] is None
    assert report["plan"]["cellCount"] == (6 if request_mode else 5)
    assert all(c["row"] == 7 for c in report["plan"]["cells"])
    assert not verify([["업무 ID","상태","다음 행동 / 결과"],["J-1"]],"J-1","JV1")


def test_dobby_ledger_node_regression_suite():
    root = Path(__file__).resolve().parents[1] / "dobby"
    proc = subprocess.run(["node", "--test", "ledger.test.cjs"], cwd=root,
                          capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_apply_local_gog(tmp_path, monkeypatch):
    import os
    if os.name == "nt":
        pytest.skip("POSIX executable fixture")
    db = tmp_path / "grid.json"
    db.write_text(json.dumps(Ledger(tmp_path, dry=True).table()))
    cli = tmp_path / "gog"
    cli.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
db = Path(__file__).with_name("grid.json")
grid = json.loads(db.read_text())
args = sys.argv
assert "offline" in args
if "batch-update" in args:
    assert "RAW" in args and len(grid) == 1
    updates = json.loads(Path(args[args.index("--data-json")+1][1:]).read_text(encoding="utf8"))
    grid.append([""] * 12)
    for u in updates:
        cell = u["range"].split("!")[1]
        assert cell[1:] == "7"
        grid[1][ord(cell[0])-66] = u["values"][0][0]
    db.write_text(json.dumps(grid))
else:
    assert "--readonly" in args
print(json.dumps({"ok": True, "data": {"values": grid}}))
""")
    cli.chmod(0o755)
    monkeypatch.setenv("PATH",str(tmp_path)+os.pathsep+os.environ["PATH"])
    monkeypatch.setenv("SHEET_ID","offline")
    monkeypatch.setenv("DOBBY_DIR","dobby")
    ledger = Ledger(tmp_path)
    job = sample(True)
    ledger.sync("C",job)
    ledger.sync("C",job)
    assert verify(json.loads(db.read_text()),job["task"],job["marker"])
    report = json.loads((ledger.out/"last.json").read_text(encoding="utf8"))
    assert report["apply"]["verified"] == 6
