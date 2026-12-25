import json
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from . import monitor
from .provider import FatalError


def today(now=None):
    now = now or datetime.now(timezone(timedelta(hours=9)))
    return now.astimezone(timezone(timedelta(hours=9))).date().isoformat()


def _fsync_dir(path: Path) -> None:
    """디렉터리 엔트리(replace 결과)를 디스크에 반영. Windows 에서는 열 수 없어 건넌다."""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic(path, data):
    """임시 파일 → replace 원자적 저장. 이전 파일이 유효한 JSON 이면 .bak 에 남긴다."""
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2)
    with tmp.open("w", encoding="utf8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if path.exists():
        try:
            json.loads(path.read_text(encoding="utf8"))
        except (ValueError, OSError):
            pass            # 손상된 이전 파일은 .bak 을 덮어쓰지 않는다
        else:
            # .bak 자체도 원자적으로 교체한다(반쪽 백업 금지)
            bak = path.with_name(path.name + ".bak")
            bak_tmp = path.with_name(path.name + ".bak.tmp")
            try:
                shutil.copyfile(path, bak_tmp)
                os.replace(bak_tmp, bak)
            except OSError:
                pass
    tmp.replace(path)
    _fsync_dir(path.parent)


def load_json(path, default):
    """JSON 을 읽는다. 원본이 손상됐으면 .bak 으로 복구한다. (data, recovered) 반환."""
    path = Path(path)
    for candidate, recovered in ((path, False), (path.with_name(path.name + ".bak"), True)):
        if not candidate.exists():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf8"))
        except (ValueError, OSError):
            continue
        return data, recovered
    return default, False


def read_json(path, default):
    return load_json(path, default)[0]


class Budget:
    """Single serial caller. Charge an interrupted reservation in full.

    호출마다 call_id 를 예약(pending)과 token_usage.jsonl 행에 남긴다. 중간에
    멈춰 다시 시작했을 때, 로그에 같은 call_id 행이 이미 있으면 다시 쓰지 않고
    상태에만 반영한다 — 중복 정산을 막는다. 로그에도 없으면 예약량을 추정치로
    전액 청구한다(기존 규약 유지).
    """

    def __init__(self, root, tokens, usd, rates, clock=None):
        self.path = root / "logs/token_usage.jsonl"
        self.state = root / "state/budget.json"
        self.limit = tokens, Decimal(usd)
        if tokens < 0 or not self.limit[1].is_finite() or self.limit[1] < 0:
            raise ValueError("Daily Cap")
        self.rates = rates
        self._clock = clock or (lambda: datetime.now(timezone(timedelta(hours=9))))
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        bak = self.state.with_name(self.state.name + ".bak")
        had_state = self.state.exists() or bak.exists()
        data, recovered = load_json(self.state, None)
        self.recovered = False
        self.rebuilt = False
        if self._valid_state(data):
            self.data = data
            self.recovered = recovered
        elif had_state:
            # 최초 실행이 아니라 원본·백업 모두 손상·필수 필드 누락 — 사용 로그로 사용량을
            # 재계산하되, 미정산 호출이 빠졌을 수 있으므로 호출은 중지 상태로 둔다.
            # 확인할 수 없으면에도 0으로 초기화하지 않는다(사용 가능 예산이 늘면 안 됨).
            self.rebuilt = True
            rebuilt = self._from_log()
            self.data = rebuilt if rebuilt is not None else dict(
                day=self._today(), tokens=0, usd="0", paused=True, warned=False, corrupt=True
            )
        else:
            self.data = {}                     # 최초 실행
            if not self.path.exists():
                self.path.touch()              # 첫 실행에는 빈 로그를 만들어 둔다(체크포인트 tar 보장)
        if "pending" in self.data:
            self.recover()                     # 복구 전에 멈춘 예약부터 정산
        self.roll()
        reconciled = self._reconcile()         # 백업·초기화로 사용량이 줄어드는 것을 막는다
        if self.recovered or self.rebuilt or reconciled or (self.data.get("corrupt") and had_state):
            atomic(self.state, self.data)

    @staticmethod
    def _valid_state(data) -> bool:
        return isinstance(data, dict) and all(k in data for k in ("day", "tokens", "usd", "paused"))

    def _today(self):
        return today(self._clock())

    def _from_log(self):
        """오늘 사용 로그에서 사용량을 다시 계산한다. 로그도 없으면 None.

        로그의 합계로 사용량은 복구하지만, 미정산 호출이 누락됐을 수 있으므로
        paused=True·corrupt=True로 세운다 — 사람이 로그·Slack을 대조할 때까지 호출 중지.
        """
        day = self._today()
        rows = monitor.load_usage(self.path.parent.parent, day)
        if not rows:
            return None
        tokens = sum(monitor._int(r.get("input")) + monitor._int(r.get("output")) for r in rows)
        usd = sum((Decimal(str(r.get("usd") or "0")) for r in rows), Decimal(0))
        return dict(day=day, tokens=tokens, usd=str(usd), paused=True, warned=False,
                    rebuilt_from_log=True, corrupt=True)

    def _reconcile(self):
        """상태 사용량이 로그 합계보다 적으면 로그 값으로 올린다. 줄이는 방향은 없다."""
        if not self.data:
            return False
        day = self.data.get("day") or self._today()
        rows = monitor.load_usage(self.path.parent.parent, day)
        if not rows:
            return False
        log_tokens = sum(monitor._int(r.get("input")) + monitor._int(r.get("output")) for r in rows)
        log_usd = sum((Decimal(str(r.get("usd") or "0")) for r in rows), Decimal(0))
        changed = False
        if log_tokens > int(self.data.get("tokens") or 0):
            self.data["tokens"] = log_tokens
            changed = True
        try:
            current_usd = Decimal(str(self.data.get("usd") or "0"))
        except ArithmeticError:
            current_usd = Decimal(0)
        if log_usd > current_usd:
            self.data["usd"] = str(log_usd)
            changed = True
        if changed and not self.data.get("corrupt"):
            # 손상 복구 상태는 호출 중지(paused)를 유지한다 — 로그 대조 전 해제 금지
            self.data["paused"] = self.exhausted(1, Decimal("0.000000000001"))
        return changed

    def roll(self):
        day = self._today()
        if self.data.get("day") != day:
            self.data = dict(day=day, tokens=0, usd="0", paused=False, warned=False)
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
        self.data["pending"] = dict(day=self._today(), at=datetime.now(timezone.utc).isoformat(), ts=ts, model=model, input=i, output=o,
                                    usd=str(cost), estimated=True, purpose=req.purpose, call_id=uuid.uuid4().hex)
        atomic(self.state, self.data)

    def recover(self):
        pending = self.data.get("pending")
        if not isinstance(pending, dict):
            self.data.pop("pending", None)
            return
        call_id = pending.get("call_id")
        if call_id and self.path.exists():
            try:
                lines = self.path.read_text(encoding="utf8").splitlines()[-50:]
            except OSError:
                lines = []
            for line in reversed(lines):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("call_id") == call_id:
                    # 로그에는 써졌고 상태 반영 전에 멈춘 경우 → 다시 쓰지 않고 반영만
                    self._apply(row)
                    return
        # 로그에도 없는 중단 호출 → 예약량 전액을 추정치로 청구(기존 규약)
        self.finish(None)

    def finish(self, usage):
        row = dict(self.data["pending"])
        if usage and usage.prompt_tokens > 0 and usage.completion_tokens >= 0:
            i, o = usage.prompt_tokens, usage.completion_tokens
            row.update(input=i, output=o, usd=str(self.charge(row["model"], i, o)), estimated=False)
        row.setdefault("call_id", uuid.uuid4().hex)
        with self.path.open("a", encoding="utf8") as f:
            print(json.dumps(row), file=f)
            f.flush()
            os.fsync(f.fileno())
        return self._apply(row)

    def _apply(self, row):
        d = self.data
        d.pop("pending", None)
        d["tokens"] = int(d.get("tokens") or 0) + int(row.get("input") or 0) + int(row.get("output") or 0)
        d["usd"] = str(Decimal(str(d.get("usd") or "0")) + Decimal(str(row.get("usd") or "0")))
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
