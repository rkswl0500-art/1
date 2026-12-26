"""v27 — Personal Memory & Context Core 테스트 (로컬 · 외부 호출 0)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from debate import memory_store

REPO = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 26, 22, 30, tzinfo=KST)


def test_remember_recall_dedupe_summary_forget_ttl(tmp_path):
    store = memory_store.MemoryStore(tmp_path, {})
    a = store.remember("일요일 저녁에는 장을 미리 본다", "pref", now=NOW)
    assert a["ok"] and a["deduped"] is False and a["record"]["id"].startswith("mem-")
    assert a["record"]["source"] == "cli" and a["record"]["created_at"].startswith("2026-12-26T22:30")
    # 중복 — 공백 정규화 + 대소문자 무시로 합쳐진다
    dup = store.remember("  일요일   저녁에는 장을 미리 본다 ", "pref", now=NOW + timedelta(minutes=1))
    assert dup["ok"] and dup["deduped"] is True and dup["record"]["id"] == a["record"]["id"]
    assert dup["record"]["count"] == 2
    assert store.remember("나이트는 실제 20시 출근", "shift", now=NOW)["ok"]
    assert store.remember("연금은 노년까지 묶지 않는다", "decision", now=NOW)["ok"]
    # TTL 임시 기억
    temp = store.remember("알림 일시중지 60분", "shift", now=NOW, ttl_hours=1)
    assert temp["ok"] and temp["record"]["expires_at"].startswith("2026-12-26T23:30")
    expired = store.remember("잠깐 메모", "fact", now=NOW - timedelta(hours=5), ttl_hours=1)
    assert expired["ok"]
    hits = store.recall("장을 미리", now=NOW)
    assert hits and hits[0]["id"] == a["record"]["id"]
    assert len(store.recall("", now=NOW)) == 4                       # 만료된 '잠깐 메모' 제외
    assert [h["note"] for h in store.recall("출근", now=NOW)] == ["나이트는 실제 20시 출근"]
    summary = store.summary(now=NOW)
    assert "기억 요약 (4개)" in summary and "선호" in summary and "근무 리듬" in summary
    assert "알림 일시중지" in summary and "잠깐 메모" not in summary
    assert "만료" in summary
    assert store.counts(now=NOW) == {"total": 4, "by_tag": {"pref": 1, "fact": 0, "decision": 1, "shift": 2}}
    gone = store.forget(a["record"]["id"], now=NOW)
    assert gone["ok"] and gone["removed"]["id"] == a["record"]["id"]
    assert store.forget("mem-없음", now=NOW)["ok"] is False
    assert store.recall("장을 미리", now=NOW) == []
    # 잘못된 태그 · 빈 메모 · 긴 메모 · 잘못된 TTL
    assert store.remember("x", "unknown", now=NOW)["ok"] is False
    assert store.remember("   ", "pref", now=NOW)["ok"] is False
    assert store.remember("가" * 501, "pref", now=NOW)["ok"] is False
    assert store.remember("메모", "pref", now=NOW, ttl_hours=0)["ok"] is False


def test_pii_and_secret_rejection_never_echoes_values(tmp_path):
    store = memory_store.MemoryStore(tmp_path, {"JARVIS_PII_DENYLIST": "비밀별명"})
    samples = [
        "카드 " + " ".join(["4111"] * 4) + " 로 결제",
        "주민번호 900101" + "-" + "1234567",
        "연락처 010" + "-1234-5678",
        "메일 test.person" + "@" + "gmail.com",
        "비밀별명 메모",
        "토큰 xoxb-" + "1234567890-abcdefghij",
        "password: hunter2pass",
    ]
    for note in samples:
        res = store.remember(note, "fact", now=NOW)
        assert res["ok"] is False and res["kinds"], note
        blob = json.dumps(res, ensure_ascii=False)
        for secret in ("4111", "900101", "010-1234", "gmail.com", "비밀별명", "xoxb-", "hunter2pass"):
            if secret in note:
                assert secret not in blob
    assert not store.path.exists()                                   # 거부된 메모는 파일에 남지 않는다
    # 정상 메모는 저장된다
    ok = store.remember("선호: 아침 브리핑은 짧게", "pref", now=NOW)
    assert ok["ok"] is True


def test_memory_file_is_0600_posix_and_atomic(tmp_path):
    if os.name == "nt":
        pytest.skip("Windows chmod 는 NTFS ACL 을 POSIX 0600 으로 설정하지 못함 — 별도 ACL 확인 필요")
    store = memory_store.MemoryStore(tmp_path, {})
    store.remember("첫 메모", "fact", now=NOW)
    store.remember("둘째 메모", "fact", now=NOW)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    leftovers = [p for p in store.path.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    lines = store.path.read_text(encoding="utf8").splitlines()
    assert len(lines) == 2 and all(json.loads(line)["id"] for line in lines)
    # 손상된 줄은 건너뛰고 정상 메모는 남는다
    store.path.write_text(lines[0] + "\n{broken\n" + lines[1] + "\n", encoding="utf8")
    assert len(store.active(now=NOW)) == 2


def test_memory_cli_end_to_end(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("JARVIS_MEMORY_PATH", "DIGEST_SNAPSHOT_DIR")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})

    def run(*args):
        return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=tmp_path,
                              capture_output=True, text=True, timeout=60, env=env)

    p = run("--remember", "외출 전 충전기 챙기기", "--tag", "pref", "--memory-now", "2026-12-26T22:30:00+09:00")
    assert p.returncode == 0, p.stderr
    assert "기억 저장" in p.stdout and "mem-" in p.stdout
    p = run("--recall", "충전기", "--memory-now", "2026-12-26T22:35:00+09:00")
    assert p.returncode == 0 and "외출 전 충전기 챙기기" in p.stdout
    p = run("--context-summary", "--memory-now", "2026-12-26T22:35:00+09:00")
    assert p.returncode == 0 and "기억 요약" in p.stdout
    p = run("--remember", "카드 " + " ".join(["4111"] * 4), "--tag", "fact")
    assert p.returncode == 2 and "저장 거부" in p.stdout and "4111" not in p.stdout
    p = run("--remember", "태그 없음")
    assert p.returncode == 2
    p = run("--recall", "충전기", "--memory-now", "2026-12-26T22:35:00+09:00", "--memory-json")
    mem_id = json.loads(p.stdout)["hits"][0]["id"]
    p = run("--forget", mem_id)
    assert p.returncode == 0 and "기억 삭제" in p.stdout
    assert (tmp_path / "state" / "memory.jsonl").read_text(encoding="utf8").strip() == ""
