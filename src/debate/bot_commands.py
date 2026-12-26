"""v21 — 대화형 봇 명령 라우터 (읽기 전용 · 결정론적 · 유료 호출 0).

짧은 한국어 명령을 **로컬 스냅샷·상태만 보고** 답한다:

    상태      데몬(임대·hold·대기/보류)·회로 차단기·예산·아카이브·무료 플랜·시그널 요약
    근무      7일 3교대 요약 — 나이트 20:00 보정 · 최대 12시간 · 겹침 합집합
    카드      카드 실적·마감 스냅샷(신선할 때만 — 오래됐으면 정직하게 오래됐다고 답한다)
    시그널    최신 검증 환율·반도체·정책 시그널(출처·시각·링크 — 오래된 항목은 제외)
    브리핑    지금 스냅샷으로 조립한 통합 출근 브리핑 미리보기
    주간      지금 스냅샷으로 조립한 주간 브리핑 미리보기
    무료전환  Slack 무료 플랜 D-day · 90일 경계 · 아카이브 manifest · 점검표
    도움말    명령 목록

안전 규칙
  - **읽기 전용**: 셸 실행 · 파일 쓰기 · 유료 LLM 호출 · 외부 HTTP 를 하지 않는다.
  - **Slack 이벤트는 워크스페이스·사용자·채널 허용 목록이 모두 있어야 응답한다(fail-closed)**:
    `BOT_ALLOWED_TEAMS` · `BOT_ALLOWED_USERS` · `BOT_ALLOWED_CHANNELS` 중 하나라도 미설정·빈 값이면
    `allowlist_unset` 으로 차단하고, 워크스페이스 ID 가 다르면 `unauthorized_team`. 로컬 `--ask` 는
    목록이 설정된 경우에만 대조한다.
  - **이벤트 중복 제거**: 같은 event_id 뿐 아니라 같은 `team:channel:ts`(같은 메시지가 `app_mention`·
    `message` 두 갈래로 와도)도 한 번만 답한다(최근 512개 기억). 명시적 명령이 아닌 일반 대화는 무응답.
  - **사용자별 쿨다운·속도 제한**: 기본 쿨다운 3초 · 60초에 5회 (`BOT_COOLDOWN_SECONDS` · `BOT_RATE_MAX` ·
    `BOT_RATE_WINDOW_SECONDS`).
  - **응답 길이 제한과 개인정보 검사(순서 고정)**: 원문 개인정보 검사 → HTML 이스케이프+멘션 무력화
    → 이스케이프 후 기준 2800자 절단 → 최종 검사. 걸리면 응답을 보내지 않고 안전 문구로 바꾼다.
  - **최신성 공통 검증**: 오래된(48시간 초과)·미래 시각·as_of 없는 카드 스냅샷은 `카드` 뿐 아니라
    `브리핑`·`주간`에서도 금액을 빼고 경고한다. 조회 범위(coverage)가 없는 7일 합계는 '부분 합계'로 표시하고,
    `ALLOW_PAID_API=1` 이면 봇 응답에도 경고를 붙인다. 아카이브 manifest 는 v19 `archive.verify_archive()`
    로 재검증해 변조된 `complete` 문자열을 '완전'으로 표시하지 않는다(미검증/불완전).
  - **기본 OFF**: `.env` `BOT_COMMANDS_ENABLED=1` 이어야 Slack 이벤트(`--bot-dry-run`)에 답한다.
    로컬 CLI `--ask` 는 명시 실행이라 기본값과 무관하게 동작한다(허용 목록이 설정돼 있으면 대조).

CLI
  python -m debate.jarvis --ask "상태" [--ask-user ID] [--ask-channel ID] [--ask-now ISO] [--ask-json]
  python -m debate.jarvis --bot-dry-run event.json [--ask-now ISO] [--ask-json]
"""

from __future__ import annotations

import html
import json
import os
import re
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from pathlib import Path

from . import archive, daily_digest, lease, pii_guard, shifts, snapshots, signals, status_page, weekly_brief
from .watchers.calendar import KST

BOT_COMMANDS_ENABLED_ENV = "BOT_COMMANDS_ENABLED"
COMMANDS = ("상태", "근무", "카드", "시그널", "브리핑", "주간", "무료전환", "도움말")
ALIASES = {
    "도움": "도움말", "help": "도움말", "명령": "도움말", "명령어": "도움말",
    "status": "상태", "상태확인": "상태",
    "근무일정": "근무", "스케줄": "근무", "shift": "근무",
    "카드실적": "카드", "card": "카드",
    "신호": "시그널", "환율": "시그널", "signal": "시그널", "signals": "시그널",
    "digest": "브리핑", "출근브리핑": "브리핑",
    "주간브리핑": "주간", "weekly": "주간",
    "무료": "무료전환", "무료플랜": "무료전환", "freeplan": "무료전환", "free": "무료전환",
}
_LOOKUP = {**{c.lower(): c for c in COMMANDS}, **{k.lower(): v for k, v in ALIASES.items()}}
_KEYWORDS = tuple(sorted(_LOOKUP, key=len, reverse=True))
#: 명령 뒤에 붙어도 되는 꼬리말(이것만 허용 — '카드 분실했어' 같은 문장은 명령이 아니다)
_TAIL_RE = re.compile(r"^(?:요|야|좀|해|해줘|줘|보여|보여줘|알려|알려줘|확인|확인해줘|어때|브리핑|일정|브리핑보여줘|일정보여줘)$")
_MENTION_RE = re.compile(r"<@[^>]+>")
_LEADING_MENTION_RE = re.compile(r"^<@[^>]+>\s*")
_STRIP = "[](){}<>!?.,;:~`'\"*_- "

REPLY_MAX_CHARS = 2800
TRUNCATE_SUFFIX = "\n… (길어서 잘랐어요)"
CARD_STALE_HOURS = 48
FUTURE_SKEW_MINUTES = 5
DEFAULT_COOLDOWN_SECONDS = 3.0
DEFAULT_RATE_MAX = 5
DEFAULT_RATE_WINDOW_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 3600.0
MAX_RATE_WINDOW_SECONDS = 86400.0
DEDUPE_CAP = 512
SHIFT_HORIZON_HOURS = 168

HELP_TEXT = """자비스 봇 명령 (읽기 전용 · 외부 호출 0)
- 상태 — 데몬·임대·회로 차단기·예산·아카이브·무료 플랜·시그널 요약
- 근무 — 7일 3교대 (나이트 20:00 보정 · 최대 12시간)
- 카드 — 카드 실적·마감 (신선한 스냅샷일 때만)
- 시그널 — 환율·반도체·정책 시그널 (출처·시각·링크)
- 브리핑 — 통합 출근 브리핑 미리보기
- 주간 — 주간 브리핑 미리보기
- 무료전환 — Slack 무료 플랜 D-day·아카이브·점검표
- 도움말 — 이 목록"""


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _flag(value, name: str) -> bool:
    raw = str(value if value is not None else "0").strip().lower()
    if raw not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
        raise ValueError(name)
    return raw in {"1", "true", "yes", "on"}


def _number_env(env: dict, name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        raise ValueError(name) from None
    if value != value or value < minimum or value > maximum:
        raise ValueError(name)
    return value


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None


# ── 명령 정규화 ──────────────────────────────────────────────────────────────
def normalize_command(text, *, strip_mention: bool = True) -> str | None:
    """'<@U1> [상태] 알려줘' 같은 명시적 명령 → 표준 명령 이름. 모르면 None.

    - 명령 이름 뒤에는 정해진 꼬리말만 붙을 수 있다 — '카드 분실했어' 처럼 문장 속에 단어가 있는 것은 명령이 아니다.
    - `strip_mention=True`: 맨 앞의 멘션 하나만 벗긴다(CLI·app_mention). 다른 사람을 멘션한 문장은 명령이 아니다.
    """
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if strip_mention:
        m = _LEADING_MENTION_RE.match(raw)
        if m:
            raw = raw[m.end():]
    if _MENTION_RE.search(raw):            # 다른 사람을 멘션한 문장 — 명령으로 보지 않는다
        return None
    cleaned = " ".join(raw.split()).strip(_STRIP)
    if not cleaned:
        return None
    low = cleaned.lower()
    compact = low.replace(" ", "")
    for word in _KEYWORDS:
        if low == word or compact == word:
            return _LOOKUP[word]
    for word in _KEYWORDS:
        if low.startswith(word):
            rest = low[len(word):]
        elif compact.startswith(word):
            rest = compact[len(word):]
        else:
            continue
        # 붙은 꼬리말도 같은 허용 목록(_TAIL_RE)으로만 확인한다 — '카드해지했어'·'카드확인했어' 는 명령이 아니다
        tail = rest.strip(_STRIP + " \t").replace(" ", "")
        if tail[:1] in {":", "/", "-"}:
            tail = tail[1:].strip(_STRIP + " \t").replace(" ", "")
        if tail == "" or _TAIL_RE.fullmatch(tail):
            return _LOOKUP[word]
    return None


# ── 읽기 전용 컨텍스트 ────────────────────────────────────────────────────────
def _lease_summary(root: Path, now: datetime) -> dict:
    path = root / "state" / "lease.json"
    if not path.is_file():
        return {"state": "no_lease", "label": "임대 없음 (지금 실행 중인 데몬 없음)", "owner": None}
    raw = _read_json(path)
    if not isinstance(raw, dict):
        return {"state": "lease_corrupt", "label": "임대 파일 손상 — 확인 필요", "owner": None}
    try:
        alive = lease._alive(raw, now.timestamp())
    except (TypeError, ValueError):
        return {"state": "lease_corrupt", "label": "임대 파일 손상 — 확인 필요", "owner": None}
    owner = raw.get("owner") or "-"
    beat = raw.get("heartbeat_at") or "-"
    if alive:
        return {"state": "lease_ok", "owner": raw.get("owner"),
                "label": f"활성 · owner {owner} · heartbeat {beat}"}
    return {"state": "lease_expired", "owner": raw.get("owner"),
            "label": f"만료 · owner {owner} · heartbeat {beat} (지금 실행 중인 데몬 없음)"}


def _breaker_summary(root: Path, now: datetime) -> dict:
    path = root / "state" / "breaker.json"
    if not path.is_file():
        return {"open": [], "known": 0, "note": "회로 기록 없음"}
    raw = _read_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("providers"), dict):
        return {"open": [], "known": 0, "note": "회로 상태 손상"}
    opened = []
    for name, entry in raw["providers"].items():
        if not isinstance(entry, dict):
            continue
        until = _parse_iso(entry.get("open_until"))
        if until is not None and now < until:
            opened.append({"provider": str(name), "until": until})
    return {"open": opened, "known": len(raw["providers"]), "note": None}


def _archive_base(root: Path, env: dict) -> Path:
    base = Path((env.get("ARCHIVE_DIR") or "archive/slack").strip() or "archive/slack")
    if not base.is_absolute():
        base = root / base
    return base


def _archive_summary(root: Path, env: dict) -> dict:
    base = _archive_base(root, env)
    count = 0
    newest = None
    root_ok = False
    root_complete = False
    if base.is_dir():
        try:                                   # 루트 무결성(index.json·모든 run 대조)도 반영한다
            check = archive.verify_archive(base)
            root_ok = bool(check.get("ok"))
            root_complete = check.get("complete") is True
        except Exception:  # noqa: BLE001 - 검증 실패는 미검증으로 남긴다
            root_ok = root_complete = False
        try:
            manifests = sorted(base.rglob("manifest.json"))[:200]
        except OSError:
            manifests = []
        for mp in manifests:
            if mp.is_symlink():
                continue
            data = _read_json(mp)
            if not isinstance(data, dict):
                continue
            count += 1
            created = data.get("created_at")
            if isinstance(created, str) and _parse_iso(created) is not None:
                if newest is None or created > newest["created_at"]:
                    newest = {"created_at": created, "channel": data.get("channel"),
                              "complete": data.get("complete") is True and root_ok and root_complete,
                              "verified": root_ok}
    return {"count": count, "newest": newest,
            "checklist": (base / archive.CHECKLIST_NAME).is_file()}


def _cards_freshness(cards, now: datetime) -> str | None:
    """카드 스냅샷 최신성 공통 검증 — 문제 사유 코드 또는 None(신선).

    카드·브리핑·주간 모두 이 결과를 따른다(오래된 스냅샷 금액이 브리핑으로 새지 않게).
    """
    if not isinstance(cards, dict):
        return "missing"
    as_of = _parse_iso(cards.get("as_of"))
    if as_of is None:
        return "no_as_of"
    if as_of > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
        return "future"
    if (now - as_of).total_seconds() / 3600 > CARD_STALE_HOURS:
        return "stale"
    return None


def _cards_rejected_line(reason: str | None) -> str:
    return {
        "missing": "카드 스냅샷이 없어요",
        "no_as_of": "카드 스냅샷에 as_of 가 없어 최신성을 확인할 수 없어요",
        "future": "카드 스냅샷 as_of 가 미래 시각이에요",
        "stale": f"카드 스냅샷이 오래됐어요 (기준 {CARD_STALE_HOURS}시간 초과)",
    }.get(reason or "", "카드 스냅샷을 쓸 수 없어요")


def load_context(root: Path | str, env: dict | None = None, now: datetime | None = None) -> dict:
    """로컬 스냅샷·상태를 읽어 명령 응답용 컨텍스트를 만든다(파일 쓰기 없음 · 네트워크 0)."""
    root = Path(root)
    env = dict(os.environ) if env is None else dict(env)
    now = _kst(now)
    notes: list[str] = []
    snap_dir = Path((env.get("DIGEST_SNAPSHOT_DIR") or "state/snapshots").strip())
    if not snap_dir.is_absolute():
        snap_dir = root / snap_dir
    ctx: dict = {"now": now, "root": root, "env": env, "notes": notes, "snap_dir": snap_dir}

    # 캘린더 (v12 검증 통과한 것만)
    rows = None
    cal_path = snap_dir / "calendar.json"
    if cal_path.is_file():
        data = _read_json(cal_path)
        if data is None:
            notes.append("캘린더 스냅샷을 읽지 못함")
        else:
            try:
                snapshots.validate_calendar(data, now=now)
                rows = data
            except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                notes.append(f"캘린더 스냅샷 거부: {exc}")
    else:
        notes.append("캘린더 스냅샷 없음")
    ctx["calendar_rows"] = rows

    # 카드 (구조 검증만 — 신선도는 응답에서 따로 정직하게)
    cards = None
    cards_path = snap_dir / "cards.json"
    if cards_path.is_file():
        data = _read_json(cards_path)
        if data is None:
            notes.append("카드 스냅샷을 읽지 못함")
        else:
            try:
                snapshots.validate_cards(data, now=now)
                cards = data
            except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
                notes.append(f"카드 스냅샷 거부: {exc}")
    ctx["cards"] = cards
    ctx["cards_check"] = {"fresh": _cards_freshness(cards, now) is None, "reason": _cards_freshness(cards, now)}
    ctx["paid_allowed"] = str(env.get("ALLOW_PAID_API") or "0").strip().lower() in {"1", "true", "yes", "on"}
    ctx["calendar_coverage"] = None          # 봇은 스냅샷만 읽는다 — 조회 범위가 없으므로 7일 합계는 부분 합계로 표시

    # 예산 (state/budget.json — v13 엄격 검증)
    budget = None
    live_budget = root / "state" / "budget.json"
    if live_budget.is_file():
        try:
            budget = status_page.load_budget_snapshot(live_budget, env, now)
        except snapshots.SnapshotError as exc:
            notes.append(f"예산 상태 거부: {exc}")
    ctx["budget"] = budget

    # 시그널
    sig = None
    sig_error = None
    sig_path = snap_dir / "signals.json"
    if sig_path.is_file():
        try:
            raw = signals.read_snapshot(sig_path)
            signals.validate_signals(raw, now=now, env=env)
            sig = raw
        except signals.SignalError as exc:
            sig_error = str(exc)
            notes.append(f"시그널 스냅샷 거부: {sig_error}")
    ctx["signals"] = sig
    ctx["signals_error"] = sig_error

    # 데몬 상태
    state_raw = root / "state" / "processed.json"
    state = _read_json(state_raw) if state_raw.is_file() else None
    ctx["state"] = state if isinstance(state, dict) else None
    if state_raw.is_file() and not isinstance(state, dict):
        notes.append("state/processed.json 손상")
    ctx["lease"] = _lease_summary(root, now)
    ctx["breaker"] = _breaker_summary(root, now)
    ctx["archive"] = _archive_summary(root, env)
    transition = (env.get("SLACK_FREE_PLAN_DATE") or "").strip() or status_page.DEFAULT_FREE_PLAN_DATE
    try:
        # v24 — D-day + 아카이브 검증 X/Y + 연동 앱 수 안내(free_plan_summary, weekly_brief 와 같은 요약)
        ctx["free_plan"] = archive.free_plan_summary(now, env=env, out_root=_archive_base(root, env),
                                                     transition=transition)
    except ValueError:
        ctx["free_plan"] = None
        notes.append("무료 플랜 전환일 형식 오류")
    return ctx


# ── 명령별 응답 ───────────────────────────────────────────────────────────────
def _status_lines(ctx: dict) -> list[str]:
    now, env = ctx["now"], ctx["env"]
    lines = [f"자비스 상태 — {now:%Y-%m-%d %H:%M} KST"]
    if ctx.get("paid_allowed"):
        lines.append("- ⚠ ALLOW_PAID_API=1 — 유료 호출이 허용된 상태예요 (봇 자체는 외부 호출 0)")
    lines.append(f"- 운영 주체: {lease.read_mode(ctx['root']) or '미설정 (pc 기본)'}")
    lines.append(f"- 임대: {ctx['lease']['label']}")
    st = ctx.get("state")
    if st is None:
        lines.append("- 처리 상태: state/processed.json 없음 — 실행 기록 없음")
    else:
        jobs = st.get("jobs") if isinstance(st.get("jobs"), dict) else {}
        done = st.get("done") if isinstance(st.get("done"), list) else []
        deferred = sum(1 for j in jobs.values() if isinstance(j, dict) and j.get("deferred"))
        hold = " · HOLD(.bak 복구 대조 대기)" if st.get("hold") else ""
        lines.append(f"- 처리 상태: 대기 작업 {len(jobs)} · 보류 {deferred} · 완료 이력 {len(done)}{hold}")
    br = ctx["breaker"]
    if br.get("open"):
        text = ", ".join(f"{o['provider']}(해제 {o['until']:%m/%d %H:%M})" for o in br["open"][:3])
        lines.append(f"- 회로 차단기: 열림 — {text}")
    else:
        note = br.get("note") or f"기록 {br.get('known', 0)}개"
        lines.append(f"- 회로 차단기: 열림 없음 ({note})")
    budget = ctx.get("budget")
    if budget:
        try:
            pct_t = float(budget["tokens"]) / float(budget["limit_tokens"]) * 100
            pct_u = float(str(budget["usd"])) / float(str(budget["limit_usd"])) * 100
            today = "오늘" if budget.get("day") == now.date().isoformat() else f"날짜 {budget.get('day')} (오늘 아님)"
            paused = " · 호출 중지" if budget.get("paused") else ""
            lines.append(f"- 예산: {today} · 토큰 {int(float(budget['tokens'])):,}/{int(float(budget['limit_tokens'])):,} ({pct_t:.0f}%) · "
                         f"USD {budget['usd']}/{budget['limit_usd']} ({pct_u:.0f}%){paused}")
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            lines.append("- 예산: 상태를 읽지 못함")
    else:
        lines.append("- 예산: 상태 없음 (state/budget.json)")
    arch = ctx["archive"]
    newest = arch.get("newest")
    tail = ""
    if newest:
        tail = (f" · 최근 {newest['created_at'][:16].replace('T', ' ')} ({newest.get('channel') or '-'}) "
                f"{'완전' if newest.get('complete') else ('불완전' if newest.get('verified') else '미검증')}")
    lines.append(f"- 아카이브: manifest {arch['count']}개{tail}")
    fp = ctx.get("free_plan")
    if fp:
        if fp.get("transitioned"):
            fp_text = f"전환됨 ({str(fp.get('transition'))[:10]})"
        else:
            fp_text = f"D-{fp.get('days_left')} · 전환 {str(fp.get('transition'))[:10]} · 90일 경계 {str(fp.get('boundary'))[:10]}"
        lines.append(f"- Slack 무료 플랜: {fp_text}")
    snap = ctx.get("signals")
    if ctx.get("signals_error"):
        lines.append(f"- 시그널: 스냅샷 검증 실패 ({ctx['signals_error'][:80]}) — 쓰지 않음")
    elif snap is None:
        lines.append("- 시그널: 스냅샷 없음 (미수집)")
    else:
        try:
            usable = signals.usable_signals(snap, now=now, env=env)
            summary = signals.validate_signals(snap, now=now, env=env)
            note = f"오래됨 {summary['stale']}건 제외" if summary["stale"] else f"격리 {summary['quarantined']}건"
            lines.append(f"- 시그널: 신선·검증 {len(usable)}건 · {note}")
        except signals.SignalError:
            lines.append("- 시그널: 스냅샷 검증 실패 — 쓰지 않음")
    return lines


def _shift_lines(ctx: dict) -> list[str]:
    now, rows = ctx["now"], ctx.get("calendar_rows")
    lines = [f"근무 (3교대) — 기준 {now:%Y-%m-%d %H:%M} KST"]
    if rows is None:
        lines.append("- 캘린더 스냅샷이 없거나 깨져서 근무를 계산할 수 없어요.")
        return lines
    plan = shifts.plan(rows, now, horizon_hours=SHIFT_HORIZON_HOURS)
    cur, nxt = plan.get("current"), plan.get("next")
    cov = ctx.get("calendar_coverage")
    covered = bool(cov and cov[0] <= now and cov[1] >= now + timedelta(hours=SHIFT_HORIZON_HOURS))
    no_shift = "예정된 근무 없음" if covered else "스냅샷 내 근무 없음 — 전체 조회 범위 미확인"
    now_shift = (shifts._shift_line(cur) if cur
                 else "근무 중 아님" if covered else "현재 근무 확인 불가 — 조회 범위 미확인")
    lines.append(f"- 지금: {now_shift}")
    if nxt:
        lines.append(f"- 다음 근무: {shifts._shift_line(nxt)} · 출근까지 {shifts._when(plan.get('starts_in_min') or 0)}")
    else:
        lines.append(f"- 다음 근무: {no_shift}")
    week = plan.get("week") or []
    if not week:
        lines.append(f"- 앞으로 {SHIFT_HORIZON_HOURS // 24}일: {no_shift}")
    else:
        intervals = shifts.merge_intervals(week, now=now)
        total = shifts.hours_in(intervals, now, now + timedelta(hours=SHIFT_HORIZON_HOURS))
        label = "합계" if covered else "부분 합계(조회 범위 미확인)"
        lines.append(f"- 앞으로 {SHIFT_HORIZON_HOURS // 24}일: {len(week)}교대 · {label} {total:.1f}시간 (겹침 합집합)")
        for item in week[:12]:
            lines.append(f"  · {shifts._shift_line(item)}")
        if len(week) > 12:
            lines.append(f"  · 외 {len(week) - 12}교대")
    fat = plan.get("fatigue") or {}
    if fat.get("weekly_ready") and fat.get("weekly_hours") is not None:
        lines.append(f"- 최근 7일 근무: {fat['weekly_hours']:.1f}시간 (조회 범위 검증)")
    else:
        lines.append(f"- 최근 7일 근무: {fat.get('weekly_note') or '계산 불가 (조회 범위 부족)'}")
    for warning in (plan.get("warnings") or [])[:3]:
        lines.append(f"  · ℹ {warning}")
    return lines


def _card_lines(ctx: dict) -> list[str]:
    now, cards = ctx["now"], ctx.get("cards")
    lines = [f"카드·고정비 — 기준 {now:%Y-%m-%d %H:%M} KST"]
    reason = _cards_freshness(cards, now)
    if reason == "missing":
        lines.append("- 카드 스냅샷이 없어요 — 아직 받지 못했어요.")
        return lines
    if reason == "no_as_of":
        lines.append("- 카드 스냅샷에 as_of 가 없어 최신성을 확인할 수 없어요 — 숫자를 보여 주지 않을게요.")
        return lines
    if reason == "future":
        as_of = _parse_iso(cards.get("as_of"))
        lines.append(f"- 카드 스냅샷 as_of({as_of:%m/%d %H:%M})가 미래 시각이에요 — 쓰지 않을게요.")
        return lines
    if reason == "stale":
        as_of = _parse_iso(cards.get("as_of"))
        age_h = (now - as_of).total_seconds() / 3600
        lines.append(f"- 카드 스냅샷이 오래됐어요 (as_of {as_of:%m/%d %H:%M} · {age_h:.0f}시간 전, 기준 {CARD_STALE_HOURS}시간 초과) — "
                     "새 스냅샷이 필요해요.")
        return lines
    as_of = _parse_iso(cards.get("as_of"))
    age_h = (now - as_of).total_seconds() / 3600
    summary = daily_digest.card_summary(cards, now)
    lines.append(f"- 현재 스냅샷 기준 · as_of {as_of:%m/%d %H:%M} ({age_h:.0f}시간 전)")
    lines += daily_digest._card_lines(summary)[:14]
    return lines


def _signal_lines(ctx: dict) -> list[str]:
    now, env = ctx["now"], ctx["env"]
    lines = [f"시그널 — 기준 {now:%Y-%m-%d %H:%M} KST"]
    if ctx.get("signals_error"):
        lines.append(f"- 시그널 스냅샷이 검증을 통과하지 못했어요 ({ctx['signals_error'][:100]}) — 쓰지 않았어요.")
        return lines
    snap = ctx.get("signals")
    if snap is None:
        lines.append("- 시그널 스냅샷 없음 — 아직 수집하지 않았어요 (--collect-signals 로 수집).")
        return lines
    usable = signals.usable_signals(snap, now=now, env=env)
    summary = signals.validate_signals(snap, now=now, env=env)
    tail = f"- 신선·검증 {len(usable)}건"
    if summary["stale"]:
        tail += f" · 오래됨 {summary['stale']}건 제외"
    if summary["quarantined"]:
        tail += f" · 격리 {summary['quarantined']}건"
    lines.append(tail)
    if not usable:
        lines.append("- 지금 쓸 수 있는(신선하고 검증된) 시그널이 없어요.")
        return lines
    for rec in usable[:6]:
        lines.append(f"  · {signals.safe_signal_line(rec, env=env)}")
    if len(usable) > 6:
        lines.append(f"  · 외 {len(usable) - 6}건")
    lines.append("(형식·신선도 검증만 통과 — 출처 내용의 사실 검증은 아님)")
    return lines


def _briefing_lines(ctx: dict) -> list[str]:
    now = ctx["now"]
    cards_ok = bool((ctx.get("cards_check") or {}).get("fresh"))
    digest = daily_digest.build_digest(
        now, calendar_rows=ctx.get("calendar_rows"),
        cards_snapshot=ctx.get("cards") if cards_ok else None,
        budget=ctx.get("budget"), signals=ctx.get("signals"), paid_allowed=bool(ctx.get("paid_allowed")),
        signals_error=ctx.get("signals_error"), env=ctx.get("env"),
    )
    lines = [digest["title"]]
    if ctx.get("paid_allowed"):
        lines.append("⚠ ALLOW_PAID_API=1 — 유료 호출이 허용된 상태예요 (봇 자체는 외부 호출 0)")
    if ctx.get("cards") is not None and not cards_ok:
        lines.append(f"⚠ {_cards_rejected_line((ctx.get('cards_check') or {}).get('reason'))} — 카드 금액을 빼고 보여요")
    for warning in (digest.get("warnings") or [])[:3]:
        lines.append(f"⚠ {warning}")
    for sec in digest["sections"]:
        lines.append(f"[{sec['title']}]")
        lines += [f"- {line}" for line in sec["lines"][:4]]
        if len(sec["lines"]) > 4:
            lines.append(f"  · 외 {len(sec['lines']) - 4}줄")
    lines.append("(지금 스냅샷 기준 미리보기 · 외부 호출 0)")
    return lines


def _weekly_lines(ctx: dict) -> list[str]:
    now = ctx["now"]
    cards_ok = bool((ctx.get("cards_check") or {}).get("fresh"))
    weekly = weekly_brief.build_weekly(
        now, calendar_rows=ctx.get("calendar_rows"),
        cards_snapshot=ctx.get("cards") if cards_ok else None,
        budget=ctx.get("budget"), usage_rows=None, signals=ctx.get("signals"),
        free_plan=ctx.get("free_plan"), paid_allowed=bool(ctx.get("paid_allowed")),
        signals_error=ctx.get("signals_error"), env=ctx.get("env"),
    )
    lines = [weekly["title"] + " (미리보기)"]
    if ctx.get("paid_allowed"):
        lines.append("⚠ ALLOW_PAID_API=1 — 유료 호출이 허용된 상태예요 (봇 자체는 외부 호출 0)")
    if ctx.get("cards") is not None and not cards_ok:
        lines.append(f"⚠ {_cards_rejected_line((ctx.get('cards_check') or {}).get('reason'))} — 카드 금액을 빼고 보여요")
    for warning in (weekly.get("warnings") or [])[:3]:
        lines.append(f"⚠ {warning}")
    for sec in weekly["sections"]:
        lines.append(f"[{sec['title']}]")
        lines += [f"- {line}" for line in sec["lines"][:3]]
        if len(sec["lines"]) > 3:
            lines.append(f"  · 외 {len(sec['lines']) - 3}줄")
    lines.append("(지금 스냅샷 기준 미리보기 — 실제 일요일 21:00 발송 아님 · 외부 호출 0)")
    return lines


def _free_plan_lines(ctx: dict) -> list[str]:
    now = ctx["now"]
    lines = [f"Slack 무료 플랜 — 기준 {now:%Y-%m-%d %H:%M} KST"]
    report = ctx.get("free_plan")
    if not report:
        lines.append("- 전환일을 계산하지 못했어요 (SLACK_FREE_PLAN_DATE 확인).")
    elif report.get("lines"):
        # v24 — D-day · 아카이브 검증 X/Y(최신·무결성·조회 범위) · 연동 앱 수(미지정 안내 포함)
        lines += [f"- {line}" for line in report["lines"][:5]]
    elif report.get("transitioned"):
        lines.append(f"- 이미 전환됨 — 전환일 {str(report.get('transition'))[:10]} · 90일 경계 {str(report.get('boundary'))[:10]}")
    else:
        lines.append(f"- D-{report.get('days_left')} · 전환일 {str(report.get('transition'))[:10]} 00:00 KST · "
                     f"90일 경계 {str(report.get('boundary'))[:10]}")
    for warning in ((report or {}).get("warnings") or [])[:3]:
        lines.append(f"  · ⚠ {warning}")
    arch = ctx["archive"]
    newest = arch.get("newest")
    arch_line = f"- 아카이브 manifest {arch['count']}개"
    if newest:
        arch_line += (f" · 최근 {newest['created_at'][:16].replace('T', ' ')} ({newest.get('channel') or '-'}) · "
                      f"{'완전' if newest.get('complete') else ('불완전' if newest.get('verified') else '미검증')}")
    lines.append(arch_line)
    lines.append(f"- 점검표: {'있음' if arch['checklist'] else '없음'} ({archive.CHECKLIST_NAME})")
    return lines


HANDLERS = {
    "상태": _status_lines,
    "근무": _shift_lines,
    "카드": _card_lines,
    "시그널": _signal_lines,
    "브리핑": _briefing_lines,
    "주간": _weekly_lines,
    "무료전환": _free_plan_lines,
}


def answer(text: str, ctx: dict) -> dict:
    """명령 하나에 답한다(파일 쓰기·네트워크 없음). 결과 dict: ok · command · reply · warnings."""
    command = normalize_command(text)
    if command is None:
        # v28 — 정해진 명령이 아닌 자연어 문장은 결정적 한국어 라우터로 한 번 넘긴다(읽기 전용)
        from . import assistant_router

        fallback = assistant_router.route_fallback(text, ctx)
        if fallback is not None:
            return fallback
        return {"ok": False, "command": None, "reply": HELP_TEXT, "warnings": ["알 수 없는 명령 — 도움말을 보여 드려요"]}
    if command == "도움말":
        return {"ok": True, "command": command, "reply": HELP_TEXT, "warnings": []}
    try:
        lines = HANDLERS[command](ctx)
    except (ValueError, KeyError, TypeError, signals.SignalError, daily_digest.DigestInputError,
            snapshots.SnapshotError) as exc:
        return {"ok": False, "command": command,
                "reply": f"'{command}' 처리 중 데이터 문제가 있어요 ({type(exc).__name__}) — 스냅샷 형식을 확인해 주세요.",
                "warnings": [f"{command}: {type(exc).__name__}"]}
    return {"ok": True, "command": command, "reply": "\n".join(lines), "warnings": []}


# ── 내보내기 안전(길이·개인정보·멘션) ──────────────────────────────────────────
def truncate_reply(text: str, limit: int = REPLY_MAX_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = max(0, limit - len(TRUNCATE_SUFFIX))
    return text[:cut] + TRUNCATE_SUFFIX, True


SAFE_PII_TEXT = ("⚠ 응답에 개인정보로 보일 수 있는 값이 있어 보내지 않았어요. "
                 "(걸림 {n}건 — 값은 표시하지 않아요)")


def _sanitize_and_clip(reply: str, env: dict | None, limit: int = REPLY_MAX_CHARS):
    """원문 PII 검사 → 이스케이프 → 길이 제한(이스케이프 후 기준) → 최종 PII 검사.

    순서를 지킨다: 잘린 조각에서 PII 가 숨어 나오거나, 이스케이프(& → &amp;)로 길이가 다시 늘어나
    제한을 넘는 일을 막는다. -> (text, findings, truncated)
    """
    raw = str(reply or "")
    denylist = pii_guard.load_denylist(env)
    findings = pii_guard.scan_text(raw, denylist=denylist, source="bot-reply")
    if findings:
        return SAFE_PII_TEXT.format(n=len(findings)), findings, False
    escaped = html.escape(raw, quote=False)
    escaped = re.sub(r"!\[", lambda _m: "\\![\u200b", escaped)
    truncated = False
    max_len = max(len(TRUNCATE_SUFFIX) + 1, int(limit))
    if len(escaped) > max_len:
        escaped = escaped[:max_len - len(TRUNCATE_SUFFIX)] + TRUNCATE_SUFFIX
        truncated = True
    findings = pii_guard.scan_text(escaped, denylist=denylist, source="bot-reply")
    if findings:
        return SAFE_PII_TEXT.format(n=len(findings)), findings, False
    return escaped, [], truncated


def sanitize_outbound(reply: str, env: dict | None = None) -> tuple[str, list[dict]]:
    """응답을 내보내기 전에 이스케이프·멘션 무력화 + 개인정보 검사. 걸리면 응답을 보내지 않는다(fail-closed)."""
    text, findings, _truncated = _sanitize_and_clip(reply, env)
    return text, findings


def parse_allowlist(raw) -> set[str] | None:
    """None = 미설정(허용 목록 없음). 설정됐는데 빈 값이면 빈 집합 → 전부 차단(fail-closed)."""
    if raw is None:
        return None
    return {part.strip() for part in str(raw).replace("\n", ",").split(",") if part.strip()}


class BotRouter:
    """명령 라우터 — 허용 목록 · 이벤트 중복 제거 · 쿨다운/속도 제한 · 응답 안전 검사."""

    def __init__(self, root: Path | str, env: dict | None = None, *, now_fn=None, cooldown_s=None,
                 rate_max=None, rate_window_s=None, context_loader=None):
        self.root = Path(root)
        self.env = dict(os.environ) if env is None else dict(env)
        self.clock = now_fn or (lambda: datetime.now(KST))
        self.enabled = _flag(self.env.get(BOT_COMMANDS_ENABLED_ENV, "0"), BOT_COMMANDS_ENABLED_ENV)
        self.allowed_users = parse_allowlist(self.env.get("BOT_ALLOWED_USERS"))
        self.allowed_channels = parse_allowlist(self.env.get("BOT_ALLOWED_CHANNELS"))
        self.allowed_teams = parse_allowlist(self.env.get("BOT_ALLOWED_TEAMS"))
        self.cooldown_s = (DEFAULT_COOLDOWN_SECONDS if cooldown_s is None else float(cooldown_s))
        if self.cooldown_s < 0 or self.cooldown_s > MAX_COOLDOWN_SECONDS:
            raise ValueError("cooldown_s")
        self.rate_max = int(rate_max if rate_max is not None else _number_env(
            self.env, "BOT_RATE_MAX", DEFAULT_RATE_MAX, minimum=1, maximum=100))
        self.rate_window_s = float(rate_window_s if rate_window_s is not None else _number_env(
            self.env, "BOT_RATE_WINDOW_SECONDS", DEFAULT_RATE_WINDOW_SECONDS, minimum=1,
            maximum=MAX_RATE_WINDOW_SECONDS))
        if "BOT_COOLDOWN_SECONDS" in self.env and cooldown_s is None:
            self.cooldown_s = _number_env(self.env, "BOT_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS,
                                          minimum=0, maximum=MAX_COOLDOWN_SECONDS)
        self.context_loader = context_loader or load_context
        self._seen: OrderedDict[str, str] = OrderedDict()
        self._last_user: dict[str, datetime] = {}
        self._hits: dict[str, deque] = {}
        self.stats = {"handled": 0, "blocked": 0, "ignored": 0, "duplicate": 0}

    def _remember(self, event_id: str, now: datetime) -> None:
        self._seen[event_id] = now.isoformat()
        while len(self._seen) > DEDUPE_CAP:
            self._seen.popitem(last=False)

    def _slack_allowlists_ready(self) -> bool:
        """Slack 이벤트는 워크스페이스·사용자·채널 허용 목록이 **모두** 설정돼 있을 때만 실행한다(fail-closed)."""
        return all(item is not None and len(item) > 0
                   for item in (self.allowed_teams, self.allowed_users, self.allowed_channels))

    def _seen_duplicate(self, event_id: str, extra_keys=()) -> bool:
        return any(k in self._seen for k in [event_id, *(k for k in extra_keys if k)])

    def _gate(self, user: str, channel: str, event_id: str | None, now: datetime, *,
              extra_keys=()) -> str | None:
        """차단 사유 코드 또는 None(통과). 허용 목록은 설정돼 있으면 fail-closed."""
        if self.allowed_users is not None and user not in self.allowed_users:
            return "unauthorized_user"
        if self.allowed_channels is not None and channel not in self.allowed_channels:
            return "unauthorized_channel"
        if not event_id:
            return None
        keys = [event_id] + [k for k in extra_keys if k]
        if any(k in self._seen for k in keys):
            return "duplicate_event"
        for k in keys:
            self._remember(k, now)
        last = self._last_user.get(user)
        if last is not None and (now - last).total_seconds() < self.cooldown_s:
            return "cooldown"
        hits = self._hits.setdefault(user, deque())
        now_ts = now.timestamp()
        while hits and now_ts - hits[0] > self.rate_window_s:
            hits.popleft()
        if len(hits) >= self.rate_max:
            return "rate_limited"
        hits.append(now_ts)
        self._last_user[user] = now
        return None

    def _reply(self, result: dict) -> dict:
        # 원문 PII 검사 → 이스케이프 → 길이 제한 → 최종 검사(_sanitize_and_clip) — 절단 후 검사 순서를 없앴다
        safe, findings, truncated = _sanitize_and_clip(result.get("reply") or "", self.env, REPLY_MAX_CHARS)
        out = dict(result)
        out["reply"] = safe
        out["truncated"] = truncated
        out["pii_blocked"] = bool(findings)
        if findings:
            out["warnings"] = list(result.get("warnings") or []) + [f"pii: {len(findings)}건 — 응답 차단"]
        return out

    def ask(self, text: str, *, user: str = "local-cli", channel: str = "local-cli",
            event_id: str | None = None, now: datetime | None = None, ctx: dict | None = None) -> dict:
        """로컬 CLI·테스트용 한 번 응답. 허용 목록이 설정돼 있으면 똑같이 대조한다."""
        now = _kst(now or self.clock())
        reason = self._gate(user, channel, event_id, now)
        if reason:
            self.stats["blocked" if reason.startswith("unauthorized") else "ignored"] += 1
            return {"status": "blocked" if reason.startswith("unauthorized") else "ignored",
                    "reason": reason, "command": None, "reply": None, "event_id": event_id,
                    "user": user, "channel": channel}
        ctx = ctx if ctx is not None else self.context_loader(self.root, self.env, now)
        res = answer(text, ctx)
        res.update({"status": "replied" if res["ok"] else "unknown_command",
                    "event_id": event_id, "user": user, "channel": channel})
        out = self._reply(res)
        self.stats["handled"] += 1
        return out

    def handle_event(self, event: dict, *, event_id: str | None = None, team_id: str | None = None,
                     now: datetime | None = None, ctx: dict | None = None) -> dict:
        """Slack Events API 이벤트 하나를 처리한다(게시 없음 — 반환된 reply 를 호출자가 보낸다)."""
        now = _kst(now or self.clock())
        if not self.enabled:
            self.stats["ignored"] += 1
            return {"status": "ignored", "reason": "disabled", "reply": None, "command": None}
        if not isinstance(event, dict):
            self.stats["ignored"] += 1
            return {"status": "ignored", "reason": "invalid_event", "reply": None, "command": None}
        if event.get("type") not in {"app_mention", "message"}:
            self.stats["ignored"] += 1
            return {"status": "ignored", "reason": "unsupported_type", "reply": None, "command": None}
        if event.get("bot_id") or event.get("subtype") in {"bot_message", "message_changed", "message_deleted"}:
            self.stats["ignored"] += 1
            return {"status": "ignored", "reason": "bot_message", "reply": None, "command": None}
        user = str(event.get("user") or "").strip()
        channel = str(event.get("channel") or "").strip()
        if not user or user == "USLACKBOT" or not channel:
            self.stats["ignored"] += 1
            return {"status": "ignored", "reason": "missing_user_or_channel", "reply": None, "command": None}
        team = str(team_id or "").strip()
        # P0 — Slack 이벤트는 워크스페이스·사용자·채널 허용 목록이 모두 설정돼 있을 때만 응답한다
        if not self._slack_allowlists_ready():
            self.stats["blocked"] += 1
            return {"status": "blocked", "reason": "allowlist_unset", "reply": None, "command": None,
                    "user": user, "channel": channel}
        if not team:
            self.stats["blocked"] += 1
            return {"status": "blocked", "reason": "missing_team", "reply": None, "command": None,
                    "user": user, "channel": channel}
        if team not in self.allowed_teams:
            self.stats["blocked"] += 1
            return {"status": "blocked", "reason": "unauthorized_team", "reply": None, "command": None,
                    "user": user, "channel": channel}
        eid = event_id
        ts = event.get("ts")
        if not eid and team and channel and ts:
            eid = f"{team}:{channel}:{ts}"
        if not eid:
            self.stats["blocked"] += 1
            return {"status": "blocked", "reason": "missing_event_id", "reply": None, "command": None,
                    "user": user, "channel": channel}
        # 같은 메시지가 message 와 app_mention 으로 따로 와도 team:channel:ts 로 한 번만
        ts_key = f"{team}:{channel}:{ts}" if ts else None
        extra = (ts_key,) if ts_key != eid else ()
        if self._seen_duplicate(eid, extra):           # 중복은 쿨다운·명령 판정 전에 바로 거른다
            self.stats["duplicate"] += 1
            return {"status": "ignored", "reason": "duplicate_event", "command": None, "reply": None,
                    "event_id": eid, "user": user, "channel": channel}
        # 명시적 명령이 아닌 일반 대화는 **쿨다운·중복 기록을 쓰기 전에** 걸러낸다(직후 정상 명령이 막히지 않게)
        text = str(event.get("text") or "")
        if normalize_command(text, strip_mention=(event.get("type") == "app_mention")) is None:
            self.stats["ignored"] += 1
            return {"status": "ignored", "reason": "not_a_command", "reply": None, "command": None,
                    "event_id": eid, "user": user, "channel": channel}
        reason = self._gate(user, channel, eid, now, extra_keys=extra)
        if reason:
            if reason == "duplicate_event":
                self.stats["duplicate"] += 1
            elif reason.startswith("unauthorized") or reason == "missing_event_id":
                self.stats["blocked"] += 1
            else:
                self.stats["ignored"] += 1
            return {"status": "blocked" if reason.startswith("unauthorized") else "ignored",
                    "reason": reason, "command": None, "reply": None, "event_id": eid,
                    "user": user, "channel": channel}
        ctx = ctx if ctx is not None else self.context_loader(self.root, self.env, now)
        res = answer(text, ctx)
        res.update({"status": "replied" if res["ok"] else "unknown_command",
                    "event_id": eid, "user": user, "channel": channel})
        out = self._reply(res)
        self.stats["handled"] += 1
        return out


def dry_run_event(payload, *, router: BotRouter, now: datetime | None = None) -> dict:
    """Slack Events API 페이로드(JSON dict) 한 건을 드라이런한다. 게시·파일 쓰기 0."""
    now = _kst(now or router.clock())
    if not isinstance(payload, dict):
        return {"dry_run": True, "status": "ignored", "reason": "invalid_payload", "would_reply": False,
                "reply": None, "command": None}
    event = payload.get("event")
    if not isinstance(event, dict):
        return {"dry_run": True, "status": "ignored", "reason": "missing_event", "would_reply": False,
                "reply": None, "command": None}
    res = router.handle_event(
        event, event_id=payload.get("event_id") or payload.get("envelope_id"),
        team_id=payload.get("team_id"), now=now, ctx=None,
    )
    out = dict(res)
    out["dry_run"] = True
    out["would_reply"] = bool(res.get("reply")) and res.get("status") in {"replied", "unknown_command"}
    return out
