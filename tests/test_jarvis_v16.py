"""v16 — 7일(168시간) 3교대 카오스 & 풀스택 리플레이 검증.

실제 `Daemon.tick()` 경로로 672틱을 돌린 리포트를 검사한다(외부 요청 0 · 유료 0).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from debate import replay_week


def _run_cli(tmp_path: Path, out: Path | None = None) -> tuple[subprocess.CompletedProcess, dict]:
    out = out or (tmp_path / "week")
    before = set(out.glob("run-*")) if out.exists() else set()
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--replay-week", "--out", str(out)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=240,
    )
    # 같은 초에 두 번 돌면 run-<시각>-<hex> 이름 정렬로는 새 폴더를 못 고를 수 있다 — 실행 전후 차이로 찾는다
    new = sorted(set(out.glob("run-*")) - before) if out.exists() else []
    target = new[-1] if new else (sorted(out.glob("run-*"))[-1] if out.exists() and sorted(out.glob("run-*")) else None)
    report = json.loads((target / "replay-week-report.json").read_text(encoding="utf8")) if target else {}
    return proc, report


def test_cli_replay_week_passes_all_16_assertions_without_duplicates_or_loss(tmp_path):
    proc, report = _run_cli(tmp_path)
    assert proc.returncode == 0, proc.stdout[-800:] + proc.stderr[-400:]
    assert report["result"]["ok"] is True and report["result"]["total"] >= 16
    assert report["result"]["passed"] == report["result"]["total"]
    names = [a["name"] for a in report["assertions"]]
    for needle in ("168시간(672틱)", "나이트 경계 보정", "Slack 503 장애", "ambiguous", "429 폭풍",
                   "중복 웹훅", ".bak 복구", "자정 예산 초기화", "카드 마감 D-3", "주간 브리핑",
                   "중복 게시 0", "알림 유실 0", "외부 요청 0"):
        assert any(needle in n for n in names), needle
    # 168시간 창 · 15분 간격 672틱
    w = report["window"]
    assert w["hours"] == 168 and w["ticks"] == 672 and w["step_minutes"] == 15
    # 중복 게시 0 — 메시지 ID 모두 1회
    pids = [p["pid"] for p in report["posts"]]
    assert len(pids) == len(set(pids))
    # 알림 유실 0 — 기대 알림이 게시 목록에 있다
    heads = "\n".join(p["head"] for p in report["posts"])
    for needle in ("통합 브리핑", "예산 알림", "실적 마감 D-3", "실적 마감 D-1", "주간 브리핑", "[DOPI-DONE]"):
        assert needle in heads, needle
    # 예상 밖 예외 0 · 예상 예외는 429 폭풍 1 + hold 2
    assert report["unexpected_errors"] == []
    kinds = sorted(e["kind"] for e in report["expected_errors"])
    assert kinds == ["hold", "hold", "storm"]
    # 주간 브리핑은 blocks 를 달고 나갔다
    weekly = [p for p in report["posts"] if "주간 브리핑" in p["head"]]
    assert len(weekly) == 1 and weekly[0]["blocks"] is True and weekly[0]["at"].startswith("2027-01-03T21:00")
    # md 리포트 — 실행별 폴더(run-…) 안에 json·md 가 함께 있고, 작업 폴더는 그 안의 state-root
    assert Path(report["run_dir"]).is_dir() and Path(report["run_dir"]).name.startswith("run-")
    assert Path(report["state_root"]).parent == Path(report["run_dir"])
    md = Path(report["files"]["markdown"]).read_text(encoding="utf8")
    assert "PASS" in md and "168시간" in md and "중복 게시 0" in md
    assert report["counts"]["storm_provider_calls"] == 2
    assert report["counts"]["posts"] == len(report["posts"])
    # 실측값: 외부 HTTP 차단 0 · 유료 0 · USD 0 · 사용 로그 있음 · 원장은 스텁 카운터만
    assert report["external_requests_blocked"] == 0 and report["paid_model_calls"] == 0
    assert report["total_usd"] == "0" and report["usage_log_rows"] > 0
    assert report["ledger_calls"] == 1 and "LedgerSpy" in report["assertions"][-1]["detail"]
    # 실행마다 새 폴더 — 기존 폴더·리포트를 지우거나 덮어쓰지 않는다
    assert Path(report["state_root"]).is_dir() and Path(report["state_root"]).name == "state-root"


def test_replay_week_window_constants_and_markdown_renderer():
    assert replay_week.WEEK_START.isoformat() == "2026-12-28T00:00:00+09:00"
    assert (replay_week.WEEK_END - replay_week.WEEK_START).days == 7
    assert replay_week.at(3, 20).isoformat() == "2026-12-31T20:00:00+09:00"
    assert replay_week._key_id("briefing:2026-12-28:데이") == "1697884542ae"
    md = replay_week.render_markdown({
        "result": {"ok": False, "passed": 1, "total": 2},
        "window": {"start": "2026-12-28T00:00", "end": "2027-01-04T00:00", "hours": 168,
                   "step_minutes": 15, "ticks": 672},
        "counts": {"posts": 1, "attempts": 1, "done_keys": 1, "fallback_entries": 0},
        "assertions": [{"name": "가", "ok": True, "detail": "d1"}, {"name": "나", "ok": False, "detail": "d2"}],
        "posts": [{"at": "2026-12-28T07:00", "kind": "jarvis_alert", "head": "출근", "blocks": False}],
        "expected_errors": [], "unexpected_errors": [{"at": "2026-12-30T13:00", "msg": "boom"}],
        "files": {"json": "x.json"},
    })
    assert "**FAIL**" in md and "[✓] 가" in md and "[✗] 나" in md and "boom" in md


def test_replay_week_preserves_existing_out_files_and_refuses_unsafe_out_paths(tmp_path):
    out = tmp_path / "week"
    (out / "state-root").mkdir(parents=True)
    (out / "state-root" / "keep.txt").write_text("사용자 파일", encoding="utf8")
    (out / "keep-me.txt").write_text("유지", encoding="utf8")
    (out / "replay-week-report.json").write_text("이전 리포트", encoding="utf8")
    proc1, report1 = _run_cli(tmp_path)
    proc2, report2 = _run_cli(tmp_path)
    assert proc1.returncode == 0 and proc2.returncode == 0
    # 기존 폴더·파일·이전 리포트는 그대로 — 실행마다 새 run-<시각>-<hex> 폴더가 생긴다
    assert (out / "state-root" / "keep.txt").read_text(encoding="utf8") == "사용자 파일"
    assert (out / "keep-me.txt").exists()
    assert (out / "replay-week-report.json").read_text(encoding="utf8") == "이전 리포트"
    assert report1["run_dir"] != report2["run_dir"]
    assert Path(report1["files"]["json"]).is_file() and Path(report2["files"]["json"]).is_file()

    # Git 저장소 안의 무시되지 않은 경로에는 쓰지 않는다(디렉터리 생성 전에 검증)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    bad = subprocess.run([sys.executable, "-m", "debate.jarvis", "--replay-week", "--out", str(repo / "leak")],
                         cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=240)
    assert bad.returncode != 0 and "출력 경로 오류" in (bad.stderr + bad.stdout)
    assert not (repo / "leak").exists()
    # 심볼릭 링크 출력 경로 거부(다른 파일 덮어쓰기 방지)
    target = tmp_path / "target.txt"
    target.write_text("원본", encoding="utf8")
    link = tmp_path / "linkout"
    link.symlink_to(target)
    sym = subprocess.run([sys.executable, "-m", "debate.jarvis", "--replay-week", "--out", str(link)],
                         cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=240)
    assert sym.returncode != 0 and "심볼릭 링크" in (sym.stderr + sym.stdout)
    assert target.read_text(encoding="utf8") == "원본"


def test_usage_summary_rejects_empty_corrupt_and_invalid_rows(tmp_path):
    from debate import replay_week

    log = tmp_path / "logs"
    log.mkdir()
    good = {"at": "2026-12-28T01:00:00+00:00", "model": "gemini-free/x", "input": 10, "output": 5, "usd": "0"}
    lines = [
        json.dumps(good), "{not json", json.dumps({}), json.dumps(dict(good, usd="abc")),
        json.dumps(dict(good, input=-1)), json.dumps(dict(good, model="")), json.dumps(dict(good, at="언제")),
    ]
    (log / "token_usage.jsonl").write_text("\n".join(lines) + "\n", encoding="utf8")
    summary = replay_week._usage_summary(tmp_path)
    assert summary["rows"] == 1 and summary["corrupt_rows"] == 6 and summary["paid_rows"] == 0
    assert summary["usd"] == "0"
    (log / "token_usage.jsonl").write_text(json.dumps(dict(good, usd="0.25")) + "\n", encoding="utf8")
    paid = replay_week._usage_summary(tmp_path)
    assert paid["paid_rows"] == 1 and paid["usd"] == "0.25" and paid["corrupt_rows"] == 0


async def test_token_log_chunk_keys_differ_by_call_id_even_with_identical_text(tmp_path):
    from debate import replay_week
    from debate.jarvis import Daemon

    clock = replay_week.WeekClock(replay_week.WEEK_START)
    web = replay_week.WeekWeb(clock)
    env = {"EXECUTION_MODE": "local", "WATCH_SLACK": "0", "WATCH_CALENDAR": "0", "WATCH_GMAIL": "0",
           "DAILY_TOKENS": "100000", "DAILY_USD": "1", "OLDEST": "0"}
    app = Daemon(tmp_path, web, replay_week.LedgerSpy(), env, True, clock=clock)
    same_body = "[TOKEN-LOG]\ngemini-free/x 100+50 tokens USD 0"
    for tid, call_id in (("100.1", "call-a"), ("100.2", "call-b")):
        app.state["jobs"][tid] = {"log": same_body, "log_ids": [call_id], "body": f"완료 {tid}", "thread": None}
    await app.tick()
    ids = [((p.get("metadata") or {}).get("event_payload") or {}).get("id") for p in web.posts]
    assert len(ids) == 4 and len(set(ids)) == 4          # 같은 본문 2개 + 본문 2개 — 모두 다른 메시지 ID
    logs = [p for p in web.posts if "[TOKEN-LOG]" in p["text"]]
    assert len(logs) == 2 and len({p["client_msg_id"] for p in logs}) == 2
