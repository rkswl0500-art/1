"""v31 — Approval Queue & Decision Journal (로컬 · 승인 대기함 · 실행은 사람이 · 0600).

  python -m debate.jarvis --proposals
  python -m debate.jarvis --approve prop-1a2b3c4d
  python -m debate.jarvis --reject  prop-1a2b3c4d --reason "지금은 안 해도 됨"
  python -m debate.jarvis --decisions

원칙
  - v28 확인 게이트 제안(state/proposals.jsonl)을 **승인 대기함**으로 읽고, approve / reject 결정을
    `state/decisions.jsonl`(0600 원자 · FileLock · 엄격 JSONL)에 남긴다.
  - `--approve` 는 결정을 기록하고 **준비된 명령(argv)을 출력만** 한다 — 자동 실행·외부 호출·게시·결제 0.
    argv 가 없는 제안(카드 갱신 preview 등)은 "확인용 제안 — 실행 명령 없음"으로만 승인 처리한다.
    (v31 에는 --execute 같은 자동 실행 경로를 두지 않는다. 실행은 사용자가 직접.)
  - 이미 결정된 제안은 다시 결정할 수 없다(exit 2). 제안/결정 저장소가 손상되면 원본을 보존하고 중단.
  - 결정 사유(reason)는 개인정보·비밀값 검사를 통과할 때만 저장하고, 걸리면 사유 없이 "가림"으로 남긴다.
  - 요약(--decisions): 행동(action)별 승인/거절 횟수 — 무엇을 승인하고 거절하는지 보여 준다.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock

from . import archive, assistant_router, memory_store

KST = ZoneInfo("Asia/Seoul")
DECISIONS_FILE = "state/decisions.jsonl"
LOCK_TIMEOUT_S = 10.0
MAX_REASON_CHARS = 200
DECISION_KEYS = ("decision_id", "proposal_id", "action", "title", "decision", "reason", "decided_at",
                 "argv", "status_after")
DECISION_ID_RE = re.compile(r"^dec-[0-9a-f]{8}$")
REDACTED_REASON = "[가림 — 개인정보 검사로 저장하지 않음]"


class ApprovalError(Exception):
    """승인 대기함·결정 저장소 오류 — 원본을 보존하고 중단한다(값은 메시지에 넣지 않는다)."""


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _iso(when: datetime) -> str:
    return when.astimezone(KST).isoformat(timespec="seconds")


def decisions_path(root: Path | str) -> Path:
    return Path(root) / DECISIONS_FILE


def _check_state_path(path: Path) -> None:
    try:
        memory_store._check_path(path)
        memory_store._check_lock_path(path.with_name(path.name + ".lock"))
    except memory_store.MemoryStoreError as exc:
        raise ApprovalError(str(exc).replace("기억 저장소", "상태 저장소")) from None


def _lock_for(path: Path) -> FileLock:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(str(path.with_name(path.name + ".lock")), timeout=LOCK_TIMEOUT_S)


def _validate_decision(rec, lineno: int) -> dict:
    if not isinstance(rec, dict):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 객체가 아닙니다 — 원본을 보존하고 중단합니다")
    if set(rec) != set(DECISION_KEYS):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 스키마가 맞지 않습니다 — 원본을 보존하고 중단합니다")
    if not isinstance(rec["decision_id"], str) or not DECISION_ID_RE.fullmatch(rec["decision_id"]):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: decision_id 형식 오류 — 원본을 보존하고 중단합니다")
    if not isinstance(rec["proposal_id"], str) or not assistant_router.PROPOSAL_ID_RE.fullmatch(rec["proposal_id"]):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: proposal_id 형식 오류 — 원본을 보존하고 중단합니다")
    if rec["decision"] not in ("approved", "rejected"):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: decision 값 오류 — 원본을 보존하고 중단합니다")
    if not isinstance(rec["reason"], str) or len(rec["reason"]) > MAX_REASON_CHARS:
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: reason 형식 오류 — 원본을 보존하고 중단합니다")
    if memory_store.sensitive_kinds(rec["reason"], {}) or memory_store.sensitive_kinds(str(rec.get("title") or ""), {}):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 민감 값 검사 실패 — 원본을 보존하고 중단합니다")
    if not isinstance(rec["decided_at"], str) or memory_store._parse_iso(rec["decided_at"]) is None:
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: decided_at 형식 오류 — 원본을 보존하고 중단합니다")
    if rec["argv"] is not None and (not isinstance(rec["argv"], list) or not all(isinstance(a, str) for a in rec["argv"])):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: argv 형식 오류 — 원본을 보존하고 중단합니다")
    return rec


def load_decisions(root: Path | str) -> list[dict]:
    """결정 일지 엄격 읽기 — 없으면 [], 손상·스키마 오류는 ApprovalError(원본 보존)."""
    path = decisions_path(root)
    _check_state_path(path)
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf8")
    except (OSError, UnicodeDecodeError):
        raise ApprovalError("결정 저장소를 읽지 못했습니다 — 원본을 보존하고 중단합니다") from None
    out: list[dict] = []
    seen: set[str] = set()
    for lineno, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: JSON 손상 — 원본을 보존하고 중단합니다") from None
        _validate_decision(rec, lineno)
        if rec["decision_id"] in seen:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 중복 decision_id — 원본을 보존하고 중단합니다")
        seen.add(rec["decision_id"])
        out.append(rec)
    return out


def _save_decisions(root: Path | str, records: list[dict]) -> None:
    path = decisions_path(root)
    _check_state_path(path)
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records)
    archive._atomic_text(path, body)


def _save_proposals(root: Path | str, proposals: list[dict]) -> None:
    path = assistant_router.proposals_path(root)
    _check_state_path(path)
    archive._atomic_text(path, json.dumps(proposals[-200:], ensure_ascii=False, indent=1) + "\n")


def _clean_reason(reason: str | None, env: dict | None) -> str:
    text = re.sub(r"\s+", " ", str(reason or "").strip())
    if not text:
        return ""
    if len(text) > MAX_REASON_CHARS:
        text = text[:MAX_REASON_CHARS]
    if memory_store.sensitive_kinds(text, env):
        return REDACTED_REASON
    return text


def summarize_decisions(records: list[dict]) -> dict:
    """행동별 승인/거절 횟수 + 최근 결정 목록."""
    by_action: dict[str, dict[str, int]] = {}
    for rec in records:
        bucket = by_action.setdefault(str(rec.get("action")), {"approved": 0, "rejected": 0})
        bucket[str(rec.get("decision"))] = bucket.get(str(rec.get("decision")), 0) + 1
    return {"total": len(records), "by_action": by_action,
            "approved": sum(1 for r in records if r.get("decision") == "approved"),
            "rejected": sum(1 for r in records if r.get("decision") == "rejected")}


def list_queue(root: Path | str) -> dict:
    """승인 대기함 — 제안 목록과 상태별 건수(읽기 전용 · 엄격 로드)."""
    proposals = assistant_router.load_proposals(root)
    pending = [p for p in proposals if p.get("status") == "pending_approval"]
    decided = [p for p in proposals if p.get("status") != "pending_approval"]
    return {"pending": pending, "decided": decided, "pending_count": len(pending), "total": len(proposals)}


def decide(root: Path | str, proposal_id: str, *, decision: str, reason: str | None = None,
           now: datetime | None = None, env: dict | None = None, dry_run: bool = False) -> dict:
    """제안 하나를 승인/거절하고 결정 일지에 남긴다. **실행하지 않는다** — 준비된 argv 를 돌려줄 뿐."""
    now = _kst(now)
    if decision not in ("approved", "rejected"):
        raise ApprovalError("결정 값이 올바르지 않습니다")
    if not isinstance(proposal_id, str) or not assistant_router.PROPOSAL_ID_RE.fullmatch(proposal_id):
        return {"ok": False, "error": "제안 ID 형식이 올바르지 않습니다 (prop-xxxxxxxx)"}
    _check_state_path(decisions_path(root))
    _check_state_path(assistant_router.proposals_path(root))
    with _lock_for(decisions_path(root)):
        proposals = assistant_router.load_proposals(root)          # 손상이면 여기서 중단
        decisions = load_decisions(root)                           # 손상이면 여기서 중단
        hit = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
        if hit is None:
            return {"ok": False, "error": f"제안 {proposal_id} 을(를) 찾지 못했습니다"}
        if hit.get("status") != "pending_approval":
            return {"ok": False, "error": f"제안 {proposal_id} 은(는) 이미 결정됐습니다 ({hit.get('status')})"}
        if any(d.get("proposal_id") == proposal_id for d in decisions):
            return {"ok": False, "error": f"제안 {proposal_id} 에 대한 결정이 이미 일지에 있습니다"}
        existing_ids = {d["decision_id"] for d in decisions}
        dec_id = "dec-" + secrets.token_hex(4)
        while dec_id in existing_ids:
            dec_id = "dec-" + secrets.token_hex(4)
        record = {
            "decision_id": dec_id, "proposal_id": proposal_id, "action": str(hit.get("action")),
            "title": str(hit.get("title")), "decision": decision,
            "reason": _clean_reason(reason, env), "decided_at": _iso(now),
            "argv": hit.get("argv") if isinstance(hit.get("argv"), list) else None,
            "status_after": decision,
        }
        updated = [dict(p) for p in proposals]
        for p in updated:
            if p.get("proposal_id") == proposal_id:
                p["status"] = decision
                p["decided_at"] = _iso(now)
                p["decision_id"] = dec_id
        if not dry_run:
            _save_decisions(root, decisions + [record])
            _save_proposals(root, updated)
        return {"ok": True, "decision": record, "proposal": next(p for p in updated if p["proposal_id"] == proposal_id),
                "prepared_argv": record["argv"], "executed": False, "dry_run": bool(dry_run)}


# ── CLI ───────────────────────────────────────────────────────────────────────
def _parse_now(raw) -> datetime | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("--decision-now 가 ISO 시각이 아닙니다") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def render_queue(queue: dict) -> str:
    lines = [f"승인 대기함 — 대기 {queue['pending_count']}건 · 결정됨 {len(queue['decided'])}건 (총 {queue['total']}건)"]
    if not queue["pending"]:
        lines.append("· 대기 중인 제안 없음")
    for p in queue["pending"]:
        lines.append(f"· {p['proposal_id']} [{p['action']}] {p['title']}"
                     + (" · 준비된 명령 있음" if p.get("argv") else " · 확인용(명령 없음)"))
    if queue["decided"]:
        lines.append("· 최근 결정: " + " / ".join(
            f"{p['proposal_id']}→{p.get('status')}" for p in queue["decided"][-5:]))
    lines.append("· 승인: --approve <제안ID> · 거절: --reject <제안ID> --reason \"사유\" · 일지: --decisions")
    return "\n".join(lines)


def render_decisions(records: list[dict]) -> str:
    summary = summarize_decisions(records)
    lines = [f"결정 일지 — 총 {summary['total']}건 · 승인 {summary['approved']} · 거절 {summary['rejected']}"]
    for action, counts in sorted(summary["by_action"].items()):
        lines.append(f"· {action}: 승인 {counts.get('approved', 0)} · 거절 {counts.get('rejected', 0)}")
    for rec in records[-8:]:
        line = f"· {rec['decided_at'][:16].replace('T', ' ')} {rec['decision']} {rec['proposal_id']} [{rec['action']}] {rec['title']}"
        if rec.get("reason"):
            line += f" — 사유: {rec['reason']}"
        lines.append(line)
    return "\n".join(lines)


def cli(args, *, root: Path | str | None = None, env: dict | None = None) -> int:
    root = Path(root) if root is not None else Path.cwd()
    env = dict(env or {})
    as_json = bool(getattr(args, "decision_json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        now = _parse_now(getattr(args, "decision_now", None))
        if getattr(args, "approval_proposals", False):
            queue = list_queue(root)
            if as_json:
                print(json.dumps({"pending_count": queue["pending_count"], "total": queue["total"],
                                  "pending": [{k: p.get(k) for k in ("proposal_id", "action", "title", "status",
                                                                      "requires_approval", "executed", "command")}
                                              for p in queue["pending"]]}, ensure_ascii=False))
            else:
                print(render_queue(queue))
            return 0
        if args.decisions:
            records = load_decisions(root)
            if as_json:
                print(json.dumps({"summary": summarize_decisions(records), "decisions": records},
                                 ensure_ascii=False))
            else:
                print(render_decisions(records))
            return 0
        target = args.approve if args.approve is not None else args.reject
        decision = "approved" if args.approve is not None else "rejected"
        res = decide(root, target, decision=decision, reason=getattr(args, "reason", None), now=now, env=env,
                     dry_run=dry_run)
        if not res["ok"]:
            print(res["error"] if as_json else f"결정 거부 — {res['error']}")
            return 2
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            rec = res["decision"]
            verb = "승인" if decision == "approved" else "거절"
            prefix = "[미리보기 · 저장 안 함] " if dry_run else ""
            print(f"{prefix}{verb} 기록 — {rec['proposal_id']} [{rec['action']}] {rec['title']} (결정 {rec['decision_id']})")
            if rec.get("reason"):
                print(f"· 사유: {rec['reason']}")
            if decision == "rejected":
                print("· 거절 — 실행 명령은 준비하지 않았어요 (자동 실행·외부 호출 0)")
            elif res.get("prepared_argv"):
                print("· 준비된 명령(자동 실행하지 않았어요 — 직접 실행): "
                      + assistant_router._display_command(res["prepared_argv"]))
            else:
                print("· 확인용 제안이라 실행 명령이 없어요 — 자동 실행·외부 호출 0")
            print("· 자동 실행 0 · 외부 호출 0 · 유료 0")
        return 0
    except (ApprovalError, ValueError, assistant_router.RouterStateError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"승인 대기함 오류 — {exc}")
        return 2
