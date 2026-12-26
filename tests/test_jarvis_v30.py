"""v30 — 24시간 자비스 생애주기 리플레이 & 자정 데모 테스트."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from debate import replay_v30

REPO = Path(__file__).resolve().parents[1]


def test_replay_v30_passes_offline_with_zero_external_and_paid_calls(tmp_path):
    report = replay_v30.run_replay_v30(tmp_path / "r30")
    res = report["result"]
    assert res["ok"] is True and res["total"] >= 35
    assert res["passed"] + res["skipped"] == res["total"] and res["failed"] == 0
    assert res["skipped"] == (3 if os.name == "nt" else 0)      # 0600 실측 3건 — Windows 는 skipped
    names = "\n".join(a["name"] for a in report["assertions"])
    if os.name != "nt":
        assert res["passed"] == res["total"] and "POSIX 0600 실측" in names
        assert report["permissions"]["posix_0600_checked"] is True
    for needle in ("on_shift — 월 21:00", "on_shift P0 우회", "night_quiet — 화 03:00", "post_shift — 화 09:30",
                   "pre_night — 화 18:30", "pre_night 일시중지", "시간선", "멀티턴", "--remember", "--recall", "--forget", "PII 거부",
                   "확인 게이트", "카드 갱신 제안은 확인용", "실행 0: 제안 저장소·잠금 외 모든 상태 파일",
                   "실제 외부 HTTP·DNS 호출 0회", "제공자(유료) 호출 시도 0회", "유료 사용 흔적 0건", "ALLOW_PAID_API=0"):
        assert needle in names, needle
    assert report["result"]["missing_required"] == []
    assert report["result"]["total"] >= report["result"]["min_assertions"]
    assert report["timeline"]["monotonic"] is True and report["timeline"]["span_hours"] <= 24.0
    assert report["timeline"]["start"] < report["timeline"]["end"]
    steps = report["timeline"]["steps"]
    assert len(steps) == 7 and steps == sorted(steps) and len(set(steps)) == 7
    assert report["network"]["real_external_calls_blocked"] == 0
    assert report["network"]["httpx_calls_blocked"] == 0
    ext = report["external"]
    assert ext["paid_api_calls"] == 0 and ext["paid_usage_files"] == 0
    assert report["network"]["provider_attempts_blocked"] == 0
    assert ext["slack_posts"] == 0 and ext["sheet_writes"] == 0 and ext["cloud_deploys"] == 0
    assert set(ext["not_exercised"]) == {"paid_provider_calls", "slack_posts", "slack_read_calls",
                                         "sheet_writes", "cloud_deploys"}
    md = Path(report["files"]["markdown"]).read_text(encoding="utf8")
    js = json.loads(Path(report["files"]["json"]).read_text(encoding="utf8"))
    assert "v30 리플레이 보고서" in md and "✓ 통과" in md and js["version"] == "30"
    if os.name != "nt":
        import stat
        assert stat.S_IMODE(Path(report["files"]["markdown"]).stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(report["files"]["json"]).stat().st_mode) == 0o600


def test_replay_v30_windows_branch_never_false_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(replay_v30, "_is_windows", lambda: True)
    report = replay_v30.run_replay_v30(tmp_path / "r30-win")
    res = report["result"]
    assert res["ok"] is True and res["failed"] == 0 and res["skipped"] == 3
    assert res["passed"] == res["total"] - 3
    skipped = [a for a in report["assertions"] if a.get("skipped")]
    assert len(skipped) == 3 and all("ACL 별도 확인 필요" in a["name"] and a["ok"] is False for a in skipped)
    assert report["permissions"]["posix_0600_checked"] is False
    md = Path(report["files"]["markdown"]).read_text(encoding="utf8")
    assert "✓ 통과(확인 필요 3건)" in md and "[⚠ 확인 필요]" in md


def test_replay_v30_cli_exit_zero_and_report_saved(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("SLACK_BOT_TOKEN", "DIGEST_SNAPSHOT_DIR")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--replay-v30", "--out", str(tmp_path / "cli")],
                          cwd=tmp_path, capture_output=True, text=True, timeout=180, env=env)
    assert proc.returncode == 0, proc.stderr[-500:] + proc.stdout[-500:]
    assert "✓ 통과" in proc.stdout and "24시간 자비스 생애주기" in proc.stdout
    assert list((tmp_path / "cli").rglob("replay-v30-report.json"))


def test_midnight_demo_is_one_page_with_exact_commands():
    text = (REPO / "MIDNIGHT-DEMO.md").read_text(encoding="utf8")
    assert len(text) <= 4000
    for needle in (
        "--replay-v30", "--situational-brief", "--chat", "--chat-session", "--remember", "--recall",
        "--context-summary", "--render-status", "ALLOW_PAID_API=0", "외부 호출 0", "운영자 승인",
        "실행하지 않", "제안",
    ):
        assert needle in text, needle
    # 정확히 5개의 번호 명령 묶음
    assert text.count("## ①") == 1 and text.count("## ⑤") == 1


def test_replay_v30_fails_when_a_network_attempt_happens(tmp_path, monkeypatch):
    """회귀 테스트 — 리플레이 중 외부 호출 시도가 있으면 결과는 반드시 FAIL 이어야 한다(차단 계수>0)."""
    from debate import signals as signals_mod

    original = replay_v30._replay_on_shift

    def probing(rp, root):
        res = original(rp, root)
        try:
            signals_mod._default_http_get("https://example.com/x", 1, 100, {})
        except Exception:  # noqa: BLE001 - 차단된 호출이 이 테스트의 목적
            pass
        return res

    monkeypatch.setattr(replay_v30, "_replay_on_shift", probing)
    report = replay_v30.run_replay_v30(tmp_path / "r30-net")
    assert report["network"]["real_external_calls_blocked"] == 1
    assert report["result"]["ok"] is False                     # 차단 호출이 있으면 성공으로 보지 않는다
    assert "실제 외부 HTTP·DNS 호출 0회" in "\n".join(
        a["name"] for a in report["assertions"] if not a["ok"])


def test_replay_v30_fails_when_required_assertions_are_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(replay_v30, "REQUIRED_ASSERTIONS",
                        replay_v30.REQUIRED_ASSERTIONS + ("존재하지 않는 필수 단언",))
    report = replay_v30.run_replay_v30(tmp_path / "r30-req")
    assert report["result"]["ok"] is False
    assert "존재하지 않는 필수 단언" in report["result"]["missing_required"]


def test_tree_digest_keys_are_posix_style_on_every_os(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "b.json").write_text("{}", encoding="utf8")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "proposals.jsonl").write_text("[]", encoding="utf8")
    dig = replay_v30._tree_digest(tmp_path, exclude={"state/proposals.jsonl", "state/proposals.jsonl.lock"})
    assert set(dig) == {"a/b.json"}                      # Windows 에서도 / 구분자로 제외 목록과 일치
    assert all("\\" not in key for key in dig)


def test_replay_doc_assertion_count_matches_source():
    """문서에 적은 단언 수와 실제 단언 수가 같아야 한다(35개)."""
    report = replay_v30.run_replay_v30.__globals__["REQUIRED_ASSERTIONS"]
    assert len(report) >= 18 and replay_v30.MIN_ASSERTIONS == 35
    md = (REPO / "MIDNIGHT-DEMO.md").read_text(encoding="utf8")
    assert "35개 단언" in md
