"""v24 — 다채널 --archive-all 자동화 & 무료 전환 점검 요약 연동 테스트.

- SLAК_TARGET_CHANNELS 검증 · 증분/전체 판단(next_archive_plan) · 이어서 하기(resume skip) · 부분 실패 · 백오프
- 읽기 전용(메시지 변경 0) · 루트 무결성 검증 · 실패/건너뜀 채널 정확히 보고
- free_plan_summary: D-day + 아카이브 검증 X/Y + 연동 앱 수(미지정 안내) → weekly_brief · bot_commands(무료전환) · Daemon
- CLI --archive-all --dry-run · ARCHIVE_ALL_ENABLED 기본 OFF
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from debate import archive, bot_commands, daily_digest, weekly_brief
from debate.jarvis import Daemon, Demo

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 26, 18, 0, tzinfo=KST)
REPO = Path(__file__).resolve().parents[1]
ENV0 = {"ALLOW_PAID_API": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}


def _iso(dt):
    return dt.astimezone(KST).isoformat()


def _msgs(start_ts: float, count: int = 2):
    return [{"ts": f"{start_ts + i:.6f}", "user": "U1", "text": f"[안건] 논의 {i}"} for i in range(count)]


class _Web:
    """읽기 전용 Slack 대역 — 호출 메서드를 전부 기록하고 지정한 채널은 실패시킨다."""

    def __init__(self, msgs_by_channel=None, fail=None, team="TDEMO"):
        self.msgs = msgs_by_channel or {}
        self.fail = dict(fail or {})          # channel -> (exception, 남은 횟수)
        self.team = team
        self.calls = []

    async def _call(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "auth.test":
            return {"ok": True, "team_id": self.team}
        channel = params.get("channel")
        if method == "conversations.history":
            plan = self.fail.get(channel)
            if plan is not None:
                exc, left = plan
                if left > 0:
                    self.fail[channel] = (exc, left - 1)
                    raise exc
            return {"ok": True, "messages": list(self.msgs.get(channel, [])), "has_more": False,
                    "response_metadata": {"next_cursor": ""}}
        if method == "conversations.replies":
            return {"ok": True, "messages": []}
        raise AssertionError(method)

    def methods(self):
        return {m for m, _ in self.calls}


# ── SLACK_TARGET_CHANNELS 검증 ────────────────────────────────────────────────
def test_parse_target_channels():
    assert archive.parse_target_channels(" C0AAA11111 , C0BBB22222 ,C0AAA11111 ") == ["C0AAA11111", "C0BBB22222"]
    assert archive.parse_target_channels("") == [] and archive.parse_target_channels(None) == []
    assert archive.parse_target_channels("G012345678,D012345678") == ["G012345678", "D012345678"]
    for bad in ("not-a-channel", "C12", "X012345678", "C0AAA11111,bad!"):
        with pytest.raises(ValueError, match="SLACK_TARGET_CHANNELS"):
            archive.parse_target_channels(bad)
    many = ",".join(f"C{i:09d}" for i in range(archive.MAX_TARGET_CHANNELS + 1))
    with pytest.raises(ValueError, match="최대"):
        archive.parse_target_channels(many)


# ── export_all ────────────────────────────────────────────────────────────────
async def test_export_all_multi_channel_resume_and_incremental(tmp_path):
    channels = ["C0AAA11111", "C0BBB22222", "C0CCC33333"]
    web = _Web({ch: _msgs(1733700000 + i * 1000) for i, ch in enumerate(channels)})
    out = tmp_path / "archive"
    first = await archive.export_all(web, channels, out_root=out, team="TDEMO", now=NOW, sleep=lambda _s: None)
    assert first["ok"] is True and first["completed"] == channels and first["skipped"] == []
    assert first["root_verified"] is True and archive.archive_all_exit_code(first) == 0
    assert archive.verified_channels(out) == sorted(channels)
    assert all(r["mode"] == "full" and r["complete"] and r["verified"] for r in first["channels"])
    assert web.methods() <= {"conversations.history", "conversations.replies"}     # 읽기 전용 — 게시·변경 0
    index = json.loads((out / "index.json").read_text(encoding="utf8"))
    assert len(index["runs"]) == 3
    # 다시 실행 → 24h 안 최신 검증 백업이 있으면 건너뛴다(resume)
    web2 = _Web()
    second = await archive.export_all(web2, channels, out_root=out, team="TDEMO", now=NOW + timedelta(hours=1),
                                      sleep=lambda _s: None)
    assert second["ok"] is True and second["skipped"] == channels and second["completed"] == []
    assert web2.calls == []                                               # 건너뛴 채널은 API 를 부르지 않는다
    # force=True 기본은 **전체 재수집** — 스레드 새 답글 누락 방지(증분은 명시할 때만)
    web3 = _Web({ch: _msgs(1733710000 + i * 1000) for i, ch in enumerate(channels)})
    third = await archive.export_all(web3, channels, out_root=out, team="TDEMO", now=NOW + timedelta(hours=2),
                                     force=True, sleep=lambda _s: None)
    assert third["ok"] is True and third["completed"] == channels
    assert all(r["mode"] == "full" for r in third["channels"])
    history_calls = [p for m, p in web3.calls if m == "conversations.history"]
    assert len(history_calls) == len(channels)
    assert all("oldest" not in p for p in history_calls)           # 기본은 제한 조회 없이 전체
    assert third["root_verified"] is True
    # incremental=True 를 명시할 때만 마지막 수집 지점 이후 증분
    web4 = _Web({ch: _msgs(1733720000 + i * 1000) for i, ch in enumerate(channels)})
    fourth = await archive.export_all(web4, channels, out_root=out, team="TDEMO", now=NOW + timedelta(hours=3),
                                      force=True, incremental=True, sleep=lambda _s: None)
    assert fourth["ok"] is True and all(r["mode"] == "incremental" for r in fourth["channels"])
    expected = {ch: f"{1733710000 + i * 1000 + 1:.6f}" for i, ch in enumerate(channels)}
    history_calls = [p for m, p in web4.calls if m == "conversations.history"]
    assert len(history_calls) == len(channels)
    assert all(p.get("oldest") == expected[p["channel"]] for p in history_calls)   # 채널별 마지막 수집 지점


async def test_export_all_partial_failure_reports_and_resumes(tmp_path):
    channels = ["C0AAA11111", "C0BBB22222", "C0CCC33333"]
    sleeps = []
    # 레이트리밋(SlackWeb 이 SlackError 를 던지는 상황) → 그 채널은 누락 구간이 남은 incomplete 로 기록된다
    fail = {"C0BBB22222": (RuntimeError("Slack conversations.history: ratelimited (Retry-After 5초)"), 99)}
    web = _Web({ch: _msgs(1733700000 + i * 100) for i, ch in enumerate(channels)}, fail=fail)
    out = tmp_path / "archive"
    first = await archive.export_all(web, channels, out_root=out, team="TDEMO", now=NOW,
                                     sleep=sleeps.append, backoff_s=2.0, max_backoff_s=8.0)
    assert first["ok"] is False and archive.archive_all_exit_code(first) == 2
    assert first["completed"] == ["C0AAA11111", "C0CCC33333"]
    assert first["failed"] == [] and first["incomplete"] == ["C0BBB22222"]
    entry = next(r for r in first["channels"] if r["channel"] == "C0BBB22222")
    assert entry["complete"] is False and entry["verified"] is True and "누락" in entry["reason"]
    assert sleeps == [2.0]                                     # 실패 뒤 다음 채널 전에 백오프(429 대비)
    text = archive.render_archive_all(first)
    assert "미완료 1: C0BBB22222" in text and "건너뜀(이미 최신 검증) 0" in text and "종료 코드 2" in text
    # 다시 실행: 미완료 채널만 실제로 받고, 이미 완료된 채널은 건너뛴다
    web2 = _Web({ch: _msgs(1733720000 + i * 100) for i, ch in enumerate(channels)})
    second = await archive.export_all(web2, channels, out_root=out, team="TDEMO", now=NOW + timedelta(minutes=10),
                                      sleep=lambda _s: None)
    assert second["ok"] is True and second["completed"] == ["C0BBB22222"]
    assert second["skipped"] == ["C0AAA11111", "C0CCC33333"]
    assert {p.get("channel") for m, p in web2.calls if m == "conversations.history"} == {"C0BBB22222"}
    assert archive.verified_channels(out) == sorted(channels)


async def test_export_all_hard_failure_exponential_backoff(tmp_path, monkeypatch):
    original = archive.export

    async def flaky(web, channel, **kwargs):
        if channel in ("C0AAA11111", "C0BBB22222"):
            raise RuntimeError("Slack conversations.history: ratelimited (Retry-After 5초)")
        return await original(web, channel, **kwargs)

    monkeypatch.setattr(archive, "export", flaky)
    sleeps2 = []
    web3 = _Web({})
    res3 = await archive.export_all(web3, ["C0AAA11111", "C0BBB22222", "C0CCC33333"], out_root=tmp_path / "a2",
                                    team="TDEMO", now=NOW, sleep=sleeps2.append, backoff_s=2.0, max_backoff_s=3.0)
    assert res3["failed"] == ["C0AAA11111", "C0BBB22222"] and res3["completed"] == ["C0CCC33333"]
    assert res3["ok"] is False and archive.archive_all_exit_code(res3) == 2
    assert all(r.get("rate_limited") is True for r in res3["channels"] if r["status"] == "failed")
    assert sleeps2 == [2.0, 3.0]                               # 2 → 4(상한 3) · 연속 실패는 두 배씩
    text = archive.render_archive_all(res3)
    assert "실패 2: C0AAA11111, C0BBB22222" in text and "ratelimited" in text


async def test_export_all_incomplete_channel_and_root_tamper(tmp_path):
    # complete=false 가 되는 상황: 페이지에 is_limited 를 돌려주는 웹
    class _LimitedWeb(_Web):
        async def _call(self, method, params):
            body = await super()._call(method, params)
            if method == "conversations.history":
                body["is_limited"] = True
            return body

    out = tmp_path / "archive"
    res = await archive.export_all(_LimitedWeb({}), ["C0AAA11111"], out_root=out, team="TDEMO", now=NOW,
                                   sleep=lambda _s: None)
    assert res["ok"] is False and res["incomplete"] == ["C0AAA11111"] and res["failed"] == []
    assert archive.archive_all_exit_code(res) == 2
    assert "미완료 1: C0AAA11111" in archive.render_archive_all(res)
    # 다음 실행은 미완료 채널을 건너뛰지 않고 다시 받는다
    good = _Web({"C0AAA11111": _msgs(1733700000)})
    res2 = await archive.export_all(good, ["C0AAA11111"], out_root=out, team="TDEMO", now=NOW + timedelta(minutes=30),
                                    sleep=lambda _s: None)
    assert res2["ok"] is True and res2["completed"] == ["C0AAA11111"]
    # 루트가 변조되면 ok=False(루트 검증 실패를 숨기지 않는다)
    manifest = sorted(out.rglob("manifest.json"))[0]
    manifest.write_text(manifest.read_text(encoding="utf8") + " ", encoding="utf8")
    check = archive.verify_archive(out)
    assert check["ok"] is False
    res3 = await archive.export_all(_Web(), ["C0AAA11111"], out_root=out, team="TDEMO", now=NOW + timedelta(hours=1),
                                    sleep=lambda _s: None)
    assert res3["root_verified"] is False and res3["ok"] is False


async def test_export_all_team_mismatch_forces_full_not_incremental(tmp_path):
    out = tmp_path / "archive"
    web = _Web({"C0AAA11111": _msgs(1733700000)})
    first = await archive.export_all(web, ["C0AAA11111"], out_root=out, team="TDEMO", now=NOW, force=True,
                                     sleep=lambda _s: None)
    assert first["ok"] is True
    # 기본(allow_incremental=False)은 언제나 전체
    assert archive.next_archive_plan(out, "C0AAA11111", team="TDEMO")["mode"] == "full"
    assert archive.next_archive_plan(out, "C0AAA11111", team="TDEMO", allow_incremental=True)["mode"] == "incremental"
    assert archive.next_archive_plan(out, "C0AAA11111", team="TOTHER", allow_incremental=True)["mode"] == "full"
    assert archive.next_archive_plan(out, "C0NONE00000", team="TDEMO", allow_incremental=True)["mode"] == "full"


# ── free_plan_summary ────────────────────────────────────────────────────────
async def _archive_channels(tmp_path, channels, team="TDEMO"):
    out = tmp_path / "archive"
    web = _Web({ch: _msgs(1733700000 + i * 1000) for i, ch in enumerate(channels)})
    res = await archive.export_all(web, channels, out_root=out, team=team, now=NOW, sleep=lambda _s: None)
    assert res["ok"] is True
    return out


async def test_free_plan_summary_dday_archive_xy_and_app_reminder(tmp_path):
    out = await _archive_channels(tmp_path, ["C0AAA11111", "C0BBB22222", "C0CCC33333"])
    env = {**ENV0, "SLACK_TEAM_ID": "TDEMO", "SLACK_TARGET_CHANNELS": "C0AAA11111,C0BBB22222,C0CCC33333",
           "SLACK_CHANNEL_COUNT": "3", "SLACK_APP_COUNT": "4"}
    summary = archive.free_plan_summary(NOW, env=env, out_root=out)
    assert summary["days_left"] == 7 and summary["transition"].startswith("2027-01-02")
    arch = summary["archive"]
    assert arch["ok"] is True and arch["root_ok"] is True and arch["backups_ok"] is True and arch["problems"] == []
    assert arch["verified"] == 3 and arch["total"] == 3
    assert arch["verified_channels"] == ["C0AAA11111", "C0BBB22222", "C0CCC33333"] and arch["failed_channels"] == []
    assert summary["gate_ok"] is True
    text = "\n".join(summary["lines"])
    assert "D-7" in text and "2027-01-02" in text and "90일 경계 2026-10-04" in text
    assert "아카이브 검증 3/3 채널" in text and "모두 통과" in text
    assert "연동 앱 4/10 — 한도 내" in text and "무료 전환 준비 미완료" not in text
    # 앱 수 미지정 → 안내 + gate_ok False (free-plan-prep 처럼 모든 항목이 확인돼야 준비 완료)
    env2 = {**env}
    env2.pop("SLACK_APP_COUNT")
    summary2 = archive.free_plan_summary(NOW, env=env2, out_root=out)
    assert summary2["app"]["count"] is None and "SLACK_APP_COUNT" in summary2["app"]["reminder"]
    assert summary2["archive"]["ok"] is True and summary2["gate_ok"] is False
    text2 = "\n".join(summary2["lines"])
    assert "연동 앱 수 미지정" in text2 and "한도 10개" in text2 and "무료 전환 준비 미완료" in text2
    # 한 채널이 오래되면(26시간 뒤) 검증 X/Y 가 내려가고 확인 필요로 표시
    later = NOW + timedelta(hours=26)
    summary3 = archive.free_plan_summary(later, env=env, out_root=out)
    assert summary3["archive"]["verified"] == 0 and summary3["archive"]["total"] == 3
    assert summary3["archive"]["ok"] is False
    text3 = "\n".join(summary3["lines"])
    assert "아카이브 검증 0/3 채널" in text3 and "확인 필요" in text3 and "C0AAA11111" in text3
    # 대상 채널 미지정 → 발견된 채널은 세지만 미지정 사유로 ok=False
    env4 = {**ENV0, "SLACK_TEAM_ID": "TDEMO", "SLACK_CHANNEL_COUNT": "3"}
    summary4 = archive.free_plan_summary(NOW, env=env4, out_root=out)
    assert summary4["archive"]["total"] == 3 and summary4["archive"]["ok"] is False
    assert any("대상 채널 미지정" in p for p in summary4["archive"]["problems"])
    env4b = {**env}
    env4b.pop("SLACK_TEAM_ID")
    summary4b = archive.free_plan_summary(NOW, env=env4b, out_root=out)
    assert summary4b["archive"]["ok"] is False
    assert any("워크스페이스 미지정" in p for p in summary4b["archive"]["problems"])
    summary4c = archive.free_plan_summary(NOW, env={**env, "SLACK_CHANNEL_COUNT": "5"}, out_root=out)
    assert summary4c["archive"]["ok"] is False and any("채널 수 미달" in p for p in summary4c["archive"]["problems"])
    assert "확인 필요" in "\n".join(summary4c["lines"])
    # 아카이브 폴더가 없으면: 대상은 아는데 검증 0/3 · 대상도 없으면 0/0 안내
    summary5 = archive.free_plan_summary(NOW, env=env, out_root=tmp_path / "nope")
    assert summary5["archive"]["total"] == 3 and summary5["archive"]["verified"] == 0
    assert summary5["archive"]["ok"] is False
    assert "아카이브 검증 0/3 채널" in "\n".join(summary5["lines"])
    summary6 = archive.free_plan_summary(NOW, env={**ENV0, "SLACK_TEAM_ID": "TDEMO"}, out_root=tmp_path / "nope")
    assert summary6["archive"]["total"] == 0 and summary6["archive"]["ok"] is False
    assert "아카이브 검증 0/0 채널" in "\n".join(summary6["lines"])


async def test_weekly_brief_and_bot_and_daemon_use_summary(tmp_path):
    out = await _archive_channels(tmp_path, ["C0AAA11111"])
    env = {**ENV0, "SLACK_TEAM_ID": "TDEMO", "SLACK_TARGET_CHANNELS": "C0AAA11111",
           "SLACK_CHANNEL_COUNT": "1", "ARCHIVE_DIR": str(out), "DIGEST_SNAPSHOT_DIR": str(tmp_path / "snaps")}
    summary = archive.free_plan_summary(NOW, env=env, out_root=out)
    weekly = weekly_brief.build_weekly(NOW, free_plan=summary)
    sec = next(s for s in weekly["sections"] if s["id"] == "free_plan")
    text = "\n".join(sec["lines"])
    assert "D-7" in text and "아카이브 검증 1/1 채널" in text and "연동 앱 수 미지정" in text
    md = weekly_brief.render_markdown(weekly)
    assert "아카이브 검증 1/1 채널" in md
    # 봇 무료전환 — 줄이 그대로 반영되고 기존 manifest·점검표 줄도 남는다
    router = bot_commands.BotRouter(tmp_path, env, now_fn=lambda: NOW)
    reply = router.ask("무료전환", now=NOW)["reply"]
    assert "D-7" in reply and "전환일 2027-01-02" in reply and "90일 경계 2026-10-04" in reply
    assert "아카이브 검증 1/1 채널" in reply and "연동 앱 수 미지정" in reply
    assert "아카이브 manifest" in reply and "점검표:" in reply
    # Daemon 주간 브리핑 상태도 같은 요약(아카이브 X/Y 포함)
    class _Clock:
        def __call__(self):
            return NOW

    app = Daemon(tmp_path / "d", _Web(), Demo(), env, True, clock=_Clock())
    fp = app._free_plan_status(NOW)
    assert fp["days_left"] == 7 and fp["archive"]["verified"] == 1 and fp["lines"]


# ── CLI ──────────────────────────────────────────────────────────────────────
def test_archive_all_cli_dry_run_and_gate(tmp_path):
    cmd = [sys.executable, "-m", "debate.jarvis", "--archive-all", "--dry-run", "--out", str(tmp_path / "a")]
    proc = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    assert proc.returncode == 0, proc.stderr
    assert "PASS — 다채널 아카이브 dry-run" in proc.stdout and "CDEMO, CDEMO2" in proc.stdout
    assert "메시지 변경 0" in proc.stdout and "유료 0" in proc.stdout
    # 기본 OFF — ARCHIVE_ALL_ENABLED 없이 실운영을 부르면 거부(종료 코드 1)
    cmd2 = [sys.executable, "-m", "debate.jarvis", "--archive-all"]
    env2 = {k: v for k, v in os.environ.items() if k not in ("ARCHIVE_ALL_ENABLED", "SLACK_BOT_TOKEN")}
    env2.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    proc2 = subprocess.run(cmd2, cwd=tmp_path, capture_output=True, text=True, timeout=60, env=env2)
    assert proc2.returncode == 1 and "ARCHIVE_ALL_ENABLED=1" in (proc2.stderr + proc2.stdout)
    # ARCHIVE_ALL_ENABLED=1 이어도 채널 목록이 없으면 중단
    env3 = {**env2, "ARCHIVE_ALL_ENABLED": "1", "SLACK_BOT_TOKEN": "xoxb-test-token-not-real",
            "SLACK_TARGET_CHANNELS": ""}
    proc3 = subprocess.run(cmd2, cwd=tmp_path, capture_output=True, text=True, timeout=60, env=env3)
    assert proc3.returncode == 1 and "SLACK_TARGET_CHANNELS" in (proc3.stderr + proc3.stdout)
    # 잘못된 채널 ID 는 조용히 건너뛰지 않고 중단
    env4 = {**env3, "SLACK_TARGET_CHANNELS": "C0AAA11111,bad-channel"}
    proc4 = subprocess.run(cmd2, cwd=tmp_path, capture_output=True, text=True, timeout=60, env=env4)
    assert proc4.returncode == 1 and "채널 ID 형식" in (proc4.stderr + proc4.stdout)


def test_weekly_brief_old_plain_report_still_rendered():
    fp = {"transition": "2027-01-02", "boundary": "2026-10-04", "days_left": 6, "transitioned": False,
          "warnings": ["채널 수가 지정되지 않았습니다"]}
    weekly = weekly_brief.build_weekly(NOW, free_plan=fp)
    text = "\n".join(next(s for s in weekly["sections"] if s["id"] == "free_plan")["lines"])
    assert "D-6" in text and "채널 수" in text and "아카이브 검증" not in text
    # daily_digest 는 이 변경으로 영향 없음
    assert [s["id"] for s in daily_digest.build_digest(NOW)["sections"]] == ["shift", "cards", "api"]


# ── v24 리뷰 1 보강 (아스트라 4건) ────────────────────────────────────────────────
async def test_export_all_awaits_async_sleep_backoff(tmp_path):
    """기본 asyncio.sleep 포함 — 비동기 sleep 이 실제로 await 되어 호출된다."""
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    fail = {"C0AAA11111": (RuntimeError("ratelimited"), 99)}
    web = _Web({"C0AAA11111": _msgs(1733700000), "C0BBB22222": _msgs(1733701000)}, fail=fail)
    res = await archive.export_all(web, ["C0AAA11111", "C0BBB22222"], out_root=tmp_path / "a", team="TDEMO",
                                   now=NOW, sleep=fake_sleep, backoff_s=2.0, max_backoff_s=8.0)
    assert res["completed"] == ["C0BBB22222"] and res["incomplete"] == ["C0AAA11111"]
    assert sleeps == [2.0]                                   # await 없이 지나가면 0회가 된다
    # sleep 인자를 안 주면 기본 asyncio.sleep 이 실제로 await 된다 (짧은 백오프로 시간 확인)
    import time

    web2 = _Web({"C0AAA11111": _msgs(1733700000), "C0BBB22222": _msgs(1733701000)},
                fail={"C0AAA11111": (RuntimeError("ratelimited"), 99)})
    started = time.monotonic()
    res2 = await archive.export_all(web2, ["C0AAA11111", "C0BBB22222"], out_root=tmp_path / "b", team="TDEMO",
                                    now=NOW, backoff_s=0.05, max_backoff_s=0.05)
    assert res2["ok"] is False and (time.monotonic() - started) >= 0.04


async def test_export_all_limited_oldest_without_full_chain_is_not_success(tmp_path):
    web = _Web({"C0AAA11111": _msgs(1733700000)})
    res = await archive.export_all(web, ["C0AAA11111"], out_root=tmp_path / "a", team="TDEMO", now=NOW,
                                   oldest="1733699000.000000", sleep=lambda _s: None)
    assert res["ok"] is False and archive.archive_all_exit_code(res) == 2
    assert res["incomplete"] == ["C0AAA11111"] and res["completed"] == []
    assert "조회 범위·검증 게이트 실패" in res["channels"][0]["reason"]
    assert "미완료 1: C0AAA11111" in archive.render_archive_all(res)
    full = await archive.export_all(_Web({"C0AAA11111": _msgs(1733700000)}), ["C0AAA11111"], out_root=tmp_path / "b",
                                    team="TDEMO", now=NOW, sleep=lambda _s: None)
    assert full["ok"] is True and full["completed"] == ["C0AAA11111"]


async def test_free_plan_summary_root_tamper_and_channel_count_mismatch_block_gate(tmp_path):
    out = await _archive_channels(tmp_path, ["C0AAA11111", "C0BBB22222"])
    env = {**ENV0, "SLACK_TEAM_ID": "TDEMO", "SLACK_TARGET_CHANNELS": "C0AAA11111,C0BBB22222",
           "SLACK_CHANNEL_COUNT": "2", "SLACK_APP_COUNT": "3"}
    ok_summary = archive.free_plan_summary(NOW, env=env, out_root=out)
    assert ok_summary["archive"]["ok"] is True and ok_summary["gate_ok"] is True
    manifest = sorted(out.rglob("manifest.json"))[0]
    manifest.write_text(manifest.read_text(encoding="utf8") + " ", encoding="utf8")
    bad = archive.free_plan_summary(NOW, env=env, out_root=out)
    assert bad["archive"]["ok"] is False and bad["archive"]["root_ok"] is False and bad["gate_ok"] is False
    assert any("루트 무결성 실패" in p for p in bad["archive"]["problems"])
    assert "확인 필요" in "\n".join(bad["lines"])
    out2 = await _archive_channels(tmp_path / "x", ["C0AAA11111", "C0BBB22222"])
    wrong_team = archive.free_plan_summary(NOW, env={**env, "SLACK_TEAM_ID": "TOTHER"}, out_root=out2)
    assert wrong_team["archive"]["ok"] is False and wrong_team["gate_ok"] is False
    no_count = archive.free_plan_summary(NOW, env={**env, "SLACK_CHANNEL_COUNT": ""}, out_root=out2)
    assert no_count["archive"]["ok"] is False and any("채널 수 미지정" in p for p in no_count["archive"]["problems"])


# ── v24 리뷰 2 보강 (아스트라 1건 — 제한·증분 백업은 준비·resume 에서 제외) ───────────────
async def test_incremental_run_is_allowed_but_excluded_from_resume_and_free_plan(tmp_path):
    channels = ["C0AAA11111", "C0BBB22222"]
    msgs = {ch: _msgs(1733700000 + i * 1000) for i, ch in enumerate(channels)}
    out = tmp_path / "archive"
    first = await archive.export_all(_Web(msgs), channels, out_root=out, team="TDEMO", now=NOW,
                                     sleep=lambda _s: None)
    assert first["ok"] is True and all(r.get("limited") is False for r in first["channels"])
    # 증분(incremental=True)은 별도로 허용 — 수집 자체는 ok, limited 로 표시
    inc = await archive.export_all(_Web(msgs), channels, out_root=out, team="TDEMO", now=NOW + timedelta(minutes=30),
                                   force=True, incremental=True, sleep=lambda _s: None)
    assert inc["ok"] is True and all(r["mode"] == "incremental" and r["limited"] is True for r in inc["channels"])
    # 그러나 최신이 증분 백업이면 backup_status(require_full 기본) 는 무료 전환 준비용으로 인정하지 않는다
    st = archive.backup_status(out, now=NOW + timedelta(hours=1), targets=channels, team="TDEMO")
    assert st["ok"] is False and all(not info["ok"] for info in st["channels"].values())
    assert all(any("제한·증분 백업" in r for r in info["reasons"]) for info in st["channels"].values())
    env = {**ENV0, "SLACK_TEAM_ID": "TDEMO", "SLACK_TARGET_CHANNELS": ",".join(channels),
           "SLACK_CHANNEL_COUNT": "2", "SLACK_APP_COUNT": "3"}
    summary = archive.free_plan_summary(NOW + timedelta(hours=1), env=env, out_root=out)
    assert summary["archive"]["ok"] is False and summary["gate_ok"] is False
    assert any("제한·증분 백업" in p for p in summary["archive"]["problems"])
    # resume 건너뜀도 되지 않는다 — 다시 실행하면 전체 재수집(기본)으로 채우고, 그 뒤에는 건너뛴다
    again_web = _Web({ch: _msgs(1733720000 + i * 1000) for i, ch in enumerate(channels)})
    again = await archive.export_all(again_web, channels, out_root=out, team="TDEMO", now=NOW + timedelta(hours=2),
                                     sleep=lambda _s: None)
    assert again["ok"] is True and again["skipped"] == [] and again["completed"] == channels
    assert all(r["mode"] == "full" and r.get("limited") is False for r in again["channels"])
    skipped = await archive.export_all(_Web({}), channels, out_root=out, team="TDEMO", now=NOW + timedelta(hours=3),
                                       sleep=lambda _s: None)
    assert skipped["skipped"] == channels and skipped["ok"] is True
    summary2 = archive.free_plan_summary(NOW + timedelta(hours=3), env=env, out_root=out)
    assert summary2["archive"]["ok"] is True and summary2["gate_ok"] is True


async def test_archive_all_cli_does_not_apply_oldest_env(tmp_path, monkeypatch):
    import argparse

    from debate import jarvis as jm

    captured = {}

    async def fake_export_all(web, channels, **kwargs):
        captured.update(kwargs)
        captured["channels"] = list(channels)
        return {"ok": True, "checked_at": NOW.isoformat(), "channels": [], "completed": list(channels), "skipped": [],
                "failed": [], "incomplete": [], "root_verified": False, "root_problems": []}

    async def fake_team(web):
        return "TDEMO"

    class _Web:
        def __init__(self, token):
            self.token = token

        async def aclose(self):
            pass

    monkeypatch.setattr(archive, "export_all", fake_export_all)
    monkeypatch.setattr(archive, "team_id", fake_team)
    monkeypatch.setattr(jm, "SlackWeb", _Web)
    monkeypatch.delenv("ARCHIVE_ALL_ENABLED", raising=False)
    for key, val in {"ARCHIVE_ALL_ENABLED": "1", "SLACK_BOT_TOKEN": "xoxb-" + "t" * 24,
                     "SLACK_TARGET_CHANNELS": "C0AAA11111,C0BBB22222", "SLACK_TEAM_ID": "TDEMO",
                     "OLDEST": "1733699000.000000", "ARCHIVE_DIR": str(tmp_path / "a")}.items():
        monkeypatch.setenv(key, val)
    args = argparse.Namespace(dry_run=False, out=None, archive_all_force=False)
    await jm.archive_all_cli(args)
    assert captured["channels"] == ["C0AAA11111", "C0BBB22222"]
    assert captured["oldest"] is None and captured["incremental"] is False     # OLDEST 환경변수로 제한 조회 우회 불가
