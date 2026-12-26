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


_BRIEF_FLAGS = {"--digest-calendar", "--digest-cards", "--digest-budget"}
_SNOOZE_NOTE_RE = re.compile(r"^알림 일시중지 ([0-9]{1,4})분$")
_BASE = ["python", "-m", "debate.jarvis"]


def _valid_iso_arg(value: str) -> bool:
    return isinstance(value, str) and memory_store._parse_iso(value) is not None


def _safe_arg(value) -> bool:
    """브리핑 스냅샷 경로 인자 — 길이·제어문자·상위 경로(..)·확장자(.json) 제한."""
    return (isinstance(value, str) and 0 < len(value) <= 300 and not any(ord(c) < 32 for c in value)
            and value.endswith(".json") and ".." not in value.replace("\\", "/").split("/"))


def validated_argv(action: str, argv, env: dict | None = None) -> list[str] | None:
    """행동별 허용 목록으로 argv 를 검증한다 — 통과 못 하면 ApprovalError(변조 의심, 출력·기록 금지)."""
    if argv is None:
        return None
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ApprovalError("제안 명령 형식이 올바르지 않습니다 — 승인할 수 없습니다")
    if action == "card_update":
        raise ApprovalError("카드 갱신 제안은 확인용(preview)이라 실행 명령을 가질 수 없습니다")
    if action == "briefing_preview":
        if argv[:6] != _BASE + ["--digest", "--dry-run", "--digest-now"] or len(argv) < 7 \
                or not _valid_iso_arg(argv[6]):
            raise ApprovalError("브리핑 미리보기 명령이 허용 목록과 달라 승인할 수 없습니다")
        rest = argv[7:]
        if len(rest) % 2:
            raise ApprovalError("브리핑 미리보기 명령 인자가 짝이 맞지 않습니다")
        seen_flags: set[str] = set()
        for flag, path in zip(rest[::2], rest[1::2]):
            if flag not in _BRIEF_FLAGS or flag in seen_flags or not _safe_arg(path):
                raise ApprovalError("브리핑 미리보기 명령에 허용되지 않은 인자가 있습니다")
            seen_flags.add(flag)
    elif action == "snooze_alerts":
        ok = (len(argv) == 11 and argv[:4] == _BASE + ["--remember"] and argv[5:7] == ["--tag", "shift"]
              and argv[7] == "--ttl-hours" and argv[9] == "--memory-now")
        if not ok or not _SNOOZE_NOTE_RE.fullmatch(argv[4] or "") or not _valid_iso_arg(argv[10]):
            raise ApprovalError("일시중지 명령이 허용 목록과 달라 승인할 수 없습니다")
        m = _SNOOZE_NOTE_RE.fullmatch(argv[4])
        try:
            ttl = float(argv[8])
        except ValueError:
            raise ApprovalError("일시중지 TTL 형식이 올바르지 않습니다") from None
        if not (1 <= int(m.group(1)) <= 1440) or not (0 < ttl <= 24):
            raise ApprovalError("일시중지 시간·TTL 범위가 올바르지 않습니다")
    else:
        raise ApprovalError("이 행동은 실행 명령을 가질 수 없습니다")
    if memory_store.sensitive_kinds(json.dumps(argv, ensure_ascii=False), env):
        raise ApprovalError("명령에 민감한 값이 있어 승인할 수 없습니다")
    return [str(a) for a in argv]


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


def _validate_decision(rec, lineno: int, env: dict | None = None) -> dict:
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
    if not isinstance(rec["title"], str) or not isinstance(rec["action"], str):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 필드 형식 오류 — 원본을 보존하고 중단합니다")
    if not isinstance(rec["decided_at"], str) or memory_store._parse_iso(rec["decided_at"]) is None:
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: decided_at 형식 오류 — 원본을 보존하고 중단합니다")
    # 출력 대상 필드 전체(제목·사유·명령)를 현재 DENYLIST 포함 정책으로 검사
    if memory_store.sensitive_kinds(json.dumps(
            [rec["title"], rec["reason"], rec["action"], rec["argv"]], ensure_ascii=False), env):
        raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 민감 값 검사 실패 — 원본을 보존하고 중단합니다")
    if rec["argv"] is not None:
        if rec["decision"] != "approved":
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 거절 기록에 명령이 남아 있습니다 — 중단합니다")
        try:
            validated_argv(rec["action"], rec["argv"], env)
        except ApprovalError:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 허용 목록을 통과하지 못한 명령 — 중단합니다") from None
    return rec


def load_decisions(root: Path | str, env: dict | None = None) -> list[dict]:
    """결정 일지 엄격 읽기 — 없으면 [], 손상·스키마·PII·허용목록 위반은 ApprovalError(원본 보존)."""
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
    seen_props: set[str] = set()
    for lineno, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: JSON 손상 — 원본을 보존하고 중단합니다") from None
        _validate_decision(rec, lineno, env)
        if rec["decision_id"] in seen:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 중복 decision_id — 원본을 보존하고 중단합니다")
        if rec["proposal_id"] in seen_props:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: 같은 제안의 결정이 둘 — 원본을 보존하고 중단합니다")
        if rec.get("status_after") != rec["decision"]:
            raise ApprovalError(f"결정 저장소 {lineno}번째 줄: status_after 가 decision 과 다릅니다 — 중단합니다")
        seen.add(rec["decision_id"])
        seen_props.add(rec["proposal_id"])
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
    full = re.sub(r"\s+", " ", str(reason or "").strip())
    if not full:
        return ""
    if memory_store.sensitive_kinds(full, env):        # **절단 전 전체 원문**을 먼저 검사
        return REDACTED_REASON
    return full[:MAX_REASON_CHARS]


def summarize_decisions(records: list[dict]) -> dict:
    """행동별 승인/거절 횟수 + 최근 결정 목록."""
    by_action: dict[str, dict[str, int]] = {}
    for rec in records:
        bucket = by_action.setdefault(str(rec.get("action")), {"approved": 0, "rejected": 0})
        bucket[str(rec.get("decision"))] = bucket.get(str(rec.get("decision")), 0) + 1
    return {"total": len(records), "by_action": by_action,
            "approved": sum(1 for r in records if r.get("decision") == "approved"),
            "rejected": sum(1 for r in records if r.get("decision") == "rejected")}


PUBLIC_PROPOSAL_KEYS = ("proposal_id", "action", "title", "impact", "status", "requires_approval", "executed",
                        "created_at", "missing_inputs", "preview", "decided_at", "decision_id")


def _proposal_fields_ok(p: dict, env: dict | None) -> bool:
    """제안 **전체 객체**(preview·source·추가 필드 포함)를 현재 DENYLIST 로 검사 — 조금이라도 걸리면 표시 금지."""
    return not memory_store.sensitive_kinds(json.dumps(p, ensure_ascii=False), env)


def public_proposal(p: dict) -> dict:
    """응답에 내보낼 화이트리스트 필드만 — command/argv 원문 문자열은 절대 싣지 않는다."""
    return {k: p.get(k) for k in PUBLIC_PROPOSAL_KEYS if k in p}


def proposal_has_valid_command(p: dict, env: dict | None) -> bool:
    """대기 목록 표시용 — 허용 목록을 통과한 argv 가 있을 때만 True(명령 문자열은 내보내지 않음)."""
    try:
        return validated_argv(str(p.get("action")), p.get("argv"), env) is not None
    except ApprovalError:
        return False


def list_queue(root: Path | str, env: dict | None = None) -> dict:
    """승인 대기함 — 결정 일지(단일 진실 원천)로 상태를 정한다 · 출력 필드 PII 검사 · 읽기 전용."""
    proposals = assistant_router.load_proposals(root)
    decisions = load_decisions(root, env)
    by_proposal = {d["proposal_id"]: d for d in decisions}
    pending, decided = [], []
    for p in proposals:
        if not _proposal_fields_ok(p, env):
            raise ApprovalError("제안에 민감한 값이 있어 표시할 수 없습니다 — 원본을 보존하고 중단합니다")
        d = by_proposal.get(p.get("proposal_id"))
        if d is None and p.get("status") == "pending_approval":
            item = public_proposal(p)
            item["has_command"] = proposal_has_valid_command(p, env)   # 명령 문자열이 아니라 검증된 argv 유무만
            pending.append(item)
        else:
            q = public_proposal(p)
            q["status"] = d["decision"] if d else "already_decided"
            q["decision_id"] = d["decision_id"] if d else None
            decided.append(q)
    return {"pending": pending, "decided": decided, "pending_count": len(pending), "total": len(proposals)}


def decide(root: Path | str, proposal_id: str, *, decision: str, reason: str | None = None,
           now: datetime | None = None, env: dict | None = None, dry_run: bool = False) -> dict:
    """제안 하나를 승인/거절하고 결정 일지에 남긴다. **실행하지 않는다** — 검증된 argv 를 돌려줄 뿐.

    - 결정 일지(state/decisions.jsonl)가 **단일 진실 원천** — 제안 파일은 다시 쓰지 않는다(이중 쓰기 없음).
    - v28 제안 생성과 같은 공통 잠금(state/proposals.jsonl.lock)을 써서 신규 제안 유실을 막는다.
    - dry_run 이면 잠금 파일·폴더·파일을 하나도 만들지 않는다.
    """
    now = _kst(now)
    if decision not in ("approved", "rejected"):
        raise ApprovalError("결정 값이 올바르지 않습니다")
    if not isinstance(proposal_id, str) or not assistant_router.PROPOSAL_ID_RE.fullmatch(proposal_id):
        return {"ok": False, "error": "제안 ID 형식이 올바르지 않습니다 (prop-xxxxxxxx)"}
    _check_state_path(decisions_path(root))
    _check_state_path(assistant_router.proposals_path(root))
    lock_path = assistant_router.proposals_path(root)            # v28 과 같은 잠금 파일
    lock = None if dry_run else _lock_for(lock_path)
    if lock is not None:
        lock.acquire()
    try:
        proposals = assistant_router.load_proposals(root)          # 손상이면 여기서 중단
        decisions = load_decisions(root, env)                      # 손상이면 여기서 중단
        hit = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
        if hit is None:
            return {"ok": False, "error": f"제안 {proposal_id} 을(를) 찾지 못했습니다"}
        if not _proposal_fields_ok(hit, env):
            return {"ok": False, "error": "제안에 민감한 값이 있어 결정할 수 없습니다 — 상태 저장소를 확인하세요"}
        if any(d.get("proposal_id") == proposal_id for d in decisions) or hit.get("status") != "pending_approval":
            current = next((d["decision"] for d in decisions if d.get("proposal_id") == proposal_id), None)
            return {"ok": False, "error": f"제안 {proposal_id} 은(는) 이미 결정됐습니다 ({current or hit.get('status')})"}
        # 승인 시에만, 행동별 허용 목록을 통과한 명령만 준비한다 — 변조됐으면 승인 거부
        prepared: list[str] | None = None
        if decision == "approved":
            try:
                prepared = validated_argv(str(hit.get("action")), hit.get("argv"), env)
            except ApprovalError as exc:
                return {"ok": False, "error": f"명령 검증 실패 — {exc}"}
        existing_ids = {d["decision_id"] for d in decisions}
        dec_id = "dec-" + secrets.token_hex(4)
        while dec_id in existing_ids:
            dec_id = "dec-" + secrets.token_hex(4)
        record = {
            "decision_id": dec_id, "proposal_id": proposal_id, "action": str(hit.get("action")),
            "title": str(hit.get("title")), "decision": decision,
            "reason": _clean_reason(reason, env), "decided_at": _iso(now),
            "argv": prepared if decision == "approved" else None,   # 거절 기록에는 명령을 남기지 않는다
            "status_after": decision,
        }
        if not dry_run:
            _save_decisions(root, decisions + [record])
        shown = public_proposal(hit)                                 # 화이트리스트만 — command/argv 원문 미포함
        shown["status"] = decision
        shown["decided_at"] = _iso(now)
        shown["decision_id"] = dec_id
        shown["has_command"] = prepared is not None if decision == "approved" else False
        return {"ok": True, "decision": dict(record), "proposal": shown,
                "prepared_argv": (prepared if decision == "approved" else None),
                "executed": False, "dry_run": bool(dry_run)}
    finally:
        if lock is not None:
            lock.release()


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
                     + (" · 준비된 명령 있음" if p.get("has_command") else " · 확인용(명령 없음)"))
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
            queue = list_queue(root, env)
            if as_json:
                pend = [public_proposal(p) | {"has_command": bool(p.get("has_command"))}
                        for p in queue["pending"]]                   # command/argv 문자열은 내보내지 않는다
                print(json.dumps({"pending_count": queue["pending_count"], "total": queue["total"],
                                  "pending": pend}, ensure_ascii=False))
            else:
                print(render_queue(queue))
            return 0
        if args.decisions:
            records = load_decisions(root, env)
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
