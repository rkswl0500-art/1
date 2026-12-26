import json
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from debate import archive
from debate.slack_bridge import SlackError, SlackWeb

NOW = datetime(2026, 12, 26, 2, 30, tzinfo=archive.KST)
CUTOFF = f"{(NOW - timedelta(days=90)).timestamp():.6f}"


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
    assert sorted(p.name for p in folder.iterdir()) == ["manifest.json", "messages.json", "summary.md", "transcript.md"]

    doc = json.loads((folder / "messages.json").read_text(encoding="utf8"))
    assert [t["task_id"] for t in doc["pending_tasks"]] == ["JARVIS-demo2"]
    assert doc["signals"]["dopi_done"][0]["task_id"] == "JARVIS-demo1"
    assert [r["ts"] for r in doc["threads"]["1733700000.000100"]] == ["1733700000.000110", "1733700000.000120"]
    # 답글의 부모 메시지는 threads 에 중복으로 넣지 않는다
    assert all(r["ts"] != "1733700000.000100" for r in doc["threads"]["1733700000.000100"])

    summary = (folder / "summary.md").read_text(encoding="utf8")
    assert "미완료 업무" in summary and "JARVIS-demo2" in summary
    assert "누락 구간: 없음" in summary
    # _one_line 이 짧은 문장을 두 번 붙이지 않는다
    assert "— [DOPI-REQ] 합의안 실행 검토 • 업무 ID: JARVIS-demo2\n" in summary
    assert "JARVIS-demo2— JARVIS-demo2" not in summary

    for name, meta in manifest["files"].items():
        assert archive.sha256_file(folder / name) == meta["sha256"]
        assert (folder / name).stat().st_size == meta["bytes"]

    if sys.platform != "win32":
        assert stat.S_IMODE((folder / "messages.json").stat().st_mode) == 0o600
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700

    index = json.loads((tmp_path / "index.json").read_text(encoding="utf8"))
    assert len(index["runs"]) == 1
    assert index["runs"][0]["archive_id"] == manifest["archive_id"]
    assert index["runs"][0]["manifest_sha256"] == archive.sha256_file(folder / "manifest.json")


def _history_page(ts: str, text: str, cursor: str | None = None, has_more: bool = True) -> dict:
    return {
        "ok": True,
        "has_more": has_more,
        "response_metadata": {"next_cursor": cursor or ""},
        "messages": [
            {"ts": ts, "user": "U1", "text": text, "thread_ts": ts, "reply_count": 3, "latest_reply": f"{ts}3"},
        ],
    }


async def test_archive_replies_through_slackweb_send_get_with_cursor():
    """실제 SlackWeb 을 통과해도 conversations.replies 가 GET + cursor 로 페이지를 돈다."""
    seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if "cursor" not in request.url.params:
            return httpx.Response(200, json={
                "ok": True, "has_more": True, "response_metadata": {"next_cursor": "r2"},
                "messages": [
                    {"ts": "100.000100", "thread_ts": "100.000100", "text": "부모"},
                    {"ts": "100.000101", "thread_ts": "100.000100", "text": "답글1"},
                ],
            })
        return httpx.Response(200, json={
            "ok": True, "has_more": False, "response_metadata": {"next_cursor": ""},
            "messages": [
                {"ts": "100.000100", "thread_ts": "100.000100", "text": "부모"},
                {"ts": "100.000102", "thread_ts": "100.000100", "text": "답글2"},
            ],
        })

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    missing: list[dict] = []
    try:
        replies = await archive._replies(
            web, "C0CPX0X7BAL", "100.000100", 200, 60,
            time.monotonic() + 60, time.monotonic, missing,
        )
    finally:
        await web.aclose()

    assert [r["ts"] for r in replies] == ["100.000101", "100.000102"] and missing == []
    assert [method for method, _, _ in seen] == ["GET", "GET"]
    assert seen[0][1] == "/api/conversations.replies"
    assert seen[0][2] == {"channel": "C0CPX0X7BAL", "ts": "100.000100", "limit": "200"}
    assert seen[1][2] == {
        "channel": "C0CPX0X7BAL", "ts": "100.000100", "limit": "200", "cursor": "r2",
    }


async def test_thread_replies_use_replies_api_and_record_missing(tmp_path):
    calls: list[tuple[str, dict]] = []

    class PagedWeb:
        async def _call(self, method, payload):
            calls.append((method, dict(payload)))
            if method == "conversations.history":
                if "cursor" not in payload:
                    return _history_page("100.000100", "[안건] 첫 안건", cursor="h2")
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
    reasons = {(m["kind"], m.get("ts"), m["reason"]) for m in manifest["missing_ranges"]}
    assert ("thread", "100.000100", "replies_pagination_incomplete") in reasons
    assert ("thread", "100.000100", "reply_count_mismatch") in reasons   # 기대 3, 실제 2
    assert manifest["counts"]["signals"] == 4               # 안건 + DOPI-REQ + DOPI-DONE + 상태
    assert doc["pending_tasks"][0]["task_id"] == "JARVIS-1"


async def test_partial_history_keeps_earlier_pages(tmp_path):
    calls = 0

    class FailingSecondPage:
        async def _call(self, method, payload):
            nonlocal calls
            calls += 1
            if "cursor" not in payload:
                return {
                    "ok": True,
                    "has_more": True,
                    "response_metadata": {"next_cursor": "h2"},
                    "messages": [{"ts": "100.000100", "user": "U1", "text": "[안건] 첫 페이지"}],
                }
            raise RuntimeError("Slack conversations.history 실패 (missing_scope) — 권한이 없습니다")

    manifest = await archive.export(FailingSecondPage(), "CDEMO", out_root=tmp_path, team="T", now=NOW)
    doc = json.loads((Path(manifest["dir"]) / "messages.json").read_text(encoding="utf8"))
    assert [m["ts"] for m in doc["messages"]] == ["100.000100"]     # 첫 페이지는 남는다
    assert calls == 2
    assert manifest["complete"] is False
    item = manifest["missing_ranges"][0]
    assert item["kind"] == "history" and item["reason"] == "history_api_error"
    assert item["error"] == "RuntimeError" and "missing_scope" in item["detail"]
    assert manifest["files"]["messages.json"]["sha256"] == archive.sha256_file(Path(manifest["dir"]) / "messages.json")


async def test_thread_second_page_failure_keeps_first_page_replies(tmp_path):
    class ThreadFails:
        async def _call(self, method, payload):
            if method == "conversations.history":
                return {
                    "ok": True,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [
                        {"ts": "100.000100", "user": "U1", "text": "[안건] 스레드",
                         "thread_ts": "100.000100", "reply_count": 2},
                    ],
                }
            if method == "conversations.replies":
                if "cursor" not in payload:
                    return {
                        "ok": True,
                        "has_more": True,
                        "response_metadata": {"next_cursor": "r2"},
                        "messages": [
                            {"ts": "100.000100", "text": "[안건] 스레드"},
                            {"ts": "100.000101", "thread_ts": "100.000100", "text": "첫 답글"},
                        ],
                    }
                raise RuntimeError("missing_scope on replies page 2")
            raise AssertionError(method)

    manifest = await archive.export(ThreadFails(), "CDEMO", out_root=tmp_path, team="T", now=NOW)
    doc = json.loads((Path(manifest["dir"]) / "messages.json").read_text(encoding="utf8"))
    assert [r["ts"] for r in doc["threads"]["100.000100"]] == ["100.000101"]
    reasons = {(m["kind"], m.get("ts"), m["reason"]) for m in manifest["missing_ranges"]}
    assert ("thread", "100.000100", "thread_api_error") in reasons
    assert ("thread", "100.000100", "reply_count_mismatch") in reasons
    assert manifest["complete"] is False


async def test_is_limited_and_duplicates_mark_incomplete(tmp_path):
    class LimitedWeb:
        async def _call(self, method, payload):
            if method == "conversations.history":
                return {
                    "ok": True,
                    "has_more": False,
                    "is_limited": True,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [
                        {"ts": "100.000100", "text": "하나", "thread_ts": "100.000100", "reply_count": 2},
                        {"ts": "100.000100", "text": "중복"},
                        {"ts": "200.000200", "text": "[상태]"},
                    ],
                }
            if method == "conversations.replies":
                return {
                    "ok": True,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [
                        {"ts": "100.000100", "text": "하나"},
                        {"ts": "100.000101", "thread_ts": "100.000100", "text": "답글"},
                        {"ts": "100.000101", "thread_ts": "100.000100", "text": "답글 중복"},
                    ],
                }
            raise AssertionError(method)

    manifest = await archive.export(LimitedWeb(), "CDEMO", out_root=tmp_path, team="T", now=NOW)
    doc = json.loads((Path(manifest["dir"]) / "messages.json").read_text(encoding="utf8"))
    assert [m["ts"] for m in doc["messages"]] == ["100.000100", "200.000200"]
    assert manifest["duplicate_ts"] == 1
    assert {"kind": "history", "reason": "slack_is_limited"} in manifest["missing_ranges"]
    assert {"kind": "history", "reason": "duplicate_ts", "count": 1} in manifest["missing_ranges"]
    assert {"kind": "thread", "ts": "100.000100", "reason": "duplicate_reply_ts", "count": 1} in manifest["missing_ranges"]
    assert manifest["complete"] is False


async def test_time_budget_blocks_calls_before_they_start(tmp_path):
    calls = 0

    class CountingWeb:
        async def _call(self, method, payload):
            nonlocal calls
            calls += 1
            return {"ok": True, "has_more": False, "messages": []}

    manifest = await archive.export(CountingWeb(), "CDEMO", out_root=tmp_path, team="T", now=NOW, max_seconds=0.0)
    assert calls == 0                                        # 시간 예산이 없으면 첫 호출도 하지 않는다
    assert manifest["missing_ranges"] == [{"kind": "history", "reason": "time_budget_exceeded", "pages": 0}]
    assert manifest["complete"] is False


async def test_time_budget_cuts_slow_thread_call(tmp_path):
    import asyncio

    class SlowRepliesWeb:
        async def _call(self, method, payload):
            if method == "conversations.history":
                return {
                    "ok": True,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [
                        {"ts": "100.000100", "text": "[안건]", "thread_ts": "100.000100", "reply_count": 1},
                    ],
                }
            await asyncio.sleep(0.5)                         # 예산 0.05초를 넘긴다
            return {"ok": True, "messages": []}

    manifest = await archive.export(
        SlowRepliesWeb(), "CDEMO", out_root=tmp_path, team="T", now=NOW, max_seconds=0.05
    )
    reasons = {(m["kind"], m.get("ts"), m["reason"]) for m in manifest["missing_ranges"]}
    assert ("thread", "100.000100", "time_budget_exceeded") in reasons
    assert ("thread", "100.000100", "reply_count_mismatch") in reasons
    assert manifest["counts"]["messages"] == 1 and manifest["counts"]["replies"] == 0
    assert manifest["complete"] is False


async def test_time_budget_skips_later_threads(tmp_path):
    class OneThreadWeb:
        def __init__(self):
            self.calls = 0

        async def _call(self, method, payload):
            self.calls += 1
            if method == "conversations.history":
                return {
                    "ok": True,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                    "messages": [
                        {"ts": "100.000100", "text": "a", "thread_ts": "100.000100", "reply_count": 1},
                        {"ts": "200.000200", "text": "b", "thread_ts": "200.000200", "reply_count": 1},
                    ],
                }
            return {"ok": True, "messages": [{"ts": "100.000101", "text": "r"}]}

    ticks = iter([0.0, 0.0, 0.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0])

    class Clock:
        def __call__(self):
            return next(ticks)

    web = OneThreadWeb()
    manifest = await archive.export(
        web, "CDEMO", out_root=tmp_path, team="T", now=NOW, max_seconds=1.0, clock=Clock()
    )
    reasons = {(m["kind"], m.get("ts"), m["reason"]) for m in manifest["missing_ranges"]}
    assert ("thread", "200.000200", "time_budget_exceeded") in reasons
    # 두 번째 스레드는 시간 예산 초과로 API 호출을 하지 않는다
    assert web.calls == 2
    assert manifest["complete"] is False


async def test_free_plan_guard_only_clamps_after_transition(tmp_path):
    web = archive.DemoWeb()
    manifest = await archive.export(
        web, "CDEMO", out_root=tmp_path / "off", team="T", now=NOW, oldest="0", free_plan=False
    )
    assert manifest["complete"] is True
    history = [p for m, p in web.calls if m == "conversations.history"]
    assert history[0]["oldest"] == "0" and "inclusive" not in history[0]

    web2 = archive.DemoWeb()
    manifest2 = await archive.export(
        web2, "CDEMO", out_root=tmp_path / "on", team="T", now=NOW, oldest="0", free_plan=True
    )
    history2 = [p for m, p in web2.calls if m == "conversations.history"]
    assert history2[0]["oldest"] == CUTOFF
    assert history2[0]["inclusive"] is True                 # 경계에 정확히 걸친 메시지도 받는다
    assert manifest2["complete"] is False
    assert manifest2["missing_ranges"] == [
        {"kind": "history", "from": "0", "to": CUTOFF, "reason": "free_plan_90d_limit"}
    ]


def test_free_plan_guard_boundary_microseconds():
    cutoff = float(CUTOFF)
    just_older = f"{cutoff - 0.000001:.6f}"
    just_newer = f"{cutoff + 0.000001:.6f}"
    # 정확히 90일 경계 → 자르지 않는다
    assert archive.apply_free_plan_guard(CUTOFF, NOW, True) == (CUTOFF, None)
    assert archive.apply_free_plan_guard(just_newer, NOW, True) == (just_newer, None)
    oldest, gap = archive.apply_free_plan_guard(just_older, NOW, True)
    assert oldest == CUTOFF
    assert gap == {"kind": "history", "from": just_older, "to": CUTOFF, "reason": "free_plan_90d_limit"}
    assert archive.apply_free_plan_guard("0", NOW, False) == ("0", None)
    assert archive.apply_free_plan_guard(None, NOW, False) == (None, None)


async def test_free_plan_exact_boundary_is_inclusive(tmp_path):
    web = archive.DemoWeb()
    manifest = await archive.export(
        web, "CDEMO", out_root=tmp_path, team="T", now=NOW, oldest=CUTOFF, free_plan=True
    )
    history = [p for m, p in web.calls if m == "conversations.history"][0]
    assert history["oldest"] == CUTOFF and history["inclusive"] is True
    assert manifest["missing_ranges"] == [] and manifest["complete"] is True


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
async def test_refuses_output_inside_git_without_ignore(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".gitignore").write_text("archive/\n", encoding="utf8")

    # 무시되는 경로는 허용
    manifest = await archive.export(
        archive.DemoWeb(), "CDEMO", out_root=repo / "archive" / "slack", team="T", now=NOW
    )
    assert Path(manifest["dir"]).is_relative_to(repo / "archive" / "slack")

    # 무시되지 않는 경로와 저장소 루트는 거부
    with pytest.raises(ValueError, match=".gitignore"):
        await archive.export(archive.DemoWeb(), "CDEMO", out_root=repo / "leak", team="T", now=NOW)
    with pytest.raises(ValueError, match="루트"):
        await archive.export(archive.DemoWeb(), "CDEMO", out_root=repo, team="T", now=NOW)
    assert not (repo / "leak").exists()
    # git 저장소 밖 임시 폴더는 그대로 허용
    assert await archive.export(archive.DemoWeb(), "CDEMO", out_root=tmp_path / "free", team="T", now=NOW)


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


async def test_slack_web_does_not_retry_when_retry_after_exceeds_cap():
    attempts = 0
    sleeps: list[float] = []

    def handler(request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json={"ok": False, "error": "ratelimited", "retry_after": 99})

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    web = SlackWeb(
        "xoxb-test", transport=httpx.MockTransport(handler), attempts=3, max_retry_after_s=30, sleep=fake_sleep
    )
    try:
        with pytest.raises(SlackError) as exc:
            await web.post("C1", "hi")
    finally:
        await web.aclose()
    assert "ratelimited" in str(exc.value)
    assert "상한" in str(exc.value)
    assert attempts == 1 and sleeps == []          # 99초 > 상한 30초 → 재시도하지 않고 보류


async def test_slack_web_http_429_retry_after_exceeds_cap():
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"retry-after": "60"}, json={"ok": False, "error": "ratelimited"})

    async def fake_sleep(seconds):
        raise AssertionError("should not sleep past the cap")

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), max_retry_after_s=30, sleep=fake_sleep)
    try:
        with pytest.raises(SlackError, match="상한"):
            await web.post("C1", "hi")
    finally:
        await web.aclose()
    assert attempts == 1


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
