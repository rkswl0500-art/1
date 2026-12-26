"""v27 — Personal Memory & Context Core 테스트 (로컬 · 외부 호출 0)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from debate import memory_store

REPO = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 26, 22, 30, tzinfo=KST)
PAST = datetime(2026, 1, 5, 10, 0, tzinfo=KST)
CARD = " ".join(["4111"] * 4)
RRN = "900101" + "-" + "1234567"
PHONE = "010" + "-1234-5678"
MAIL = "test.person" + "@" + "gmail.com"
TOKEN = "xoxb-" + "1234567890-abcdefghij"


def _cli_env():
    env = {k: v for k, v in os.environ.items() if k not in ("JARVIS_MEMORY_PATH", "DIGEST_SNAPSHOT_DIR")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    return env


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
    assert "알림 일시중지" in summary and "잠깐 메모" not in summary and "만료" in summary
    assert store.counts(now=NOW) == {"total": 4, "by_tag": {"pref": 1, "fact": 0, "decision": 1, "shift": 2}}
    gone = store.forget(a["record"]["id"], now=NOW)
    assert gone["ok"] and gone["removed"]["id"] == a["record"]["id"] and "note" not in gone["removed"]
    assert store.forget("mem-없음", now=NOW)["ok"] is False
    assert store.recall("장을 미리", now=NOW) == []
    # 잘못된 태그 · 빈 메모 · 긴 메모 · 잘못된 TTL · 잘못된 source
    assert store.remember("x", "unknown", now=NOW)["ok"] is False
    assert store.remember("   ", "pref", now=NOW)["ok"] is False
    assert store.remember("가" * 501, "pref", now=NOW)["ok"] is False
    assert store.remember("메모", "pref", now=NOW, ttl_hours=0)["ok"] is False
    assert store.remember("메모", "pref", now=NOW, source="공백 있는 출처")["ok"] is False


def test_ttl_uses_the_same_now_on_every_path(tmp_path):
    """저장할 때 실제 벽시계가 아니라 같은 now 를 써야 과거 기준 테스트/리플레이가 사라지지 않는다."""
    store = memory_store.MemoryStore(tmp_path, {})
    first = store.remember("임시 알림 1시간", "shift", now=PAST, ttl_hours=1)
    assert first["ok"]
    second = store.remember("다른 메모", "fact", now=PAST + timedelta(minutes=30))
    assert second["ok"]
    active = store.active(now=PAST + timedelta(minutes=40))
    assert {r["note"] for r in active} == {"임시 알림 1시간", "다른 메모"}
    assert [r["note"] for r in store.active(now=PAST + timedelta(minutes=61))] == ["다른 메모"]
    # 만료 정리 후 파일에도 남지 않는다 + 같은 now 로 지운다
    store.remember("세 번째", "fact", now=PAST + timedelta(minutes=62))
    lines = store.path.read_text(encoding="utf8").splitlines()
    assert len(lines) == 2 and all("임시 알림 1시간" not in ln for ln in lines)
    with pytest.raises(memory_store.MemoryStoreError):
        memory_store.parse_now("어제 밤")


def test_pii_and_secret_rejection_after_normalization_never_echoes_values(tmp_path):
    store = memory_store.MemoryStore(tmp_path, {"JARVIS_PII_DENYLIST": "비밀별명"})
    samples = [
        "카드 " + CARD + " 로 결제",
        "줄바꿈 카드 " + "4111\n1111 1111 1111",
        "주민번호 " + RRN,
        "연락처 " + PHONE,
        "메일 " + MAIL,
        "비밀별명 메모",
        "토큰 " + TOKEN,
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
    assert store.remember("선호: 아침 브리핑은 짧게", "pref", now=NOW)["ok"] is True


def test_corrupt_existing_file_blocks_save_and_preserves_original(tmp_path):
    store = memory_store.MemoryStore(tmp_path, {})
    store.remember("정상 메모", "fact", now=NOW)
    original = store.path.read_text(encoding="utf8")
    # 1) JSON 손상 줄
    broken = original + "{broken\n"
    store.path.write_text(broken, encoding="utf8")
    with pytest.raises(memory_store.MemoryStoreError):
        store.remember("새 메모", "fact", now=NOW)
    assert store.path.read_text(encoding="utf8") == broken          # 원본 보존
    # 2) 스키마 위반(낯선 키)
    foreign = json.dumps({"id": "mem-12345678", "tag": "fact", "note": "ok", "created_at": "x",
                          "updated_at": "x", "extra": 1}) + "\n"
    store.path.write_text(foreign, encoding="utf8")
    with pytest.raises(memory_store.MemoryStoreError):
        store.remember("새 메모", "fact", now=NOW)
    assert store.path.read_text(encoding="utf8") == foreign
    # 3) 기존 레코드에 개인정보가 들어 있으면 저장 거부
    pii_rec = json.dumps({"id": "mem-12345678", "tag": "fact", "note": "카드 " + CARD,
                          "created_at": "2026-12-26T22:00:00+09:00", "updated_at": "2026-12-26T22:00:00+09:00"}) + "\n"
    store.path.write_text(pii_rec, encoding="utf8")
    with pytest.raises(memory_store.MemoryStoreError):
        store.remember("새 메모", "fact", now=NOW)
    assert store.path.read_text(encoding="utf8") == pii_rec
    # 4) 일반 파일을 저장소 경로로 지정하면 덮어쓰지 않는다
    foreign_file = tmp_path / "notes.txt"
    foreign_file.write_text("내 소중한 다른 파일 내용\n", encoding="utf8")
    other = memory_store.MemoryStore(tmp_path, {}, path=foreign_file)
    with pytest.raises(memory_store.MemoryStoreError):
        other.remember("새 메모", "fact", now=NOW)
    assert foreign_file.read_text(encoding="utf8") == "내 소중한 다른 파일 내용\n"
    # 5) 심볼릭 링크 거부 (드라이런 포함 · 잠금 파일도 만들지 않는다)
    link = tmp_path / "link.jsonl"
    link.symlink_to(foreign_file)
    with pytest.raises(memory_store.MemoryStoreError):
        memory_store.MemoryStore(tmp_path, {}, path=link).remember("새 메모", "fact", now=NOW, dry_run=True)
    assert not (tmp_path / (link.name + ".lock")).exists()
    # 6) 잠금 경로가 심볼릭 링크면 잠금·저장 전에 거부
    lock_target = tmp_path / "lock-target"
    lock_target.write_text("x", encoding="utf8")
    (tmp_path / "mem.jsonl.lock").symlink_to(lock_target)
    with pytest.raises(memory_store.MemoryStoreError):
        memory_store.MemoryStore(tmp_path, {}, path=tmp_path / "mem.jsonl").remember("메모", "fact", now=NOW)
    assert not (tmp_path / "mem.jsonl").exists() and lock_target.read_text(encoding="utf8") == "x"
    (tmp_path / "mem.jsonl.lock").unlink()
    # 7) created_at·updated_at 엄격 ISO + 중복 ID 거부
    base = {"id": "mem-12345678", "tag": "fact", "note": "정상", "created_at": "2026-12-26T22:00:00+09:00",
            "updated_at": "2026-12-26T22:00:00+09:00"}
    bad_date = json.dumps({**base, "created_at": "어제 밤 카드 4111"}) + "\n"
    store.path.write_text(bad_date, encoding="utf8")
    with pytest.raises(memory_store.MemoryStoreError):
        store.remember("새 메모", "fact", now=NOW)
    assert store.path.read_text(encoding="utf8") == bad_date
    dup_id = json.dumps(base) + "\n" + json.dumps({**base, "note": "다른 메모"}) + "\n"
    store.path.write_text(dup_id, encoding="utf8")
    with pytest.raises(memory_store.MemoryStoreError):
        store.active(now=NOW)
    # 8) source 도 같은 DENYLIST 정책(env 포함)
    denied = memory_store.MemoryStore(tmp_path, {"JARVIS_PII_DENYLIST": "badword"})
    denied.path = tmp_path / "denied.jsonl"
    assert denied.remember("메모", "fact", now=NOW, source="badword")["ok"] is False


def test_concurrent_saves_do_not_lose_records(tmp_path):
    store = memory_store.MemoryStore(tmp_path, {})
    errors: list[BaseException] = []

    def worker(idx: int):
        try:
            res = store.remember(f"동시 메모 {idx}", "fact", now=NOW + timedelta(seconds=idx))
            assert res["ok"] is True
        except BaseException as exc:          # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    notes = {r["note"] for r in store.active(now=NOW + timedelta(minutes=1))}
    assert notes == {f"동시 메모 {i}" for i in range(10)}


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


def test_memory_cli_end_to_end_and_guards(tmp_path):
    env = _cli_env()

    def run(*args):
        return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=tmp_path,
                              capture_output=True, text=True, timeout=60, env=env)

    p = run("--remember", "외출 전 충전기 챙기기", "--tag", "pref", "--memory-now", "2026-12-26T22:30:00+09:00",
            "--dry-run")
    assert p.returncode == 0 and "미리보기" in p.stdout
    assert not (tmp_path / "state").exists()                         # 드라이런은 폴더·잠금 파일도 만들지 않는다
    p = run("--remember", "외출 전 충전기 챙기기", "--tag", "pref", "--memory-now", "2026-12-26T22:30:00+09:00")
    assert p.returncode == 0, p.stderr
    assert "기억 저장" in p.stdout and "mem-" in p.stdout
    p = run("--recall", "충전기", "--memory-now", "2026-12-26T22:35:00+09:00")
    assert p.returncode == 0 and "외출 전 충전기 챙기기" in p.stdout
    p = run("--context-summary", "--memory-now", "2026-12-26T22:35:00+09:00")
    assert p.returncode == 0 and "기억 요약" in p.stdout
    p = run("--remember", "카드 " + CARD, "--tag", "fact")
    assert p.returncode == 2 and "저장 거부" in p.stdout and "4111" not in p.stdout
    # 검색어 원문(PII 모양)을 출력으로 되풀이하지 않는다
    p = run("--recall", CARD)
    assert p.returncode == 0 and "4111" not in p.stdout
    # 잘못된 ISO · 보조 인자 단독 · 상호 배타 · 태그 누락 · 다른 작업 명령과의 동시 지정 거부
    assert run("--recall", "x", "--memory-now", "not-a-date").returncode == 2
    assert run("--memory-path", "state/mem.jsonl").returncode == 2
    assert run("--remember", "a", "--tag", "pref", "--recall", "a").returncode == 2
    assert run("--remember", "태그 없음").returncode == 2
    assert run("--remember", "a", "--tag", "pref", "--rollback-switches").returncode == 2
    assert run("--remember", "a", "--tag", "pref", "--archive").returncode == 2
    # 다른 작업 명령이 먼저 실행되지 않는다 — 기억 검증이 항상 먼저(종료 코드 2 · 파일 변경 0)
    p = run("--remember", "a", "--recall", "a", "--write-env-template")
    assert p.returncode == 2 and not (tmp_path / ".env").exists()
    p = run("--memory-path", "x.jsonl", "--write-env-template")
    assert p.returncode == 2 and not (tmp_path / ".env").exists() and not (tmp_path / "x.jsonl").exists()
    p = run("--remember", "a", "--tag", "pref", "--pii-scan")
    assert p.returncode == 2
    # 잘못된 --forget 인자는 형식부터 검증하고 입력값을 출력하지 않는다
    p = run("--forget", "카드 " + CARD)
    assert p.returncode == 2 and "4111" not in p.stdout and "형식" in p.stdout
    p = run("--forget", "mem-deadbeef")
    assert p.returncode == 2 and "찾지 못했" in p.stdout
    # --memory-path 로 기존 일반 파일을 덮어쓰지 않는다 (Git 저장소 밖 파일도 형식 검증)
    foreign = tmp_path / "foreign.txt"
    foreign.write_text("원본\n", encoding="utf8")
    p = run("--remember", "메모", "--tag", "fact", "--memory-path", str(foreign))
    assert p.returncode == 2 and "원본" in foreign.read_text(encoding="utf8")
    # 삭제 시 원문을 되풀이하지 않는다
    p = run("--recall", "충전기", "--memory-now", "2026-12-26T22:35:00+09:00", "--memory-json")
    mem_id = json.loads(p.stdout)["hits"][0]["id"]
    p = run("--forget", mem_id, "--dry-run")
    assert p.returncode == 0 and "미리보기" in p.stdout and "충전기" not in p.stdout
    assert (tmp_path / "state" / "memory.jsonl").read_text(encoding="utf8").strip() != ""
    p = run("--forget", mem_id)
    assert p.returncode == 0 and "기억 삭제" in p.stdout and "충전기" not in p.stdout
    assert (tmp_path / "state" / "memory.jsonl").read_text(encoding="utf8").strip() == ""
