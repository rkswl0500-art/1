"""v8 — Slack 아카이브(대화록+JSON+매니페스트), 무결성 검증, 무료 플랜 전환 점검표."""

import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from debate import archive

KST = archive.KST
NOW = datetime(2026, 12, 26, 3, 30, tzinfo=KST)
TRANSITION = "2027-01-02"


def _ts(dt: datetime) -> str:
    return f"{dt.timestamp():.6f}"


async def test_transcript_markdown_is_readable_with_threads_and_files(tmp_path):
    manifest = await archive.export(archive.DemoWeb(), "CDEMO", out_root=tmp_path, team="TDEMO", now=NOW)
    folder = Path(manifest["dir"])
    text = (folder / "transcript.md").read_text(encoding="utf8")

    # 날짜 절 + 메시지 제목 + 인용 본문 + 스레드 답글 표시
    assert text.startswith("# Slack 대화록 — CDEMO (TDEMO)")
    assert "## 2024-12-09" in text                      # ts 1733700000 = 2024-12-09 KST
    assert "### 08:20:00 · U1 · ts 1733700000.000100" in text
    assert "> [안건] 회의록 자동화 방안" in text
    assert "#### ↳ 08:20:00 · U1 · ts 1733700000.000110, thread 1733700000.000100" in text
    assert "> [TOKEN-LOG]" in text
    # 최상위 메시지 4건 + 답글 3건 = 7개 블록
    assert text.count("\n### ") + text.count("### ") >= 4
    assert text.count("#### ↳ ") == 3
    assert manifest["files"]["transcript.md"]["sha256"] == archive.sha256_file(folder / "transcript.md")


def test_transcript_formats_attachments_and_empty_text():
    doc = {
        "team": "T", "channel": "C", "captured_at": NOW.isoformat(),
        "counts": {"messages": 1, "threads": 0, "replies": 0, "signals": 0},
        "messages": [{
            "ts": _ts(NOW), "user": "U1", "text": "",
            "files": [{"id": "F1", "name": "보고서.pdf", "size": 1234, "mimetype": "application/pdf"}],
        }],
        "threads": {},
    }
    text = archive.render_transcript(doc)
    assert "_(본문 없음)_" in text
    assert "- 첨부: `보고서.pdf` (1,234 bytes, application/pdf)" in text

    empty = dict(doc, messages=[], counts={"messages": 0, "threads": 0, "replies": 0, "signals": 0})
    assert "_메시지 없음_" in archive.render_transcript(empty)


async def test_verify_archive_roundtrip_and_tamper_cases(tmp_path):
    manifest = await archive.export(archive.DemoWeb(), "CDEMO", out_root=tmp_path, team="TDEMO", now=NOW)
    folder = Path(manifest["dir"])

    good = archive.verify_archive(folder)
    assert good["ok"] is True and good["archives"] == 1 and good["files_checked"] == 3
    assert good["problems"] == [] and good["warnings"] == []
    assert "통과" in archive.render_verify(good)

    # 1) 본문 한 글자 변조 → SHA-256 불일치
    copy = tmp_path / "tamper1"
    shutil.copytree(folder, copy)
    target = copy / "messages.json"
    target.write_text(target.read_text(encoding="utf8") + " ", encoding="utf8")
    bad = archive.verify_archive(copy)
    assert bad["ok"] is False
    assert any("SHA-256 불일치: messages.json" in p for p in bad["problems"])
    assert "실패" in archive.render_verify(bad)

    # 2) 파일 누락
    copy2 = tmp_path / "tamper2"
    shutil.copytree(folder, copy2)
    (copy2 / "transcript.md").unlink()
    bad2 = archive.verify_archive(copy2)
    assert bad2["ok"] is False and any("누락된 파일: transcript.md" in p for p in bad2["problems"])

    # 3) 매니페스트 건수를 손대면 messages.json 실제 건수와 어긋난다
    copy3 = tmp_path / "tamper3"
    shutil.copytree(folder, copy3)
    m = json.loads((copy3 / "manifest.json").read_text(encoding="utf8"))
    m["counts"]["messages"] = 99
    (copy3 / "manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf8")
    bad3 = archive.verify_archive(copy3)
    assert bad3["ok"] is False and any("건수 불일치" in p for p in bad3["problems"])

    # 4) 매니페스트에 없는 파일은 경고일 뿐 실패가 아니다
    copy4 = tmp_path / "extra"
    shutil.copytree(folder, copy4)
    (copy4 / "notes.txt").write_text("memo", encoding="utf8")
    extra = archive.verify_archive(copy4)
    assert extra["ok"] is True and any("notes.txt" in w for w in extra["warnings"])


async def test_verify_archive_root_index_relocation_and_index_hash(tmp_path):
    root1 = tmp_path / "root1"
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=root1, team="T", now=NOW)
    await archive.export(archive.DemoWeb(), "C2", out_root=root1, team="T", now=NOW + timedelta(minutes=1))

    at_root = archive.verify_archive(root1)
    assert at_root["ok"] is True and at_root["archives"] == 2 and at_root["files_checked"] == 6
    index = json.loads((root1 / "index.json").read_text(encoding="utf8"))
    assert [r["channel"] for r in index["runs"]] == ["CDEMO", "C2"]
    assert archive.channel_count_from_index(root1) == ["C2", "CDEMO"]

    # 다른 PC 로 복사(원래 절대경로 dir 는 지워짐) → index.json 이 있어도 archive_id 로 찾아 검증해야 한다
    moved = tmp_path / "moved"
    shutil.copytree(root1, moved)
    shutil.rmtree(root1)
    relocated = archive.verify_archive(moved)
    assert relocated["ok"] is True and relocated["archives"] == 2

    # index 의 manifest_sha256 과 manifest.json 이 달라지면 잡는다
    manifest_path = next(moved.rglob("manifest.json"))
    m = json.loads(manifest_path.read_text(encoding="utf8"))
    m["note"] = "tampered"
    manifest_path.write_text(json.dumps(m, ensure_ascii=False), encoding="utf8")
    bad = archive.verify_archive(moved)
    assert bad["ok"] is False
    assert any("manifest_sha256" in p for p in bad["problems"])


def test_verify_archive_missing_or_empty_path(tmp_path):
    missing = archive.verify_archive(tmp_path / "nope")
    assert missing["ok"] is False and "경로가 없습니다" in missing["problems"][0]
    empty = archive.verify_archive(tmp_path)
    assert empty["ok"] is False and any("manifest.json 또는 index.json" in p for p in empty["problems"])
    a_file = tmp_path / "file.txt"
    a_file.write_text("x", encoding="utf8")
    assert archive.verify_archive(a_file)["ok"] is False


def test_signal_tags_after_a_leading_mention_are_detected():
    # 실제 Slack 메시지는 `<@U…|이름> [DOPI-REQ] …` 처럼 멘션이 먼저 올 수 있다
    messages = [
        {"ts": "1.0", "text": "<@U0CNLULNU7R|rkswl0500-dot> [DOPI-REQ] 실행 검토\n• 업무 ID: DOPI-20261209-01"},
        {"ts": "2.0", "text": "<@U0CNLULNU7R|rkswl0500-dot> [상태]"},
    ]
    threads = {"1.0": [{"ts": "1.1", "thread_ts": "1.0",
                      "text": "<@U0CNLULNU7R|rkswl0500-dot> [DOPI-DONE] 완료\n• 업무 ID: DOPI-20261209-01"}]}
    signals = archive.extract_signals(messages, threads)
    assert len(signals["dopi_req"]) == 1 and signals["dopi_req"][0]["task_id"] == "DOPI-20261209-01"
    assert len(signals["dopi_done"]) == 1 and len(signals["status"]) == 1
    assert archive.pending_tasks(signals) == []
    # 멘션 없는 기존 형식도 그대로 잡는다
    plain = archive.extract_signals([{"ts": "3.0", "text": "  [안건] 회의"}], {})
    assert len(plain["agenda"]) == 1


def test_free_plan_report_boundary_days_and_warnings():
    manifest = {
        "channel": "C1", "complete": True, "missing_ranges": [],
        "counts": {"messages": 10},
        "collected_range": {
            "oldest_ts": _ts(datetime(2026, 9, 1, 12, 0, tzinfo=KST)),
            "newest_ts": _ts(datetime(2026, 12, 25, 12, 0, tzinfo=KST)),
        },
    }
    report = archive.free_plan_report(
        NOW, transition=TRANSITION, channel_count=2, archived_channels=["C1"], app_count=10, manifest=manifest,
    )
    assert report["days_left"] == 7
    assert report["transition"].startswith("2027-01-02")
    assert report["boundary"].startswith("2026-10-04T00:00:00")
    warnings = "\n".join(report["warnings"])
    assert "가장 오래된 메시지(2026-09-01)는 이미 90일 경계" in warnings
    assert "아카이브하지 않은 채널이 1개" in warnings
    assert "연동 앱이 10개로 무료 플랜 한도(10개)에 닿았습니다" in warnings
    # 최신 메시지가 하루 안이면 '다시 --archive' 경고는 없다
    assert "하루 넘게 지났습니다" not in warnings
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["90일 경계"]["ok"] is True
    assert checks["채널 수"]["ok"] is False and checks["연동 앱 수"]["ok"] is False

    # 최근 백업이 없으면 경고, 앱 9개는 '가깝습니다'
    stale_manifest = dict(manifest, collected_range={"oldest_ts": _ts(datetime(2026, 12, 1, tzinfo=KST)),
                                                     "newest_ts": _ts(datetime(2026, 12, 20, tzinfo=KST))})
    stale = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"],
                                     app_count=9, manifest=stale_manifest)
    text = "\n".join(stale["warnings"])
    assert "하루 넘게 지났습니다" in text and "한도(10개)에 가깝습니다" in text
    assert "가장 최근 메시지(2026-12-20)도 90일 경계 이전" not in text

    # 전환일 미지정 / 이미 지난 전환일
    unknown = archive.free_plan_report(NOW, channel_count=0, app_count=1)
    assert unknown["days_left"] is None and "전환일이 지정되지 않았습니다" in "\n".join(unknown["warnings"])
    assert {c["name"]: c["ok"] for c in unknown["checks"]}["90일 경계"] is None
    past = archive.free_plan_report(datetime(2027, 1, 5, tzinfo=KST), transition=TRANSITION,
                                    channel_count=1, archived_channels=["C1"], app_count=1)
    assert past["days_left"] < 0 and "이미 무료 플랜으로 전환된 날" in "\n".join(past["warnings"])
    soon = archive.free_plan_report(datetime(2026, 12, 31, tzinfo=KST), transition=TRANSITION,
                                    channel_count=1, archived_channels=["C1"], app_count=1)
    assert "전환까지 2일 남았습니다" in "\n".join(soon["warnings"])

    with pytest.raises(ValueError, match="SLACK_FREE_PLAN_DATE"):
        archive.free_plan_report(NOW, transition="2027/01/02")


async def test_checklist_markdown_and_write_permissions(tmp_path):
    manifest = await archive.export(archive.DemoWeb(), "CDEMO", out_root=tmp_path, team="T", now=NOW)
    report = archive.free_plan_report(
        NOW, transition=TRANSITION, channel_count=1, app_count=3, manifest=manifest,
    )
    text = archive.render_free_plan_checklist(report)
    assert "# Slack 무료 플랜 전환 점검표" in text
    assert "무료 플랜 전환일: 2027-01-02 (D-7)" in text
    assert "90일 열람 경계: 2026-10-04" in text
    assert "## 체크리스트 (전환 전에 직접 확인)" in text
    assert "- [ ] `jarvis-daemon --verify-archive" in text
    assert "연동 앱 10개" in text
    assert "[✓] 연동 앱 수 — 연동 앱 3 / 10" in text

    path = archive.write_checklist(tmp_path, report)
    assert path == tmp_path / archive.CHECKLIST_NAME and path.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_cli_verify_archive_and_free_plan_checklist(tmp_path):
    manifest = await archive.export(archive.DemoWeb(), "CDEMO", out_root=tmp_path / "arc", team="T", now=NOW)
    folder = Path(manifest["dir"])
    ok = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--verify-archive", str(folder)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "결과: 통과" in ok.stdout and "파일 3개" in ok.stdout

    (folder / "summary.md").write_text("변조", encoding="utf8")
    bad = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--verify-archive", str(folder)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert bad.returncode == 2 and "SHA-256 불일치: summary.md" in bad.stdout

    (tmp_path / "arc").mkdir(exist_ok=True)
    (tmp_path / ".env").write_text(
        "SLACK_FREE_PLAN_DATE=2027-01-02\nSLACK_CHANNEL_COUNT=1\nSLACK_APP_COUNT=2\nARCHIVE_DIR=arc\n",
        encoding="utf8",
    )
    checklist = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--free-plan-checklist"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
        env=dict(os.environ, SLACK_FREE_PLAN_DATE="2027-01-02"),
    )
    assert checklist.returncode == 0, checklist.stdout + checklist.stderr
    assert "무료 플랜 전환 점검표" in checklist.stdout and "연동 앱 2 / 10" in checklist.stdout
    assert "D-" in checklist.stdout
