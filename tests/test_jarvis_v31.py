"""v31 — 승인 대기함·결정 일지 테스트 (로컬 · 실행 0 · 0600)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from debate import approval_queue, assistant_router

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=KST)
REPO = Path(__file__).resolve().parents[1]
CARD = " ".join(["4111"] * 4)


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"summary": summary, "start": {"dateTime": _iso(start)},
            "end": {"dateTime": _iso(start + timedelta(hours=hours))}}


def _make_root(tmp_path):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    mon = datetime(2026, 12, 28, 8, 0, tzinfo=KST)
    (snap / "calendar.json").write_text(json.dumps([_row("나이트", mon, 24)]), encoding="utf8")
    (snap / "cards.json").write_text(json.dumps({"as_of": _iso(NOW), "cards": [
        {"name": "신한 B.Big", "spend": 247990, "target": 270000, "rate": 0.05, "cap": 30000,
         "deadline": (NOW.date() + timedelta(days=2)).isoformat(), "observed_at": _iso(NOW)}],
        "fixed_costs": []}), encoding="utf8")
    (root / "state" / "budget.json").write_text(json.dumps({
        "day": NOW.date().isoformat(), "tokens": 0, "limit_tokens": 100000, "usd": "0",
        "limit_usd": "1", "paused": False}), encoding="utf8")
    env = {"ALLOW_PAID_API": "0"}
    r1 = assistant_router.chat("오늘 브리핑 미리 보내", root=root, env=env, now=NOW)
    r2 = assistant_router.chat("알림 잠시 꺼줘", root=root, env=env, now=NOW)
    r3 = assistant_router.chat("신한카드 실적 갱신해 260000원", root=root, env=env, now=NOW)
    return root, [r1["proposal"]["proposal_id"], r2["proposal"]["proposal_id"], r3["proposal"]["proposal_id"]]


def _tree(root: Path, exclude: set[str]) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            if rel in exclude or (rel.endswith(".lock") and rel[:-5] in exclude) or rel + ".lock" in exclude:
                continue
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_queue_decide_decisions_and_file_mode(tmp_path):
    root, (brief, snooze, card) = _make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    queue = approval_queue.list_queue(root)
    assert queue["pending_count"] == 3 and queue["total"] == 3
    assert {p["proposal_id"] for p in queue["pending"]} == {brief, snooze, card}

    res = approval_queue.decide(root, brief, decision="approved", reason="아침에 볼 것", now=NOW, env=env)
    assert res["ok"] and res["executed"] is False and res["prepared_argv"]
    assert "--digest --dry-run" in " ".join(res["prepared_argv"])
    assert res["proposal"]["status"] == "approved" and res["decision"]["decision"] == "approved"
    assert res["decision"]["decision_id"].startswith("dec-")

    # 카드 갱신은 확인용(preview) — argv 없음 → 승인해도 실행 명령 없음
    res2 = approval_queue.decide(root, card, decision="approved", now=NOW, env=env)
    assert res2["ok"] and res2["prepared_argv"] is None and res2["executed"] is False

    # 거절 + PII 사유는 가림
    res3 = approval_queue.decide(root, snooze, decision="rejected", reason="연락처 " + "010" + "-1234-5678",
                                 now=NOW, env=env)
    assert res3["ok"] and res3["decision"]["reason"] == approval_queue.REDACTED_REASON
    assert "010" not in json.dumps(res3, ensure_ascii=False)

    # 이미 결정된 제안은 다시 결정 불가
    again = approval_queue.decide(root, brief, decision="rejected", now=NOW, env=env)
    assert again["ok"] is False and "이미 결정" in again["error"]
    # 잘못된 ID 형식은 입력을 되풀이하지 않는다
    bad = approval_queue.decide(root, "카드 " + CARD, decision="approved", now=NOW, env=env)
    assert bad["ok"] is False and "4111" not in json.dumps(bad, ensure_ascii=False)

    decisions = approval_queue.load_decisions(root)
    assert len(decisions) == 3
    summary = approval_queue.summarize_decisions(decisions)
    assert summary["total"] == 3 and summary["approved"] == 2 and summary["rejected"] == 1
    assert summary["by_action"]["briefing_preview"] == {"approved": 1, "rejected": 0}
    assert summary["by_action"]["snooze_alerts"] == {"approved": 0, "rejected": 1}
    queue2 = approval_queue.list_queue(root)
    assert queue2["pending_count"] == 0 and len(queue2["decided"]) == 3
    # 결정 일지가 단일 진실 원천 — proposals.jsonl 은 다시 쓰지 않는다(이중 쓰기 없음)
    props_unchanged = [p["status"] for p in json.loads(
        assistant_router.proposals_path(root).read_text(encoding="utf8"))]
    assert props_unchanged == ["pending_approval"] * 3
    if os.name != "nt":
        assert stat.S_IMODE(approval_queue.decisions_path(root).stat().st_mode) == 0o600
        assert stat.S_IMODE(assistant_router.proposals_path(root).stat().st_mode) == 0o600


def test_approve_never_executes_anything(tmp_path):
    root, (brief, snooze, _card) = _make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    exclude = {"state/proposals.jsonl", "state/decisions.jsonl"}
    before = _tree(root, exclude)
    res = approval_queue.decide(root, brief, decision="approved", now=NOW, env=env)
    assert res["executed"] is False
    approval_queue.decide(root, snooze, decision="approved", now=NOW, env=env)
    assert _tree(root, exclude) == before           # 스냅샷·기억·세션·예산 어떤 것도 바뀌지 않음
    # 준비된 명령은 출력용이고 자동 실행 경로(--execute 류)는 없다
    assert not hasattr(approval_queue, "execute_proposal")
    assert "--execute" not in (REPO / "src" / "debate" / "jarvis.py").read_text(encoding="utf8")
    # 기억 파일은 여전히 없다(브리핑 미리보기·일시중지 모두 실행되지 않음)
    assert not (root / "state" / "memory.jsonl").exists()


def test_dry_run_and_corrupt_state_preserved(tmp_path):
    root, (brief, _snooze, _card) = _make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    before_props = assistant_router.proposals_path(root).read_bytes()
    res = approval_queue.decide(root, brief, decision="approved", now=NOW, env=env, dry_run=True)
    assert res["ok"] and res["dry_run"] is True
    assert assistant_router.proposals_path(root).read_bytes() == before_props
    assert not approval_queue.decisions_path(root).exists()
    assert not (root / "state" / "decisions.jsonl.lock").exists()      # 드라이런은 잠금 파일도 만들지 않는다

    # 결정 저장소 손상 → 원본 보존·중단
    dpath = approval_queue.decisions_path(root)
    dpath.write_text("{broken\n", encoding="utf8")
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.load_decisions(root)
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.decide(root, brief, decision="approved", now=NOW, env=env)
    assert dpath.read_text(encoding="utf8") == "{broken\n"
    # 스키마 위반 결정 줄
    bad = json.dumps({"decision_id": "dec-12345678", "proposal_id": brief, "action": "x", "title": "t",
                      "decision": "approved", "reason": "", "decided_at": _iso(NOW), "argv": None,
                      "status_after": "approved", "extra": 1}) + "\n"
    dpath.write_text(bad, encoding="utf8")
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.load_decisions(root)
    assert dpath.read_text(encoding="utf8") == bad
    # 결정 저장소가 심볼릭 링크면 거부
    target = tmp_path / "target.jsonl"
    target.write_text("", encoding="utf8")
    dpath.unlink()
    dpath.symlink_to(target)
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.decide(root, brief, decision="approved", now=NOW, env=env)
    assert target.read_text(encoding="utf8") == ""
    # 제안 저장소가 손상돼도 목록·결정 모두 중단(원본 보존)
    dpath.unlink()
    assistant_router.proposals_path(root).write_text("[{oops\n", encoding="utf8")
    with pytest.raises(assistant_router.RouterStateError):
        approval_queue.list_queue(root)
    assert assistant_router.proposals_path(root).read_text(encoding="utf8") == "[{oops\n"


def test_approval_cli_end_to_end(tmp_path):
    root, (brief, snooze, card) = _make_root(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("DIGEST_SNAPSHOT_DIR", "JARVIS_MEMORY_PATH")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})

    def run(*args):
        return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=root,
                              capture_output=True, text=True, timeout=60, env=env)

    p = run("--proposals", "--decision-json")
    assert p.returncode == 0, p.stderr
    data = json.loads(p.stdout)
    assert data["pending_count"] == 3
    assert all("command" not in it and "argv" not in it for it in data["pending"])
    assert any(it["has_command"] is True for it in data["pending"])
    p = run("--approve", brief, "--reason", "아침 확인", "--decision-now", _iso(NOW))
    assert p.returncode == 0 and "승인 기록" in p.stdout and "직접 실행" in p.stdout
    assert "자동 실행하지 않았어요" in p.stdout and "--digest --dry-run" in p.stdout
    p = run("--approve", brief)
    assert p.returncode == 2 and "이미 결정" in p.stdout
    p = run("--reject", snooze, "--reason", "필요 없음", "--decision-now", _iso(NOW))
    assert p.returncode == 0 and "거절 기록" in p.stdout and "실행 명령은 준비하지 않았어요" in p.stdout
    assert "--remember" not in p.stdout
    p = run("--decisions", "--decision-json")
    assert p.returncode == 0
    d = json.loads(p.stdout)
    assert d["summary"]["approved"] == 1 and d["summary"]["rejected"] == 1
    # 보조 인자 단독 · 상호 배타 · 다른 작업 명령과 충돌
    assert run("--reason", "x").returncode == 2
    assert run("--approve", brief, "--reject", snooze).returncode == 2
    assert run("--proposals", "--remember", "x", "--tag", "fact").returncode == 2
    assert run("--decisions", "--rollback-switches").returncode == 2
    assert run("--approve", "not-an-id").returncode == 2
    assert run("--approve", brief, "--remember", "a", "--tag", "pref", "--recall", "b").returncode == 2
    # 보조 인자·상황 인자와의 충돌도 분기 전에 거부 — 파일 변경 0
    before_dec = (root / "state" / "decisions.jsonl").read_bytes()
    assert run("--proposals", "--chat-session", "x").returncode == 2
    assert run("--decisions", "--now", "bad-date").returncode == 2
    assert run("--decisions", "--situational-json").returncode == 2
    assert (root / "state" / "decisions.jsonl").read_bytes() == before_dec
    # 거절 결과(JSON 포함)에는 명령이 남지 않는다
    p = run("--reject", card, "--decision-json")
    assert p.returncode == 0, p.stdout
    rej = json.loads(p.stdout)
    assert rej["decision"]["argv"] is None and rej["prepared_argv"] is None
    assert "command" not in rej["proposal"] and "argv" not in rej["proposal"]
    assert "source" not in rej["proposal"]                   # 화이트리스트 밖 필드(추가 필드 포함) 미노출
    assert rej["proposal"]["has_command"] is False
    p = run("--decisions", "--decision-json")
    assert p.returncode == 0
    for d in json.loads(p.stdout)["decisions"]:
        if d["decision"] == "rejected":
            assert d["argv"] is None


def test_tampered_argv_is_refused_and_rejected_never_stores_command(tmp_path):
    root, (brief, snooze, _card) = _make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    ppath = assistant_router.proposals_path(root)
    proposals = json.loads(ppath.read_text(encoding="utf8"))
    for p in proposals:
        if p["proposal_id"] == brief:
            p["argv"] = list(p["argv"]) + ["--evil", "x"]              # 변조
    ppath.write_text(json.dumps(proposals, ensure_ascii=False, indent=1) + "\n", encoding="utf8")
    before = approval_queue.decisions_path(root)
    res = approval_queue.decide(root, brief, decision="approved", now=NOW, env=env)
    assert res["ok"] is False and "명령 검증 실패" in res["error"]
    assert not before.exists()                                        # 결정 기록 0

    # 카드 갱신은 반드시 argv=None — 변조로 argv 가 붙으면 승인 거부
    root2, (c_brief, _c_snooze, card) = _make_root(tmp_path / "r2")
    ppath2 = assistant_router.proposals_path(root2)
    proposals2 = json.loads(ppath2.read_text(encoding="utf8"))
    for p in proposals2:
        if p["proposal_id"] == card:
            p["argv"] = ["python", "-m", "debate.jarvis", "--update-card"]
    ppath2.write_text(json.dumps(proposals2, ensure_ascii=False, indent=1) + "\n", encoding="utf8")
    res2 = approval_queue.decide(root2, card, decision="approved", now=NOW, env=env)
    assert res2["ok"] is False and "preview" in res2["error"]

    # 정상 거절 — 결정 일지에도 응답에도 argv 가 없다
    ok_reject = approval_queue.decide(root2, c_brief, decision="rejected", reason="나중에", now=NOW, env=env)
    assert ok_reject["ok"] and ok_reject["decision"]["argv"] is None and ok_reject["prepared_argv"] is None
    assert "command" not in ok_reject["proposal"] and "argv" not in ok_reject["proposal"]


def test_reason_pii_checked_before_truncation_and_denylist_on_read(tmp_path):
    root, (brief, _snooze, _card) = _make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0", "JARVIS_PII_DENYLIST": "비밀별명"}
    # 200자 절단 뒤에 민감 값이 오도록 — 절단 전 전체 원문을 검사해야 걸린다
    reason = ("가" * 210) + " " + "010" + "-1234-5678"
    res = approval_queue.decide(root, brief, decision="rejected", reason=reason, now=NOW, env=env)
    assert res["ok"] and res["decision"]["reason"] == approval_queue.REDACTED_REASON
    dpath = approval_queue.decisions_path(root)
    text = dpath.read_text(encoding="utf8")
    assert ("010" + "-1234-5678") not in text and len(json.loads(text.splitlines()[0])["reason"]) <= 200
    # 읽을 때 현재 DENYLIST 적용 — 제목에 금지어가 있는 결정 기록은 거부
    rec = json.loads(text.splitlines()[0])
    rec["title"] = "비밀별명 관련 제안"
    dpath.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf8")
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.load_decisions(root, env)
    # 기존 결정 기록의 argv 도 허용 목록 검증
    dpath.write_text(json.dumps({**rec, "title": "정상"}, ensure_ascii=False) + "\n", encoding="utf8")
    good = approval_queue.load_decisions(root, env)
    assert len(good) == 1
    bad = {**good[0], "decision": "approved", "argv": ["rm", "-rf", "/"]}
    dpath.write_text(json.dumps(bad, ensure_ascii=False) + "\n", encoding="utf8")
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.load_decisions(root, env)


def test_journal_integrity_and_argv_path_limits(tmp_path):
    root, (brief, _snooze, _card) = _make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    dpath = approval_queue.decisions_path(root)
    # 승인·거절 기록이 같은 제안에 공존하면 거부
    approval_queue.decide(root, brief, decision="approved", now=NOW, env=env)
    rec = json.loads(dpath.read_text(encoding="utf8").splitlines()[0])
    dup_prop = {**rec, "decision_id": "dec-aaaaaaaa", "decision": "rejected", "argv": None, "status_after": "rejected"}
    dpath.write_text(json.dumps(rec, ensure_ascii=False) + "\n" + json.dumps(dup_prop, ensure_ascii=False) + "\n",
                     encoding="utf8")
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.load_decisions(root, env)
    # status_after 가 decision 과 다르면 거부
    mismatch = {**rec, "status_after": "rejected"}
    dpath.write_text(json.dumps(mismatch, ensure_ascii=False) + "\n", encoding="utf8")
    with pytest.raises(approval_queue.ApprovalError):
        approval_queue.load_decisions(root, env)
    # argv 허용 목록 — 상위 경로(..), .json 아님, 중복 플래그 거부
    good = {"action": "briefing_preview", "argv": ["python", "-m", "debate.jarvis", "--digest", "--dry-run",
                                                    "--digest-now", _iso(NOW), "--digest-calendar", "state/snapshots/calendar.json"]}
    assert approval_queue.validated_argv("briefing_preview", good["argv"], env) == good["argv"]
    bads = [
        good["argv"][:-1] + ["../secret.json"],
        good["argv"][:-1] + ["state/snapshots/calendar.txt"],
        good["argv"] + ["--digest-calendar", "state/snapshots/cards.json"],
        good["argv"][:-2] + ["--evil", "x.json"],
    ]
    for argv in bads:
        with pytest.raises(approval_queue.ApprovalError):
            approval_queue.validated_argv("briefing_preview", argv, env)
