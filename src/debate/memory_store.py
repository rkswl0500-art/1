"""v27 — Personal Memory & Context Core (로컬 · LLM 0 · 외부 호출 0 · 유료 0).

  python -m debate.jarvis --remember "외출 전 충전기 챙기기" --tag pref [--ttl-hours 24]
  python -m debate.jarvis --recall "충전기"
  python -m debate.jarvis --forget mem-1a2b3c4d
  python -m debate.jarvis --context-summary

원칙
  - 저장소: state/memory.jsonl (기본) · 0600 원자 저장(archive._atomic_text, 임시 파일 + os.replace).
  - 개인정보 가드: 카드번호·주민등록번호·전화·이메일·금지 문자열(pii_guard)과 토큰·비밀번호 모양은
    **저장 거부**. 거부 사유에는 종류만 남기고 값은 화면·파일 어디에도 쓰지 않는다.
  - 태그: pref(선호) · fact(반복 사실) · decision(결정) · shift(3교대 리듬 메모).
  - 중복: 공백 정규화 + 대소문자 무시로 같은 태그의 같은 메모는 하나로 합친다(count 증가).
  - TTL: --ttl-hours 를 주면 만료 시각이 붙고, 만료된 메모는 recall/summary 에서 빠지며
    다음 저장 때 정리된다.
  - provenance: source(기본 cli) · created_at · updated_at.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import archive, pii_guard

KST = ZoneInfo("Asia/Seoul")
TAGS = ("pref", "fact", "decision", "shift")
TAG_LABELS = {"pref": "선호", "fact": "사실", "decision": "결정", "shift": "근무 리듬"}
MAX_NOTE_CHARS = 500
MAX_ITEMS = 500
MAX_TTL_HOURS = 24 * 365
SUMMARY_MAX_CHARS = 600

#: 토큰·비밀번호 모양 — 종류 이름만 돌려주고 값은 절대 남기지 않는다.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("토큰", re.compile(r"(?i)(?<![A-Za-z0-9])(?:xox[baprs]-[A-Za-z0-9-]{8,}|gh[pousr]_[A-Za-z0-9]{16,}"
                        r"|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})(?![A-Za-z0-9])")),
    ("비밀번호", re.compile(r"(?i)(?:password|passwd|비밀번호|비번|secret|api[_ -]?key|access[_ -]?token)"
                          r"\s*[:=]\s*\S+")),
)


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _iso(when: datetime) -> str:
    return when.astimezone(KST).isoformat(timespec="seconds")


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def default_path(root: Path | str, env: dict | None = None) -> Path:
    """기본 저장소 경로 — env JARVIS_MEMORY_PATH 가 있으면 상대 경로는 root 기준."""
    raw = str((env or {}).get("JARVIS_MEMORY_PATH") or "").strip()
    if not raw:
        return Path(root) / "state" / "memory.jsonl"
    p = Path(raw).expanduser()
    return p if p.is_absolute() else Path(root) / p


def _norm(note: str) -> str:
    return re.sub(r"\s+", " ", str(note or "").strip()).casefold()


def validate_note(note: str, env: dict | None = None) -> dict:
    """메모 검증 — (ok, reason, kinds). 거부해도 값은 돌려주지 않는다."""
    text = str(note or "").strip()
    if not text:
        return {"ok": False, "reason": "빈 메모는 저장할 수 없습니다", "kinds": []}
    if len(text) > MAX_NOTE_CHARS:
        return {"ok": False, "reason": f"메모가 너무 깁니다(최대 {MAX_NOTE_CHARS}자)", "kinds": []}
    kinds: list[str] = []
    denylist = pii_guard.load_denylist(env)
    for finding in pii_guard.scan_text(text, denylist=denylist, source="memory"):
        if finding["kind"] not in kinds:
            kinds.append(finding["kind"])
    for kind, pattern in SECRET_PATTERNS:
        if pattern.search(text) and kind not in kinds:
            kinds.append(kind)
    if kinds:
        return {"ok": False, "reason": "개인정보·비밀값 모양이 있어 저장하지 않았습니다", "kinds": kinds}
    return {"ok": True, "reason": "", "kinds": []}


class MemoryStore:
    """0600 JSONL 개인 기억 저장소 — 파일 하나 · LLM 0 · 네트워크 0."""

    def __init__(self, root: Path | str, env: dict | None = None, *, path: Path | str | None = None):
        self.root = Path(root)
        self.env = dict(env or {})
        self.path = Path(path) if path is not None else default_path(self.root, self.env)

    # ── 읽기/쓰기 ────────────────────────────────────────────────────────────
    def _read_all(self) -> list[dict]:
        if not self.path.is_file():
            return []
        out: list[dict] = []
        try:
            raw = self.path.read_text(encoding="utf8")
        except OSError:
            return []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("id") and rec.get("note"):
                out.append(rec)
        return out

    def _save(self, records: list[dict]) -> None:
        # 만료 정리 + 상한 — 최신 updated_at 우선 보존
        now = _kst(None)
        keep = [r for r in records if not _expired(r, now)]
        keep.sort(key=lambda r: str(r.get("updated_at") or ""))
        if len(keep) > MAX_ITEMS:
            keep = keep[-MAX_ITEMS:]
        keep.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id"))))
        body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in keep)
        archive._atomic_text(self.path, body)          # 0600 원자 저장

    def active(self, now: datetime | None = None) -> list[dict]:
        now = _kst(now)
        return [r for r in self._read_all() if not _expired(r, now)]

    def counts(self, now: datetime | None = None) -> dict:
        items = self.active(now)
        by_tag = {t: sum(1 for r in items if r.get("tag") == t) for t in TAGS}
        return {"total": len(items), "by_tag": by_tag}

    # ── 기능 ────────────────────────────────────────────────────────────────
    def remember(self, note: str, tag: str, *, source: str = "cli", now: datetime | None = None,
                 ttl_hours: float | None = None) -> dict:
        now = _kst(now)
        if tag not in TAGS:
            return {"ok": False, "error": f"알 수 없는 태그 — {'|'.join(TAGS)} 중 하나", "kinds": []}
        check = validate_note(note, self.env)
        if not check["ok"]:
            return {"ok": False, "error": check["reason"], "kinds": check["kinds"]}
        expires_at = None
        if ttl_hours is not None:
            try:
                ttl = float(ttl_hours)
            except (TypeError, ValueError):
                return {"ok": False, "error": "ttl-hours 는 숫자여야 합니다", "kinds": []}
            if not (0 < ttl <= MAX_TTL_HOURS):
                return {"ok": False, "error": f"ttl-hours 는 0 초과 {MAX_TTL_HOURS} 이하", "kinds": []}
            expires_at = _iso(now + timedelta(hours=ttl))
        text = re.sub(r"\s+", " ", str(note).strip())
        all_records = self._read_all()
        live = [r for r in all_records if not _expired(r, now)]
        norm = _norm(text)
        for rec in live:
            if rec.get("tag") == tag and _norm(rec.get("note", "")) == norm:
                rec["updated_at"] = _iso(now)
                rec["count"] = int(rec.get("count") or 1) + 1
                if expires_at:
                    rec["expires_at"] = expires_at
                self._save(all_records)
                return {"ok": True, "record": rec, "deduped": True, "kinds": []}
        existing_ids = {str(r.get("id")) for r in all_records}
        mem_id = "mem-" + secrets.token_hex(4)
        while mem_id in existing_ids:
            mem_id = "mem-" + secrets.token_hex(4)
        rec = {"id": mem_id, "tag": tag, "note": text, "source": str(source or "cli")[:40],
               "created_at": _iso(now), "updated_at": _iso(now), "count": 1, "expires_at": expires_at}
        all_records.append(rec)
        self._save(all_records)
        return {"ok": True, "record": rec, "deduped": False, "kinds": []}

    def recall(self, query: str = "", *, now: datetime | None = None, limit: int = 5) -> list[dict]:
        now = _kst(now)
        items = self.active(now)
        tokens = [t.casefold() for t in re.split(r"[\s,.;:!?\"'()\[\]{}]+", str(query or "")) if len(t) >= 2]
        scored = []
        for rec in items:
            hay = f"{rec.get('note', '')} {rec.get('tag', '')} {TAG_LABELS.get(rec.get('tag'), '')}".casefold()
            score = sum(1 for t in tokens if t in hay)
            if tokens and score == 0:
                continue
            scored.append((score, str(rec.get("updated_at") or ""), rec))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        out = []
        for score, _ts, rec in scored[: max(1, int(limit))]:
            item = dict(rec)
            item["score"] = score
            out.append(item)
        return out

    def forget(self, memory_id: str, *, now: datetime | None = None) -> dict:
        now = _kst(now)
        all_records = self._read_all()
        hit = next((r for r in all_records if r.get("id") == memory_id), None)
        if hit is None:
            return {"ok": False, "error": f"기억 {memory_id} 을(를) 찾지 못했습니다", "removed": None}
        remaining = [r for r in all_records if r.get("id") != memory_id]
        self._save(remaining if remaining else all_records[:0])   # 빈 파일도 0600 으로 남긴다
        _ = now
        return {"ok": True, "removed": hit}

    def summary(self, now: datetime | None = None, max_chars: int = SUMMARY_MAX_CHARS) -> str:
        now = _kst(now)
        items = self.active(now)
        if not items:
            return "기억 요약 — 저장된 기억 없음"
        lines = [f"기억 요약 ({len(items)}개)"]
        for tag in TAGS:
            group = [r for r in items if r.get("tag") == tag]
            if not group:
                continue
            notes = []
            for rec in sorted(group, key=lambda r: str(r.get("updated_at") or ""), reverse=True):
                note = str(rec.get("note", ""))
                if rec.get("expires_at"):
                    note += f" (만료 {str(rec['expires_at'])[5:16].replace('T', ' ')})"
                notes.append(note)
            lines.append(f"· {TAG_LABELS[tag]}: " + " / ".join(notes))
        text = "\n".join(lines)
        if len(text) > max_chars:
            text = text[: max(0, max_chars - 1)] + "…"
        return text


def _expired(rec: dict, now: datetime) -> bool:
    exp = _parse_iso(rec.get("expires_at"))
    return bool(exp and exp <= now)


def format_record(rec: dict) -> str:
    line = f"{rec.get('id')} [{TAG_LABELS.get(rec.get('tag'), rec.get('tag'))}] {rec.get('note')}"
    if rec.get("expires_at"):
        line += f" · 만료 {str(rec['expires_at'])[:16].replace('T', ' ')}"
    if int(rec.get("count") or 1) > 1:
        line += f" · {rec['count']}회 기록"
    return line


def context_summary(root: Path | str, env: dict | None = None, *, now: datetime | None = None,
                    max_chars: int = SUMMARY_MAX_CHARS) -> str:
    return MemoryStore(root, env).summary(now=now, max_chars=max_chars)


# ── CLI ───────────────────────────────────────────────────────────────────────
def cli(args, *, root: Path | str | None = None, env: dict | None = None) -> int:
    """--remember / --recall / --forget / --context-summary 처리. 외부 호출 0."""
    root = Path(root) if root is not None else Path.cwd()
    store = MemoryStore(root, env, path=getattr(args, "memory_path", None))
    now = _parse_iso(getattr(args, "memory_now", None))
    as_json = bool(getattr(args, "memory_json", False))

    if args.remember is not None:
        tag = getattr(args, "tag", None)
        if not tag:
            print("--remember 에는 --tag pref|fact|decision|shift 가 필요합니다")
            return 2
        res = store.remember(args.remember, tag, source=getattr(args, "memory_source", "cli"),
                             now=now, ttl_hours=getattr(args, "ttl_hours", None))
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        elif res["ok"]:
            verb = "이미 기억하고 있음(합침)" if res.get("deduped") else "기억 저장"
            print(f"{verb} — {format_record(res['record'])}")
        else:
            kinds = ", ".join(res.get("kinds") or [])
            tail = f" (걸림: {kinds})" if kinds else ""
            print(f"저장 거부 — {res.get('error')}{tail}")
        return 0 if res["ok"] else 2

    if args.recall is not None:
        hits = store.recall(args.recall, now=now, limit=int(getattr(args, "memory_limit", 5) or 5))
        if as_json:
            print(json.dumps({"query": args.recall, "hits": hits}, ensure_ascii=False))
        elif hits:
            print(f"기억 검색 — '{args.recall}' {len(hits)}건")
            for rec in hits:
                print(" · " + format_record(rec))
        else:
            print(f"기억 검색 — '{args.recall}' 맞는 기억 없음")
        return 0

    if args.forget is not None:
        res = store.forget(args.forget, now=now)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        elif res["ok"]:
            print("기억 삭제 — " + format_record(res["removed"]))
        else:
            print(res["error"])
        return 0 if res["ok"] else 2

    if args.context_summary:
        if as_json:
            print(json.dumps({"summary": store.summary(now=now), "counts": store.counts(now)},
                             ensure_ascii=False))
        else:
            print(store.summary(now=now))
        return 0
    return 0
