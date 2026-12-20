import argparse
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv
from filelock import FileLock
from pydantic import SecretStr

from .budget import Budget, Guard, atomic
from .config import FREE_TIER_PRESETS, OLLAMA, ProviderSlot, Settings
from .handoff import Ledger
from .models import AgentSpec
from .provider import FakeBehavior, FakeProvider, MeteredProvider, OpenAICompatProvider, ProviderPool
from .slack_bridge import SlackWeb, run_consensus
from .watchers import slack

WATCHERS = {"slack": slack.poll}
LOCAL = "ollama/qwen2.5:14b,ollama/llama3.1:8b"
PRESETS = {p.name: p for p in (*FREE_TIER_PRESETS, OLLAMA)}


def team(models):
    names = [v.strip() for v in models.split(",")]
    if len(names) == 1:
        names *= 2
    specs = []
    for i, value in enumerate(names):
        name, model = value.split("/", 1)
        if model not in PRESETS[name].models:
            raise ValueError("unknown preset model")
        specs.append(AgentSpec(f"p{i}", f"참가자 {i+1}", name, model,
                               "위험과 반례 검토" if i % 2 else "실행안 설계"))
    return specs


def report(rows):
    return "[TOKEN-LOG]\n" + "\n".join(
        f"{r['model']} {r['purpose']} {r['input']}+{r['output']} tokens USD {r['usd']}"
        + (" (추정)" if r["estimated"] else "") for r in rows)


def action(job, key, c, channel, allowed):
    task = "JARVIS-" + key.replace(".", "")
    marker = "JV" + key.replace(".", "")
    summary = " ".join(c.summary.split())[:1200].translate(str.maketrans("[]<>", "［］＜＞"))
    request = c.reached and job["topic"].startswith("[실행]") and job["user"] in allowed
    if request:
        body = (f"[DOPI-REQ] 합의안 실행 검토\n• 업무 ID: {task}\n"
                f"• 필요한 작업: {marker} {summary}\n• 조건·제약: 조회만 허용, 변경·결제 전 승인 필수\n"
                f"• 마감·우선순위: 협의 / 보통\n• 참조 링크: https://slack.com/archives/{channel}/p{key.replace('.', '')}")
    else:
        outcome = "합의 도달" if c.reached else "미합의 · 검토 필요"
        if job["topic"].startswith("[실행]"):
            outcome += " · 실행 보류"
        body = (f"[DOPI-DONE] 토론 종료 — {outcome}\n• 업무 ID: {task}\n"
                f"• 상태: 잠정 산출물 · 증거 대조 대기\n• 결과: {marker} {outcome} — {summary}")
    job.update(body=body, task=task, marker=marker)


class Daemon:
    def __init__(self, root, web, ledger, env, fake=False):
        self.root, self.web, self.ledger, self.fake = root, web, ledger, fake
        self.channel = env.get("SLACK_CHANNEL", "C0CPX0X7BAL")
        self.allowed = set(env.get("EXEC_USERS", "").split(",")) - {""}
        self.specs = team(env.get("MODELS", LOCAL))
        self.slots = {}
        rates = json.loads(env.get("RATES", "{}"))
        for spec in self.specs:
            p = PRESETS[spec.provider]
            key = env.get(p.api_key_env)
            if not fake and p != OLLAMA and not key:
                raise ValueError(p.api_key_env)
            self.slots[p.name] = ProviderSlot(p.name, p.base_url, SecretStr(key) if key else None, "off")
            model = p.name+"/"+spec.model
            if p == OLLAMA:
                rates[model] = [0, 0]
            a, b = rates[model]
            if not (0 <= float(a) < float("inf") and 0 <= float(b) < float("inf")):
                raise ValueError("invalid rates")
        for folder in ("logs", "state"):
            (root / folder).mkdir(exist_ok=True)
        self.budget = Budget(root, int(env.get("DAILY_TOKENS", 100000)), env.get("DAILY_USD", "1"), rates)
        self.path = root / "state/processed.json"
        self.state = (json.loads(self.path.read_text(encoding="utf8")) if self.path.exists() else
                      dict(channel=self.channel, done=[], jobs={}, cursors={"slack":env.get("OLDEST") or str(time.time())}))
        if self.state["channel"] != self.channel:
            raise ValueError("channel changed")
        self.save()

    def save(self):
        atomic(self.path, self.state)

    async def brain(self, ts, job, rows):
        def factory(meter):
            providers = {}
            for name, slot in self.slots.items():
                inner = (FakeProvider(default=FakeBehavior(latency_ms=0)) if self.fake
                         else OpenAICompatProvider(slot))
                providers[name] = MeteredProvider(Guard(name, inner, self.budget, ts, rows), meter)
            return ProviderPool(providers)

        result = await run_consensus(job["topic"], self.specs, rounds=3, quorum=1,
                                     fake=self.fake, pool_factory=factory,
                                     settings=Settings(max_concurrency=1, request_timeout_s=240,
                                                       round_timeout_s=1200, max_output_tokens=1024),
                                     db_path=self.root/"state/debates.db")
        if not result.result.consensus or result.result.dropped or result.result.status.startswith("aborted"):
            raise RuntimeError("incomplete debate")
        action(job, ts, result.result.consensus, self.channel, self.allowed)

    async def alert(self):
        d = self.budget.data
        if d["paused"] and not d["warned"]:
            await self.web.post(self.channel, f"⚠ Daily Cap 도달 또는 다음 호출 예산 부족 — KST 자정까지 중지 · {d['tokens']} tokens USD {d['usd']}")
            d["warned"] = True
            atomic(self.budget.state, d)

    async def process(self, ts, job):
        if job.get("sending"):
            raise RuntimeError("ambiguous post")
        if "body" not in job and not job.get("log"):
            if self.budget.data["paused"]:
                return
            rows = []
            try:
                await self.brain(ts, job, rows)
            finally:
                if rows:
                    job["log"] = report(rows)
                self.save()
                await self.alert()
        if job.get("log"):
            await self.web.post(self.channel, job["log"], thread_ts=job["thread"])
            del job["log"]
            self.save()
        if "body" not in job:
            return
        if "posted" not in job:
            job["sending"] = True
            self.save()
            reply = await self.web.post(self.channel, job["body"], thread_ts=job["thread"])
            job["posted"] = reply["ts"]
            del job["sending"]
            self.save()
        self.ledger.sync(self.channel, job)
        self.state["done"].append(ts)
        del self.state["jobs"][ts]
        self.save()

    async def tick(self):
        self.budget.roll()
        await self.alert()
        s = self.state
        errors = []
        for name, poll in WATCHERS.items():
            try:
                high, items = await poll(self.web, self.channel, s["cursors"].get(name, "0"))
                for ts, job in items.items():
                    if ts not in s["done"]:
                        s["jobs"].setdefault(ts, job)
                s["cursors"][name] = high
                self.save()
            except Exception as exc:
                errors.append((name, type(exc).__name__))
        for ts in sorted(list(s["jobs"])):
            try:
                await self.process(ts, s["jobs"][ts])
            except Exception as exc:
                errors.append((ts, type(exc).__name__))
        if errors:
            raise RuntimeError(errors)


class Demo:
    async def _call(self, method, params):
        return {"messages":[dict(ts="1733700000.000100", text="[안건] 회의록 자동화 방안")]}

    async def post(self, channel, text, **kwargs):
        print(text)
        return {"ts":"1733700001.000001"}

    def sync(self, channel, job):
        print("MOCK ledger", job["task"])


async def run(args):
    if args.dry_run:
        with tempfile.TemporaryDirectory() as d:
            app = Daemon(Path(d), Demo(), Ledger(Path(d), dry=True), {"OLDEST":"0"}, True)
            await app.tick()
            await app.tick()
            if len(app.state["done"]) != 1:
                raise RuntimeError("dry-run failed")
            job = dict(topic="[실행] 확인", user="demo", thread="1.1", posted="2.1")
            from .models import Consensus
            action(job, "1.1", Consensus(True, 1, "조회 요청"), app.channel, {"demo"})
            app.ledger.sync(app.channel, job)
            print("PASS — 2 polls / 1 processed")
        return
    load_dotenv(".env", encoding="utf-8-sig")
    interval = int(os.getenv("INTERVAL", "300"))
    if not 300 <= interval <= 600:
        raise ValueError("INTERVAL")
    with FileLock("state/daemon.lock", timeout=0):
        if not os.getenv("SLACK_BOT_TOKEN"):
            raise ValueError("SLACK_BOT_TOKEN")
        web = SlackWeb(os.environ["SLACK_BOT_TOKEN"])
        try:
            app = Daemon(Path.cwd(), web, Ledger(Path.cwd()), os.environ)
            while True:
                try:
                    await app.tick()
                except Exception as exc:
                    if args.once:
                        raise
                    print(time.ctime(), exc if type(exc) is RuntimeError else type(exc).__name__, flush=True)
                if args.once:
                    break
                await asyncio.sleep(interval)
        finally:
            await web.aclose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
