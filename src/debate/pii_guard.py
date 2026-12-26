"""v15 — 개인정보 유출 방지 가드 (스캔 전용 · 외부 호출 0회 · 유료 0).

  python -m debate.jarvis --pii-scan [PATH ...] [--pii-history] [--pii-deny 단어,단어]
  JARVIS_PII_DENYLIST=단어1,단어2   — 파일에 남으면 안 되는 문자열(이름·별명·회사명 등)

찾는 것
  · 한국 휴대폰(01X-XXXX-XXXX · 01XXXXXXXXX · +82 10-XXXX-XXXX 모양) · 유선 전화(02·031·070 등)
  · 이메일 — 공용·예시 도메인(example.com/invalid/org/net · *.example · 메일 서비스 알림 도메인 openai.com ·
    openrouter.ai · groq.com · google.com)만 면제하고 나머지는 모두 찾는다
  · 카드번호 — 구분자 4-4-4-4 모양 또는 Luhn 검사를 통과한 13~19자리 숫자
  · 주민등록번호 모양(YYMMDD-성별자리 7자리) — 체크섬과 무관하게 모양만으로 찾는다
  · 금지 문자열(JARVIS_PII_DENYLIST)

원칙
  - 결과에는 **파일·줄·종류만** — 찾은 값은 화면·로그·JSON 어디에도 쓰지 않는다(유출 방지 도구가 값을 다시 흘리면 안 됨).
  - git 이 추적하는 파일은 건너뜀 규칙(.gitignore·.env·logs 등)보다 우선해서 검사한다.
  - `scan_git_history()` 는 과거 커밋의 **추가된 줄**도 같은 규칙으로 검사한다(보고만 — 공개 이력을 재작성하지 않는다).
  - 화면·로그·배포 산출물: `status_page` 는 렌더링한 HTML 을 `scan_text()` 로 한 번 더 확인한다.
"""

from __future__ import annotations

import html as html_lib
import os
import re
import subprocess
from pathlib import Path

#: 공용·예시 도메인과 이 앱이 다루는 메일 서비스 알림 도메인 — 이 도메인만 이메일 검사에서 면제한다.
PUBLIC_EMAIL_DOMAINS = frozenset({
    "example.com", "example.invalid", "example.org", "example.net",
    "openai.com", "openrouter.ai", "groq.com", "google.com", "b.com",
})
PUBLIC_EMAIL_SUFFIXES = (".example", ".openai.com", ".openrouter.ai", ".groq.com", ".google.com")

MOBILE_RE = re.compile(r"(?<![0-9])(?:\+?82[- .]?|0)1[016789][- .]?[0-9]{3,4}[- .]?[0-9]{4}(?![0-9])")
LANDLINE_RE = re.compile(
    r"(?<![0-9])0(?:2|3[1-3]|4[1-4]|5[1-4]|6[1-4]|70|80)[- .][0-9]{3,4}[- .][0-9]{4}(?![0-9])"
)
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
RRN_RE = re.compile(r"(?<![0-9])[0-9]{6}[- ]?[1-4][0-9]{6}(?![0-9])")
CARD_SEP_RE = re.compile(r"(?<![0-9])[0-9]{4}[- ][0-9]{4}[- ][0-9]{4}[- ][0-9]{4}(?![0-9])")
CARD_DIGITS_RE = re.compile(r"(?<![0-9])[0-9]{13,19}(?![0-9])")

KIND_MOBILE = "휴대폰"
KIND_LANDLINE = "유선 전화"
KIND_EMAIL = "이메일"
KIND_CARD = "카드번호"
KIND_RRN = "주민등록번호"
KIND_DENY = "금지 문자열"
KIND_ORDER = (KIND_RRN, KIND_CARD, KIND_MOBILE, KIND_LANDLINE, KIND_EMAIL, KIND_DENY)

SCAN_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache",
    "state", "logs", "archive", "reports", "data", "dist", "build", ".mypy_cache", "downloads",
}
SCAN_SKIP_FILES = {".env"}
#: 이진(바이너리) 확장자만 건너뛴다 — .html·.md·.json 같은 텍스트 산출물은 **검사 대상**이다.
#: (git 이 추적하는 파일은 아래 건너뜀 규칙과 무관하게 검사한다.)
BINARY_SUFFIX = {
    ".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".zip", ".gz", ".db", ".sqlite",
    ".pdf", ".xlsx", ".docx", ".ttf", ".woff", ".woff2", ".mp3", ".mp4", ".bin",
}
SCAN_SKIP_SUFFIX = BINARY_SUFFIX
MAX_SCAN_BYTES = 2_000_000
MAX_FINDINGS = 200


def _printable_ratio(text: str) -> float:
    if not text:
        return 0.0
    good = sum(1 for ch in text[:4096] if ch.isprintable() or ch in "\r\n\t")
    return good / min(len(text), 4096)


def _decode_text(raw: bytes) -> tuple[str | None, str]:
    """BOM·내용 기반 디코딩 — UTF-16(LE/BE, BOM 유무)·UTF-8 BOM·UTF-8.

    사람이 읽을 수 없는 이진 내용이면 (None, "binary") — 조용히 통과시키지 않는다.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            return None, "binary"
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            return None, "binary"
    if b"\x00" in raw[:4096]:
        even_nul = raw[:4096:2].count(0)
        odd_nul = raw[1:4096:2].count(0)
        enc = "utf-16-le" if odd_nul >= even_nul and odd_nul > 0 else "utf-16-be"
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            return None, "binary"
        return (text, enc) if _printable_ratio(text) >= 0.85 else (None, "binary")
    try:
        return raw.decode("utf-8"), "utf-8"          # 엄격 UTF-8 — 잘못된 바이트는 실패로 간주
    except UnicodeDecodeError:
        pass
    try:
        text = raw.decode("cp949")                   # 한국 Windows 텍스트(CP949)
    except UnicodeDecodeError:
        return None, "binary"
    return (text, "cp949") if _printable_ratio(text) >= 0.85 else (None, "binary")


def _looks_text_bytes(head: bytes) -> bool:
    """확장자와 무관하게 내용이 텍스트인지(예: .png 로 저장된 일반 텍스트) 확인한다."""
    if not head:
        return False
    text, how = _decode_text(head)
    return text is not None and how != "binary" and _printable_ratio(text) >= 0.85


def _mask_terms(text, terms) -> str:
    """금지 문자열을 *** 로 가린다."""
    out = str(text)
    for t in terms or ():
        if t and len(t) >= 2:
            out = re.sub(re.escape(t), "***", out, flags=re.I)
    return out


def _mask_label(text, terms) -> str:
    """보고에 쓰는 파일명·경로 마스킹 — 금지 문자열 + 개인정보 탐지 규칙(전화·이메일·카드·주민번호) 모두 적용.

    검사 결과 자체가 유출 경로가 되지 않게 한다(예: 파일 이름에 번호·메일이 들어 있는 경우).
    """
    out = _mask_terms(text, terms)
    out = MOBILE_RE.sub("***", out)
    out = LANDLINE_RE.sub("***", out)
    out = RRN_RE.sub("***", out)
    out = CARD_SEP_RE.sub("***", out)
    out = CARD_DIGITS_RE.sub(lambda m: "***" if luhn_ok(m.group(0)) else m.group(0), out)
    out = EMAIL_RE.sub(lambda m: m.group(0) if _email_allowed(m.group(0)) else "***", out)
    return out


def luhn_ok(digits: str) -> bool:
    """카드번호 Luhn 검사(13~19자리 숫자)."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = ord(ch) - 48
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def load_denylist(env=None, extra=None) -> list[str]:
    """JARVIS_PII_DENYLIST(쉼표 구분) + extra — 2자 이상, 대소문자 무시, 중복 제거."""
    terms: list[str] = []
    raw = ""
    if isinstance(env, dict):
        raw = env.get("JARVIS_PII_DENYLIST") or ""
    if isinstance(env, str):
        raw = env
    candidates = [t.strip() for t in str(raw).split(",")]
    if extra:
        for item in ([extra] if isinstance(extra, str) else list(extra)):
            candidates += [t.strip() for t in str(item).split(",")]
    seen = set()
    for term in candidates:
        low = term.lower()
        if len(low) < 2 or low in seen:
            continue
        seen.add(low)
        terms.append(term)
    return terms


def _email_allowed(address: str) -> bool:
    domain = address.rsplit("@", 1)[-1].lower().strip(".")
    if domain in PUBLIC_EMAIL_DOMAINS:
        return True
    return any(domain.endswith(suffix) for suffix in PUBLIC_EMAIL_SUFFIXES)


def scan_line(line: str, denylist=()) -> list[str]:
    """한 줄에서 찾은 개인정보 **종류** 목록(값 없음 · KIND_ORDER 순서)."""
    kinds: set[str] = set()
    rrn_spans = [m.span() for m in RRN_RE.finditer(line)]
    if rrn_spans:
        kinds.add(KIND_RRN)

    def _in_rrn(span) -> bool:
        return any(span[0] < e and s < span[1] for s, e in rrn_spans)

    for m in CARD_SEP_RE.finditer(line):
        if not _in_rrn(m.span()):
            kinds.add(KIND_CARD)
    for m in CARD_DIGITS_RE.finditer(line):
        if _in_rrn(m.span()):
            continue
        if luhn_ok(m.group(0)):
            kinds.add(KIND_CARD)
    for m in MOBILE_RE.finditer(line):
        if not _in_rrn(m.span()):
            kinds.add(KIND_MOBILE)
    if LANDLINE_RE.search(line):
        kinds.add(KIND_LANDLINE)
    for m in EMAIL_RE.finditer(line):
        if not _email_allowed(m.group(0)):
            kinds.add(KIND_EMAIL)
    low = line.lower()
    if denylist:
        # HTML 이스케이프(&amp; → &)된 형태로 숨겨진 금지 문자열도 잡는다
        low_plain = html_lib.unescape(line).lower()
        for term in denylist:
            if not term:
                continue
            t = term.lower()
            if t in low or t in low_plain:
                kinds.add(KIND_DENY)
    return [k for k in KIND_ORDER if k in kinds]


def scan_text(text: str, *, denylist=(), source: str = "<text>") -> list[dict]:
    """텍스트 전체를 줄 단위로 검사 — 결과에 값은 절대 넣지 않는다."""
    out: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for kind in scan_line(line, denylist):
            out.append({"file": source, "line": lineno, "kind": kind})
            if len(out) >= MAX_FINDINGS:
                return out
    return out


def _git_tracked(root: Path) -> set[str] | None:
    try:
        proc = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf8", errors="ignore")
    return {p for p in raw.split("\0") if p}


def scan_paths(paths, *, root: Path | str | None = None, env=None, denylist=None,
               max_files: int = 5000, explicit: bool = False) -> dict:
    """파일·디렉토리를 검사한다.

    - git 이 추적하는 파일은 건너뜀 규칙(.gitignore·.env·logs 등)보다 우선해 검사한다.
    - explicit=True(사용자가 경로를 직접 지정)면 로그·상태·.env 같은 건너뜀 규칙을 적용하지 않는다.
    - 내용 기반으로 텍스트를 판별한다: UTF-16(Windows)·UTF-8 BOM 을 디코딩하고, `.png` 확장자여도
      내용이 텍스트면 검사한다. 추적·명시 파일이 이진이거나 해석 불가면 errors 에 '미검사'로 남긴다(ok=False).
    - 보고에 쓰는 파일명·경로의 금지 문자열은 *** 로 가린다.
    - 검사한 파일이 0개면 성공이 아니다(미검사를 성공으로 처리하지 않는다).
    """
    root = Path(root) if root is not None else Path.cwd()
    terms = load_denylist(env, denylist)
    targets = [Path(p) for p in (paths if paths is not None else [root])]
    tracked = _git_tracked(root) if root.is_dir() else None
    findings: list[dict] = []
    errors: list[dict] = []
    scanned = 0
    limit_hit = False

    def _scan_file(path: Path, label: str, required: bool) -> None:
        nonlocal scanned, limit_hit
        if scanned >= max_files:
            limit_hit = True
            return
        disp = _mask_label(label, terms)
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                errors.append({"file": disp, "error": "too_large — 검사하지 못함"})
                return
            raw = path.read_bytes()
        except OSError as exc:
            errors.append({"file": disp, "error": type(exc).__name__})
            return
        text, how = _decode_text(raw)
        if text is None:
            if required:
                errors.append({"file": disp, "error": "이진·해석 불가 — 검사하지 못함"})
            return
        scanned += 1
        for f in scan_text(text, denylist=terms, source=disp):
            findings.append(f)
            if len(findings) >= MAX_FINDINGS:
                break

    for target in targets:
        if target.is_file():
            try:
                label = target.resolve().relative_to(root.resolve()).as_posix()
            except (ValueError, OSError):
                label = target.name
            _scan_file(target, label, True)
            continue
        if not target.is_dir():
            errors.append({"file": _mask_label(str(target), terms), "error": "not_found"})
            continue
        for path in sorted(target.rglob("*")):
            if limit_hit or len(findings) >= MAX_FINDINGS:
                if scanned >= max_files:
                    limit_hit = True
                break
            if path.is_symlink() or not path.is_file():
                continue
            try:
                rel = path.resolve().relative_to(root.resolve()).as_posix()
            except (ValueError, OSError):
                rel = path.name
            parts = rel.split("/")
            is_tracked = bool(tracked and (rel in tracked or path.relative_to(target).as_posix() in tracked))
            required = is_tracked or explicit
            if not required:
                if any(part in SCAN_SKIP_DIRS for part in parts[:-1]):
                    continue
                if path.name in SCAN_SKIP_FILES:
                    continue
            if path.suffix.lower() in BINARY_SUFFIX:
                try:
                    head = path.read_bytes()[:4096]
                except OSError:
                    head = b""
                if not _looks_text_bytes(head):          # 진짜 이진이면 건너뜀(추적·명시 파일은 미검사로 남김)
                    if required:
                        errors.append({"file": _mask_label(rel, terms), "error": "이진 파일 — 검사하지 못함"})
                    continue
            _scan_file(path, rel, required)

    if scanned == 0 and not errors:
        errors.append({"file": _mask_label(str(targets[0]), terms), "error": "검사할 파일 없음"})
    ok = not findings and not errors and not limit_hit
    return {"ok": ok, "findings": findings, "errors": errors[:50], "errors_total": len(errors),
            "scanned_files": scanned, "limit_hit": limit_hit, "max_files": max_files,
            "denylist_terms": len(terms), "tracked_known": tracked is not None}


def scan_repository(root: Path | str, *, env=None, denylist=None, max_files: int = 5000) -> dict:
    """저장소(또는 작업 폴더) 전체 검사 — preflight·--pii-scan 기본."""
    return scan_paths([Path(root)], root=Path(root), env=env, denylist=denylist, max_files=max_files)


def scan_git_history(root: Path | str, *, env=None, denylist=None, max_commits: int = 2000) -> dict:
    """과거 커밋에서 **추가된 줄**(diff 의 + 줄)을 같은 규칙으로 검사한다 — 보고만, 이력은 다시 쓰지 않는다."""
    root = Path(root)
    terms = load_denylist(env, denylist)
    if _git_tracked(root) is None:
        return {"ok": True, "known": False, "commits_scanned": 0, "findings": [], "note": "git 저장소가 아님"}
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", "--all", "--no-merges", "-p", "-U0", "--no-color",
             f"--max-count={max_commits}", "--format=@@COMMIT %h"],
            capture_output=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "known": True, "commits_scanned": 0, "findings": [],
                "note": f"git log 실패: {type(exc).__name__}"}
    if proc.returncode != 0:
        return {"ok": False, "known": True, "commits_scanned": 0, "findings": [],
                "note": "git log 실패"}
    findings: list[dict] = []
    commits: set[str] = set()
    cur = "?"
    path = ""
    for line in proc.stdout.decode("utf8", errors="ignore").splitlines():
        if line.startswith("@@COMMIT "):
            cur = line.split()[1]
            commits.add(cur)
        elif line.startswith("+++ b/"):
            path = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            for kind in scan_line(line[1:], terms):
                findings.append({"commit": cur, "file": _mask_label(path, terms), "kind": kind})
                if len(findings) >= MAX_FINDINGS:
                    break
    return {"ok": not findings, "known": True, "commits_scanned": len(commits),
            "findings": findings, "note": "Git 이력은 보고만 — 공개 이력은 다시 쓰지 않음"}


def render_report(result: dict, *, history: dict | None = None) -> str:
    """사람이 읽는 보고 — 값은 없다(파일:줄:종류)."""
    lines = []
    if result.get("ok"):
        lines.append(f"개인정보(PII) 스캔: 파일 {result.get('scanned_files', 0)}개 · 발견 0건 · 외부 호출 0회")
    else:
        lines.append(f"개인정보(PII) 스캔: 파일 {result.get('scanned_files', 0)}개 · 발견 {len(result.get('findings') or [])}건")
        for f in (result.get("findings") or [])[:30]:
            lines.append(f"  - {f['file']}:{f['line']} ({f['kind']})")
        if len(result.get("findings") or []) > 30:
            lines.append(f"  … 외 {len(result['findings']) - 30}건")
        for e in (result.get("errors") or [])[:10]:
            lines.append(f"  ! {e['file']} ({e['error']})")
        if result.get("limit_hit"):
            lines.append(f"  ! 파일 수 한도 {result.get('max_files')}개 초과 — 전부 검사하지 못함")
    if history is not None:
        if not history.get("known", True):
            lines.append("Git 이력 스캔: git 저장소가 아님 — 생략")
        elif history.get("ok"):
            lines.append(f"Git 이력 스캔: 커밋 {history.get('commits_scanned', 0)}개 · 발견 0건 ({history.get('note')})")
        else:
            lines.append(f"Git 이력 스캔: 커밋 {history.get('commits_scanned', 0)}개 · 발견 {len(history.get('findings') or [])}건 "
                         f"({history.get('note')})")
            for f in (history.get("findings") or [])[:15]:
                lines.append(f"  - {f['commit']} {f['file']} ({f['kind']})")
    return "\n".join(lines)


def main(argv: list[str] | None = None, root: Path | str | None = None, env=None) -> int:
    """`python -m debate.pii_guard [PATH ...] [--history] [--deny 단어,단어]`"""
    import argparse

    parser = argparse.ArgumentParser(prog="pii_guard", description="개인정보 유출 방지 스캔(외부 호출 0)")
    parser.add_argument("paths", nargs="*", help="검사할 파일·폴더 (기본: 현재 폴더)")
    parser.add_argument("--history", action="store_true", help="과거 git 커밋의 추가 줄도 검사")
    parser.add_argument("--deny", default=None, help="금지 문자열(쉼표 구분) — JARVIS_PII_DENYLIST 에 더한다")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    root = Path(root) if root is not None else Path.cwd()
    paths = [Path(p) for p in args.paths] or [root]
    result = scan_paths(paths, root=root, env=env, denylist=args.deny, explicit=bool(args.paths))
    history = scan_git_history(root, env=env, denylist=args.deny) if args.history else None
    if args.as_json:
        import json

        print(json.dumps({"scan": result, "history": history}, ensure_ascii=False, indent=2))
    else:
        print(render_report(result, history=history))
    ok = result["ok"] and (history is None or history.get("ok", True))
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
