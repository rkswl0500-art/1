"""v28 — Natural-Language Korean Assistant Router & Action Proposals (결정적 · 로컬 · 유료 0).

  python -m debate.jarvis --chat "이번 주 출근 언제야?"
  python -m debate.jarvis --chat "신한카드 얼마나 더 써야 해?"
  python -m debate.jarvis --chat "기억해둬: 일요일 저녁에 장 본다" --chat-session me
  python -m debate.jarvis --chat "그거 마감 언제야?" --chat-session me
  python -m debate.jarvis --chat "내일 브리핑 미리 보내"

원칙
  - LLM 0 · 외부 호출 0: 정해진 키워드·패턴으로 의도를 고르고, 답은 기존 로컬 스냅샷·기억·함수에서만 만든다.
  - **확인 게이트 제안**: "보내/갱신/꺼줘" 같은 행동 요청은 실행하지 않고
    `proposal_id · action · impact · requires_approval: true · command` 구조의 제안만 만든다.
    외부 전송·게시·결제는 자동 실행하지 않는다(approval 대기 상태로 state/proposals.jsonl 에 0600 저장).
  - 세션: --chat-session <id> → state/chat_sessions/<id>.json (0600 원자 저장 · 최근 20턴).
  - bot_commands.answer() 의 알 수 없는 문장은 이 라우터로 한 번 넘긴다(읽기 전용 · 파일 쓰기 없음).
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock

from . import archive, bot_commands, briefing, memory_store, pii_guard, shifts, signals

KST = ZoneInfo("Asia/Seoul")
SESSION_DIR = "state/chat_sessions"
PROPOSALS_FILE = "state/proposals.jsonl"
MAX_TURNS = 20
MAX_TEXT_CHARS = 400
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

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

_REMEMBER_RE = re.compile(r"^(?:기억해\s*둬|기억해|잊지\s*마|메모해\s*둬|메모해)\s*[:：]?\s*(.*)$", re.S)
_CARD_WORDS = ("신한", "롯데", "삼성", "현대", "국민", "하나", "우리", "농협", "비씨")
_SHIFT_WORDS = ("근무", "출근", "퇴근", "교대", "오피스", "나이트", "스케줄", "데이")
_CARD_KW = ("카드", "캐시백", "실적", "한도", "고정비", "납부")
_SIGNAL_KW = ("환율", "엔화", "달러", "유로", "시그널", "반도체", "뉴스", "주식", "지수", "s.6088",
              "s6088", "정책", "금리")
_IMPERATIVE_RE = re.compile(r"(보내|발송|게시|전송|올려|예약|신청|결제|삭제|해지|켜줘|꺼줘|꺼\s*줘|꺼|중지|멈춰|갱신|업데이트|반영|최신화)")
_FOLLOWUP_RE = re.compile(r"^(그거|그건|그게|그것|그 카드|아까|방금|거기서|그럼|그러면|더 자세|자세히|또 뭐|그때)")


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


# ── 세션 ──────────────────────────────────────────────────────────────────────
def _session_path(root: Path, session_id: str) -> Path:
    if not SESSION_ID_RE.fullmatch(str(session_id or "")):
        raise ValueError("--chat-session 은 영문·숫자·_- 1~40자만 허용합니다")
    return Path(root) / SESSION_DIR / f"{session_id}.json"


def load_session(root: Path | str, session_id: str) -> dict:
    path = _session_path(Path(root), session_id)
    if not path.is_file():
        return {"id": session_id, "turns": [], "last_intent": None, "updated_at": None}
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {"id": session_id, "turns": [], "last_intent": None, "updated_at": None}
    if not isinstance(data, dict):
        return {"id": session_id, "turns": [], "last_intent": None, "updated_at": None}
    return data


def save_session(root: Path | str, session_id: str, data: dict, *, now: datetime) -> Path:
    path = _session_path(Path(root), session_id)
    data = dict(data)
    data["id"] = session_id
    data["updated_at"] = _iso(now)
    data["turns"] = list(data.get("turns") or [])[-MAX_TURNS:]
    archive._atomic_text(path, json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")
    return path


# ── 제안(확인 게이트) ─────────────────────────────────────────────────────────
def _proposals_path(root: Path | str) -> Path:
    return Path(root) / PROPOSALS_FILE


def _safe_text(value: str, env: dict | None) -> bool:
    return not pii_guard.scan_text(str(value), denylist=pii_guard.load_denylist(env), source="proposal")


def make_proposal(root: Path | str, *, action: str, title: str, impact: str, command: str | None,
                  now: datetime, env: dict | None = None, source: str = "chat",
                  extra: dict | None = None, persist: bool = True) -> dict:
    """확인 필요 제안 — 실행은 절대 하지 않는다(제안 구조만 만들고 저장)."""
    proposal = {
        "proposal_id": "prop-" + secrets.token_hex(4),
        "action": action,
        "title": title,
        "impact": impact,
        "requires_approval": True,
        "executed": False,
        "status": "pending_approval",
        "command": command if (command and _safe_text(command, env)) else None,
        "created_at": _iso(now),
        "source": source,
    }
    if extra:
        proposal.update(extra)
    if persist:
        path = _proposals_path(root)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(str(path) + ".lock", timeout=10):
            existing = []
            if path.is_file():
                try:
                    existing = json.loads(path.read_text(encoding="utf8"))
                except (OSError, ValueError):
                    existing = []
                if not isinstance(existing, list):
                    existing = []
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


def _memory_recall_answer(text: str, store: memory_store.MemoryStore, now: datetime) -> str:
    query = text
    for word in ("내가", "뭐라고", "기억하라고", "기억해둔", "기억해 둔", "기억", "메모", "했지", "보여줘", "보여",
                 "알려줘", "알려", "목록", "정리", "요약", "아까", "정한", "거", "있어", "있나", "뭐", "해둬", "?"):
        query = query.replace(word, " ")
    query = re.sub(r"\s+", " ", query).strip()
    hits = store.recall(query, now=now, limit=8) if query else store.recall("", now=now, limit=8)
    if not hits:
        return ("기억하고 있는 게 없어요. \"기억해둬: 내용\" 으로 저장할 수 있어요."
                if not query else f"'{query[:40]}' 와 맞는 기억은 없어요.")
    lines = [f"기억하고 있는 것 — {len(hits)}개"]
    lines += [" · " + memory_store.format_record(rec) for rec in hits]
    return "\n".join(lines)


def _next_brief_time(now: datetime, text: str) -> datetime:
    seven = now.replace(hour=7, minute=0, second=0, microsecond=0)
    if "내일" in text or seven <= now:
        return seven + timedelta(days=1)
    return seven


def _card_proposal(root: Path, ctx: dict, text: str, now: datetime, *, persist: bool = True) -> dict:
    cards = (ctx.get("cards") or {}).get("cards") if isinstance(ctx.get("cards"), dict) else None
    card = None
    if isinstance(cards, list) and cards:
        named = [w for w in _CARD_WORDS if w in text]
        card = next((c for c in cards if isinstance(c, dict) and any(w in str(c.get("name", "")) for w in named)), None)
        if card is None and len(cards) == 1:
            card = cards[0] if isinstance(cards[0], dict) else None
    if card and card.get("name"):
        alias = str(card["name"])
        spend, target = card.get("spend"), card.get("target")
        parts = [f'--card-alias "{alias}"']
        missing = []
        if spend is not None:
            parts.append(f"--spent {int(spend)}")
        else:
            parts.append("--spent <사용액>")
            missing.append("spent")
        if target is not None:
            parts.append(f"--target {int(target)}")
        else:
            parts.append("--target <목표액>")
            missing.append("target")
        if card.get("rate") is not None:
            parts.append(f"--rate {card['rate']}")
        if card.get("cap") is not None:
            parts.append(f"--cap {int(card['cap'])}")
        if card.get("deadline"):
            parts.append(f"--deadline {card['deadline']}")
        command = "python -m debate.jarvis --update-card " + " ".join(parts)
        title = f"{alias} 실적 갱신"
        impact = "로컬 카드 스냅샷의 실적을 위 값으로 갱신합니다(외부 전송 0 · 유료 0). 먼저 --dry-run 으로 확인하세요."
        return make_proposal(root, action="card_update", title=title, impact=impact, command=command,
                             now=now, env=ctx.get("env"), source="chat", extra={"missing_inputs": missing} or None,
                             persist=persist)
    command = "python -m debate.jarvis --update-card --card-alias <카드별칭> --spent <사용액> --target <목표액>"
    return make_proposal(root, action="card_update", title="카드 실적 갱신",
                         impact="로컬 카드 스냅샷의 실적을 갱신합니다(외부 전송 0). 카드 스냅샷이 없어 값이 비어 있어요.",
                         command=command, now=now, env=ctx.get("env"), source="chat",
                         extra={"missing_inputs": ["card_alias", "spent", "target"]}, persist=persist)


def _snooze_proposal(root: Path, ctx: dict, text: str, now: datetime, *, persist: bool = True) -> dict:
    m = re.search(r"(\d+)\s*(분|시간)", text)
    minutes = 60
    if m:
        minutes = int(m.group(1)) * (60 if m.group(2) == "시간" else 1)
    minutes = max(1, min(minutes, 24 * 60))
    hours = round(minutes / 60, 2)
    note = f"알림 일시중지 {minutes}분"
    command = (f'python -m debate.jarvis --remember "{note}" --tag shift --ttl-hours {hours} '
               f'--memory-now "{_iso(now)}"')
    return make_proposal(root, action="snooze_alerts", title=f"알림 {minutes}분 일시중지",
                         impact=(f"기억 저장소(state/memory.jsonl)에 TTL {hours}시간 메모를 추가해 그동안 "
                                 "비긴급 알림을 보류합니다. 외부 게시·전송 0."),
                         command=command, now=now, env=ctx.get("env"), source="chat",
                         extra={"minutes": minutes}, persist=persist)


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
         persist: bool = True, source: str = "chat") -> dict:
    """자연어 한 문장 → 결정적 의도·답·(필요하면) 확인 대기 제안. 부작용: 기억 1건 저장/세션 파일만."""
    root = Path(root)
    env = dict(env or {})
    raw = _clean(text)
    result: dict = {"ok": True, "intent": "unknown", "matched": False, "reply": "", "proposal": None,
                    "warnings": [], "session_id": session_id}
    if not raw:
        result["reply"] = "무엇을 도와드릴까요?\n" + HELP_EXAMPLES
        return result
    if len(raw) > MAX_TEXT_CHARS:
        raw = raw[:MAX_TEXT_CHARS]
    if ctx is None:
        ctx = bot_commands.load_context(root, env, now=now)
    when = _kst(now or ctx.get("now"))
    ctx = dict(ctx)
    ctx["now"] = when
    store = store or memory_store.MemoryStore(root, env)
    session = load_session(root, session_id) if session_id else None

    intent = _classify(raw)
    # 세션 문맥: "그거 마감 언제야?" 같은 후속 질문은 직전 화제로 보낸다
    if intent == "unknown" and session and session.get("last_intent") and _FOLLOWUP_RE.match(raw):
        prev = session["last_intent"]
        if prev in ("cards", "shifts", "signals", "memory_recall", "briefing", "status"):
            intent = "followup"
            result["resolved_intent"] = prev

    try:
        if intent == "remember":
            m = _REMEMBER_RE.match(raw)
            note = (m.group(1) if m else "").strip().strip("\"'")
            if not note:
                result.update(intent="remember", matched=True,
                              reply="무엇을 기억할까요? 예: 기억해둬: 일요일 저녁에 장 본다")
            else:
                tag = _remember_tag(note)
                res = store.remember(note, tag, source="chat", now=when)
                if res["ok"]:
                    verb = "이미 기억하고 있어요(합침)" if res.get("deduped") else "기억해 둘게요"
                    result.update(intent="remember", matched=True,
                                  reply=f"{verb} — [{memory_store.TAG_LABELS[tag]}] "
                                        f"{res['record']['note']} ({res['record']['id']})")
                else:
                    kinds = ", ".join(res.get("kinds") or [])
                    tail = f" (걸림: {kinds})" if kinds else ""
                    result.update(intent="remember", matched=True, ok=False,
                                  reply=f"그 내용은 저장하지 않았어요 — {res.get('error')}{tail}")
        elif intent == "memory_recall":
            result.update(intent="memory_recall", matched=True, reply=_memory_recall_answer(raw, store, when))
        elif intent == "proposal":
            if _has(raw, ("알림", "조용", "방해", "시끄")):
                proposal = _snooze_proposal(root, ctx, raw, when, persist=persist)
            elif "브리핑" in raw:
                target = _next_brief_time(when, raw)
                command = f'python -m debate.jarvis --digest --dry-run --digest-now "{_iso(target)}"'
                proposal = make_proposal(
                    root, action="briefing_preview", title=f"브리핑 미리보기 ({target:%m/%d %H:%M})",
                    impact="통합 브리핑을 로컬에서 조립해 화면에만 보여 줍니다(dry-run · 파일 쓰기 0 · Slack 게시 0 · 유료 0).",
                    command=command, now=when, env=env, source="chat", persist=persist)
            else:
                proposal = _card_proposal(root, ctx, raw, when, persist=persist)
            result.update(intent="proposal", matched=True, proposal=proposal,
                          reply="바로 실행하지 않았어요. 아래 제안을 확인한 뒤 승인해 주세요.\n" + render_proposal(proposal))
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
            result.update(intent="help", matched=True, reply="자비스입니다. 읽기 전용으로 답하고, 행동은 확인 제안으로만 만들어요.\n" + HELP_EXAMPLES)
        elif intent == "followup":
            prev = result.get("resolved_intent")
            if prev == "cards":
                reply = bot_commands.answer("카드", ctx)["reply"]
            elif prev == "shifts":
                reply = _shifts_answer(raw, ctx)
            elif prev == "signals":
                reply = _signals_answer(raw, ctx)
            elif prev == "memory_recall":
                reply = _memory_recall_answer(raw, store, when)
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
                                     "알림 일시중지 중 하나면 그대로 말해 주세요."))
            else:
                result["reply"] = "잘 알아듣지 못했어요.\n" + HELP_EXAMPLES
    except (ValueError, KeyError, TypeError, signals.SignalError, memory_store.MemoryStoreError) as exc:
        result.update(ok=False, intent=intent, matched=True,
                      reply=f"처리 중 데이터 문제가 있어요 ({type(exc).__name__}) — 스냅샷·기억 저장소를 확인해 주세요.",
                      warnings=[f"{intent}: {type(exc).__name__}"])

    primary = result["intent"].split(":")[0]
    if session is not None and persist and primary not in ("unknown", "help", "blocked"):
        topic = result.get("resolved_intent") if intent == "followup" else primary
        if topic in ("cards", "shifts", "signals", "memory_recall", "briefing", "status", "proposal", "remember"):
            session["last_intent"] = topic
        session["turns"] = list(session.get("turns") or []) + [
            {"at": _iso(when), "text": raw[:200], "intent": result["intent"]}]
        save_session(root, session_id, session, now=when)
    return result


def route_fallback(text: str, ctx: dict) -> dict | None:
    """bot_commands.answer() 의 알 수 없는 문장을 자연어 라우터로 한 번 넘긴다(쓰기 0 · 제안 저장 0)."""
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
        res = chat(args.chat, root=root, env=env, now=now, session_id=session_id)
    except ValueError as exc:
        print(str(exc))
        return 2
    if getattr(args, "chat_json", False):
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(res["reply"])
    return 0 if res.get("ok", True) else 1
