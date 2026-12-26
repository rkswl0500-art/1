"""v16 — 7일(168시간) 3교대 카오스 & 풀스택 리플레이 검증.

실제 `Daemon.tick()` 경로로 672틱을 돌린 리포트를 검사한다(외부 요청 0 · 유료 0).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from debate import replay_week


def _run_cli(tmp_path: Path) -> tuple[subprocess.CompletedProcess, dict]:
    out = tmp_path / "week"
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--replay-week", "--out", str(out)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=240,
    )
    report = json.loads((out / "replay-week-report.json").read_text(encoding="utf8"))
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
    # md 리포트
    md = (tmp_path / "week" / "replay-week-report.md").read_text(encoding="utf8")
    assert "PASS" in md and "168시간" in md and "중복 게시 0" in md
    assert report["counts"]["storm_provider_calls"] == 2
    assert report["counts"]["posts"] == len(report["posts"])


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
