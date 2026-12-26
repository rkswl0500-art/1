"""v25 — PC 3분 온보딩(.env 점검·템플릿) + 카드·예산 간편 갱신 (읽기 전용 외부 호출 0).

`--init-env-check` / `--write-env-template`
  - `.env` 의 모든 키를 표(스펙)대로 점검한다: 형식(`xoxb-` 접두, 채널 ID, `SLACK_TARGET_CHANNELS` 목록,
    `ALLOW_PAID_API=0`, `DAILY_TOKENS`, 스위치 0/1, 날짜 …)과 자리표시자(placeholder) 여부.
  - **비밀값은 어떤 경우에도 출력하지 않는다** — 상태와 키 이름, 고치는 방법만 말한다.
  - `--write-env-template` 은 BOM 없는 UTF-8 · 0600 으로 최소 `.env` 템플릿을 만든다(이미 있으면 절대 덮어쓰지 않는다).
  - 실패 항목마다 "지금 할 일"을 평문 한국어로 번호 매겨 알려준다.

`--update-card` / `--update-budget`
  - 손으로 JSON 을 고치지 않고, 별칭과 숫자만으로 `cards.json` · `budget.json` 을 원자적으로(0600) 갱신한다.
  - 모든 입력은 `pii_guard` 와 스냅샷 별칭 규칙으로 검사한다 — 카드번호(Luhn 통과 숫자 13~19자리)·전화번호·이메일·
    4자리 이상 숫자가 섞인 별칭은 **거부**한다.
  - 기존 스냅샷은 먼저 엄격 검증(`snapshots.validate_cards/validate_budget`)을 통과해야 고치고, 쓰기 뒤
    `validate_snapshots` 로 바로 확인한다. `observed_at`(as_of / day)은 정확한 기준 시각으로 기록한다.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values

from . import archive, daily_digest, pii_guard, snapshots
from .watchers.calendar import KST

CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{8,}$")
TEAM_ID_RE = re.compile(r"^T[A-Z0-9]{6,}$")
TRUE_SET = {"1", "true", "yes", "on"}
SWITCH_KEYS = ("DIGEST_BRIEFING", "PROACTIVE", "WEEKLY_BRIEF", "SIGNALS_ENABLED", "BOT_COMMANDS_ENABLED",
               "PROACTIVE_SIGNAL_P0", "AUTO_REFRESH_SIGNALS", "ARCHIVE_ALL_ENABLED", "SLACK_FREE_PLAN")
PLACEHOLDER_HINTS = ("your_", "your-", "changeme", "change_me", "change-me", "placeholder", "여기에", "todo", "xxx",
                     "<", ">")


class QuickUpdateError(ValueError):
    """카드·예산 간편 갱신 입력/기존 스냅샷 오류(값 없이 사유만)."""


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    return bool(low) and any(hint in low for hint in PLACEHOLDER_HINTS)


def _check(key: str, status: str, detail: str, hint: str = "") -> dict:
    return {"key": key, "status": status, "detail": detail, "hint": hint}


# ── .env 점검 ────────────────────────────────────────────────────────────────
def _read_env_file(path: Path) -> tuple[dict, dict]:
    """(.env 값 dict, 파일 상태) — 파일이 없으면 빈 dict. 값은 여기서만 쓰고 밖으로 내보내지 않는다."""
    info = {"exists": False, "bom": False, "perms_loose": False, "tracked": False}
    if path.is_symlink() or not path.is_file():
        return {}, info
    info["exists"] = True
    raw = path.read_bytes()
    info["bom"] = raw.startswith(b"\xef\xbb\xbf")
    if os.name != "nt":
        try:
            info["perms_loose"] = bool(stat.S_IMODE(path.stat().st_mode) & 0o077)
        except OSError:
            pass
    try:
        proc = subprocess.run(["git", "-C", str(path.parent.resolve()), "ls-files", "--error-unmatch", path.name],
                              capture_output=True, timeout=10)
        info["tracked"] = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        info["tracked"] = False
    values = {}
    for key, value in dotenv_values(path, encoding="utf-8-sig").items():
        if value is not None:
            values[key] = value
    return values, info


def _effective_env(file_values: dict, env: dict | None) -> dict:
    """실제 실행과 같은 우선순위 — 시스템 환경변수가 .env 보다 우선한다(load_dotenv 와 동일)."""
    out = dict(file_values)
    for key, value in (os.environ if env is None else env).items():
        if value is not None:
            out[key] = value
    return out


def _secret_check(env: dict, key: str, *, required: bool, prefix: str, min_len: int, hint: str) -> dict:
    value = (env.get(key) or "").strip()
    if not value:
        if required:
            return _check(key, "fail", "없음", hint)
        return _check(key, "info", "없음 (선택)")
    if _is_placeholder(value):
        return _check(key, "fail", "예시/자리표시자 값으로 보입니다", hint)
    if prefix and not value.startswith(prefix):
        return _check(key, "fail", f"{prefix} 로 시작하지 않음 — 올바른 키인지 확인", hint)
    if len(value) < min_len:
        return _check(key, "warn", "너무 짧음 — 완전한 값인지 확인", hint)
    return _check(key, "ok", f"설정됨 ({prefix}… · 길이 {len(value)})" if prefix else f"설정됨 (길이 {len(value)})")


def _switch_status(value) -> str | None:
    raw = (str(value).strip() if value is not None else "").lower()
    if raw in ("", "0", "1"):
        return None
    if raw in TRUE_SET:
        return None
    return "0 또는 1 이어야 합니다"


def check_env(env_path: Path | str = ".env", *, env: dict | None = None) -> dict:
    """`.env` 준비 상태를 점검한다 — **비밀값을 결과에 담지 않는다**(키 이름·상태·고치는 방법만)."""
    path = Path(env_path)
    file_values, file_info = _read_env_file(path)
    eff = _effective_env(file_values, env)
    checks: list[dict] = []
    steps: list[str] = []

    # 1) 파일 자체
    if not file_info["exists"]:
        checks.append(_check(".env 파일", "warn", "없음 — --write-env-template 으로 만들 수 있습니다",
                             "python -m debate.jarvis --write-env-template"))
    else:
        state = "ok"
        notes = ["있음"]
        if file_info["bom"]:
            state = "warn"
            notes.append("UTF-8 BOM — 동작하지만 BOM 없는 저장 권장")
        if file_info["perms_loose"]:
            state = "warn"
            notes.append("권한이 넓음(0600 권장)")
        if file_info["tracked"]:
            state = "fail"
            notes.append("Git 에 추적되고 있음 — .gitignore 확인·추적 해제 필요")
        checks.append(_check(".env 파일", state, " · ".join(notes), 
                             "git rm --cached .env 로 추적을 끊으세요" if file_info["tracked"] else ""))

    # 2) 필수 키
    checks.append(_secret_check(eff, "SLACK_BOT_TOKEN", required=True, prefix="xoxb-", min_len=20,
                                hint="Slack 앱 설정 → OAuth & Permissions → Bot User OAuth Token(xoxb-…)을 SLACK_BOT_TOKEN 에"))
    channel = (eff.get("SLACK_CHANNEL") or "").strip()
    if not channel:
        checks.append(_check("SLACK_CHANNEL", "fail", "없음", "채널 ID(C… / D… / G…)를 SLACK_CHANNEL 에"))
    elif not CHANNEL_ID_RE.fullmatch(channel):
        checks.append(_check("SLACK_CHANNEL", "fail", "채널 ID 형식이 아님 (C·G·D + 영숫자 8자 이상)",
                             "예: C0CPX0X7BAL"))
    else:
        checks.append(_check("SLACK_CHANNEL", "ok", f"설정됨 ({channel[:2]}…)"))
    sheet = (eff.get("SHEET_ID") or "").strip()
    if not sheet:
        checks.append(_check("SHEET_ID", "fail", "없음 — 데몬 시작 시 원장 Ledger 가 요구합니다",
                             "원장 구글 시트 ID 를 SHEET_ID 에"))
    elif _is_placeholder(sheet):
        checks.append(_check("SHEET_ID", "fail", "예시/자리표시자 값으로 보입니다", "실제 시트 ID 로 바꾸세요"))
    else:
        checks.append(_check("SHEET_ID", "ok", "설정됨"))

    # 3) 무료 API 키(선택 — 있으면 형식만)
    free_keys = 0
    for key, prefix, hint in (("GEMINI_API_KEY", "AIza", "https://aistudio.google.com/apikey"),
                              ("OPENROUTER_API_KEY", "sk-or-", "https://openrouter.ai/keys"),
                              ("GROQ_API_KEY", "gsk_", "https://console.groq.com/keys")):
        value = (eff.get(key) or "").strip()
        if value:
            free_keys += 1
        checks.append(_secret_check(eff, key, required=False, prefix=prefix, min_len=20,
                                    hint=f"무료 키 발급: {hint}"))
    if free_keys == 0:
        checks.append(_check("무료 API 키", "warn", "하나도 없음 — local 모드면 괜찮지만 cloud/hybrid 는 하나 필요",
                             "GEMINI_API_KEY(무료) 하나만 넣어도 됩니다 — https://aistudio.google.com/apikey"))

    # 4) 비용 안전장치
    allow_paid = (eff.get("ALLOW_PAID_API") or "0").strip().lower()
    if allow_paid in ("0", "false", "no", ""):
        checks.append(_check("ALLOW_PAID_API", "ok", "0 — 유료 호출 차단"))
    elif allow_paid in TRUE_SET:
        checks.append(_check("ALLOW_PAID_API", "fail", "1 — 유료 호출이 허용된 상태 (무료 운영 기준에서는 0)",
                             "무료로만 쓰려면 ALLOW_PAID_API=0"))
    else:
        checks.append(_check("ALLOW_PAID_API", "fail", "0 또는 1 이 아님", "ALLOW_PAID_API=0"))
    tokens_raw = (eff.get("DAILY_TOKENS") or "").strip()
    if not tokens_raw:
        checks.append(_check("DAILY_TOKENS", "warn", "없음 — 기본 100000 사용", "DAILY_TOKENS=100000"))
    else:
        try:
            tokens_val = int(tokens_raw)
            if tokens_val < 1:
                raise ValueError
            checks.append(_check("DAILY_TOKENS", "ok", f"{tokens_val:,} 토큰/일"))
        except ValueError:
            checks.append(_check("DAILY_TOKENS", "fail", "1 이상의 정수가 아님", "DAILY_TOKENS=100000"))
    usd_raw = (eff.get("DAILY_USD") or "").strip()
    if usd_raw:
        try:
            usd_val = Decimal(usd_raw)
            if not usd_val.is_finite() or usd_val < 0:
                raise InvalidOperation
            checks.append(_check("DAILY_USD", "ok", f"USD {usd_raw}"))
        except (InvalidOperation, ValueError):
            checks.append(_check("DAILY_USD", "fail", "0 이상의 숫자가 아님", "DAILY_USD=1"))
    rates_raw = (eff.get("RATES") or "").strip()
    if rates_raw:
        try:
            rates = json.loads(rates_raw)
            if not isinstance(rates, dict):
                raise ValueError
            for model, pair in rates.items():
                if not isinstance(model, str) or not model.strip() or not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError
                for num in pair:
                    if (isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(num)
                            or num < 0):
                        raise ValueError                               # Infinity·NaN 거부, 빈 객체 {} 는 허용
            checks.append(_check("RATES", "ok", f"{len(rates)}개 모델 단가"))
        except (ValueError, TypeError):
            checks.append(_check("RATES", "fail", "JSON 객체({모델:[in,out] 유한한 숫자})가 아님",
                                 "RATES='{\"gemini-free/gemini-3.6-flash\":[0,0]}' (비어 있으면 {})"))
    for key, low, high in (("INTERVAL", 300, 600), ("BRIEFING_MINUTES", 1, 1440)):
        raw = (eff.get(key) or "").strip()
        if not raw:
            continue
        try:
            val = int(raw)
            if not low <= val <= high:
                raise ValueError
            checks.append(_check(key, "ok", str(val)))
        except ValueError:
            checks.append(_check(key, "fail", f"{low}~{high} 정수가 아님", f"{key}={low}"))

    # 5) 무료 플랜 전환 · 아카이브
    targets_raw = (eff.get("SLACK_TARGET_CHANNELS") or "").strip()
    if not targets_raw:
        checks.append(_check("SLACK_TARGET_CHANNELS", "warn", "미지정 — --archive-all · --free-plan-prep 대상 채널 목록",
                             "대상 채널 ID 를 쉼표로: SLACK_TARGET_CHANNELS=C0…,C0…"))
    else:
        try:
            targets = archive.parse_target_channels(targets_raw)
            checks.append(_check("SLACK_TARGET_CHANNELS", "ok", f"채널 {len(targets)}개"))
        except ValueError as exc:
            checks.append(_check("SLACK_TARGET_CHANNELS", "fail", str(exc)[:120],
                                 "C·G·D + 영숫자 8자 이상 채널 ID 를 쉼표로 구분해 적으세요"))
    team = (eff.get("SLACK_TEAM_ID") or "").strip()
    if team:
        if TEAM_ID_RE.fullmatch(team):
            checks.append(_check("SLACK_TEAM_ID", "ok", "형식 확인"))
        else:
            checks.append(_check("SLACK_TEAM_ID", "fail", "워크스페이스 ID 형식이 아님 (T + 영숫자 6자 이상)",
                                 "Slack auth.test 의 team_id (T…)"))
    fp_date = (eff.get("SLACK_FREE_PLAN_DATE") or "").strip()
    if not fp_date:
        checks.append(_check("SLACK_FREE_PLAN_DATE", "warn", "미지정 — 90일 경계를 계산할 수 없음",
                             "예: SLACK_FREE_PLAN_DATE=2027-01-02"))
    else:
        try:
            date.fromisoformat(fp_date)
            checks.append(_check("SLACK_FREE_PLAN_DATE", "ok", fp_date))
        except ValueError:
            checks.append(_check("SLACK_FREE_PLAN_DATE", "fail", "YYYY-MM-DD 형식이 아님", "예: 2027-01-02"))
    for key in ("SLACK_CHANNEL_COUNT", "SLACK_APP_COUNT"):
        raw = (eff.get(key) or "").strip()
        if not raw:
            hint = ("Slack → 도구 및 설정 → 앱 관리(slack.com/apps/manage)에서 세어 적으세요 (한도 10개)"
                    if key == "SLACK_APP_COUNT" else "아카이브할 채널 수")
            checks.append(_check(key, "warn", "미지정", hint))
        elif raw.isdigit() and 0 <= int(raw) <= 100:
            checks.append(_check(key, "ok", raw))
        else:
            checks.append(_check(key, "fail", "0~100 정수가 아님", f"{key}=5"))

    # 6) 스위치 (기본 OFF 확인)
    for key in SWITCH_KEYS:
        raw = str(eff.get(key, "")).strip()
        if not raw:
            checks.append(_check(key, "info", "없음 — 기본 0(꺼짐)"))
        elif raw.lower() in ("0", "1"):
            checks.append(_check(key, "ok", f"{raw}{' — 켜짐' if raw == '1' else ' — 꺼짐'}",))
        else:
            checks.append(_check(key, "fail", "0 또는 1 이 아님", f"{key}=0"))
    if (eff.get("JARVIS_PII_DENYLIST") or "").strip():
        checks.append(_check("JARVIS_PII_DENYLIST", "info", "설정됨 (값은 표시하지 않음)"))
    role = (eff.get("JARVIS_ROLE") or "").strip()
    if not role:
        checks.append(_check("JARVIS_ROLE", "fail", "없음 — 운영 주체가 정해지지 않았습니다",
                             "이 PC 가 운영 주체면 JARVIS_ROLE=pc (클라우드면 cloud)"))
    elif role in ("pc", "cloud"):
        checks.append(_check("JARVIS_ROLE", "ok", role))
    else:
        checks.append(_check("JARVIS_ROLE", "fail", "pc 또는 cloud 가 아님", "JARVIS_ROLE=pc"))
    mode = (eff.get("EXECUTION_MODE") or "").strip()
    if mode:
        if mode in ("local", "hybrid", "cloud"):
            checks.append(_check("EXECUTION_MODE", "ok", mode))
        else:
            checks.append(_check("EXECUTION_MODE", "fail", "local·hybrid·cloud 중 하나", "EXECUTION_MODE=local"))

    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    oks = [c for c in checks if c["status"] == "ok"]
    if not file_info["exists"]:
        steps.append("python -m debate.jarvis --write-env-template 실행 → 만든 .env 를 메모장으로 여세요")
    for item in fails + warns:
        if item.get("hint"):
            steps.append(f"[{'필수' if item['status'] == 'fail' else '권장'}] {item['key']} — {item['hint']}")
    if not fails and not warns:
        steps.append("모두 확인됐습니다 — 이제 데몬을 켜고 --replay-v26 로 한 번 리허설하세요")
    return {"ok": not fails, "fails": len(fails), "warns": len(warns), "oks": len(oks), "skipped_info":
            sum(1 for c in checks if c["status"] == "info"), "checks": checks, "steps": steps,
            "env_file": str(path)}


def render_env_check(result: dict) -> str:
    """--init-env-check 사람용 출력 — 비밀값 없음(키 이름·상태·할 일만)."""
    mark = {"ok": "✓", "warn": "!", "fail": "✗", "info": "·"}
    lines = [f"환경 점검: {result.get('env_file', '.env')}"]
    for item in result.get("checks") or []:
        lines.append(f"  [{mark.get(item['status'], '?')}] {item['key']}: {item['detail']}")
    steps = result.get("steps") or []
    if steps:
        lines.append("")
        lines.append("지금 할 일:")
        lines += [f"  {i}. {step}" for i, step in enumerate(steps, 1)]
    lines.append("")
    lines.append(f"환경 점검 결과: 통과 {result.get('oks', 0)} · 주의 {result.get('warns', 0)} · "
                 f"실패 {result.get('fails', 0)} — 외부 호출 0회 · 비밀값은 출력하지 않습니다")
    if result.get("fails"):
        lines.append("실패 항목을 고친 뒤 다시 실행하세요 (종료 코드 1).")
    return "\n".join(lines)


def env_template_text() -> str:
    """최소 `.env` 템플릿(BOM 없는 UTF-8 · 비밀값은 빈칸)."""
    return """# jarvis-daemon .env — v25 온보딩 템플릿 (BOM 없는 UTF-8 · 0600)
# 값을 채운 뒤: python -m debate.jarvis --init-env-check

# ── 필수 ──
SLACK_BOT_TOKEN=
SLACK_CHANNEL=
SHEET_ID=
# ── 무료 API 키 (cloud/hybrid 에서 하나 이상 · 모두 무료 티어) ──
GEMINI_API_KEY=
OPENROUTER_API_KEY=
GROQ_API_KEY=
# ── 예산 · 비용 안전장치 ──
ALLOW_PAID_API=0
DAILY_TOKENS=100000
DAILY_USD=1
RATES='{"gemini-free/gemini-3.6-flash":[0,0]}'
INTERVAL=300
BRIEFING_MINUTES=60
EXECUTION_MODE=local
JARVIS_ROLE=pc
# ── Slack 무료 플랜 전환 · 아카이브 ──
SLACK_FREE_PLAN=0
SLACK_FREE_PLAN_DATE=
SLACK_TEAM_ID=
SLACK_TARGET_CHANNELS=
SLACK_CHANNEL_COUNT=
SLACK_APP_COUNT=
ARCHIVE_DIR=archive/slack
ARCHIVE_ALL_ENABLED=0
# ── 브리핑 스위치 (모두 기본 OFF) ──
DIGEST_BRIEFING=0
PROACTIVE=0
WEEKLY_BRIEF=0
SIGNALS_ENABLED=0
AUTO_REFRESH_SIGNALS=0
BOT_COMMANDS_ENABLED=0
PROACTIVE_SIGNAL_P0=0
SIGNALS_REGISTRY=config/signals.yaml
DIGEST_SNAPSHOT_DIR=state/snapshots
JARVIS_PII_DENYLIST=
"""


def write_env_template(path: Path | str = ".env", *, force: bool = False) -> Path:
    """`.env` 템플릿 생성(0600 · BOM 없는 UTF-8). 이미 있으면 절대 덮어쓰지 않는다(비밀값 보호)."""
    target = Path(path)
    if target.exists() or target.is_symlink():
        if not force:
            raise QuickUpdateError(f".env 가 이미 있습니다 — 덮어쓰지 않습니다 ({target}). "
                                   "값을 바꾸려면 직접 편집하거나 --init-env-check 로 빠진 항목을 확인하세요")
        raise QuickUpdateError("기존 .env 덮어쓰기는 허용하지 않습니다 — 비밀값을 지킬 수 없습니다")
    if target.is_dir():
        raise QuickUpdateError(f".env 경로가 폴더입니다 ({target})")
    target.parent.mkdir(parents=True, exist_ok=True)
    archive._atomic_text(target, env_template_text())
    return target


# ── 카드 · 예산 간편 갱신 ─────────────────────────────────────────────────────
def _number(value, field: str, *, minimum: Decimal = Decimal(0), maximum: Decimal | None = None) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise QuickUpdateError(f"{field}: 숫자가 필요합니다")
    try:
        number = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise QuickUpdateError(f"{field}: 숫자가 아닙니다") from None
    if not number.is_finite() or number < minimum or (maximum is not None and number > maximum):
        bound = f"{minimum} 이상" if maximum is None else f"{minimum}~{maximum}"
        raise QuickUpdateError(f"{field}: {bound} 숫자가 필요합니다")
    return number


def _clean_number(value: Decimal):
    """정수면 int, 아니면 float — 스냅샷 숫자 모양 유지."""
    return int(value) if value == value.to_integral_value() else float(value)


def validate_card_alias(alias, *, env=None) -> str:
    """카드 별칭 검증 — 개인정보(카드번호 Luhn·전화번호·이메일·4자리 이상 숫자·JARVIS_PII_DENYLIST 금지어)는 거부한다."""
    if not isinstance(alias, str) or not alias.strip():
        raise QuickUpdateError("--card-alias: 비어 있습니다")
    name = " ".join(alias.split())
    if len(name) > 60:
        raise QuickUpdateError("--card-alias: 60자 이하로 써 주세요")
    digits_only = re.sub(r"[^0-9]", "", name)
    if re.search(r"(?<!\d)\d{13,19}(?!\d)", name) or (len(digits_only) >= 13 and pii_guard.luhn_ok(digits_only)):
        raise QuickUpdateError("--card-alias: 카드번호(원본)로 보이는 값은 받지 않습니다 — 카드 별칭만 넣으세요")
    if pii_guard.scan_text(name, denylist=pii_guard.load_denylist(env), source="card-alias"):
        raise QuickUpdateError("--card-alias: 개인정보(카드번호·전화번호·이메일·금지어 등)로 보이는 값이 있어 거부합니다")
    try:
        return snapshots._alias(name, "name")
    except snapshots.SnapshotError as exc:
        raise QuickUpdateError(str(exc)) from None


def _load_json_file(path: Path, label: str):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except OSError:
        raise QuickUpdateError(f"{label}: 읽을 수 없습니다") from None
    except ValueError:
        raise QuickUpdateError(f"{label}: JSON 이 아닙니다") from None


def _duplicate_card_names(raw: dict) -> list[str]:
    """카드 별칭 중복 — 같은 이름이 둘 이상이면 갱신 대상 모호·미확인 카드 최신 둔갑 위험으로 거부한다."""
    counts: dict[str, int] = {}
    for item in (raw.get("cards") or []) if isinstance(raw, dict) else []:
        if isinstance(item, dict):
            key = " ".join(str(item.get("name") or "").split())
            counts[key] = counts.get(key, 0) + 1
    return sorted(n for n, c in counts.items() if c > 1 and n)


def _freeze_cards(raw: dict, fallback_as_of: str | None, target_card: str | None = None) -> tuple[dict, list[str]]:
    """v25 — 관측 시각이 없는 기존 항목에는 스냅샷의 옛 as_of 를 그 항목의 관측 시각으로 박아 둔다.

    한 장만 갱신할 때 다른 카드·고정비의 오래된 관측 시각이 '지금'으로 덮이지 않게 한다.
    옛 as_of 도 observed_at 도 없어 관측 시각을 확인할 수 없는 항목은 unresolved 로 돌려준다(갱신 거부).
    """
    data = json.loads(json.dumps(raw))
    unresolved: list[str] = []
    for key, label in (("cards", "카드"), ("fixed_costs", "고정비")):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("observed_at"):
                continue
            if (key == "cards" and target_card is not None
                    and " ".join(str(item.get("name") or "").split()) == target_card):
                continue                                       # 갱신할 카드 한 장만 제외 — 같은 이름의 고정비는 제외하지 않는다
            if fallback_as_of:
                item["observed_at"] = fallback_as_of
            else:
                unresolved.append(f"{label} '{item.get('name') or '?'}'")
    return data, unresolved


def _apply_card(raw: dict, *, alias: str, spent: Decimal, target, rate, cap, cashback, deadline,
                observed_at: str | None = None) -> tuple[dict, bool]:
    data = json.loads(json.dumps(raw))
    cards = data.get("cards")
    if not isinstance(cards, list):
        raise QuickUpdateError("cards.json: cards 목록이 없습니다")
    found = None
    for item in cards:
        if isinstance(item, dict) and " ".join(str(item.get("name") or "").split()) == alias:
            found = item
            break
    created = found is None
    if found is None:
        found = {"name": alias, "spend": 0}
        cards.append(found)
    found["spend"] = _clean_number(spent)
    if target is not None:
        found["target"] = _clean_number(target)
    if rate is not None:
        found["rate"] = _clean_number(rate)
    if cap is not None:
        found["cap"] = _clean_number(cap)
    if cashback is not None:
        found["cashback_so_far"] = _clean_number(cashback)
    if deadline is not None:
        found["deadline"] = deadline
    if observed_at is not None:
        found["observed_at"] = observed_at
    return data, created


def _precheck_existing(out: Path, now: datetime, skip_file: str) -> None:
    """v25 — 고치지 않는 다른 스냅샷(budget·calendar·signals)이 이미 깨져 있으면 쓰기 전에 멈춘다(부분 변경 방지)."""
    if not out.is_dir():
        return
    report = snapshots.validate_snapshots(out, now=now)
    bad = [e for e in report.get("errors") or []
           if not e.startswith(skip_file + ":") and "검증할 스냅샷 파일이 없습니다" not in e]
    if bad:
        raise QuickUpdateError("기존 스냅샷 검증 실패 — 아무것도 수정하지 않았습니다: " + "; ".join(bad[:3]))


def _write_all(writes: list[tuple[Path, dict]]) -> list[str]:
    """검증을 마친 스냅샷들을 차례로 원자적(0600) 저장. 중간에 실패하면 이미 저장된 파일을 밝히고 중단."""
    written: list[str] = []
    for path, data in writes:
        try:
            snapshots._write(path, data)
        except (OSError, ValueError, snapshots.SnapshotError) as exc:
            done = ", ".join(written) if written else "없음"
            raise QuickUpdateError(f"저장 실패({type(exc).__name__}) — 이미 저장된 파일: {done}. "
                                   f"나머지({path.name})는 저장되지 않았습니다") from None
        written.append(str(path))
    return written


def update_card(out_dir: Path | str, *, alias: str, spent, target=None, rate=None, cap=None, cashback_so_far=None,
                deadline=None, now: datetime | None = None, raw_dir: Path | str | None = None, env=None,
                dry_run: bool = False) -> dict:
    """`cards.json` 의 카드 한 장 실적을 별칭으로 갱신(없으면 추가) — 전 대상 검증 → 원자적 0600 쓰기 → 재검증.

    항목별 `observed_at`: 갱신한 카드만 now, 나머지 카드·고정비는 기존 관측 시각(= 옛 as_of)을 그대로 둔다.
    dry_run=True 면 검증만 하고 아무것도 쓰지 않는다.
    """
    now = (now or datetime.now(KST))
    now = now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)
    name = validate_card_alias(alias, env=env)
    spent_d = _number(spent, "--spent")
    target_d = _number(target, "--target", minimum=Decimal("0.01")) if target is not None else None
    rate_d = _number(rate, "--rate", minimum=Decimal(0), maximum=Decimal(1)) if rate is not None else None
    cap_d = _number(cap, "--cap") if cap is not None else None
    cash_d = _number(cashback_so_far, "--cashback-so-far") if cashback_so_far is not None else None
    if deadline is not None:
        if not isinstance(deadline, str):
            raise QuickUpdateError("--deadline: YYYY-MM-DD 문자열이 필요합니다")
        try:
            date.fromisoformat(deadline)
        except ValueError:
            raise QuickUpdateError("--deadline: YYYY-MM-DD 형식이 아닙니다") from None
    out = Path(out_dir)
    path = out / "cards.json"
    if path.is_symlink():
        raise QuickUpdateError("cards.json 이 심볼릭 링크입니다 — 쓰지 않습니다")
    if path.is_file():
        existing = _load_json_file(path, "cards.json")
        try:
            snapshots.validate_cards(existing, now=now)
        except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
            raise QuickUpdateError(f"기존 cards.json 이 검증을 통과하지 못해 수정하지 않았습니다: {exc}") from None
    else:
        existing = {"as_of": now.isoformat(), "cards": [], "fixed_costs": []}
    _precheck_existing(out, now, "cards.json")                      # 다른 스냅샷이 깨져 있으면 쓰지 않는다
    dupes = _duplicate_card_names(existing)
    if dupes:
        raise QuickUpdateError("cards.json 에 같은 이름의 카드가 여러 개 있어 어느 것을 갱신하는지 모호합니다 — "
                               "갱신을 거부합니다: " + ", ".join(dupes[:5]))
    old_as_of = existing.get("as_of") if isinstance(existing.get("as_of"), str) else None
    frozen, unresolved = _freeze_cards(existing, old_as_of, target_card=name)   # 다른 항목의 관측 시각 고정
    if unresolved:
        raise QuickUpdateError("관측 시각(as_of·observed_at)이 없어 최신성을 확인할 수 없는 기존 항목이 있어 "
                               "갱신을 거부합니다: " + ", ".join(unresolved[:5]))
    updated, created = _apply_card(frozen, alias=name, spent=spent_d, target=target_d, rate=rate_d, cap=cap_d,
                                   cashback=cash_d, deadline=deadline, observed_at=now.isoformat())
    updated["as_of"] = now.isoformat()                              # 파일 쓰기 시각(항목 관측 시각과 별개)
    try:
        snapshots.validate_cards(updated, now=now)
    except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
        raise QuickUpdateError(f"갱신 결과가 검증을 통과하지 못했습니다: {exc}") from None
    writes: list[tuple[Path, dict]] = [(path, updated)]
    raw_updated = None
    if raw_dir is not None:
        raw_path = Path(raw_dir) / "raw-cards.json"
        if raw_path.is_file() and not raw_path.is_symlink():
            raw_existing = _load_json_file(raw_path, "raw-cards.json")
            if not isinstance(raw_existing, dict):
                raise QuickUpdateError("raw-cards.json: 객체가 필요합니다")
            raw_dupes = _duplicate_card_names(raw_existing)
            if raw_dupes:
                raise QuickUpdateError("raw-cards.json 에 같은 이름의 카드가 여러 개 있어 갱신을 거부합니다: "
                                       + ", ".join(raw_dupes[:5]))
            raw_as_of = raw_existing.get("as_of") if isinstance(raw_existing.get("as_of"), str) else None
            # raw 는 자기 스냅샷의 관측 시각만 인정한다 — cards.json 의 as_of 를 빌려 쓰지 않는다
            raw_frozen, raw_unresolved = _freeze_cards(raw_existing, raw_as_of, target_card=name)
            if raw_unresolved:
                raise QuickUpdateError("raw-cards.json: 관측 시각이 없어 최신성을 확인할 수 없는 기존 항목이 있어 "
                                       "갱신을 거부합니다: " + ", ".join(raw_unresolved[:5]))
            raw_new, _ = _apply_card(raw_frozen, alias=name, spent=spent_d, target=target_d, rate=rate_d, cap=cap_d,
                                     cashback=cash_d, deadline=deadline, observed_at=now.isoformat())
            raw_new["as_of"] = now.isoformat()
            try:
                sanitized_raw, _dropped = snapshots.sanitize_cards(raw_new)   # 모든 대상 검증을 쓰기 전에 마친다
                snapshots.validate_cards(sanitized_raw, now=now)
            except snapshots.SnapshotError as exc:
                raise QuickUpdateError(f"raw-cards.json 갱신 결과가 검증을 통과하지 못했습니다: {exc}") from None
            writes.append((raw_path, raw_new))
            raw_updated = str(raw_path)
    written: list[str] = []
    if dry_run:
        verification = snapshots.validate_snapshots(out, now=now) if out.is_dir() else {"ok": True, "checked": []}
    else:
        written = _write_all(writes)
        verification = snapshots.validate_snapshots(out, now=now)
    card = next(c for c in daily_digest.card_summary(updated, now)["cards"] if c["name"] == name)
    return {"ok": bool(verification.get("ok")), "file": str(path), "alias": name, "created": created,
            "observed_at": now.isoformat(), "snapshot_as_of": updated["as_of"], "dry_run": bool(dry_run),
            "written": written, "spent": card["spend"], "target": card["target"],
            "progress_pct": card.get("progress_pct"), "remaining_to_target": card.get("remaining_to_target"),
            "raw_updated": raw_updated if not dry_run else None, "verification": verification}


def _apply_budget(existing: dict, *, day: str, tokens: Decimal, usd: Decimal, limit_tokens: Decimal,
                  limit_usd: Decimal, paused: bool) -> dict:
    """v25 — 모든 필드를 명시값으로 채운다(누락을 0·중지 해제로 지어내지 않는다)."""
    data = dict(existing) if isinstance(existing, dict) else {}
    data.update({"day": day, "tokens": _clean_number(tokens), "usd": str(usd),
                 "limit_tokens": _clean_number(limit_tokens), "limit_usd": str(limit_usd), "paused": bool(paused)})
    return {k: data[k] for k in snapshots.BUDGET_KEYS if k in data}


def update_budget(out_dir: Path | str, *, now: datetime | None = None, day: str | None = None, tokens=None,
                  usd=None, limit_tokens=None, limit_usd=None, paused=None,
                  state_path: Path | str | None = None, raw_dir: Path | str | None = None,
                  dry_run: bool = False) -> dict:
    """`budget.json` 을 오늘(KST) 기준으로 갱신 — 사용량은 **같은 날짜의** state/budget.json 에서만 읽는다.

    어제 사용량을 오늘로 옮기거나, 사용량·중지 상태 없이 한도만 적어 0·해제로 저장하지 않도록
    tokens·usd·limit_tokens·limit_usd·paused 를 모두 명시값(인자 또는 같은 날짜 state)으로 받는다.
    """
    now = (now or datetime.now(KST))
    now = now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)
    day_value = day or now.date().isoformat()
    try:
        date.fromisoformat(day_value)
    except ValueError:
        raise QuickUpdateError("--day: YYYY-MM-DD 형식이 아닙니다") from None
    tokens_d = _number(tokens, "--tokens") if tokens is not None else None
    limit_tokens_d = _number(limit_tokens, "--limit-tokens", minimum=Decimal("0.01")) if limit_tokens is not None else None
    usd_d = _number(usd, "--usd") if usd is not None else None
    limit_usd_d = (_number(limit_usd, "--limit-usd", minimum=Decimal("0.0000001")) if limit_usd is not None else None)
    if paused is not None and not isinstance(paused, bool):
        raise QuickUpdateError("--paused: true/false(0|1) 가 필요합니다")
    out = Path(out_dir)
    path = out / "budget.json"
    if path.is_symlink():
        raise QuickUpdateError("budget.json 이 심볼릭 링크입니다 — 쓰지 않습니다")
    existing: dict = {}
    if path.is_file():
        existing = _load_json_file(path, "budget.json")
        try:
            snapshots.validate_budget(existing, now=now)
        except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
            raise QuickUpdateError(f"기존 budget.json 이 검증을 통과하지 못해 수정하지 않았습니다: {exc}") from None
    state_values: dict = {}
    state_note = None
    if state_path is not None and Path(state_path).is_file() and not Path(state_path).is_symlink():
        raw_state = _load_json_file(Path(state_path), "state/budget.json")
        if not isinstance(raw_state, dict):
            raise QuickUpdateError("state/budget.json: 객체가 필요합니다")
        state_day = str(raw_state.get("day") or "")
        if state_day == day_value:
            if "paused" in raw_state and not isinstance(raw_state["paused"], bool):
                raise QuickUpdateError("state/budget.json: paused 가 true/false 가 아닙니다")
            for key in ("tokens", "usd", "limit_tokens", "limit_usd", "paused"):
                if key in raw_state:
                    state_values[key] = raw_state[key]
        else:
            state_note = (f"state/budget.json 날짜({state_day or '없음'})가 대상 날짜({day_value})와 달라 "
                          "사용량을 옮기지 않았습니다")
    if tokens_d is None and "tokens" in state_values:
        tokens_d = _number(state_values["tokens"], "state.tokens")
    if usd_d is None and "usd" in state_values:
        usd_d = _number(state_values["usd"], "state.usd")
    if limit_tokens_d is None and "limit_tokens" in state_values:
        limit_tokens_d = _number(state_values["limit_tokens"], "state.limit_tokens", minimum=Decimal("0.01"))
    if limit_usd_d is None and "limit_usd" in state_values:
        limit_usd_d = _number(state_values["limit_usd"], "state.limit_usd", minimum=Decimal("0.0000001"))
    if paused is None and "paused" in state_values:
        paused = state_values["paused"]
    missing = [flag for flag, val in (("--tokens", tokens_d), ("--usd", usd_d), ("--limit-tokens", limit_tokens_d),
                                      ("--limit-usd", limit_usd_d)) if val is None]
    if paused is None:
        missing.append("--paused 0|1")
    if missing:
        hint = f" ({state_note})" if state_note else ""
        raise QuickUpdateError("예산 갱신에 필요한 값이 없습니다: " + ", ".join(missing) +
                               " — 사용량을 0 으로 지어내지 않습니다" + hint)
    _precheck_existing(out, now, "budget.json")                     # 다른 스냅샷이 깨져 있으면 쓰지 않는다
    updated = _apply_budget(existing, day=day_value, tokens=tokens_d, usd=usd_d, limit_tokens=limit_tokens_d,
                            limit_usd=limit_usd_d, paused=paused)
    try:
        snapshots.validate_budget(updated, now=now)
        daily_digest.api_section(updated, None, today=now.date())
    except (snapshots.SnapshotError, daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
        raise QuickUpdateError(f"갱신 결과가 검증을 통과하지 못했습니다: {exc}") from None
    writes: list[tuple[Path, dict]] = [(path, updated)]
    raw_updated = None
    if raw_dir is not None:
        raw_path = Path(raw_dir) / "raw-budget.json"
        if raw_path.is_file() and not raw_path.is_symlink():
            _load_json_file(raw_path, "raw-budget.json")             # 쓰기 전에 읽기·검증
            raw_new = _apply_budget({}, day=day_value, tokens=tokens_d, usd=usd_d, limit_tokens=limit_tokens_d,
                                    limit_usd=limit_usd_d, paused=paused)
            writes.append((raw_path, raw_new))
            raw_updated = str(raw_path)
    written: list[str] = []
    if dry_run:
        verification = snapshots.validate_snapshots(out, now=now) if out.is_dir() else {"ok": True, "checked": []}
    else:
        written = _write_all(writes)
        verification = snapshots.validate_snapshots(out, now=now)
    return {"ok": bool(verification.get("ok")), "file": str(path), "day": day_value,
            "observed_at": now.isoformat(), "dry_run": bool(dry_run), "written": written, "budget": updated,
            "state_note": state_note, "raw_updated": raw_updated if not dry_run else None,
            "verification": verification}


def render_card_update(result: dict) -> str:
    lines = [f"카드 스냅샷 갱신: {result.get('file')} — {'정상' if result.get('ok') else '확인 필요'}"]
    line = f"- {result['alias']} · 사용 {result['spent']:,}원"
    if result.get("target") is not None:
        line += f" / 목표 {result['target']:,}원 ({result.get('progress_pct')}%) · 남은 실적 {result.get('remaining_to_target'):,}원"
    if result.get("created"):
        line += " · 새 카드로 추가"
    lines.append(line)
    lines.append(f"- as_of {result.get('observed_at')} (관측 시각)")
    if result.get("raw_updated"):
        lines.append(f"- 원본도 갱신: {result['raw_updated']}")
    lines.append("- 바로 검증: " + ("통과" if result.get("ok") else "실패"))
    if result.get("dry_run"):
        lines.append("- 드라이런 — 파일을 저장하지 않았습니다")
    return "\n".join(lines)


def render_budget_update(result: dict) -> str:
    budget = result.get("budget") or {}
    lines = [f"예산 스냅샷 갱신: {result.get('file')} — {'정상' if result.get('ok') else '확인 필요'}"]
    lines.append(f"- 오늘 {budget.get('day')} KST · 토큰 {budget.get('tokens')} / {budget.get('limit_tokens')} · "
                 f"USD {budget.get('usd')} / {budget.get('limit_usd')} · 중지 {budget.get('paused')}")
    lines.append(f"- 기준 시각 {result.get('observed_at')}")
    if result.get("state_note"):
        lines.append(f"- ℹ {result['state_note']}")
    if result.get("raw_updated"):
        lines.append(f"- 원본도 갱신: {result['raw_updated']}")
    lines.append("- 바로 검증: " + ("통과" if result.get("ok") else "실패"))
    if result.get("dry_run"):
        lines.append("- 드라이런 — 파일을 저장하지 않았습니다")
    return "\n".join(lines)
