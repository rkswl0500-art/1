import json
import os
import subprocess
from pathlib import Path

from .budget import atomic


def verify(table, task, marker):
    idx = next(i for i, row in enumerate(table) if "업무 ID" in row)
    header, *rows = table[idx:]
    result = header.index("다음 행동 / 결과")
    status = header.index("상태")
    col = header.index("업무 ID")
    hits = [r for r in rows if len(r) > col and r[col] == task]
    return (len(hits) == 1 and len(hits[0]) > max(result, status) and bool(hits[0][status])
            and marker in str(hits[0][result]))


class Ledger:
    def __init__(self, root, dry=False):
        self.dry = dry
        self.cwd = Path("dobby" if dry else os.environ.get("DOBBY_DIR", "dobby")).resolve()
        self.sheet = "offline" if dry else os.environ["SHEET_ID"].strip()
        if not self.sheet:
            raise ValueError("SHEET_ID")
        self.out = (root / "state/runner").resolve()
        self.out.mkdir(parents=True, exist_ok=True)
        self.path = self.out / "input.json"
        for script in ("runner.cjs", "dopi-bridge.cjs", "ledger.gs"):
            if not (self.cwd / script).is_file():
                raise FileNotFoundError(script)

    def run(self, args, payload=""):
        return subprocess.run(args, cwd=self.cwd, input=payload, capture_output=True,
                              env={**os.environ, "SHEET_ID": self.sheet},
                              encoding="utf8", timeout=300, check=True).stdout

    def table(self):
        if self.dry:
            return [["업무 ID","분야","업무","상태","우선순위","마감/일시 (KST)","기한 근거",
                     "예상 비용","다음 행동 / 결과","출처","확인일","완료일"]]
        data = json.loads(self.run(["gog", "--readonly", "sheets", "get", self.sheet, "업무 원장!B6:M"]))
        if data.get("ok") is not True or not data["data"]["values"]:
            raise RuntimeError("ledger read failed")
        return data["data"]["values"]

    def sync(self, channel, job):
        task, marker = job["task"], job["marker"]
        link = f"https://slack.com/archives/{channel}/p" + job["posted"].replace(".", "")
        msg = dict(channel=channel, ts=job["posted"], thread_ts=job["thread"],
                   text=job["body"], permalink=link)
        data = {"messages": [msg], "grid": self.table()}
        bridge = json.loads(self.run(["node", "dopi-bridge.cjs"], json.dumps(data, ensure_ascii=False)))
        patches = bridge["patches"]
        if (not bridge["ok"] or len(patches) != 1 or patches[0]["업무 ID"] != task
                or marker not in patches[0]["다음 행동 / 결과"]):
            raise ValueError("bridge rejected")
        if verify(data["grid"], task, marker):
            return
        atomic(self.path, data)
        args = ["node", "runner.cjs", "--input", str(self.path), "--out", str(self.out),
                "--strict", "--json"]

        def invoke(apply=False):
            flags = ["--apply", "--yes", "--writer", "gog"] if apply else []
            r = json.loads(self.run(args + flags))
            if (not r["ok"] or r["runner"]["sheetId"] != self.sheet
                    or r["mode"] != ("apply" if apply else "dry-run")
                    or r["signals"]["valid"] != 1 or r["plan"]["patches"] != patches
                    or not r["plan"]["cells"] or any(c["id"] != task for c in r["plan"]["cells"])):
                raise RuntimeError("runner plan mismatch")
            return r

        plan = invoke()
        if self.dry:
            print("DOBBY dry-run", task, plan["signals"], "cells", plan["plan"]["cellCount"], "writes 0")
            return plan
        if self.table() != data["grid"]:
            raise RuntimeError("ledger changed before apply")
        result = invoke(True)["apply"]
        count = plan["plan"]["cellCount"]
        if (result["mismatches"] or result["written"] != count or result["verified"] != count
                or not verify(self.table(), task, marker)):
            raise RuntimeError("sheet mismatch")
