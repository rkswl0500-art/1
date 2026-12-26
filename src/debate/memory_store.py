"""v27 — Personal Memory & Context Core (로컬 · LLM 0 · 외부 호출 0 · 유료 0).

  python -m debate.jarvis --remember "외출 전 충전기 챙기기" --tag pref [--ttl-hours 24] [--dry-run]
  python -m debate.jarvis --recall "충전기"
  python -m debate.jarvis --forget mem-1a2b3c4d
  python -m debate.jarvis --context-summary

원칙
  - 저장소: state/memory.jsonl (기본) · 0600 원자 저장(archive._atomic_text, 임시 파일 + os.replace).
  - 경로 보호: 저장소는 Git 저장소에서 무시되는 경로만(archive.ensure_safe_out), 심볼릭 링크 거부,
    기존 파일이 이 저장소 형식(엄격 JSONL 스키마)이 아니면 저장을 멈추고 원본을 보존한다.
  - 동시 저장: FileLock 으로 읽기→수정→저장 전체를 보호한다(두 저장이 겹쳐도 유실 없음).
  - 개인정보 가드: 공백·줄바꿈 정규화 **이후** 원문과 source 를 pii_guard 로 검사해 카드번호·주민등록번호·
    전화·이메일·금지 문자열(pii_guard)과 토큰·비밀번호 모양은 저장 거부. 기존 레코드도 읽을 때 검증한다.
    거부 사유에는 종류만 남기고 값은 화면·파일 어디에도 쓰지 않는다.
  - 태그: pref(선호) · fact(반복 사실) · decision(결정) · shift(3교대 리듬 메모).
  - 중복: 공백 정규화 + 대소문자 무시로 같은 태그의 같은 메모는 하나로 합친다(count 증가).
  - TTL: --ttl-hours 를 주면 만료 시각이 붙고, 만료된 메모는 recall/summary 에서 빠지며
    같은 now 기준으로 다음 저장 때 정리된다(시계는 모든 경로에서 같은 now 를 쓴다).
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock

from . import archive, pii_guard

KST = ZoneInfo("Asia/Seoul")
TAGS = ("pref", "fact", "decision", "shift")
TAG_LABELS = {"pref": "선호", "fact": "사실", "decision": "결정", "shift": "근무 리듬"}
MAX_NOTE_CHARS = 500
MAX_ITEMS = 500
MAX_TTL_HOURS = 24 * 365
SUMMARY_MAX_CHARS = 600
LOCK_TIMEOUT_S = 10.0

#: 레코드에 허용되는 키 — 그 밖의 키나 형식이면 손상으로 보고 저장을 멈춘다.
RECORD_KEYS = frozenset({"id", "tag", "note", "source", "created_at", "updated_at", "count", "expires_at"})
REQUIRED_KEYS = ("id", "tag", "note", "created_at", "updated_at")
ID_RE = re.compile(r"^mem-[0-9a-f]{8}$")
SOURCE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")

#: 토큰·비밀번호 모양 — 종류 이름만 돌려주고 값은 절대 남기지 않는다.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("토큰", re.compile(r"(?i)(?<![A-Za-z0-9])(?:xox[baprs]-[A-Za-z0-9-]{8,}|gh[pousr]_[A-Za-z0-9]{16,}"
                        r"|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})(?![A-Za-z0-9])")),
    ("비밀번호", re.compile(r"(?i)(?:password|passwd|비밀번호|비번|secret|api[_ -]?key|access[_ -]?token)"
                          r"\s*[:=]\s*\S+")),
)


class MemoryStoreError(Exception):
    """손상·경로 문제 — 저장을 멈추고 원본을 보존한다(값은 메시지에 넣지 않는다)."""


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _iso(when: datetime) -> str:
    return when.astimezone(KST).isoformat(timespec="seconds")


def _parse_iso(value) -> datetime | None:
    if not value or not isinstance(value, str) or not ISO_RE.fullmatch(value):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(KST)


def parse_now(raw) -> datetime | None:
    """--memory-now 검증 — 비어 있으면 None(지금), 잘못된 ISO 면 예외."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        raise MemoryStoreError("--memory-now 가 ISO 시각이 아닙니다") from None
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


def check_source(source: str, env: dict | None = None) -> dict:
    """source 검증 — 형식(영문·숫자·_.-)과 같은 개인정보·금지 문자열 정책(env DENYLIST 포함)을 쓴다."""
    text = str(source if source is not None else "cli").strip()
    if not SOURCE_RE.fullmatch(text):
        return {"ok": False, "reason": "source 는 영문·숫자·_.- 1~40자만 허용합니다", "kinds": []}
    return validate_note(text, env)


def sensitive_kinds(text: str, env: dict | None = None) -> list[str]:
    """정규화한 원문에서 개인정보·비밀값 **종류만** 돌려준다(길이 제한 없음 · 값 미반환).

    v28 — 세션·제안 저장 전 원문 검사에도 같은 정책을 쓴다(절단 전 전체 입력 검사).
    """
    norm = re.sub(r"\s+", " ", str(text or "").strip())
    kinds: list[str] = []
    denylist = pii_guard.load_denylist(env)
    for finding in pii_guard.scan_text(norm, denylist=denylist, source="memory"):
        if finding["kind"] not in kinds:
            kinds.append(finding["kind"])
    for kind, pattern in SECRET_PATTERNS:
        if pattern.search(norm) and kind not in kinds:
            kinds.append(kind)
    return kinds


def validate_note(note: str, env: dict | None = None) -> dict:
    """메모 검증 — (ok, reason, kinds). 정규화한 원문에 대해 검사하고 값은 돌려주지 않는다."""
    text = re.sub(r"\s+", " ", str(note or "").strip())
    if not text:
        return {"ok": False, "reason": "빈 메모는 저장할 수 없습니다", "kinds": []}
    if len(text) > MAX_NOTE_CHARS:
        return {"ok": False, "reason": f"메모가 너무 깁니다(최대 {MAX_NOTE_CHARS}자)", "kinds": []}
    kinds = sensitive_kinds(text, env)
    if kinds:
        return {"ok": False, "reason": "개인정보·비밀값 모양이 있어 저장하지 않았습니다", "kinds": kinds}
    return {"ok": True, "reason": "", "kinds": []}


def _check_record(rec, lineno: int, env: dict | None) -> None:
    """기존 레코드 엄격 검증 — 손상·PII 가 있으면 MemoryStoreError(원문은 메시지에 넣지 않는다)."""
    if not isinstance(rec, dict):
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: 객체가 아닙니다 — 원본을 보존하고 중단합니다")
    extra = set(rec) - RECORD_KEYS
    missing = [k for k in REQUIRED_KEYS if k not in rec]
    if extra or missing:
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: 스키마가 맞지 않습니다 — 원본을 보존하고 중단합니다")
    if not isinstance(rec.get("id"), str) or not ID_RE.fullmatch(rec["id"]):
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: id 형식 오류 — 원본을 보존하고 중단합니다")
    if rec.get("tag") not in TAGS:
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: 알 수 없는 태그 — 원본을 보존하고 중단합니다")
    if not isinstance(rec.get("note"), str) or not isinstance(rec.get("created_at"), str) \
            or not isinstance(rec.get("updated_at"), str):
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: 필드 형식 오류 — 원본을 보존하고 중단합니다")
    source = rec.get("source", "cli")
    if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: source 형식 오류 — 원본을 보존하고 중단합니다")
    if check_source(source, env)["ok"] is False or validate_note(rec["note"], env)["ok"] is False:
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: 개인정보·비밀값 검사를 통과하지 못함 — 원본을 보존하고 중단합니다")
    if _parse_iso(rec["created_at"]) is None or _parse_iso(rec["updated_at"]) is None:
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: created_at·updated_at 은 엄격한 ISO 날짜여야 합니다 — 원본을 보존하고 중단합니다")
    if "count" in rec and (not isinstance(rec["count"], int) or isinstance(rec["count"], bool) or rec["count"] < 1):
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: count 형식 오류 — 원본을 보존하고 중단합니다")
    if rec.get("expires_at") is not None and _parse_iso(rec["expires_at"]) is None:
        raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: expires_at 형식 오류 — 원본을 보존하고 중단합니다")


def _check_path(path: Path) -> None:
    """저장소 경로 보호 — 심볼릭 링크·Git 비무시 경로·디렉터리 거부."""
    if path.is_symlink():
        raise MemoryStoreError("기억 저장소 경로가 심볼릭 링크입니다 — 거부합니다")
    if path.exists() and not path.is_file():
        raise MemoryStoreError("기억 저장소 경로가 일반 파일이 아닙니다 — 거부합니다")
    try:
        archive.ensure_safe_out(path.parent)          # Git 저장소 안이면 무시되는 폴더만 허용
    except ValueError as exc:
        raise MemoryStoreError(str(exc)) from None


def _check_lock_path(lock_path: Path) -> None:
    """잠금 파일 경로도 똑같이 보호한다 — 심볼릭 링크·디렉터리 거부, Git 비무시 경로 거부."""
    if lock_path.is_symlink():
        raise MemoryStoreError("기억 저장소 잠금 경로가 심볼릭 링크입니다 — 거부합니다")
    if lock_path.exists() and not lock_path.is_file():
        raise MemoryStoreError("기억 저장소 잠금 경로가 일반 파일이 아닙니다 — 거부합니다")
    try:
        archive.ensure_safe_out(lock_path.parent)
    except ValueError as exc:
        raise MemoryStoreError(str(exc)) from None


class MemoryStore:
    """0600 JSONL 개인 기억 저장소 — 파일 하나 · LLM 0 · 네트워크 0."""

    def __init__(self, root: Path | str, env: dict | None = None, *, path: Path | str | None = None):
        self.root = Path(root)
        self.env = dict(env or {})
        self.path = Path(path).expanduser() if path is not None else default_path(self.root, self.env)

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def _check_paths(self) -> None:
        """ 잠금 파일·폴더를 만들기 **전에** 저장소와 잠금 경로를 모두 검사한다."""
        _check_path(self.path)
        _check_lock_path(self.lock_path)

    def _lock(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = FileLock(str(self.lock_path), timeout=LOCK_TIMEOUT_S)
        return lock

    # ── 읽기/쓰기 ────────────────────────────────────────────────────────────
    def _read_all(self) -> list[dict]:
        """엄격 읽기 — 손상된 줄·스키마 오류·PII 는 MemoryStoreError(원본 보존)."""
        if not self.path.exists():
            return []
        if self.path.is_symlink():
            raise MemoryStoreError("기억 저장소 경로가 심볼릭 링크입니다 — 거부합니다")
        try:
            raw = self.path.read_text(encoding="utf8")
        except (OSError, UnicodeDecodeError):
            raise MemoryStoreError("기억 저장소를 읽지 못했습니다 — 원본을 보존하고 중단합니다") from None
        if raw and not raw.endswith("\n"):
            raise MemoryStoreError("기억 저장소가 완전한 JSONL 형식이 아닙니다 — 원본을 보존하고 중단합니다")
        out: list[dict] = []
        seen: set[str] = set()
        for lineno, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: JSON 손상 — 원본을 보존하고 중단합니다") from None
            _check_record(rec, lineno, self.env)
            if rec["id"] in seen:
                raise MemoryStoreError(f"기억 저장소 {lineno}번째 줄: 중복 id — 원본을 보존하고 중단합니다")
            seen.add(rec["id"])
            out.append(rec)
        return out

    def _save(self, records: list[dict], now: datetime) -> None:
        """같은 now 기준으로 만료 정리 후 0600 원자 저장(호출자가 이미 락을 잡고 있다)."""
        _check_path(self.path)
        keep = [r for r in records if not _expired(r, now)]
        keep.sort(key=lambda r: str(r.get("updated_at") or ""))
        if len(keep) > MAX_ITEMS:
            keep = keep[-MAX_ITEMS:]
        keep.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id"))))
        body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in keep)
        archive._atomic_text(self.path, body)          # 0600 원자 저장
        try:
            os.chmod(self.lock_path, 0o600)
        except OSError:
            pass

    def active(self, now: datetime | None = None) -> list[dict]:
        now = _kst(now)
        return [r for r in self._read_all() if not _expired(r, now)]

    def counts(self, now: datetime | None = None) -> dict:
        items = self.active(now)
        by_tag = {t: sum(1 for r in items if r.get("tag") == t) for t in TAGS}
        return {"total": len(items), "by_tag": by_tag}

    # ── 기능 ────────────────────────────────────────────────────────────────
    def remember(self, note: str, tag: str, *, source: str = "cli", now: datetime | None = None,
                 ttl_hours: float | None = None, dry_run: bool = False) -> dict:
        now = _kst(now)
        if tag not in TAGS:
            return {"ok": False, "error": f"알 수 없는 태그 — {'|'.join(TAGS)} 중 하나", "kinds": []}
        src_check = check_source(source, self.env)
        if not src_check["ok"]:
            return {"ok": False, "error": src_check["reason"], "kinds": src_check["kinds"]}
        text = re.sub(r"\s+", " ", str(note or "").strip())
        if not text:
            return {"ok": False, "error": "빈 메모는 저장할 수 없습니다", "kinds": []}
        check = validate_note(text, self.env)          # 정규화 이후 원문 검사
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
        self._check_paths()            # 잠금 파일·폴더를 만들기 전에 저장소·잠금 경로를 먼저 검사
        if dry_run:                    # 드라이런은 락·폴더·파일을 만들지 않는다
            return self._remember_apply(self._read_all(), text=text, tag=tag, source=source, now=now,
                                        expires_at=expires_at, dry_run=True)
        with self._lock():
            return self._remember_apply(self._read_all(), text=text, tag=tag, source=source, now=now,
                                        expires_at=expires_at, dry_run=False)

    def _remember_apply(self, all_records: list[dict], *, text: str, tag: str, source: str, now: datetime,
                        expires_at: str | None, dry_run: bool) -> dict:
        live = [r for r in all_records if not _expired(r, now)]
        norm = _norm(text)
        for rec in live:
            if rec.get("tag") == tag and _norm(rec.get("note", "")) == norm:
                updated = dict(rec)
                updated["updated_at"] = _iso(now)
                updated["count"] = int(rec.get("count") or 1) + 1
                if expires_at:
                    updated["expires_at"] = expires_at
                if not dry_run:
                    rec.update(updated)
                    self._save(all_records, now)
                return {"ok": True, "record": updated, "deduped": True, "kinds": [], "dry_run": dry_run}
        existing_ids = {str(r.get("id")) for r in all_records}
        mem_id = "mem-" + secrets.token_hex(4)
        while mem_id in existing_ids:
            mem_id = "mem-" + secrets.token_hex(4)
        rec = {"id": mem_id, "tag": tag, "note": text, "source": str(source).strip(),
               "created_at": _iso(now), "updated_at": _iso(now), "count": 1, "expires_at": expires_at}
        if not dry_run:
            all_records.append(rec)
            self._save(all_records, now)
        return {"ok": True, "record": rec, "deduped": False, "kinds": [], "dry_run": dry_run}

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

    def forget(self, memory_id: str, *, now: datetime | None = None, dry_run: bool = False) -> dict:
        now = _kst(now)
        if not isinstance(memory_id, str) or not ID_RE.fullmatch(memory_id):
            return {"ok": False, "error": "기억 ID 형식이 올바르지 않습니다 (mem-xxxxxxxx)", "removed": None}
        self._check_paths()
        if dry_run:
            return self._forget_apply(self._read_all(), memory_id, now=now, dry_run=True)
        with self._lock():
            return self._forget_apply(self._read_all(), memory_id, now=now, dry_run=False)

    def _forget_apply(self, all_records: list[dict], memory_id: str, *, now: datetime, dry_run: bool) -> dict:
        hit = next((r for r in all_records if r.get("id") == memory_id), None)
        if hit is None:
            return {"ok": False, "error": f"기억 {memory_id} 을(를) 찾지 못했습니다", "removed": None}
        remaining = [r for r in all_records if r.get("id") != memory_id]
        if not dry_run:
            self._save(remaining, now)
        return {"ok": True, "removed": {"id": hit["id"], "tag": hit["tag"]}, "dry_run": dry_run}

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
    """--remember / --recall / --forget / --context-summary 처리. 외부 호출 0.

    --dry-run 이면 저장·삭제를 하지 않고 결과만 미리 보여 준다.
    """
    root = Path(root) if root is not None else Path.cwd()
    as_json = bool(getattr(args, "memory_json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        store = MemoryStore(root, env, path=getattr(args, "memory_path", None))
        now = parse_now(getattr(args, "memory_now", None))
        return _cli(args, store, now=now, as_json=as_json, dry_run=dry_run)
    except MemoryStoreError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"기억 저장소 오류 — {exc}")
        return 2


def _cli(args, store: MemoryStore, *, now, as_json: bool, dry_run: bool) -> int:
    if args.remember is not None:
        tag = getattr(args, "tag", None)
        if not tag:
            print("--remember 에는 --tag pref|fact|decision|shift 가 필요합니다")
            return 2
        res = store.remember(args.remember, tag, source=getattr(args, "memory_source", None) or "cli",
                             now=now, ttl_hours=getattr(args, "ttl_hours", None), dry_run=dry_run)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        elif res["ok"]:
            verb = "이미 기억하고 있음(합침)" if res.get("deduped") else "기억 저장"
            if dry_run:
                verb = "[미리보기 · 저장 안 함] " + verb
            print(f"{verb} — {format_record(res['record'])}")
        else:
            kinds = ", ".join(res.get("kinds") or [])
            tail = f" (걸림: {kinds})" if kinds else ""
            print(f"저장 거부 — {res.get('error')}{tail}")
        return 0 if res["ok"] else 2

    if args.recall is not None:
        hits = store.recall(args.recall, now=now, limit=int(getattr(args, "memory_limit", 5) or 5))
        if as_json:
            print(json.dumps({"hits": hits}, ensure_ascii=False))          # 검색어는 되풀이하지 않는다
        elif hits:
            print(f"기억 검색 — {len(hits)}건")                             # 검색어 원문 미출력(PII 안전)
            for rec in hits:
                print(" · " + format_record(rec))
        else:
            print("기억 검색 — 맞는 기억 없음")
        return 0

    if args.forget is not None:
        res = store.forget(args.forget, now=now, dry_run=dry_run)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        elif res["ok"]:
            verb = "[미리보기 · 삭제 안 함] 삭제 예정" if dry_run else "기억 삭제"
            print(f"{verb} — {res['removed']['id']} [{TAG_LABELS.get(res['removed']['tag'], res['removed']['tag'])}]")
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
