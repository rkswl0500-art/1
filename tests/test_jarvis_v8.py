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

    # 5) messages.json 을 [] 로 바꾸고 해시·크기를 다시 맞춰도 구조 검증에 걸려야 한다
    copy5 = tmp_path / "tamper5"
    shutil.copytree(folder, copy5)
    forged = copy5 / "messages.json"
    forged.write_text("[]", encoding="utf8")
    m5 = json.loads((copy5 / "manifest.json").read_text(encoding="utf8"))
    m5["files"]["messages.json"] = {"sha256": archive.sha256_file(forged), "bytes": forged.stat().st_size}
    (copy5 / "manifest.json").write_text(json.dumps(m5, ensure_ascii=False), encoding="utf8")
    bad5 = archive.verify_archive(copy5)
    assert bad5["ok"] is False and any("구조 오류" in p for p in bad5["problems"])
    # 스키마 버전을 지우거나 다른 값으로 바꿔도 걸린다
    copy6 = tmp_path / "tamper6"
    shutil.copytree(folder, copy6)
    doc6 = json.loads((copy6 / "messages.json").read_text(encoding="utf8"))
    doc6["schema_version"] = 99
    (copy6 / "messages.json").write_text(json.dumps(doc6, ensure_ascii=False), encoding="utf8")
    bad6 = archive.verify_archive(copy6)
    assert bad6["ok"] is False and any("schema_version 불일치" in p for p in bad6["problems"])
    # complete=false 는 무결성(ok)과 별개로 표시된다
    copy7 = tmp_path / "incomplete"
    shutil.copytree(folder, copy7)
    m7 = json.loads((copy7 / "manifest.json").read_text(encoding="utf8"))
    m7["complete"] = False
    (copy7 / "manifest.json").write_text(json.dumps(m7, ensure_ascii=False), encoding="utf8")
    inc = archive.verify_archive(copy7)
    assert inc["ok"] is True and inc["complete"] is False and inc["results"][0]["complete"] is False


async def test_verify_archive_root_index_relocation_and_index_hash(tmp_path):
    root1 = tmp_path / "root1"
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=root1, team="T", now=NOW)
    await archive.export(archive.DemoWeb(), "C2", out_root=root1, team="T", now=NOW + timedelta(minutes=1))

    at_root = archive.verify_archive(root1)
    assert at_root["ok"] is True and at_root["archives"] == 2 and at_root["files_checked"] == 6
    index = json.loads((root1 / "index.json").read_text(encoding="utf8"))
    assert [r["channel"] for r in index["runs"]] == ["CDEMO", "C2"]
    assert archive.verified_channels(root1) == ["C2", "CDEMO"]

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


async def test_verify_root_rejects_null_index_outside_paths_and_missing_hash(tmp_path):
    root = tmp_path / "root"
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=root, team="T", now=NOW)
    index_path = root / "index.json"
    good_index = index_path.read_text(encoding="utf8")

    # 1) index.json 이 null 이면 "폴더들만 검사해서 통과" 하지 않고 실패해야 한다
    index_path.write_text("null", encoding="utf8")
    null_index = archive.verify_archive(root)
    assert null_index["ok"] is False and any("JSON 객체가 아닙니다" in p for p in null_index["problems"])
    index_path.write_text("[]", encoding="utf8")
    assert archive.verify_archive(root)["ok"] is False

    # 2) 루트 밖의 아카이브를 참조하고 archive_id·해시가 없는 run 은 실패
    outside = tmp_path / "outside"
    out_manifest = await archive.export(archive.DemoWeb(), "COUT", out_root=outside, team="T", now=NOW)
    index = json.loads(good_index)
    index["runs"].append({"archive_id": "OUTSIDE-id", "dir": out_manifest["dir"], "channel": "COUT"})
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf8")
    bad = archive.verify_archive(root)
    assert bad["ok"] is False
    assert any("루트 안에서 찾지 못했습니다" in p for p in bad["problems"])

    # 3) index run 에 manifest_sha256 이 없으면 실패
    index = json.loads(good_index)
    del index["runs"][0]["manifest_sha256"]
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf8")
    no_hash = archive.verify_archive(root)
    assert no_hash["ok"] is False and any("manifest_sha256 이 없습니다" in p for p in no_hash["problems"])

    # 4) 중복 archive_id 는 실패
    index = json.loads(good_index)
    index["runs"].append(dict(index["runs"][0]))
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf8")
    dup = archive.verify_archive(root)
    assert dup["ok"] is False and any("중복 archive_id" in p for p in dup["problems"])

    index_path.write_text(good_index, encoding="utf8")
    assert archive.verify_archive(root)["ok"] is True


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


def test_transcript_survives_bad_ts_and_neutralizes_html_images():
    doc = {
        "team": "T", "channel": "C", "captured_at": NOW.isoformat(),
        "counts": {"messages": 3, "threads": 1, "replies": 1, "signals": 0},
        "messages": [
            {"ts": "not-a-number", "user": "U1", "text": "<script>alert(1)</script>"},
            {"ts": "1733700000.000100", "user": "U2", "text": "look ![x](http://evil.example/a.png) and <img src=http://evil.example/b>"},
            {"user": "U3", "text": "no ts at all"},
        ],
        "threads": {"1733700000.000100": [{"ts": "???", "thread_ts": "1733700000.000100", "text": "reply with bad ts"}]},
    }
    text = archive.render_transcript(doc)
    assert "<script>" not in text and "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "<img" not in text and "&lt;img src=http://evil.example/b&gt;" in text
    assert "![x](http" not in text and "\\![\u200b" in text
    assert "no ts at all" in text and "reply with bad ts" in text
    # 원문은 바뀌지 않는다 (대화록만 안전 처리)
    assert doc["messages"][0]["text"] == "<script>alert(1)</script>"


class _BadTsWeb:
    """숫자가 아닌 ts 가 섞인 응답 — 수집·정렬이 멈추지 않아야 한다."""

    async def _call(self, method, params):
        if method == "conversations.history":
            return {"ok": True, "has_more": False, "response_metadata": {"next_cursor": ""},
                    "messages": [{"ts": "oops", "user": "U1", "text": "bad ts"},
                                 {"ts": "1733700000.000100", "user": "U1", "text": "good"}]}
        return {"ok": True, "messages": []}


async def test_export_with_non_numeric_ts_does_not_crash(tmp_path):
    manifest = await archive.export(_BadTsWeb(), "CBAD", out_root=tmp_path, team="T", now=NOW)
    assert manifest["counts"]["messages"] == 2
    assert manifest["collected_range"]["oldest_ts"] == manifest["collected_range"]["newest_ts"] == "1733700000.000100"
    assert archive.verify_archive(Path(manifest["dir"]))["ok"] is True
    assert "bad ts" in (Path(manifest["dir"]) / "transcript.md").read_text(encoding="utf8")


def test_signals_ignore_code_blocks_quotes_and_allow_multiple_mentions():
    text = (
        "공유합니다\n"
        "```\n<@U1> [DOPI-DONE] 이건 예시 문장입니다\n예시 [DOPI-REQ]\n```\n"
        "> <@U1> [DOPI-REQ] 인용된 예시\n"
        "<@U1> <@U2> [DOPI-REQ] 실행 검토\n• 업무 ID: T-1\n"
    )
    signals = archive.extract_signals([{"ts": "10.0", "text": text}], {})
    assert [s["task_id"] for s in signals["dopi_req"]] == ["T-1"]
    assert signals["dopi_done"] == []
    # 실제 완료 답글은 잡는다
    done = archive.extract_signals([], {"10.0": [{"ts": "11.0", "thread_ts": "10.0",
                                                "text": "<@U1> <@U2> [DOPI-DONE] 종료\n• 업무 ID: T-1"}]})
    assert [s["task_id"] for s in done["dopi_done"]] == ["T-1"]


def test_pending_tasks_require_a_done_after_the_request():
    req = {"ts": "20.0", "thread_ts": None, "user": "U1", "task_id": "T-2", "text": "[DOPI-REQ] x"}
    earlier_done = {"ts": "10.0", "thread_ts": None, "user": "U1", "task_id": "T-2", "text": "[DOPI-DONE] y"}
    later_done = {"ts": "30.0", "thread_ts": None, "user": "U1", "task_id": "T-2", "text": "[DOPI-DONE] y"}
    empty = {k: [] for k in archive.SIGNAL_PATTERNS}
    # 요청보다 먼저 온 완료는 이번 요청을 끝낸 것이 아니다 → 미완료
    pending = archive.pending_tasks(dict(empty, dopi_req=[req], dopi_done=[earlier_done]))
    assert [t["task_id"] for t in pending] == ["T-2"]
    assert archive.pending_tasks(dict(empty, dopi_req=[req], dopi_done=[earlier_done, later_done])) == []
    # 시각을 비교할 수 없으면 완료로 단정하지 않는다
    bad_done = dict(later_done, ts="???")
    assert [t["task_id"] for t in archive.pending_tasks(dict(empty, dopi_req=[req], dopi_done=[bad_done]))] == ["T-2"]


class _PartialWeb(archive.DemoWeb):
    """스레드 답글 조회가 실패해 누락 구간·complete=false 가 남는 아카이브용."""

    async def _call(self, method, payload):
        if method == "conversations.replies":
            raise RuntimeError("boom")
        return await super()._call(method, payload)


async def test_corrupt_index_is_preserved_and_recovered(tmp_path):
    root = tmp_path / "root"
    await archive.export(archive.DemoWeb(), "C1", out_root=root, team="T", now=NOW)
    (root / "index.json").write_text("{broken", encoding="utf8")
    await archive.export(archive.DemoWeb(), "C2", out_root=root, team="T", now=NOW + timedelta(minutes=1))
    corrupt = list(root.glob("index.json.corrupt-*"))
    assert len(corrupt) == 1 and corrupt[0].read_text(encoding="utf8") == "{broken"
    index = json.loads((root / "index.json").read_text(encoding="utf8"))
    assert sorted(r["channel"] for r in index["runs"]) == ["C1", "C2"]
    verified = archive.verify_archive(root)
    assert verified["ok"] is True and verified["archives"] == 2


async def test_verify_root_fails_on_unlisted_folder_and_index_channel_tamper(tmp_path):
    root = tmp_path / "root"
    await archive.export(archive.DemoWeb(), "C1", out_root=root, team="T", now=NOW)
    await archive.export(archive.DemoWeb(), "C2", out_root=root, team="T", now=NOW + timedelta(minutes=1))
    good_index = json.loads((root / "index.json").read_text(encoding="utf8"))

    # index 에 없는 아카이브 폴더가 있으면 실패
    unlisted = {"schema_version": 2, "runs": [r for r in good_index["runs"] if r["channel"] == "C1"]}
    (root / "index.json").write_text(json.dumps(unlisted, ensure_ascii=False), encoding="utf8")
    miss = archive.verify_archive(root)
    assert miss["ok"] is False and any("index 에 없는 아카이브 폴더" in p for p in miss["problems"])

    # index 의 channel 만 바꿔치면 실패하고, 채널 집계에도 들어가지 않는다
    tampered = json.loads(json.dumps(good_index))
    for run in tampered["runs"]:
        if run["channel"] == "C1":
            run["channel"] = "CEVIL"
    (root / "index.json").write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf8")
    bad = archive.verify_archive(root)
    assert bad["ok"] is False and any("index channel(CEVIL)" in p for p in bad["problems"])
    assert archive.verified_channels(root) == ["C2"]


async def test_verified_channels_counts_only_complete_verified_archives(tmp_path):
    root = tmp_path / "root"
    await archive.export(archive.DemoWeb(), "CGOOD", out_root=root, team="T", now=NOW)
    bad = await archive.export(_PartialWeb(), "CPARTIAL", out_root=root, team="T", now=NOW + timedelta(minutes=1))
    assert bad["complete"] is False
    assert archive.verified_channels(root) == ["CGOOD"]
    report = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=2,
                                      archived_channels=archive.verified_channels(root), app_count=1)
    assert "검증되고 complete=true 인 아카이브가 덮은 채널이 1개뿐" in "\n".join(report["warnings"])


def test_free_plan_report_does_not_count_incomplete_manifest_channel():
    manifest = {"channel": "C9", "complete": False, "missing_ranges": [{"kind": "history", "reason": "x"}],
                "created_at": NOW.isoformat(), "counts": {"messages": 1},
                "collected_range": {"oldest_ts": None, "newest_ts": None}}
    report = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=2,
                                      archived_channels=["C1"], app_count=1, manifest=manifest)
    # complete=false 인 manifest 의 채널(C9)은 채널 수에 더해지지 않는다
    assert "검증되고 complete=true 인 아카이브가 덮은 채널이 1개뿐" in "\n".join(report["warnings"])
    assert {c["name"]: c for c in report["checks"]}["아카이브 수집"]["ok"] is False


def test_free_plan_report_boundary_days_and_warnings():
    manifest = {
        "channel": "C1", "complete": True, "missing_ranges": [],
        "created_at": NOW.isoformat(),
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
    assert "아카이브하지 않은 채널이" in warnings or "검증되고 complete=true 인 아카이브가 덮은 채널이 1개뿐" in warnings
    assert "연동 앱이 한도(10개)에 닿았습니다" in warnings
    # 최신 메시지가 하루 안이면 '다시 --archive' 경고는 없다
    assert "하루 넘게 지났습니다" not in warnings
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["90일 경계"]["ok"] is True
    assert checks["채널 수"]["ok"] is False
    # 앱 10개는 한도 '준수'(추가 설치는 불가)로 구분한다
    assert checks["연동 앱 수"]["ok"] is True and "한도 내, 새 앱은 추가 설치 불가" in checks["연동 앱 수"]["detail"]

    # 백업 최신성은 메시지 시각이 아니라 created_at 으로 판단한다
    stale_manifest = dict(manifest, created_at=(NOW - timedelta(days=2)).isoformat(),
                          collected_range={"oldest_ts": _ts(datetime(2026, 12, 1, tzinfo=KST)),
                                           "newest_ts": _ts(datetime(2026, 12, 25, 12, tzinfo=KST))})
    stale = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"],
                                     app_count=9, manifest=stale_manifest)
    text = "\n".join(stale["warnings"])
    assert "마지막 백업이 하루 넘게 지났습니다" in text and "한도(10개)에 가깝습니다" in text
    assert "가장 최근 메시지(2026-12-20)도 90일 경계 이전" not in text
    fresh = dict(manifest, created_at=NOW.isoformat())
    assert "하루 넘게 지났습니다" not in "\n".join(archive.free_plan_report(
        NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"], app_count=1, manifest=fresh)["warnings"])
    # 앱 한도 초과는 실패, 8개 이상은 주의
    over = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"],
                                    app_count=11, manifest=fresh)
    assert {c["name"]: c for c in over["checks"]}["연동 앱 수"]["ok"] is False
    assert "한도(10개)를 넘었습니다" in "\n".join(over["warnings"])

    # 전환일 00:00 부터는 이미 전환된 것으로 안내한다 (같은 날 자정 전에는 D-1)
    before = archive.free_plan_report(datetime(2027, 1, 1, 23, 59, tzinfo=KST), transition=TRANSITION,
                                      channel_count=1, archived_channels=["C1"], app_count=1)
    assert before["transitioned"] is False and before["days_left"] == 1
    assert "전환까지 1일 남았습니다" in "\n".join(before["warnings"])
    at = archive.free_plan_report(datetime(2027, 1, 2, 0, 0, tzinfo=KST), transition=TRANSITION,
                                  channel_count=1, archived_channels=["C1"], app_count=1)
    assert at["transitioned"] is True
    assert {c["name"]: c for c in at["checks"]}["90일 경계"]["ok"] is False
    assert "이미 무료 플랜으로 전환된 시점입니다" in "\n".join(at["warnings"])

    # 전환일 미지정 / 이미 지난 전환일
    unknown = archive.free_plan_report(NOW, channel_count=0, app_count=1)
    assert unknown["days_left"] is None and "전환일이 지정되지 않았습니다" in "\n".join(unknown["warnings"])
    assert {c["name"]: c["ok"] for c in unknown["checks"]}["90일 경계"] is None
    past = archive.free_plan_report(datetime(2027, 1, 5, tzinfo=KST), transition=TRANSITION,
                                    channel_count=1, archived_channels=["C1"], app_count=1)
    assert past["days_left"] < 0 and "이미 무료 플랜으로 전환된 시점" in "\n".join(past["warnings"])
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
