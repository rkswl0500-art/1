"""v28 — Natural-Language Korean Assistant Router & Action Proposals (결정적 · 로컬 · 유료 0).

  python -m debate.jarvis --chat "이번 주 출근 언제야?"
  python -m debate.jarvis --chat "신한카드 얼마나 더 써야 해?"
  python -m debate.jarvis --chat "기억해둬: 일요일 저녁에 장 본다" --chat-session me
  python -m debate.jarvis --chat "그거 마감 언제야?" --chat-session me
  python -m debate.jarvis --chat "내일 브리핑 미리 보내"

원칙
  - LLM 0 · 외부 호출 0: 정해진 키워드·패턴으로 의도를 고르고, 답은 기존 로컬 스냅샷·기억·함수에서만 만든다.
  - **확인 게이트 제안**: "보내/갱신/꺼줘" 같은 행동 요청은 실행하지 않고
    `proposal_id · action · impact · requires_approval: true · argv(구조화된 인자) · command(표시용)`
    구조의 제안만 만든다. 외부 전송·게시·결제는 자동 실행하지 않는다.
  - **쓰기 0 모드**: --dry-run 이거나 봇 읽기 전용 경로(persist=False)에서는 기억·세션·제안 파일을 만들지 않는다.
  - **상태 파일 보호**: 세션·제안 저장소는 v27 기억 저장소와 같은 정책 — archive.ensure_safe_out(무시된 경로만),
    심볼릭 링크·디렉터리 거부, 엄격한 JSON 스키마, 손상 시 저장 중단·원본 보존, FileLock 으로 읽기→수정→저장 보호.
  - **개인정보**: 세션에 남기는 입력은 절단 전 **전체 원문**을 pii_guard·토큰 규칙으로 검사해 민감하면 남기지 않는다.
    기억 검색 실패·삭제 실패 메시지에 검색어·입력 원문을 되풀이하지 않는다.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock

from . import archive, bot_commands, briefing, daily_digest, memory_store, shifts, signals, snapshots

KST = ZoneInfo("Asia/Seoul")
SESSION_DIR = "state/chat_sessions"
PROPOSALS_FILE = "state/proposals.jsonl"
SESSIONS_DIR = "state/chat_sessions"
MAX_TURNS = 20
MAX_TEXT_CHARS = 400
LOCK_TIMEOUT_S = 10.0
SESSION_ID_RE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9_-]{1,40}$")
PROPOSAL_ID_RE = re.compile(r"^prop-[0-9a-f]{8}$")
TOPICS = ("cards", "shifts", "signals", "memory_recall", "briefing", "status", "proposal", "remember")

NATURAL_INTENTS = ("remember", "memory_recall", "proposal", "shifts", "cards", "signals",
                   "briefing", "status", "help", "followup", "blocked")

HELP_EXAMPLES = (
    "이렇게 물어보세요:\n"
    "  · \"이번 주 출근 언제야?\" · \"다음 나이트 언제?\" · \"내일 뭐 있어?\"\n"
    "  · \"신한카드 얼마나 더 써야 해?\" · \"캐시백 현황\"\n"
    "  · \"엔화 지금 얼마야?\" · \"반도체 뉴스 있어?\"\n"
    "  · \"기억해둬: 일요일 저녁에 장 본다\" · \"내가 뭐 기억하라고 했지?\"\n"
    "  · \"내일 브리핑 미리 보내\" · \"알림 잠시 꺼줘\" (→ 확인 필요 제안만)"
)

_REMEMBER_RE = re.compile(r"^(?:기억해\s*둬|기억해|잊지\s*마|메모해\s*둬|메모해)(?:\s*[:：]\s*|\s+)(.*)$", re.S)
_CARD_WORDS = ("신한", "롯데", "삼성", "현대", "국민", "하나", "우리", "농협", "비씨")
_SHIFT_WORDS = ("근무", "출근", "퇴근", "교대", "오피스", "나이트", "스케줄", "데이")
_CARD_KW = ("카드", "캐시백", "실적", "한도", "고정비", "납부")
_SIGNAL_KW = ("환율", "엔화", "달러", "유로", "시그널", "반도체", "뉴스", "주식", "지수", "s.6088",
              "s6088", "정책", "금리")
_IMPERATIVE_RE = re.compile(r"(보내|발송|게시|전송|올려|예약|신청|결제|삭제|해지|켜줘|꺼줘|꺼\s*줘|꺼|중지|멈춰|갱신|업데이트|반영|최신화)")
_FOLLOWUP_RE = re.compile(r"^(그거|그건|그게|그것|그 카드|아까|방금|거기서|그럼|그러면|더 자세|자세히|또 뭐|그때)")
_PROPOSAL_KEYS = ("proposal_id", "action", "title", "impact", "requires_approval", "executed", "status",
                  "created_at")
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_./:=+@-]+$")


class RouterStateError(Exception):
    """세션·제안 저장소 손상·경로 문제 — 저장을 멈추고 원본을 보존한다(값은 메시지에 넣지 않는다)."""


class _SensitiveBlocked(Exception):
    """민감 입력 차단 후 처리기를 건너뛰기 위한 내부 신호(사용자에게는 이미 결과가 채워짐)."""


class ProposalSensitiveError(Exception):
    """제안 객체(제목·영향·argv 포함)에 개인정보·비밀값 모양이 있어 저장하지 않는다(종류만)."""

    def __init__(self, kinds: list[str]):
        super().__init__("제안에 민감한 값이 있어 저장하지 않았어요 (걸림: " + ", ".join(kinds) + ")")
        self.kinds = kinds


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _iso(when: datetime) -> str:
    return when.astimezone(KST).isoformat(timespec="seconds")


def _parse_now(raw) -> datetime | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("--chat-now 가 ISO 시각이 아닙니다") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _has(text: str, words) -> bool:
    low = text.casefold()
    return any(w.casefold() in low for w in words)


def _display_command(argv: list[str] | None) -> str | None:
    """argv → 표시용 문자열(PowerShell 안전: 공백·특수문자는 작은따옴표로 감싸고 ' 는 '' 로)."""
    if not argv:
        return None
    parts = []
    for arg in argv:
        arg = str(arg)
        if _SAFE_ARG_RE.fullmatch(arg):
            parts.append(arg)
        else:
            parts.append("'" + arg.replace("'", "''") + "'")
    return " ".join(parts)


# ── 경로·저장소 보호(동일 정책) ───────────────────────────────────────────────
def _check_state_path(path: Path) -> None:
    """ensure_safe_out(parent) · symlink · 디렉터리 거부 — v27 기억 저장소와 같은 정책."""
    try:
        memory_store._check_path(path)
        memory_store._check_lock_path(path.with_name(path.name + ".lock"))
    except memory_store.MemoryStoreError as exc:
        raise RouterStateError(str(exc).replace("기억 저장소", "상태 저장소")) from None


def _lock_for(path: Path) -> FileLock:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(str(path.with_name(path.name + ".lock")), timeout=LOCK_TIMEOUT_S)


# ── 세션 ──────────────────────────────────────────────────────────────────────
def _session_path(root: Path, session_id: str, env: dict | None = None) -> Path:
    sid = str(session_id or "")
    if not SESSION_ID_RE.fullmatch(sid):
        raise ValueError("--chat-session 은 영문 1자 이상 포함 영문·숫자·_- 1~40자만 허용합니다")
    if memory_store.sensitive_kinds(sid, env):
        raise ValueError("세션 ID 에 개인정보 모양이 있어 거부합니다")
    return Path(root) / SESSIONS_DIR / f"{sid}.json"


def _validate_session(data, session_id: str) -> dict:
    if not isinstance(data, dict):
        raise RouterStateError("세션 파일 손상 — 원본을 보존하고 중단합니다")
    if set(data) - {"id", "turns", "last_intent", "updated_at"} or data.get("id") != session_id:
        raise RouterStateError("세션 파일 스키마가 맞지 않습니다 — 원본을 보존하고 중단합니다")
    turns = data.get("turns")
    if not isinstance(turns, list) or len(turns) > MAX_TURNS:
        raise RouterStateError("세션 turns 형식 오류 — 원본을 보존하고 중단합니다")
    for turn in turns:
        if not isinstance(turn, dict) or set(turn) - {"at", "text", "intent", "redacted"}:
            raise RouterStateError("세션 turn 스키마 오류 — 원본을 보존하고 중단합니다")
        if not isinstance(turn.get("at"), str) or memory_store._parse_iso(turn["at"]) is None:
            raise RouterStateError("세션 turn 시각 형식 오류 — 원본을 보존하고 중단합니다")
        if turn.get("text") is not None and not isinstance(turn.get("text"), str):
            raise RouterStateError("세션 turn text 형식 오류 — 원본을 보존하고 중단합니다")
    if data.get("last_intent") is not None and data.get("last_intent") not in TOPICS:
        raise RouterStateError("세션 last_intent 값 오류 — 원본을 보존하고 중단합니다")
    if data.get("updated_at") is not None and memory_store._parse_iso(data["updated_at"]) is None:
        raise RouterStateError("세션 updated_at 형식 오류 — 원본을 보존하고 중단합니다")
    return data


def load_session(root: Path | str, session_id: str, env: dict | None = None) -> dict:
    """세션 읽기 — 파일이 없으면 새 세션, 손상·스키마 오류는 RouterStateError(원본 보존)."""
    path = _session_path(Path(root), session_id, env)
    _check_state_path(path)
    if not path.exists():
        return {"id": session_id, "turns": [], "last_intent": None, "updated_at": None}
    try:
        raw = path.read_text(encoding="utf8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        raise RouterStateError("세션 파일을 읽지 못했습니다 — 원본을 보존하고 중단합니다") from None
    return _validate_session(data, session_id)


def save_session(root: Path | str, session_id: str, data: dict, *, now: datetime,
                 env: dict | None = None) -> Path:
    path = _session_path(Path(root), session_id, env)
    _check_state_path(path)
    data = dict(data)
    data["id"] = session_id
    data["updated_at"] = _iso(now)
    data["turns"] = list(data.get("turns") or [])[-MAX_TURNS:]
    _validate_session(data, session_id)
    archive._atomic_text(path, json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")
    return path


# ── 제안(확인 게이트) ─────────────────────────────────────────────────────────
def proposals_path(root: Path | str) -> Path:
    return Path(root) / PROPOSALS_FILE


def _validate_proposals(data) -> list[dict]:
    if not isinstance(data, list):
        raise RouterStateError("제안 저장소 손상(목록 아님) — 원본을 보존하고 중단합니다")
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            raise RouterStateError("제안 저장소 손상 — 원본을 보존하고 중단합니다")
        if any(k not in item for k in _PROPOSAL_KEYS):
            raise RouterStateError("제안 저장소 스키마 오류 — 원본을 보존하고 중단합니다")
        pid = item.get("proposal_id")
        if not isinstance(pid, str) or not PROPOSAL_ID_RE.fullmatch(pid) or pid in seen:
            raise RouterStateError("제안 저장소 proposal_id 오류 — 원본을 보존하고 중단합니다")
        seen.add(pid)
        if item.get("requires_approval") is not True or item.get("executed") is not False:
            raise RouterStateError("제안 저장소 상태 값 오류 — 원본을 보존하고 중단합니다")
        if memory_store._parse_iso(item.get("created_at")) is None:
            raise RouterStateError("제안 저장소 시각 형식 오류 — 원본을 보존하고 중단합니다")
        if item.get("argv") is not None and (not isinstance(item["argv"], list)
                                             or not all(isinstance(a, str) for a in item["argv"])):
            raise RouterStateError("제안 저장소 argv 형식 오류 — 원본을 보존하고 중단합니다")
    return data


def load_proposals(root: Path | str) -> list[dict]:
    """제안 목록 엄격 읽기 — 없으면 [], 손상·스키마 오류는 RouterStateError(원본 보존)."""
    path = proposals_path(root)
    _check_state_path(path)
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        raise RouterStateError("제안 저장소를 읽지 못했습니다 — 원본을 보존하고 중단합니다") from None
    return _validate_proposals(data)


def _safe_argv(argv: list[str] | None, env: dict | None) -> list[str] | None:
    if argv is None:
        return None
    vals = [str(a) for a in argv]
    for val in vals:
        if memory_store.sensitive_kinds(val, env):
            return None
    return vals


def make_proposal(root: Path | str, *, action: str, title: str, impact: str, argv: list[str] | None,
                  now: datetime, env: dict | None = None, source: str = "chat",
                  extra: dict | None = None, persist: bool = True, dry_run: bool = False) -> dict:
    """확인 필요 제안 — 실행은 절대 하지 않는다(제안 구조만 만들고 0600 으로 저장).

    쓰기 모드(persist and not dry_run)에서만 파일에 남긴다. 저장소가 손상됐으면 RouterStateError.
    """
    safe_argv = _safe_argv(argv, env)
    proposal = {
        "proposal_id": "prop-" + secrets.token_hex(4),
        "action": action,
        "title": title,
        "impact": impact,
        "requires_approval": True,
        "executed": False,
        "status": "pending_approval",
        "argv": safe_argv,
        "command": _display_command(safe_argv),
        "created_at": _iso(now),
        "source": source,
    }
    if extra:
        proposal.update(extra)
    kinds = memory_store.sensitive_kinds(json.dumps(proposal, ensure_ascii=False), env)
    if kinds:
        raise ProposalSensitiveError(kinds)
    if persist and not dry_run:
        path = proposals_path(root)
        _check_state_path(path)
        with _lock_for(path):
            existing = load_proposals(root)                 # 손상이면 여기서 중단(원본 보존)
            existing.append(proposal)
            archive._atomic_text(path, json.dumps(existing[-200:], ensure_ascii=False, indent=1) + "\n")
    return proposal


def render_proposal(proposal: dict) -> str:
    lines = [f"[확인 필요 · 실행 안 함] {proposal['title']}",
             f"· 영향: {proposal['impact']}",
             f"· 제안 ID: {proposal['proposal_id']} · 상태: 승인 대기(pending_approval)"]
    if proposal.get("command"):
        lines.append(f"· 승인 후 직접 실행할 명령: {proposal['command']}")
    else:
        lines.append("· 명령: 입력이 더 필요해 지금은 만들지 않았어요")
    if proposal.get("missing_inputs"):
        lines.append("· 빠진 입력: " + ", ".join(proposal["missing_inputs"]))
    return "\n".join(lines)


# ── 의도별 답 ─────────────────────────────────────────────────────────────────
def _shifts_answer(text: str, ctx: dict) -> str:
    now = ctx["now"]
    rows = ctx.get("calendar_rows")
    if rows is None:
        return bot_commands.answer("근무", ctx)["reply"]
    plan = shifts.plan(rows, now)
    lines: list[str] = []
    if "나이트" in text:
        upcoming = [s for s in plan["shifts"] if s["kind"] == "나이트" and s["end"] > now]
        if upcoming:
            lines.append(f"다음 나이트: {shifts._shift_line(upcoming[0])}")
            if plan.get("next") and plan["next"]["kind"] == "나이트":
                lines.append(f"출근까지 {shifts._when(plan['starts_in_min'] or 0)}")
        else:
            lines.append("예정된 나이트 근무는 없어요.")
    elif "이번 주" in text or "주간" in text:
        week = plan["week"]
        lines.append(f"이번 주 근무 ({shifts.WEEK_DAYS}일):")
        lines += [f"  · {shifts._shift_line(s)}" for s in week] or ["  · 예정된 근무 없음"]
    elif "내일" in text:
        target = (now + timedelta(days=1)).date()
        items = [s for s in plan["shifts"] if s["start"].date() <= target <= s["end"].date()]
        lines.append(f"내일({target:%m/%d}) 근무:")
        lines += [f"  · {shifts._shift_line(s)}" for s in items] or ["  · 근무 없음"]
        events = []
        for start, end, title, shift, _row in briefing.schedule(rows):
            if shift or not (start.date() <= target <= end.date()):
                continue
            if start.hour == 0 and end.hour == 0:
                events.append(f"  · 종일 · {title}")
            else:
                events.append(f"  · {start:%H:%M}~{end:%H:%M} · {title}")
        lines += events
    elif "다음" in text or "언제" in text:
        if plan.get("current"):
            lines.append("지금: " + shifts._shift_line(plan["current"]))
        if plan.get("next"):
            lines.append(f"다음 근무: {shifts._shift_line(plan['next'])} · 출근까지 {shifts._when(plan['starts_in_min'] or 0)}")
        elif not lines:
            lines.append("예정된 근무 없음")
    else:
        return bot_commands.answer("근무", ctx)["reply"]
    lines.append(f"(기준 {now:%m/%d %H:%M} KST · 나이트 로깅 08:00 → 실제 20:00 출근 보정)")
    return "\n".join(lines)


def _cards_answer(text: str, ctx: dict) -> str:
    base = bot_commands.answer("카드", ctx)["reply"]
    named = [w for w in _CARD_WORDS if w in text]
    if not named:
        return base
    kept = [ln for ln in base.splitlines() if any(w in ln for w in named)]
    if not kept:
        return base + "\n(요청하신 카드 이름이 스냅샷에 없어요)"
    return "\n".join(kept)


def _signals_answer(text: str, ctx: dict) -> str:
    now, env = ctx["now"], ctx["env"]
    if ctx.get("signals_error") or ctx.get("signals") is None:
        return bot_commands.answer("시그널", ctx)["reply"]
    try:
        usable = signals.usable_signals(ctx["signals"], now=now, env=env)
    except signals.SignalError:
        return bot_commands.answer("시그널", ctx)["reply"]
    kws: list[str] = []
    low = text.casefold()
    if _has(low, ("엔화", "엔 ", "jpy")):
        kws += ["엔", "jpy"]
    if _has(low, ("달러", "환율", "원달러", "usd")):
        kws += ["usd", "달러", "환율", "krw"]
    if "반도체" in low:
        kws += ["반도체"]
    if "s.6088" in low or "s6088" in low:
        kws += ["s.6088", "s6088"]
    if _has(low, ("금리", "정책")):
        kws += ["금리", "정책"]
    lines = [f"시그널 — 기준 {now:%m/%d %H:%M} KST"]
    if not usable:
        lines.append("- 지금 쓸 수 있는(신선하고 검증된) 시그널이 없어요.")
        return "\n".join(lines)
    rendered = [(signals.safe_signal_line(rec, env=env), rec) for rec in usable]
    if kws:
        matched = [ln for ln, _rec in rendered if any(k in ln.casefold() for k in kws)]
    else:
        matched = [ln for ln, _rec in rendered]
    if not matched:
        lines.append("- 요청하신 항목의 신선한 시그널은 없어요.")
        lines += [f"  · {ln}" for ln, _ in rendered[:3]]
    else:
        lines.append(f"- 신선·검증 {len(usable)}건 중 {len(matched)}건")
        lines += [f"  · {ln}" for ln in matched[:6]]
    lines.append("(형식·신선도 검증만 통과 — 출처 내용의 사실 검증은 아님)")
    return "\n".join(lines)


def _remember_tag(note: str) -> str:
    if _has(note, ("근무", "출근", "나이트", "교대", "수면", "퇴근")):
        return "shift"
    if _has(note, ("선호", "좋아", "싫어", "편해", "선호해")):
        return "pref"
    if _has(note, ("결정", "하기로", "안 하기로", "말기로", "채택")):
        return "decision"
    return "fact"


def _memory_recall_answer(text: str, store: memory_store.MemoryStore, now: datetime,
                          env: dict | None = None) -> str:
    # 검색어(원문 또는 정리된 말)에 민감한 값이 있으면 **검색 자체를 거부**한다 — 빈 검색어로 바꿔 전체 목록을 보여 주지 않는다
    if memory_store.sensitive_kinds(text, env):
        return "검색어에 민감한 값이 있어 기억을 검색하지 않았어요 — 저장된 기억은 그대로예요."
    query = text
    for word in ("내가", "뭐라고", "기억하라고", "기억해둔", "기억해 둔", "기억", "메모", "했지", "보여줘", "보여",
                 "알려줘", "알려", "목록", "정리", "요약", "아까", "정한", "거", "있어", "있나", "뭐", "해둬", "?"):
        query = query.replace(word, " ")
    query = re.sub(r"\s+", " ", query).strip()
    if query and not memory_store.validate_note(query, env)["ok"]:
        return "검색어에 민감한 값이 있어 기억을 검색하지 않았어요 — 저장된 기억은 그대로예요."
    hits = store.recall(query, now=now, limit=8) if query else store.recall("", now=now, limit=8)
    if not hits:
        return ("기억하고 있는 게 없어요. \"기억해둬: 내용\" 으로 저장할 수 있어요."
                if not query else "그런 기억은 없어요.")          # 검색어 원문 미출력
    lines = [f"기억하고 있는 것 — {len(hits)}개"]
    lines += [" · " + memory_store.format_record(rec) for rec in hits]
    return "\n".join(lines)


def _next_brief_time(now: datetime, text: str) -> datetime:
    seven = now.replace(hour=7, minute=0, second=0, microsecond=0)
    if "내일" in text or seven <= now:
        return seven + timedelta(days=1)
    return seven


def _snapshot_dir(root: Path, env: dict) -> Path:
    snap = Path((env.get("DIGEST_SNAPSHOT_DIR") or "state/snapshots").strip())
    return snap if snap.is_absolute() else root / snap


def _snapshot_file_ok(kind: str, path: Path, now: datetime) -> bool:
    """브리핑 입력 스냅샷이 그 종류의 엄격 스키마를 통과하는지 검사한다(실패한 파일은 인자로 넣지 않는다)."""
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        if kind == "calendar":
            snapshots.validate_calendar(data, now=now)
        elif kind == "cards":
            snapshots.validate_cards(data, now=now)
        elif kind == "budget":
            snapshots.validate_budget(data, now=now)
        return True
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError,
            snapshots.SnapshotError, daily_digest.DigestInputError):
        return False


def _briefing_proposal(root: Path, ctx: dict, text: str, now: datetime, *, persist: bool, dry_run: bool) -> dict:
    root = Path(root)
    target = _next_brief_time(now, text)
    argv = ["python", "-m", "debate.jarvis", "--digest", "--dry-run", "--digest-now", _iso(target)]
    missing: list[str] = []
    snap_dir = _snapshot_dir(root, ctx.get("env") or {})
    candidates = (("calendar", snap_dir / "calendar.json", ["--digest-calendar"]),
                  ("cards", snap_dir / "cards.json", ["--digest-cards"]),
                  ("budget", root / "state" / "budget.json", ["--digest-budget"]))
    for kind, path, flags in candidates:
        if path.is_file() and _snapshot_file_ok(kind, path, now):
            argv += flags + [str(path)]
        else:
            missing.append(f"{kind}_snapshot")
    sample_note = (" 빠진 입력(" + ", ".join(missing) + ")은 dry-run 에서 샘플 데이터로 대신합니다 — "
                   "실제 스냅샷 값이 아니에요." if missing else
                   " 실제 스냅샷 파일(state/snapshots·state/budget.json)로 조립합니다.")
    impact = ("통합 브리핑을 로컬에서 조립해 화면에만 보여 줍니다(dry-run · 파일 쓰기 0 · Slack 게시 0 · 유료 0)."
              + sample_note)
    return make_proposal(root, action="briefing_preview", title=f"브리핑 미리보기 ({target:%m/%d %H:%M})",
                         impact=impact, argv=argv, now=now, env=ctx.get("env"), source="chat",
                         extra={"missing_inputs": missing} if missing else None,
                         persist=persist, dry_run=dry_run)


def _card_fresh(card: dict, snap: dict, now: datetime) -> bool:
    """항목 observed_at 우선(없으면 스냅샷 as_of)으로 그 카드의 관측 나이를 따진다 — 48시간 초과/미상은 오래됨."""
    ts = memory_store._parse_iso(card.get("observed_at")) or memory_store._parse_iso(snap.get("as_of"))
    if ts is None:
        return False
    age_h = (now - ts).total_seconds() / 3600
    return 0 <= age_h <= bot_commands.CARD_STALE_HOURS


_CARD_GENERIC_TOKENS = {"카드", "실적", "갱신", "갱신해", "갱신해줘", "업데이트", "업데이트해", "최신화", "최신화해",
                         "반영", "반영해", "바꿔", "바꿔줘", "넣어", "넣어줘", "해줘", "해", "줘", "원", "목표", "목표액",
                         "사용", "사용액", "한도", "금액", "좀", "으로", "로", "를", "을", "은", "는", "이", "가",
                         "총", "지금까지", "까지"}
_NEGATIVE_AMOUNT_RE = re.compile(r"(?<!\d)[-−]\s*\d[\d,]{2,}")
_DELTA_RE = re.compile(r"(추가|증액|증가|더\s*썼|더\s*쓴|더\s*쓰|늘렸|늘어)")
_NON_WON_UNIT_RE = re.compile(r"\d[\d,]*\s*(?:만원|천원|만|천|k|K)(?![A-Za-z0-9가-힣])")


def _name_tokens(name: str, brand_words) -> set[str]:
    rest = name
    for w in brand_words:
        rest = rest.replace(w, " ")
    toks = [x for x in re.split(r"[^0-9A-Za-z가-힣.]+", rest) if x]
    return {x.casefold() for x in toks if x.casefold() not in _CARD_GENERIC_TOKENS}


def _text_qualifiers(text: str, brand_words) -> set[str]:
    """요청 문장에서 브랜드·일반어·숫자를 뺀 나머지 꾸밈 토큰(예: '신한카드 B' 의 B)."""
    rest = text
    for w in brand_words:
        rest = rest.replace(w, " ")
    rest = re.sub(r"[0-9][0-9,]*", " ", rest)
    toks = [x for x in re.split(r"[^0-9A-Za-z가-힣.]+", rest) if x]
    return {x.casefold() for x in toks if x.casefold() not in _CARD_GENERIC_TOKENS}


def _alias_exact_in(name: str, text: str) -> bool:
    """별칭이 문장에 **토큰 경계 그대로** 들어 있는지 — '신한카드 A' 가 '신한카드 ABC' 에 안 걸리게."""
    pat = r"(?<![0-9A-Za-z가-힣])" + re.escape(str(name).casefold()) + r"(?![0-9A-Za-z가-힣])"
    return re.search(pat, text.casefold()) is not None


def _pick_card(cards: list[dict], text: str) -> tuple[dict | None, str, list[str]]:
    """요청 문장에서 카드를 **정확히** 고른다 — 부분 일치 금지, 모호하면 (None, 이유, 후보/요청 이름들)."""
    named = [w for w in _CARD_WORDS if w in text]
    if named:
        cands = [c for c in cards if any(w in str(c["name"]) for w in named)]
        if not cands:
            return None, "not_found", named
        full = [c for c in cands if _alias_exact_in(str(c["name"]), text)]
        if len(full) == 1:
            return full[0], "ok", named
        qualifiers = _text_qualifiers(text, named)
        if qualifiers:
            # 브랜드 외 꾸밈 토큰은 카드 이름 토큰과 **정확히 같을 때만** 일치(부분 일치 금지)
            hits = [c for c in cands if qualifiers <= _name_tokens(str(c["name"]), named)
                    or (_name_tokens(str(c["name"]), named) & qualifiers)]
            if len(hits) == 1:
                return hits[0], "ok", named
            if not hits:
                return None, "not_found", sorted(qualifiers)
            return None, "ambiguous", [str(c["name"]) for c in hits]
        if len(cands) == 1:
            return cands[0], "ok", named
        return None, "ambiguous", [str(c["name"]) for c in cands]
    if len(cards) == 1:
        return cards[0], "ok", named
    return None, ("ambiguous" if cards else "empty"), [str(c.get("name")) for c in cards]


def _parse_amounts(text: str) -> tuple[int | None, int | None, bool, str | None]:
    """사용액·목표액 — 라벨(사용/쓴/spent · 목표/한도/target) 우선, 라벨 없는 숫자는 **정확히 한 개**일 때만 사용액.

    허용된 금액 문법만 받는다: 원 단위 정수(쉼표 허용). 그 밖(음수·만원·증분·남는 숫자·충돌)은 error 로 보류(fail-closed).
    반환: (spent, target, positional, error).
    """
    if _NEGATIVE_AMOUNT_RE.search(text):
        return None, None, False, "음수 금액은 해석하지 않아요"
    if _NON_WON_UNIT_RE.search(text):
        return None, None, False, "만원·천원 같은 단위는 해석하지 않아요 — 원 단위 숫자로 말해 주세요"
    if _DELTA_RE.search(text):
        return None, None, False, "'추가 반영' 같은 증분 금액은 지원하지 않아요 — 총 사용액을 알려 주세요"
    spent = target = None
    spent_values: list[int] = []
    target_values: list[int] = []
    spans: list[tuple[int, int]] = []
    for m in re.finditer(r"(?:사용(?:액)?|쓴|썼|쓰고|spent)\s*[:=]?\s*([0-9][0-9,]{2,})\s*(원)?(?![0-9A-Za-z가-힣,])",
                         text, re.I):
        spent_values.append(int(m.group(1).replace(",", "")))
        spans.append(m.span())
    for m in re.finditer(r"(?:목표(?:액)?|한도|target)\s*[:=]?\s*([0-9][0-9,]{2,})\s*(원)?(?![0-9A-Za-z가-힣,])",
                         text, re.I):
        target_values.append(int(m.group(1).replace(",", "")))
        spans.append(m.span())
    if len(set(spent_values)) > 1 or len(set(target_values)) > 1:
        return None, None, False, "같은 항목에 서로 다른 금액이 여러 번 나왔어요"
    if spent_values:
        spent = spent_values[0]
    if target_values:
        target = target_values[0]
    unlabeled: list[int] = []
    for m in re.finditer(r"(?<!\d)(\d{1,3}(?:,\d{3})+|\d{3,})\s*(원)?(?!\d)", text):
        if any(a <= m.start() < b for a, b in spans):
            continue
        val = int(m.group(1).replace(",", ""))
        unlabeled.append(val)
    positional = False
    if spent is None and target is None:
        if len(unlabeled) == 1:
            spent, positional = unlabeled[0], True
        elif len(unlabeled) == 2:
            if unlabeled[0] == unlabeled[1]:
                return None, None, False, "같은 숫자가 두 번 나왔어요"
            spent, target, positional = unlabeled[0], unlabeled[1], True
        elif len(unlabeled) > 2:
            return None, None, False, "숫자가 너무 많아 사용액·목표액을 구분하지 못했어요"
    elif spent is None:
        if len(unlabeled) == 1:
            spent, positional = unlabeled[0], True
        elif unlabeled:
            return None, None, False, "라벨 없는 숫자가 남아 사용액을 확정하지 못했어요"
    elif target is None:
        if len(unlabeled) == 1:
            target, positional = unlabeled[0], True
        elif unlabeled:
            return None, None, False, "라벨 없는 숫자가 남아 목표액을 확정하지 못했어요"
    elif unlabeled:
        return None, None, False, "해석하지 못한 숫자가 더 있어 보류했어요"
    if spent is not None and target is not None and spent == target:
        return None, None, False, "사용액과 목표액이 같아 해석을 보류했어요"
    return spent, target, positional, None


def _card_proposal(root: Path, ctx: dict, text: str, now: datetime, *, persist: bool, dry_run: bool) -> dict:
    snap = ctx.get("cards") if isinstance(ctx.get("cards"), dict) else None
    cards = [c for c in (snap or {}).get("cards", []) if isinstance(c, dict) and c.get("name")]
    card, status, detail = _pick_card(cards, text)
    if card is None:
        if status == "not_found":
            title = f"카드 실적 갱신 — {'/'.join(detail)} 카드를 스냅샷에서 찾지 못함"
            impact = "스냅샷에 정확히 맞는 카드가 없어 다른 카드로 대신 제안하지 않았어요. 카드 이름을 확인하거나 스냅샷을 먼저 갱신해 주세요(외부 전송 0)."
        elif status == "empty":
            title = "카드 실적 갱신 — 카드 스냅샷이 없어 카드를 알 수 없음"
            impact = "카드 스냅샷에 카드가 없어 어느 카드인지 제안하지 않았어요(외부 전송 0)."
        else:
            names = ", ".join(detail) if detail else "여러 장"
            title = "카드 실적 갱신 — 어느 카드인지 알려 주세요"
            impact = f"후보: {names}. 카드 이름을 정확히 함께 말해 주세요 — 모호하면 다른 카드로 대신 제안하지 않아요(외부 전송 0)."
        return make_proposal(root, action="card_update", title=title, impact=impact, argv=None, now=now,
                             env=ctx.get("env"), source="chat", extra={"missing_inputs": ["card_alias"]},
                             persist=persist, dry_run=dry_run)
    alias = str(card["name"])
    fresh = bool(snap) and _card_fresh(card, snap, now)
    spent, target, positional, amount_error = _parse_amounts(text)
    if amount_error:
        return make_proposal(
            root, action="card_update", title=f"{alias} 실적 갱신 — 금액 해석 보류",
            impact=(f"금액을 확실히 해석하지 못해 명령을 만들지 않았어요: {amount_error}. "
                    "총 사용액을 분명히 말해 주세요 — 예: \"신한카드 실적 갱신해 사용 260000원 목표 300000원\" "
                    "(외부 전송 0)."),
            argv=None, now=now, env=ctx.get("env"), source="chat",
            extra={"missing_inputs": ["spent", "target"]}, persist=persist, dry_run=dry_run)
    missing: list[str] = []
    if not fresh:
        missing.append("fresh_observation")
    if spent is None:
        missing.append("spent")
    if target is None and fresh and card.get("target") is not None:
        target = card.get("target")
    if target is None:
        missing.append("target")
    # v28 정책 — 카드 갱신은 **확인용 제안까지만** 만든다. 자연어에서 실행 명령(argv/command)은 만들지 않는다.
    preview = {"card_alias": alias, "spent": spent, "target": target, "fresh": fresh}
    parts = []
    if spent is not None or target is not None or fresh:
        bits = [f"카드 '{alias}'"]
        if spent is not None:
            bits.append(f"사용액 {int(spent):,}원")
        if target is not None:
            bits.append(f"목표액 {int(target):,}원")
        if fresh:
            for key, label in (("rate", "캐시백 비율"), ("cap", "한도"), ("deadline", "마감일")):
                if card.get(key) is not None:
                    bits.append(f"{label} {card[key]}")
        parts.append("실적 갱신 확인용 제안 — " + " · ".join(bits) + ".")
    if not fresh:
        parts.append("이 카드의 관측이 오래됐거나 없어서(신선도 확인 불가) 확인이 필요해요 — 새 관측값으로 스냅샷을 먼저 채워 주세요.")
    if "spent" in missing:
        parts.append("실제 사용액이 빠졌어요(예: \"신한카드 실적 갱신해 260000원\").")
    if "target" in missing:
        parts.append("목표액도 필요해요(예: \"목표 300000원 사용 260000원\").")
    if positional and spent is not None and target is not None and "목표" not in text and "사용" not in text:
        parts.append("라벨 없는 숫자 2개는 순서대로 사용액·목표액으로 읽었어요 — 다르면 '목표 300000원 사용 260000원'처럼 말해 주세요.")
    parts.append("v28 은 확인용 제안까지만 만들고 실행 명령은 만들지 않아요 — 승인 뒤 후속 버전(승인 큐)에서 명령을 준비합니다(외부 전송 0 · 유료 0).")
    return make_proposal(root, action="card_update",
                         title=f"{alias} 실적 갱신 확인 제안" + (" — 확인 필요" if missing else ""),
                         impact=" ".join(parts), argv=None, now=now, env=ctx.get("env"), source="chat",
                         extra={"missing_inputs": missing, "preview": preview},
                         persist=persist, dry_run=dry_run)


def _snooze_proposal(root: Path, ctx: dict, text: str, now: datetime, *, persist: bool,
                     dry_run: bool) -> dict:
    m = re.search(r"(\d+)\s*(분|시간)", text)
    minutes = 60
    if m:
        minutes = int(m.group(1)) * (60 if m.group(2) == "시간" else 1)
    minutes = max(1, min(minutes, 24 * 60))
    hours = round(minutes / 60, 2)
    note = f"알림 일시중지 {minutes}분"
    argv = ["python", "-m", "debate.jarvis", "--remember", note, "--tag", "shift",
            "--ttl-hours", str(hours), "--memory-now", _iso(now)]
    impact = (f"기억 저장소(state/memory.jsonl)에 '{note}' TTL {hours}시간 메모를 기록합니다. "
              "이 메모는 알림 발송 자체를 끄지 않아요 — 상황 인지 브리핑(v29)이 이 메모를 읽어 비긴급 알림을 보류합니다. "
              "외부 게시·전송 0.")
    return make_proposal(root, action="snooze_alerts", title=f"알림 일시중지 메모 저장 ({minutes}분)",
                         impact=impact, argv=argv, now=now, env=ctx.get("env"), source="chat",
                         extra={"minutes": minutes}, persist=persist, dry_run=dry_run)


# ── 라우터 본체 ───────────────────────────────────────────────────────────────
def _classify(text: str) -> str:
    if _REMEMBER_RE.match(text):
        return "remember"
    if _has(text, ("알림", "조용", "방해", "시끄")) and re.search(r"(꺼|중지|멈춰|조용히|잠깐|잠시)", text) \
            and not text.endswith("?"):
        return "proposal"
    if "브리핑" in text and re.search(r"(미리|보내|발송|예약|준비)", text):
        return "proposal"
    if "카드" in text and re.search(r"(갱신|업데이트|반영|최신화|바꿔|넣어)", text):
        return "proposal"
    if _has(text, ("기억", "메모")) and re.search(r"(뭐|했지|보여|목록|있어|있나|알려|정리|요약|아까)", text):
        return "memory_recall"
    if _has(text, _CARD_KW):
        return "cards"
    if _has(text, _SHIFT_WORDS) or "내일 뭐" in text or "일정" in text:
        return "shifts"
    if _has(text, _SIGNAL_KW):
        return "signals"
    if "브리핑" in text or "요약" in text:
        return "briefing"
    if _has(text, ("상태", "어때", "어떻게 돼", "어떻게돼", "점검")):
        return "status"
    if _has(text, ("도와줘", "도움", "뭐 할 수", "뭘 할 수", "명령어", "기능", "사용법")):
        return "help"
    return "unknown"


def chat(text: str, *, root: Path | str, env: dict | None = None, ctx: dict | None = None,
         now: datetime | None = None, session_id: str | None = None, store: memory_store.MemoryStore | None = None,
         persist: bool = True, dry_run: bool = False, source: str = "chat") -> dict:
    """자연어 한 문장 → 결정적 의도·답·(필요하면) 확인 대기 제안.

    persist=False(읽기 전용 봇 경로) 또는 dry_run=True 면 기억·세션·제안 파일을 **하나도** 쓰지 않는다.
    """
    root = Path(root)
    env = dict(env or {})
    full = _clean(text)
    result: dict = {"ok": True, "intent": "unknown", "matched": False, "reply": "", "proposal": None,
                    "warnings": [], "session_id": session_id, "dry_run": bool(dry_run), "wrote": False}
    if not full:
        result["reply"] = "무엇을 도와드릴까요?\n" + HELP_EXAMPLES
        return result
    allow_write = bool(persist and not dry_run)
    # 세션에 남길지 판단 — 절단 전 **전체 원문**을 검사한다
    sensitive = bool(memory_store.sensitive_kinds(full, env))
    raw = full[:MAX_TEXT_CHARS]
    if ctx is None:
        ctx = bot_commands.load_context(root, env, now=now)
    when = _kst(now or ctx.get("now"))
    ctx = dict(ctx)
    ctx["now"] = when
    store = store or memory_store.MemoryStore(root, env)

    session = None
    session_lock = None
    try:
        if session_id:
            spath = _session_path(root, session_id, env)      # ID 형식·PII 검사(env DENYLIST 포함)
            _check_state_path(spath)                          # 잠금 파일 열기 전에 경로 검사(심링크 거부)
            if allow_write:
                session_lock = _lock_for(spath)
                session_lock.acquire()                         # 잠금 획득 → 재검사 → 읽기 → 수정 → 저장 → 해제
                _check_state_path(spath)
            session = load_session(root, session_id, env)     # 손상이면 RouterStateError → 아래 except
        intent = _classify(raw)
        if intent == "unknown" and session and session.get("last_intent") and _FOLLOWUP_RE.match(raw):
            prev = session["last_intent"]
            if prev in ("cards", "shifts", "signals", "memory_recall", "briefing", "status"):
                intent = "followup"
                result["resolved_intent"] = prev
        if sensitive:
            # 절단 전 전체 입력에 민감 값이 있으면 기억 저장·검색·제안 처리를 **시작 전에** 차단한다
            kinds = memory_store.sensitive_kinds(full, env)
            if intent == "memory_recall":
                reply = "검색어에 민감한 값이 있어 기억을 검색하지 않았어요 — 저장된 기억은 그대로예요."
            else:
                reply = f"입력에 민감한 값 모양이 있어 처리하지 않았어요 (걸림: {', '.join(kinds)})."
            keep_intent = intent if intent in ("memory_recall", "remember", "proposal") else "blocked"
            result.update(intent=keep_intent, matched=True, ok=False, reply=reply)
            intent = keep_intent
        try:
            if sensitive:
                raise _SensitiveBlocked()
            if intent == "remember":
                m = _REMEMBER_RE.match(raw)
                note = (m.group(1) if m else "").strip().strip("\"'")
                if not note:
                    result.update(intent="remember", matched=True,
                                  reply="무엇을 기억할까요? 예: 기억해둬: 일요일 저녁에 장 본다")
                else:
                    tag = _remember_tag(note)
                    res = store.remember(note, tag, source="chat", now=when, dry_run=not allow_write)
                    if not res["ok"]:
                        kinds = ", ".join(res.get("kinds") or [])
                        tail = f" (걸림: {kinds})" if kinds else ""
                        result.update(intent="remember", matched=True, ok=False,
                                      reply=f"그 내용은 저장하지 않았어요 — {res.get('error')}{tail}")
                    elif not persist:
                        result.update(intent="remember", matched=True,
                                      reply="봇 경로는 읽기 전용이라 기억을 저장하지 않았어요 — "
                                            "--chat 또는 --remember 로 저장할 수 있어요.")
                    else:
                        verb = "이미 기억하고 있어요(합침)" if res.get("deduped") else "기억해 둘게요"
                        if dry_run:
                            verb = "[미리보기 · 저장 안 함] " + verb
                        result.update(intent="remember", matched=True,
                                      reply=f"{verb} — [{memory_store.TAG_LABELS[tag]}] "
                                            f"{res['record']['note']} ({res['record']['id']})")
            elif intent == "memory_recall":
                result.update(intent="memory_recall", matched=True,
                              reply=_memory_recall_answer(raw, store, when, env))
            elif intent == "proposal":
                if _has(raw, ("알림", "조용", "방해", "시끄")):
                    proposal = _snooze_proposal(root, ctx, raw, when, persist=persist, dry_run=dry_run)
                elif "브리핑" in raw:
                    proposal = _briefing_proposal(root, ctx, raw, when, persist=persist, dry_run=dry_run)
                else:
                    proposal = _card_proposal(root, ctx, raw, when, persist=persist, dry_run=dry_run)
                result.update(intent="proposal", matched=True, proposal=proposal,
                              reply="바로 실행하지 않았어요. 아래 제안을 확인한 뒤 승인해 주세요.\n"
                                    + render_proposal(proposal))
            elif intent == "cards":
                result.update(intent="cards", matched=True, reply=_cards_answer(raw, ctx))
            elif intent == "shifts":
                result.update(intent="shifts", matched=True, reply=_shifts_answer(raw, ctx))
            elif intent == "signals":
                result.update(intent="signals", matched=True, reply=_signals_answer(raw, ctx))
            elif intent == "briefing":
                result.update(intent="briefing", matched=True, reply=bot_commands.answer("브리핑", ctx)["reply"])
            elif intent == "status":
                result.update(intent="status", matched=True, reply=bot_commands.answer("상태", ctx)["reply"])
            elif intent == "help":
                result.update(intent="help", matched=True,
                              reply="자비스입니다. 읽기 전용으로 답하고, 행동은 확인 제안으로만 만들어요.\n" + HELP_EXAMPLES)
            elif intent == "followup":
                prev = result.get("resolved_intent")
                if prev == "cards":
                    reply = bot_commands.answer("카드", ctx)["reply"]
                elif prev == "shifts":
                    reply = _shifts_answer(raw, ctx)
                elif prev == "signals":
                    reply = _signals_answer(raw, ctx)
                elif prev == "memory_recall":
                    reply = _memory_recall_answer(raw, store, when, env)
                elif prev == "briefing":
                    reply = bot_commands.answer("브리핑", ctx)["reply"]
                else:
                    reply = bot_commands.answer("상태", ctx)["reply"]
                result.update(intent=f"followup:{prev}", matched=True, reply="(이어서) " + reply)
            else:
                if _IMPERATIVE_RE.search(raw) and not raw.endswith("?"):
                    result.update(intent="blocked", matched=True,
                                  reply=("외부로 나가는 일(전송·게시·결제·예약)은 제가 앞서 실행하지 않아요. "
                                         "무엇을 할지 확인 제안으로 정리해 드릴게요 — 브리핑 미리보기, 카드 실적 갱신, "
                                         "알림 일시중지 메모 저장 중 하나면 그대로 말해 주세요."))
                else:
                    result["reply"] = "잘 알아듣지 못했어요.\n" + HELP_EXAMPLES
        except _SensitiveBlocked:
            pass
        except (ValueError, KeyError, TypeError, signals.SignalError, memory_store.MemoryStoreError) as exc:
            result.update(ok=False, intent=intent, matched=True,
                          reply=f"처리 중 데이터 문제가 있어요 ({type(exc).__name__}) — 스냅샷·기억 저장소를 확인해 주세요.",
                          warnings=[f"{intent}: {type(exc).__name__}"])

        primary = result["intent"].split(":")[0]
        if session is not None and allow_write and primary not in ("unknown", "help", "blocked") and not sensitive:
            topic = result.get("resolved_intent") if intent == "followup" else primary
            if topic in TOPICS:
                session["last_intent"] = topic
            turn = {"at": _iso(when), "intent": result["intent"]}
            if intent == "remember" and not result.get("ok", True):
                turn["text"] = None
                turn["redacted"] = True
            else:
                turn["text"] = raw[:200]
            session["turns"] = list(session.get("turns") or []) + [turn]
            save_session(root, session_id, session, now=when, env=env)
            result["wrote"] = True
        elif session is not None and allow_write and sensitive:
            # 민감 입력은 세션에 원문을 남기지 않되, 거부 사실은 redacted turn 으로만 기록
            session["turns"] = list(session.get("turns") or []) + [
                {"at": _iso(when), "intent": result["intent"], "text": None, "redacted": True}]
            save_session(root, session_id, session, now=when, env=env)
            result["wrote"] = True
        elif allow_write and result.get("proposal") and (result["intent"] == "proposal"):
            result["wrote"] = True
    except RouterStateError as exc:
        result.update(ok=False, reply=f"상태 파일 오류 — {exc}", warnings=["state: RouterStateError"])
    except ProposalSensitiveError as exc:
        result.update(ok=False, reply=f"제안을 만들지 않았어요 — {exc}",
                      warnings=["proposal: ProposalSensitiveError"])
    finally:
        if session_lock is not None:
            session_lock.release()
    return result


def route_fallback(text: str, ctx: dict) -> dict | None:
    """bot_commands.answer() 의 알 수 없는 문장을 자연어 라우터로 한 번 넘긴다(쓰기 0 · 읽기 전용)."""
    raw = _clean(text)
    if not raw or "<@" in raw:
        return None
    try:
        res = chat(raw, root=ctx["root"], env=ctx.get("env"), ctx=ctx, now=ctx.get("now"),
                   session_id=None, persist=False, source="bot")
    except Exception:                              # 라우터 오류는 기존 도움말로 되돌린다  # noqa: BLE001
        return None
    if not res.get("matched"):
        return None
    return {"ok": bool(res.get("ok", True)), "command": None, "reply": res["reply"],
            "warnings": list(res.get("warnings") or []), "intent": res["intent"], "proposal": res.get("proposal")}


# ── CLI ───────────────────────────────────────────────────────────────────────
def cli(args, *, root: Path | str | None = None, env: dict | None = None) -> int:
    root = Path(root) if root is not None else Path.cwd()
    env = dict(env or {})
    try:
        now = _parse_now(getattr(args, "chat_now", None))
    except ValueError as exc:
        print(str(exc))
        return 2
    session_id = getattr(args, "chat_session", None)
    if session_id and not SESSION_ID_RE.fullmatch(str(session_id)):
        print("--chat-session 은 영문·숫자·_- 1~40자만 허용합니다")
        return 2
    try:
        res = chat(args.chat, root=root, env=env, now=now, session_id=session_id,
                   dry_run=bool(getattr(args, "dry_run", False)))
    except (ValueError, RouterStateError) as exc:
        print(str(exc))
        return 2
    if getattr(args, "chat_json", False):
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(res["reply"])
    return 0 if res.get("ok", True) else 1
