import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .provider import FatalError


def today():
    return datetime.now(timezone(timedelta(hours=9))).date().isoformat()


def atomic(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


class Budget:
    """Single serial caller. Charge an interrupted reservation in full."""
    def __init__(self, root, tokens, usd, rates):
        self.path = root / "logs/token_usage.jsonl"
        self.state = root / "state/budget.json"
        self.limit = tokens, Decimal(usd)
        if tokens < 0 or not self.limit[1].is_finite() or self.limit[1] < 0:
            raise ValueError("Daily Cap")
        self.rates = rates
        self.data = json.loads(self.state.read_text()) if self.state.exists() else {}
        if "pending" in self.data:
            self.finish(None)
        self.roll()

    def roll(self):
        if self.data.get("day") != today():
            self.data = dict(day=today(), tokens=0, usd="0", paused=False, warned=False)
            atomic(self.state, self.data)

    def exhausted(self, tokens=0, usd=0):
        return (self.data["tokens"] + tokens > self.limit[0] or
                Decimal(self.data["usd"]) + usd > self.limit[1])

    def charge(self, model, i, o):
        a, b = map(str, self.rates[model])
        return (Decimal(a)*i + Decimal(b)*o) / 1000000

    def reserve(self, model, ts, req):
        self.roll()
        if "pending" in self.data:
            raise FatalError("unsettled call")
        i = 128 + sum(32 + len(m.content.encode()) for m in req.messages)
        o = req.max_tokens or 4096
        cost = self.charge(model, i, o)
        if self.data["paused"] or self.exhausted(i+o, cost):
            self.data["paused"] = True
            atomic(self.state, self.data)
            raise FatalError("Daily Cap")
        self.data["pending"] = dict(day=today(), at=datetime.now(timezone.utc).isoformat(), ts=ts, model=model, input=i, output=o,
                                    usd=str(cost), estimated=True, purpose=req.purpose)
        atomic(self.state, self.data)

    def finish(self, usage):
        row = self.data["pending"]
        if usage and usage.prompt_tokens > 0 and usage.completion_tokens >= 0:
            i, o = usage.prompt_tokens, usage.completion_tokens
            row.update(input=i, output=o, usd=str(self.charge(row["model"], i, o)), estimated=False)
        with self.path.open("a", encoding="utf8") as f:
            print(json.dumps(row), file=f)
            f.flush()
            os.fsync(f.fileno())
        d = self.data
        d.pop("pending")
        d["tokens"] += row["input"] + row["output"]
        d["usd"] = str(Decimal(d["usd"]) + Decimal(row["usd"]))
        d["paused"] = self.exhausted(1, Decimal("0.000000000001"))
        atomic(self.state, d)
        return row


class Guard:
    def __init__(self, name, inner, budget, ts, rows):
        self.name, self.inner, self.budget = name, inner, budget
        self.ts, self.rows = ts, rows

    async def chat(self, req):
        self.budget.reserve(self.name+"/"+req.model, self.ts, req)
        usage = None
        try:
            result = await self.inner.chat(req)
            usage = result.usage
            return result
        finally:
            self.rows.append(self.budget.finish(usage))

    async def aclose(self):
        await self.inner.aclose()
