import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from debate import archive
from debate.slack_bridge import SlackError, SlackWeb

NOW = datetime(2026, 12, 26, 2, 30, tzinfo=archive.KST)


async def test_export_demo_manifest_and_summary(tmp_path):
    web = archive.DemoWeb()
    manifest = await archive.export(web, "CDEMO", out_root=tmp_path, team="TDEMO", now=NOW)

    assert manifest["complete"] is True
    assert manifest["missing_ranges"] == []
    assert manifest["counts"] == {
        "messages": 4, "threads": 2, "replies": 3, "signals": 7, "pending_tasks": 1,
    }
    folder = Path(manifest["dir"])
    assert folder == tmp_path / "TDEMO" / "CDEMO" / "20261226T023000+0900"
    assert sorted(p.name for p in folder.iterdir()) == ["manifest.json", "messages.json", "summary.md"]

    doc = json.loads((folder / "messages.json").read_text(encoding="utf8"))
    assert [t["task_id"] for t in doc["pending_tasks"]] == ["JARVIS-demo2"]
    assert doc["signals"]["dopi_done"][0]["task_id"] == "JARVIS-demo1"
    assert doc["threads"]["1733700000.000100"][0]["ts"] == "1733700000.000110"
    # 답글의 부모 메시지는 threads 에 중복으로 넣지 않는다
    assert all(r["ts"] != "1733700000.000100" for r in doc["threads"]["1733700000.000100"])

    summary = (folder / "summary.md").read_text(encoding="utf8")
    assert "미완료 업무" in summary and "JARVIS-demo2" in summary
    assert "누락 구간: 없음" in summary

    for name, meta in manifest["files"].items():
        assert archive.sha256_file(folder / name) == meta["sha256"]
        assert (folder / name).stat().st_size == meta["bytes"]

    index = json.loads((tmp_path / "index.json").read_text(encoding="utf8"))
    assert len(index["runs"]) == 1
    assert index["runs"][0]["archive_id"] == manifest["archive_id"]
    assert index["runs"][0]["manifest_sha256"] == archive.sha256_file(folder / "manifest.json")


async def test_thread_replies_use_replies_api_and_record_missing(tmp_path):
    calls: list[tuple[str, dict]] = []

    class PagedWeb:
        async def _call(self, method, payload):
            calls.append((method, dict(payload)))
            if method == "conversations.history":
                if "cursor" not in payload:
                    return {
                        "ok": True,
                        "has_more": True,
                        "response_metadata": {"next_cursor": "h2"},
                        "messages": [
                            {"ts": "100.000100", "user": "U1", "text": "[안건] 첫 안건",
                             "thread_ts": "100.000100", "reply_count": 3, "latest_reply": "100.000103"},
                        ],
                    }
                return {
                    "ok": True,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [{"ts": "200.000200", "user": "U1", "text": "[상태]"}],
                }
            if method == "conversations.replies":
                if "cursor" not in payload:
                    return {
                        "ok": True,
                        "has_more": True,
                        "response_metadata": {"next_cursor": "r2"},
                        "messages": [
                            {"ts": "100.000100", "user": "U1", "text": "[안건] 첫 안건"},
                            {"ts": "100.000101", "user": "U1", "thread_ts": "100.000100",
                             "text": "[DOPI-REQ] 검토\n• 업무 ID: JARVIS-1"},
                        ],
                    }
                return {
                    "ok": True,
                    "has_more": True,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [
                        {"ts": "100.000102", "user": "U1", "thread_ts": "100.000100", "text": "[DOPI-DONE] 종료"},
                    ],
                }
            raise AssertionError(method)

    manifest = await archive.export(PagedWeb(), "CDEMO", out_root=tmp_path, team="T", now=NOW)

    methods = [m for m, _ in calls]
    assert methods.count("conversations.history") == 2      # 페이지 2장
    assert methods.count("conversations.replies") == 2      # 답글 페이지 2장
    history_params = [p for m, p in calls if m == "conversations.history"]
    assert history_params[0]["channel"] == "CDEMO"
    assert history_params[1]["cursor"] == "h2"
    assert any(m == "conversations.replies" and p["ts"] == "100.000100" for m, p in calls)

    doc = json.loads((Path(manifest["dir"]) / "messages.json").read_text(encoding="utf8"))
    assert [m["ts"] for m in doc["messages"]] == ["100.000100", "200.000200"]
    assert [r["ts"] for r in doc["threads"]["100.000100"]] == ["100.000101", "100.000102"]
    # has_more 인데 cursor 가 없다 → 수집 실패로 기록하고 complete=False
    assert manifest["complete"] is False
    assert {"kind": "thread", "ts": "100.000100", "reason": "replies_pagination_incomplete"} in manifest["missing_ranges"]
    assert manifest["counts"]["signals"] == 4               # 안건 + DOPI-REQ + DOPI-DONE + 상태
    assert doc["pending_tasks"][0]["task_id"] == "JARVIS-1"


async def test_free_plan_guard_only_clamps_after_transition(tmp_path):
    web = archive.DemoWeb()
    manifest = await archive.export(
        web, "CDEMO", out_root=tmp_path / "off", team="T", now=NOW, oldest="0", free_plan=False
    )
    assert manifest["complete"] is True
    history = [p for m, p in web.calls if m == "conversations.history"]
    assert history[0]["oldest"] == "0"

    cutoff = f"{(NOW - timedelta(days=90)).timestamp():.6f}"
    web2 = archive.DemoWeb()
    manifest2 = await archive.export(
        web2, "CDEMO", out_root=tmp_path / "on", team="T", now=NOW, oldest="0", free_plan=True
    )
    history2 = [p for m, p in web2.calls if m == "conversations.history"]
    assert history2[0]["oldest"] == cutoff
    assert manifest2["complete"] is False
    assert manifest2["missing_ranges"] == [
        {"kind": "history", "from": "0", "to": cutoff, "reason": "free_plan_90d_limit"}
    ]

    # 이미 90일 안쪽의 OLDEST 는 그대로 둔다
    recent = f"{(NOW - timedelta(days=5)).timestamp():.6f}"
    oldest, gap = archive.apply_free_plan_guard(recent, NOW, True)
    assert oldest == recent and gap is None
    assert archive.apply_free_plan_guard("0", NOW, False) == ("0", None)


def test_extract_signals_and_pending_tasks():
    messages = [
        {"ts": "1.0", "text": "[안건] 회의록"},
        {"ts": "2.0", "text": "[STATUS]"},
        {"ts": "3.0", "text": "[DOPI-REQ] 실행 검토\n• 업무 ID: JARVIS-A", "thread_ts": "3.0"},
    ]
    threads = {
        "3.0": [
            {"ts": "3.1", "thread_ts": "3.0", "text": "[DOPI-DONE] 종료 — 합의 도달\n• 업무 ID: JARVIS-A"},
            {"ts": "3.2", "thread_ts": "3.0", "text": "[TOKEN-LOG]\ngroq-free 10+2 tokens USD 0"},
        ]
    }
    signals = archive.extract_signals(messages, threads)
    assert [len(signals[k]) for k in ("dopi_req", "dopi_done", "agenda", "status", "token_log")] == [1, 1, 1, 1, 1]
    assert signals["dopi_done"][0]["thread_ts"] == "3.0"
    assert archive.pending_tasks(signals) == []

    # DOPI-DONE 에 업무 ID 가 없으면 미완료로 남긴다
    orphan = {"dopi_req": [{"ts": "4.0", "task_id": None, "text": "x", "thread_ts": None}], "dopi_done": []}
    assert archive.pending_tasks(orphan)[0]["task_id"] == "ts:4.0"


async def test_slack_web_retries_429_and_ratelimited():
    sleeps: list[float] = []
    responses = [
        httpx.Response(429, headers={"retry-after": "0.5"}, json={"ok": False, "error": "ratelimited"}),
        httpx.Response(200, json={"ok": False, "error": "ratelimited", "retry_after": 2}),
        httpx.Response(200, json={"ok": True, "ts": "9.9"}),
    ]

    def handler(request):
        return responses.pop(0)

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=fake_sleep)
    try:
        body = await web.post("C1", "hi")
    finally:
        await web.aclose()
    assert body["ts"] == "9.9"
    assert sleeps == [0.5, 2.0]


async def test_slack_web_gives_up_after_attempts():
    sleeps: list[float] = []

    def handler(request):
        return httpx.Response(200, json={"ok": False, "error": "ratelimited", "retry_after": 99})

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    web = SlackWeb(
        "xoxb-test", transport=httpx.MockTransport(handler), attempts=2, max_retry_after_s=5, sleep=fake_sleep
    )
    try:
        with pytest.raises(SlackError) as exc:
            await web.post("C1", "hi")
    finally:
        await web.aclose()
    assert "ratelimited" in str(exc.value)
    assert sleeps == [5]                    # Retry-After 99 를 cap 5 로 자른다


def test_archive_cli_dry_run(tmp_path):
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--archive", "--dry-run"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS — Slack 아카이브 dry-run" in proc.stdout
    assert "유료 호출 0" in proc.stdout
    assert not (tmp_path / "archive").exists()   # dry-run 은 임시 폴더에만 쓴다
    assert root.is_dir()
