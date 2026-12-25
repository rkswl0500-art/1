"""배포 전 점검(pre-flight) — `.env` 필수/선택 키·값 검증과 하드코딩된 시크릿 스캔.

  jarvis-daemon --check-deploy [--deploy-mode cloud|hybrid|local]
  python deploy/check-env.py [--mode cloud]

유료 모델 호출·Slack 호출 없이 파일과 환경변수만 본다. 비밀값은 어떤 경우에도 출력하지 않는다
(찾은 시크릿은 파일·줄·종류만 보고하고 값은 마스킹하지 않고 아예 쓰지 않는다).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import archive, notify
from .config import FREE_TIER_PRESETS, execution_mode

STATUS_MARK = {"ok": "✓", "warn": "!", "fail": "✗"}

CHANNEL_RE = re.compile(r"^[CGD][A-Z0-9]{8,}$")
PLACEHOLDER_HINTS = (
    "your_", "your-", "changeme", "change_me", "change-me", "placeholder", "여기에", "example", "todo", "xxx", "<", ">",
)

#: 파일에 하드코딩된 시크릿 모양. (이름, 정규식) — 길이를 넉넉히 잡아 예제·테스트의 짧은 가짜 값은 피한다.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Slack 토큰", re.compile(r"xox[baprs]-[0-9A-Za-z-]{20,}")),
    ("OpenAI 키", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{32,}")),
    ("OpenRouter 키", re.compile(r"sk-or-v1-[0-9a-fA-F]{32,}")),
    ("Groq 키", re.compile(r"gsk_[A-Za-z0-9]{30,}")),
    ("Gemini 키", re.compile(r"AIza[0-9A-Za-z_-]{30,}")),
    ("GitHub 토큰", re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}")),
    ("개인키", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("주민등록번호 모양", re.compile(r"(?<!\d)\d{6}[- ][1-4]\d{6}(?!\d)")),
    ("카드번호 모양", re.compile(r"(?<!\d)(?:\d{4}[- ]){3}\d{4}(?!\d)")),
]
SCAN_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache",
    "state", "logs", "archive", "reports", "data", "dist", "build", ".mypy_cache",
}
SCAN_SKIP_FILES = {".env"}
SCAN_SKIP_SUFFIX = {
    ".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".zip", ".gz", ".db", ".sqlite",
    ".pdf", ".eml", ".xlsx", ".docx", ".ttf", ".woff", ".woff2", ".mp3", ".mp4", ".bin",
}
MAX_SCAN_BYTES = 2_000_000
SCAN_TEXT_SUFFIX = {".py", ".md", ".txt", ".yml", ".yaml", ".json", ".toml", ".sh", ".ps1", ".cfg", ".ini", ".example", ".cjs", ".js", ".html", ".env"}


def _check(name: str, state: str, detail: str, hint: str = "") -> dict:
    return {"name": name, "status": state, "detail": detail, "hint": hint}


def _flag(state: str) -> str:
    return STATUS_MARK[state]


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    if not low:
        return False
    return any(hint in low for hint in PLACEHOLDER_HINTS)


def _env_int(env, name: str, default: int, low: int, high: int | None = None) -> tuple[bool, str]:
    raw = (env.get(name) or "").strip()
    if not raw:
        return True, f"{default} (기본)"
    try:
        value = int(raw)
    except ValueError:
        return False, "정수가 아님"
    if value < low or (high is not None and value > high):
        return False, f"{low}" + (f"~{high}" if high is not None else " 이상") + " 범위가 아님"
    return True, str(value)


def scan_secrets(root: Path | str, *, max_files: int = 5000) -> dict:
    """저장소 파일에서 하드코딩된 시크릿 모양을 찾는다. 값은 결과에 넣지 않는다."""
    root = Path(root)
    findings: list[dict] = []
    scanned = 0
    for path in sorted(root.rglob("*")):
        if scanned >= max_files:
            break
        rel_parts = path.relative_to(root).parts
        if any(part in SCAN_SKIP_DIRS for part in rel_parts[:-1]):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        name = path.name
        if name in SCAN_SKIP_FILES or path.suffix.lower() in SCAN_SKIP_SUFFIX:
            continue
        # .env 본문 파일만 건너뛴다(.env.example 은 스캔).
        if name.startswith(".env.") and name != ".env.example":
            continue
        if path.suffix.lower() not in SCAN_TEXT_SUFFIX and name not in {"Dockerfile", "docker-compose.yml"}:
            continue
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                continue
            text = path.read_text(encoding="utf8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), 1):
            for kind, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    findings.append({"file": path.relative_to(root).as_posix(), "line": lineno, "kind": kind})
    return {"ok": not findings, "findings": findings, "scanned_files": scanned}


def _env_checks(env, mode: str) -> list[dict]:
    checks: list[dict] = []

    try:
        resolved = execution_mode(env)
        ok = resolved == mode
        checks.append(_check("EXECUTION_MODE", "ok" if ok else "warn",
                             f"{resolved}" + ("" if ok else f" (점검 모드 {mode} 와 다름)")))
    except ValueError as exc:
        checks.append(_check("EXECUTION_MODE", "fail", str(exc), "local·hybrid·cloud 중 하나"))

    token = (env.get("SLACK_BOT_TOKEN") or "").strip()
    if not token:
        checks.append(_check("SLACK_BOT_TOKEN (필수)", "fail", "없음", ".env 에 봇 토큰(xoxb-)을 넣으세요"))
    elif _is_placeholder(token):
        checks.append(_check("SLACK_BOT_TOKEN (필수)", "fail", "예시/자리표시자 값으로 보입니다",
                             "실제 봇 토큰으로 바꾸세요"))
    elif not token.startswith("xoxb-"):
        checks.append(_check("SLACK_BOT_TOKEN (필수)", "warn", "xoxb- 로 시작하지 않음 — 봇 토큰인지 확인"))
    elif len(token) < 20:
        checks.append(_check("SLACK_BOT_TOKEN (필수)", "warn", "너무 짧음 — 완전한 토큰인지 확인"))
    else:
        checks.append(_check("SLACK_BOT_TOKEN (필수)", "ok", "설정됨"))

    channel = (env.get("SLACK_CHANNEL") or "").strip()
    if not channel:
        checks.append(_check("SLACK_CHANNEL (필수)", "fail", "없음", "채널 ID(C… / D… / G…)를 넣으세요"))
    elif not CHANNEL_RE.match(channel):
        checks.append(_check("SLACK_CHANNEL (필수)", "fail", "채널 ID 형식이 아님 (C·G·D + 영숫자 8자 이상)",
                             "예: C0CPX0X7BAL"))
    else:
        checks.append(_check("SLACK_CHANNEL (필수)", "ok", channel))

    configured = [p.name for p in FREE_TIER_PRESETS if (env.get(p.api_key_env) or "").strip()]
    bad_keys = []
    for p in FREE_TIER_PRESETS:
        value = (env.get(p.api_key_env) or "").strip()
        if value and _is_placeholder(value):
            bad_keys.append(p.api_key_env)
    if bad_keys:
        checks.append(_check("무료 API 키", "fail", f"예시/자리표시자 값: {', '.join(bad_keys)}", "실제 키로 바꾸거나 지우세요"))
    elif configured:
        checks.append(_check("무료 API 키", "ok", f"{', '.join(configured)} 설정됨"))
    elif mode == "local":
        checks.append(_check("무료 API 키", "ok", "없음 (local 모드는 필요 없음)"))
    else:
        checks.append(_check("무료 API 키", "fail", f"{mode} 모드인데 무료 API 키가 없음",
                             "GEMINI_API_KEY·OPENROUTER_API_KEY·GROQ_API_KEY 중 하나 (모두 무료 티어)"))

    if (env.get("SHEET_ID") or "").strip():
        checks.append(_check("SHEET_ID (선택)", "ok", "설정됨 — 원장 동기화 활성"))
    else:
        checks.append(_check("SHEET_ID (선택)", "warn", "없음 — 원장 쓰기 비활성 (게시만 함)"))

    for name, default, low, high in (
        ("INTERVAL", 300, 300, 600), ("BRIEFING_MINUTES", 60, 1, 1440),
        ("DAILY_TOKENS", 100000, 0, None), ("API_ALERT_BUCKET_HOURS", 6, 1, None),
        ("BREAKER_THRESHOLD", 3, 1, None), ("BREAKER_COOLDOWN_S", 600, 1, None),
        ("BREAKER_MAX_COOLDOWN_S", 3600, 1, None),
        ("FALLBACK_AFTER", 2, 1, None), ("FALLBACK_COOLDOWN_S", 300, 1, None),
        ("FALLBACK_MAX_RETRIES", 5, 1, None), ("FALLBACK_ALERT_EVERY", 10, 1, None),
    ):
        ok, detail = _env_int(env, name, default, low, high)
        checks.append(_check(name, "ok" if ok else "fail", detail))

    try:
        usd = Decimal(str(env.get("DAILY_USD") or "1"))
        if not usd.is_finite() or usd < 0:
            raise InvalidOperation
        checks.append(_check("DAILY_USD", "ok", f"USD {usd}"))
    except (InvalidOperation, ValueError):
        checks.append(_check("DAILY_USD", "fail", "0 이상의 숫자가 아님"))

    try:
        from .jarvis import LOCAL, team

        configured_models = (env.get("MODELS") or LOCAL).strip() or LOCAL
        specs = team(configured_models)
        checks.append(_check("MODELS", "ok", f"{len(specs)}명: " + ", ".join(f"{s.provider}/{s.model}" for s in specs[:3])))
    except (ValueError, KeyError):
        checks.append(_check("MODELS", "fail", "알 수 없는 프리셋/모델", "예: ollama/qwen2.5:14b,ollama/llama3.1:8b"))

    try:
        cfg = notify.quiet_config(env)
        label = "자동(근무 기반)" if cfg.auto else (f"{notify.hhmm(cfg.start)}~{notify.hhmm(cfg.end)}" if cfg.enabled else "꺼짐")
        checks.append(_check("조용한 시간", "ok", label))
    except ValueError as exc:
        checks.append(_check("조용한 시간", "fail", f"설정 오류 ({exc})", "QUIET_START·QUIET_END 를 HH:MM 쌍으로"))

    try:
        rates = json.loads(env.get("RATES") or "{}")
        if not isinstance(rates, dict) or not all(
            isinstance(v, list) and len(v) == 2 for v in rates.values()
        ):
            raise ValueError
        checks.append(_check("RATES", "ok", f"{len(rates)}개 모델 단가"))
    except (ValueError, TypeError):
        checks.append(_check("RATES", "fail", "JSON 객체({모델:[in,out]})가 아님"))

    date_raw = (env.get("SLACK_FREE_PLAN_DATE") or "").strip()
    if date_raw:
        try:
            archive._parse_day(date_raw, "SLACK_FREE_PLAN_DATE")
            checks.append(_check("SLACK_FREE_PLAN_DATE", "ok", date_raw))
        except ValueError:
            checks.append(_check("SLACK_FREE_PLAN_DATE", "fail", "YYYY-MM-DD 형식이 아님"))
    else:
        checks.append(_check("SLACK_FREE_PLAN_DATE", "warn", "없음 — 무료 플랜 점검표의 90일 경계를 계산하지 못함",
                             "예: 2027-01-02"))

    for name in ("SLACK_CHANNEL_COUNT", "SLACK_APP_COUNT"):
        raw = (env.get(name) or "").strip()
        if not raw:
            checks.append(_check(name, "ok", "없음 (선택)"))
        elif raw.isdigit():
            checks.append(_check(name, "ok", raw))
        else:
            checks.append(_check(name, "fail", "0 이상의 정수가 아님"))

    email_to = (env.get("FALLBACK_EMAIL_TO") or "").strip()
    if email_to and "@" in email_to and not _is_placeholder(email_to):
        checks.append(_check("FALLBACK_EMAIL_TO", "ok", "설정됨 (초안 파일의 To 헤더로만 쓰임 — 발송 안 함)"))
    else:
        checks.append(_check("FALLBACK_EMAIL_TO", "warn", "없음/자리표시자 — 폴백 메일 초안의 To 가 owner@example.invalid 로 채워짐"))

    if mode == "cloud":
        if (env.get("STATE_PASSWORD") or "").strip():
            checks.append(_check("STATE_PASSWORD (Actions 체크포인트)", "ok", "설정됨"))
        else:
            checks.append(_check("STATE_PASSWORD (Actions 체크포인트)", "warn", "없음 — GitHub Actions 체크포인트 암호화에 필요",
                                 "GitHub Secrets 에 STATE_PASSWORD 를 넣으세요 (VM/compose 배포에는 불필요)"))
        gog = [n for n in ("GOG_URL", "GOG_SHA256", "GOG_CONFIG_B64") if (env.get(n) or "").strip()]
        checks.append(_check("gog 자격 증명 (Actions)", "ok" if len(gog) == 3 else "warn",
                             "3/3 설정됨" if len(gog) == 3 else f"{len(gog)}/3 설정됨 — 캘린더·Gmail·원장 조회에 필요"))
    return checks


def _file_checks(root: Path) -> list[dict]:
    checks: list[dict] = []
    env_path = root / ".env"
    if env_path.is_file():
        raw = env_path.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        perms = ""
        state = "warn" if bom else "ok"
        if os.name != "nt":
            mode = stat.S_IMODE(env_path.stat().st_mode)
            if mode & 0o077:
                state = "warn"
                perms = " · 권한이 넓음(0600 권장)"
        checks.append(_check(".env 파일", state, ("있음" + (" (UTF-8 BOM — 동작하지만 BOM 없는 저장 권장)" if bom else "") + perms)))
    else:
        checks.append(_check(".env 파일", "warn", "없음 — 환경변수만으로 점검합니다",
                             "cp .env.example .env 후 값을 채우세요"))
    for name in ("Dockerfile", "docker-compose.yml", "deploy/jarvis-cloud.yml", "deploy/check-env.py",
                 "deploy/preflight.sh", "deploy/preflight.ps1"):
        path = root / name
        checks.append(_check(f"배포 파일 {name}", "ok" if path.is_file() else "warn",
                             "있음" if path.is_file() else "없음"))
    gitignore = root / ".gitignore"
    missing = []
    if gitignore.is_file():
        lines = {ln.strip().rstrip("/") for ln in gitignore.read_text(encoding="utf8").splitlines()}
        missing = [n for n in (".env", "state", "logs", "archive") if n not in lines]
    else:
        missing = [".env", "state", "logs", "archive"]
    checks.append(_check(".gitignore 안전 목록", "ok" if not missing else "fail",
                         "확인됨" if not missing else f"빠짐: {', '.join(missing)}",
                         "" if not missing else ".env·state·logs·archive 는 절대 커밋되면 안 됩니다"))
    return checks


def run_preflight(root: Path | str, env, mode: str | None = None) -> list[dict]:
    """배포 전 점검 항목 목록."""
    root = Path(root)
    if mode is None:
        try:
            mode = execution_mode(env)
        except ValueError:
            mode = "local"
    checks: list[dict] = []
    checks += _env_checks(env, mode)
    checks += _file_checks(root)
    scan = scan_secrets(root)
    if scan["ok"]:
        checks.append(_check("하드코딩 시크릿 스캔", "ok", f"파일 {scan['scanned_files']}개에서 토큰·키 모양 없음"))
    else:
        where = ", ".join(f"{f['file']}:{f['line']} ({f['kind']})" for f in scan["findings"][:8])
        more = f" 외 {len(scan['findings']) - 8}건" if len(scan["findings"]) > 8 else ""
        checks.append(_check("하드코딩 시크릿 스캔", "fail", f"발견 {len(scan['findings'])}건: {where}{more}",
                             "값을 지우고 .env·환경변수로 옮기세요. 값을 돌려준 토큰은 폐기·재발급하세요"))
    return checks


def render(checks: list[dict]) -> str:
    lines = []
    for c in checks:
        mark = _flag(c["status"])
        lines.append(f"[{mark}] {c['name']}: {c['detail']}")
        if c["status"] != "ok" and c.get("hint"):
            lines.append(f"      → {c['hint']}")
    ok = sum(1 for c in checks if c["status"] == "ok")
    warn = sum(1 for c in checks if c["status"] == "warn")
    fail = sum(1 for c in checks if c["status"] == "fail")
    lines += ["", f"배포 전 점검 결과: 통과 {ok} · 주의 {warn} · 실패 {fail} — 외부 호출 0회"]
    if fail:
        lines.append("실패 항목을 고친 뒤 다시 실행하세요 (실패가 하나라도 있으면 종료 코드 1).")
    return "\n".join(lines)


def main(argv: list[str] | None = None, root: Path | str | None = None, env: dict | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check-env", description="jarvis-daemon 배포 전 점검")
    parser.add_argument("--mode", choices=["local", "hybrid", "cloud"], default=None)
    args = parser.parse_args(argv)
    root = Path(root) if root is not None else Path.cwd()
    if env is None:
        env = dict(os.environ)
        env_path = root / ".env"
        if env_path.is_file():
            from dotenv import dotenv_values

            for key, value in dotenv_values(env_path, encoding="utf-8-sig").items():
                if value is not None and not env.get(key):
                    env[key] = value
    checks = run_preflight(root, env, args.mode)
    print(render(checks))
    return 0 if not any(c["status"] == "fail" for c in checks) else 1
