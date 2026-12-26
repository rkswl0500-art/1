"""v26 — 귀가 즉시 퀵스타트(TONIGHT-START.md) & 통합 스트레스 리플레이(--replay-v26) 테스트."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from debate import replay_v26

REPO = Path(__file__).resolve().parents[1]


def test_replay_v26_passes_offline_with_zero_external_and_paid_calls(tmp_path):
    report = replay_v26.run_replay_v26(tmp_path / "r26")
    res = report["result"]
    assert res["ok"] is True
    assert res["total"] >= 30
    assert res["passed"] + res["skipped"] == res["total"] and res["failed"] == 0
    # POSIX 는 0600 실측 3건 포함 전부 통과, Windows 는 그 3건을 skipped 로 (거짓 PASS 없음)
    assert res["skipped"] == (3 if os.name == "nt" else 0)
    names = "\n".join(a["name"] for a in report["assertions"])
    if os.name != "nt":
        assert res["passed"] == res["total"] and "POSIX 0600 실측" in names
        assert report["permissions"]["posix_0600_checked"] is True
    assert report["network"]["real_external_calls_blocked"] == 0
    assert report["network"]["httpx_calls_blocked"] == 0
    ext = report["external"]
    assert ext["paid_api_calls"] == 0 and ext["paid_usage_files"] == 0          # 실측: 사용 로그 0
    assert ext["slack_posts"] == 0 and ext["slack_read_calls"] > 0               # 실측: 읽기만, 게시 0
    assert ext["not_exercised"] == ["sheet_writes", "cloud_deploys"]             # 경로 미실행을 0 으로 지어내지 않음
    for needle in ("다중 출처 환율", "타임아웃", "429", "회로 열림", "archive-all", "resume", "무료 플랜 게이트",
                   "update-card", "환경 점검", "--write-env-template", "기본 OFF"):
        assert needle in names, needle
    md = Path(report["files"]["markdown"]).read_text(encoding="utf8")
    js = json.loads(Path(report["files"]["json"]).read_text(encoding="utf8"))
    assert "v26 리플레이 보고서" in md and "✓ 통과" in md and js["version"] == "26"


def test_replay_v26_windows_branch_marks_acl_manual_check_and_never_false_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(replay_v26, "_is_windows", lambda: True)
    report = replay_v26.run_replay_v26(tmp_path / "r26-win")
    res = report["result"]
    assert res["ok"] is True and res["failed"] == 0 and res["skipped"] == 3
    assert res["passed"] == res["total"] - 3
    skipped = [a for a in report["assertions"] if a.get("skipped")]
    assert len(skipped) == 3 and all("ACL 별도 확인 필요" in a["name"] for a in skipped)
    assert all(a["ok"] is False for a in skipped)                              # 확인 필요는 PASS 로 세지 않는다
    assert not any("POSIX 0600 실측" in a["name"] for a in report["assertions"])
    assert report["permissions"]["posix_0600_checked"] is False
    md = Path(report["files"]["markdown"]).read_text(encoding="utf8")
    assert "✓ 통과(확인 필요 3건)" in md and "[⚠ 확인 필요]" in md and "ACL 별도 확인 필요" in md
    assert f"{res['total']}/{res['total']} 단언" not in md


def test_replay_v26_cli_exit_zero_and_report_saved(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("SLACK_BOT_TOKEN", "DIGEST_SNAPSHOT_DIR")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--replay-v26", "--out", str(tmp_path / "cli")],
                          cwd=tmp_path, capture_output=True, text=True, timeout=120, env=env)
    assert proc.returncode == 0, proc.stderr[-500:] + proc.stdout[-500:]
    assert "✓ 통과" in proc.stdout and "외부 호출: 실제 HTTP·DNS 0회" in proc.stdout
    assert list((tmp_path / "cli").rglob("replay-v26-report.json"))


def test_tonight_start_checklist_is_one_page_and_covers_all_steps():
    text = (REPO / "TONIGHT-START.md").read_text(encoding="utf8")
    assert len(text) <= 4500                                      # 1페이지 분량
    for needle in (
        "git pull origin claude/ai-debate-room-architecture-749t6v",  # ① 3명령
        "pip install -e", "--init-env-check", "first-run.ps1", "--replay-v26",
        "SLACK_BOT_TOKEN", "SLACK_CHANNEL", "SHEET_ID", "GEMINI_API_KEY", "SLACK_TARGET_CHANNELS",
        "SLACK_FREE_PLAN_DATE", "SLACK_APP_COUNT", "SLACK_TEAM_ID", "SLACK_CHANNEL_COUNT", "JARVIS_ROLE",
        "--rollback-switches", "운영자 승인",
        "ALLOW_PAID_API=0", "DAILY_TOKENS", "DAILY_USD",
        '--update-card --card-alias "신한 B.Big" --spent 247990 --target 270000',   # ③ 카드 10초
        "--update-budget", "--validate-snapshots", "--archive-all", "ARCHIVE_ALL_ENABLED=1",
        "DIGEST_BRIEFING=1", "WATCH_CALENDAR=1", "--digest --dry-run",             # ⑤ 1단계 켜기
        "Stop-ScheduledTask", "Start-ScheduledTask", "Unregister-ScheduledTask",   # ⑥ v19 롤백 절차
        "오프라인", "유료 호출 0",
    ):
        assert needle in text, needle
    # 비밀값·실제 토큰·전화번호 같은 예시는 넣지 않는다 / 문자 치환 롤백 금지
    assert "xoxb-" in text and "xoxb-A" not in text
    assert "010-" not in text
    assert "Get-Content" not in text and "Set-Content" not in text
    # v26 리뷰 2: DIGEST_BRIEFING=0 이어도 데몬의 기존 게시·원장 동기화가 일어난다는 점을 분명히 적는다
    assert "DIGEST_BRIEFING=0` 이어도" in text and "원장(시트) 동기화" in text
    assert "DIGEST_BRIEFING=1` 만이" not in text


def test_jarvis_doc_v26_section_matches_tonight_start_facts():
    doc = (REPO / "JARVIS.md").read_text(encoding="utf8")
    section = doc.split("## v26 —", 1)[1].split("### v26 리뷰", 1)[0]        # 본문 설명(리뷰 이력·수정 전 인용 제외)
    assert ".env` 8개 키" not in section                         # 수정 전 설명이 남지 않았는지
    assert "모든 단계가 오프라인" not in section
    assert "실제 게시는 ⑤ 뿐" not in section
    assert "10개 키" in section and "DIGEST_BRIEFING=0" in section
    assert "38단언" in section and "Windows" in section and "skipped" in section


def test_first_run_ps1_points_to_replay_v26_and_keeps_encoding():
    raw = (REPO / "deploy" / "first-run.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
    text = raw.decode("utf-8-sig")
    assert "--replay-v26" in text and "TONIGHT-START.md" in text
    assert "--write-env-template" in text and "--init-env-check" in text


def test_v26_switches_remain_default_off_in_template_and_env_example():
    from debate import onboarding

    template = onboarding.env_template_text()
    for key in ("AUTO_REFRESH_SIGNALS=0", "ARCHIVE_ALL_ENABLED=0", "SIGNALS_ENABLED=0", "BOT_COMMANDS_ENABLED=0",
                "DIGEST_BRIEFING=0", "PROACTIVE=0", "WEEKLY_BRIEF=0", "ALLOW_PAID_API=0"):
        assert key in template, key
    env_example = (REPO / ".env.example").read_text(encoding="utf8")
    for key in ("AUTO_REFRESH_SIGNALS=0", "ARCHIVE_ALL_ENABLED=0", "SIGNALS_ENABLED=0", "BOT_COMMANDS_ENABLED=0"):
        assert key in env_example, key
