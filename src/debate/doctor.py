"""jarvis doctor — 한국어 체크리스트 진단(유료 모델 호출 0회).

기본은 로컬 파일·환경변수만 본다. `--online` 을 주면 Slack auth.test(무료)와
Ollama /api/tags(로컬)까지 확인한다. 비밀값은 어떤 경우에도 출력하지 않는다.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from . import archive, breaker, notify, status
from .budget import load_json
from .config import FREE_TIER_PRESETS, execution_mode

STATUS_MARK = {"ok": "✓", "warn": "!", "fail": "✗"}


def _check(name: str, state: str, detail: str, hint: str = "") -> dict:
    return {"name": name, "status": state, "detail": detail, "hint": hint}


def _node_version():
    exe = shutil.which("node")
    if not exe:
        return None, None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return exe, None
    return exe, out


def _parse_version(text):
    try:
        return tuple(int(p) for p in str(text).lstrip("v").split(".")[:3])
    except (ValueError, AttributeError):
        return None


async def diagnose(root: Path | str, env: dict, *, online: bool = False, web=None, ollama_check=None) -> list[dict]:
    """진단 항목 목록을 돌려준다. 각 항목: name·status(ok/warn/fail)·detail·hint."""
    root = Path(root)
    checks: list[dict] = []

    v = sys.version_info
    checks.append(_check("Python", "ok" if v >= (3, 11) else "fail", f"{v.major}.{v.minor}.{v.micro} (3.11+)",
                         "" if v >= (3, 11) else "Python 3.12 를 설치하고 새 venv 를 만드세요"))

    missing = []
    for mod in ("httpx", "pydantic", "pydantic_settings", "yaml", "dotenv", "filelock"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    checks.append(_check("의존성", "ok" if not missing else "fail",
                         "httpx·pydantic·PyYAML·python-dotenv·filelock 확인" if not missing else f"없음: {', '.join(missing)}",
                         "" if not missing else '.\\.venv\\Scripts\\python.exe -m pip install -e ".[dev,api]"'))

    env_path = root / ".env"
    if env_path.is_file():
        bom = env_path.read_bytes().startswith(b"\xef\xbb\xbf")
        checks.append(_check(".env", "warn" if bom else "ok",
                             "있음" + (" (UTF-8 BOM — 동작하지만 BOM 없는 저장 권장)" if bom else "")))
    else:
        checks.append(_check(".env", "warn", "없음", "Copy-Item .env.example .env 후 값을 채우세요"))

    try:
        mode = execution_mode(env)
        checks.append(_check("EXECUTION_MODE", "ok", mode))
    except ValueError as exc:
        mode = "local"
        checks.append(_check("EXECUTION_MODE", "fail", str(exc), "local·hybrid·cloud 중 하나"))

    token = (env.get("SLACK_BOT_TOKEN") or "").strip()
    channel = (env.get("SLACK_CHANNEL") or "").strip()
    if not token:
        checks.append(_check("SLACK_BOT_TOKEN", "fail", "없음", ".env 에 봇 토큰(xoxb-)을 넣으세요"))
    elif not token.startswith("xoxb-"):
        checks.append(_check("SLACK_BOT_TOKEN", "warn", "xoxb- 로 시작하지 않음 — 봇 토큰인지 확인"))
    else:
        checks.append(_check("SLACK_BOT_TOKEN", "ok", f"설정됨 (…{token[-4:]})"))
    checks.append(_check("SLACK_CHANNEL", "ok" if channel else "fail", channel or "없음",
                         "" if channel else "채널 ID(C…)를 넣으세요"))

    configured = [p.name for p in FREE_TIER_PRESETS if (env.get(p.api_key_env) or "").strip()]
    if configured:
        checks.append(_check("무료 API 키", "ok", f"{', '.join(configured)} 설정됨"))
    elif mode == "local":
        checks.append(_check("무료 API 키", "ok", "없음 (local 모드는 필요 없음)"))
    else:
        checks.append(_check("무료 API 키", "warn", f"없음 — {mode} 모드에서는 Gmail 규칙 필터만 동작",
                             "GEMINI_API_KEY·OPENROUTER_API_KEY·GROQ_API_KEY 중 하나"))

    try:
        from .jarvis import LOCAL, team

        configured_models = (env.get("MODELS") or LOCAL).strip() or LOCAL
        specs = team(configured_models)
        checks.append(_check("MODELS", "ok", f"{len(specs)}명: " + ", ".join(f"{s.provider}/{s.model}" for s in specs[:3])))
    except (ValueError, KeyError):
        checks.append(_check("MODELS", "fail", "알 수 없는 프리셋/모델", "예: ollama/qwen2.5:14b,ollama/llama3.1:8b"))

    try:
        interval = int(env.get("INTERVAL") or 300)
        if not 300 <= interval <= 600:
            raise ValueError
        checks.append(_check("INTERVAL", "ok", f"{interval}초"))
    except ValueError:
        checks.append(_check("INTERVAL", "fail", "300~600초 정수가 아님"))

    try:
        tokens = int(env.get("DAILY_TOKENS") or 100000)
        usd = Decimal(str(env.get("DAILY_USD") or "1"))
        if tokens < 0 or usd < 0 or not usd.is_finite():
            raise ValueError
        checks.append(_check("DAILY_TOKENS·DAILY_USD", "ok", f"{tokens:,} 토큰 · USD {usd}"))
    except (ValueError, ArithmeticError):
        checks.append(_check("DAILY_TOKENS·DAILY_USD", "fail", "0 이상의 숫자가 아님"))

    try:
        lead = int(env.get("BRIEFING_MINUTES") or 60)
        if not 1 <= lead <= 1440:
            raise ValueError
        checks.append(_check("BRIEFING_MINUTES", "ok", f"{lead}분"))
    except ValueError:
        checks.append(_check("BRIEFING_MINUTES", "fail", "1~1440분 정수가 아님"))

    try:
        cfg = notify.quiet_config(env)
        label = "자동(근무 기반)" if cfg.auto else (f"{notify.hhmm(cfg.start)}~{notify.hhmm(cfg.end)}" if cfg.enabled else "꺼짐")
        checks.append(_check("조용한 시간", "ok", label))
    except ValueError as exc:
        checks.append(_check("조용한 시간", "fail", f"설정 오류 ({exc})",
                             "QUIET_START·QUIET_END 를 HH:MM 쌍으로, QUIET_AUTO 는 0/1"))

    try:
        threshold = int(env.get("BREAKER_THRESHOLD") or 3)
        cooldown = int(env.get("BREAKER_COOLDOWN_S") or 600)
        max_cooldown = int(env.get("BREAKER_MAX_COOLDOWN_S") or 3600)
        if threshold < 1 or cooldown < 1 or max_cooldown < cooldown:
            raise ValueError
        checks.append(_check("회로 차단기 설정", "ok", f"{threshold}회 · {cooldown}초 · 최대 {max_cooldown}초"))
    except ValueError:
        checks.append(_check("회로 차단기 설정", "fail", "BREAKER_* 값이 올바르지 않음",
                             "BREAKER_THRESHOLD≥1, BREAKER_COOLDOWN_S≥1, BREAKER_MAX_COOLDOWN_S≥COOLDOWN_S"))
    try:
        from .jarvis import _positive_int, _thresholds

        pcts = _thresholds(env.get("ALERT_THRESHOLDS", "50,80"))
        bucket = _positive_int(env.get("API_ALERT_BUCKET_HOURS", "6"), "API_ALERT_BUCKET_HOURS")
        checks.append(_check("예산 경고 설정", "ok", f"임계치 {pcts or '없음'}% · API 경고 {bucket}시간 구간"))
    except ValueError:
        checks.append(_check("예산 경고 설정", "fail", "ALERT_THRESHOLDS(1~99)·API_ALERT_BUCKET_HOURS(≥1) 확인"))

    exe, ver = _node_version()
    parsed = _parse_version(ver)
    if exe and parsed and parsed >= (22, 0, 0):
        checks.append(_check("Node.js", "ok", str(ver)))
    elif exe and parsed:
        checks.append(_check("Node.js", "warn", f"{ver} (22+ 권장)"))
    else:
        checks.append(_check("Node.js", "fail", "찾을 수 없음 — 원장 브리지가 동작하지 않음",
                             "Node.js 22+ 설치 후 PATH 등록"))

    dobby_dir = root / (env.get("DOBBY_DIR") or "dobby")
    missing = [n for n in ("runner.cjs", "dopi-bridge.cjs", "ledger.gs") if not (dobby_dir / n).is_file()]
    checks.append(_check("dobby 스크립트", "ok" if not missing else "fail",
                         str(dobby_dir) if not missing else f"빠짐: {', '.join(missing)}"))

    gog = shutil.which("gog")
    checks.append(_check("gog CLI", "ok" if gog else "warn", gog or "없음 — 캘린더·Gmail·원장 조회에 필요",
                         "" if gog else "러너 호환 gog 를 PATH 에 두세요"))
    checks.append(_check("SHEET_ID", "ok" if (env.get("SHEET_ID") or "").strip() else "warn",
                         "설정됨" if (env.get("SHEET_ID") or "").strip() else "없음 — 원장 쓰기 비활성"))

    for name in ("processed.json", "budget.json", "breaker.json"):
        path = root / "state" / name
        if not path.exists():
            if path.with_name(name + ".bak").exists():
                checks.append(_check(f"state/{name}", "warn", "본 파일 없음 · .bak 만 있음"))
            continue
        try:
            parsed = json.loads(path.read_text(encoding="utf8"))
        except (ValueError, OSError):
            data, recovered = load_json(path, None)
            if recovered and isinstance(data, dict):
                checks.append(_check(f"state/{name}", "warn", "손상 → .bak 에서 복구 가능",
                                     "다음 저장 때 본 파일이 다시 쓰입니다"))
            else:
                checks.append(_check(f"state/{name}", "fail", "손상 · .bak 도 없음",
                                     "백업에서 복원하거나 파일을 옮겨 두고 다시 시작"))
            continue
        # 문법만 보지 않고 필수 필드까지 확인한다.
        checks.append(_state_fields(name, parsed))

    data, _ = load_json(root / "state/processed.json", None)
    if isinstance(data, dict) and data.get("hold"):
        checks.append(_check("상태 복구 보류(hold)", "warn", f"hold={data['hold']} — 외부 게시 보류 중",
                             "Slack 스레드를 대조한 뒤 state/processed.json 의 hold 를 지우세요"))
    data, _ = load_json(root / "state/budget.json", None)
    if isinstance(data, dict) and data.get("corrupt"):
        checks.append(_check("예산 상태", "fail", "budget.json 손상 · 로그로도 복구 불가 → 호출 중지 상태",
                             "사람이 로그와 대조한 뒤 state/budget.json 을 정리하세요"))
    if isinstance(data, dict) and data.get("paused"):
        checks.append(_check("오늘 예산", "warn",
                             f"호출 중지 상태 · {data.get('tokens', 0)} tokens · USD {data.get('usd', '0')} (KST 자정 해제)"))

    for folder in ("state", "logs"):
        d = root / folder
        try:
            d.mkdir(exist_ok=True)
            probe = d / ".doctor-write-test"
            probe.write_text("ok", encoding="utf8")
            probe.unlink()
            checks.append(_check(f"{folder}/ 쓰기", "ok", "가능"))
        except OSError as exc:
            checks.append(_check(f"{folder}/ 쓰기", "fail", type(exc).__name__, "폴더 권한 확인"))

    out = Path(env.get("ARCHIVE_DIR") or "archive/slack")
    try:
        archive.ensure_safe_out(out if out.is_absolute() else root / out)
        checks.append(_check("아카이브 경로", "ok", str(out)))
    except ValueError as exc:
        checks.append(_check("아카이브 경로", "fail", str(exc)))

    data, _ = load_json(root / "state/fallback.json", None)
    if isinstance(data, dict):
        active = bool(data.get("fallback_active"))
        detail = (f"폴백 모드 · 게시 연속 실패 {data.get('consecutive_failures', 0)}회 · 대기 큐 확인 필요" if active
                  else f"정상 (연속 실패 {data.get('consecutive_failures', 0)}회 · 총 실패 {data.get('total_failures', 0)}회)")
        checks.append(_check("Slack 폴백 상태", "warn" if active else "ok", detail,
                             "logs/fallback/ 요약과 이메일 초안을 보고 Slack 복구를 기다리세요" if active else ""))
    else:
        checks.append(_check("Slack 폴백 상태", "ok", "기록 없음 — 폴백 없이 동작 중"))

    if not online:
        checks.append(_check("Slack 연결", "warn", "생략 (--online 으로 확인)"))
        if mode in {"local", "hybrid"}:
            checks.append(_check("Ollama", "warn", "생략 (--online 으로 확인)"))
        return checks

    own = web is None
    if own and token:
        from .slack_bridge import SlackWeb

        web = SlackWeb(token)
    if web is None:
        checks.append(_check("Slack 연결", "fail", "SLACK_BOT_TOKEN 없음"))
    else:
        try:
            body = await web._call("auth.test", {})
            checks.append(_check("Slack 연결", "ok", f"team {body.get('team_id', '?')} · bot {body.get('user_id', '?')}"))
        except Exception as exc:  # noqa: BLE001 - 진단은 무엇이든 결과로 남긴다
            checks.append(_check("Slack 연결", "fail", breaker.redact(f"{type(exc).__name__}: {exc}"),
                                 "토큰·권한·채널 초대 확인"))
    if own and web is not None:
        await web.aclose()

    if mode in {"local", "hybrid"}:
        health = await ollama_check() if ollama_check else await status.ollama_health()
        checks.append(_check("Ollama", "ok" if health.startswith("정상") else "fail", health,
                             "" if health.startswith("정상") else "ollama serve 실행·모델 pull 확인"))
    return checks


def _state_fields(name: str, parsed) -> dict:
    """state 파일의 필수 필드를 확인한다."""
    if not isinstance(parsed, dict):
        return _check(f"state/{name}", "fail", "JSON 객체가 아님")
    if name == "processed.json":
        ok = isinstance(parsed.get("channel"), str) and isinstance(parsed.get("done"), list) \
            and isinstance(parsed.get("jobs"), dict)
        return _check(f"state/{name}", "ok" if ok else "fail",
                      f"정상 (처리 {len(parsed.get('done', []))}건 · 대기 {len(parsed.get('jobs', {}))}건)" if ok
                      else "필수 필드(channel·done·jobs) 누락")
    if name == "budget.json":
        ok = all(k in parsed for k in ("day", "tokens", "usd", "paused"))
        return _check(f"state/{name}", "ok" if ok else "fail",
                      f"정상 ({parsed.get('tokens')} 토큰 · USD {parsed.get('usd')})" if ok
                      else "필수 필드(day·tokens·usd·paused) 누락")
    ok = isinstance(parsed.get("providers"), dict)
    return _check(f"state/{name}", "ok" if ok else "fail",
                  f"정상 ({len(parsed.get('providers', {}))}개 제공자 기록)" if ok else "providers 필드 누락")


def render(checks: list[dict]) -> str:
    lines = []
    for c in checks:
        mark = STATUS_MARK[c["status"]]
        line = breaker.redact(f"[{mark}] {c['name']}: {c['detail']}")
        if c["status"] != "ok" and c.get("hint"):
            line += f"\n      → {breaker.redact(c['hint'])}"
        lines.append(line)
    ok = sum(1 for c in checks if c["status"] == "ok")
    warn = sum(1 for c in checks if c["status"] == "warn")
    fail = sum(1 for c in checks if c["status"] == "fail")
    lines += ["", f"결과: 통과 {ok} · 주의 {warn} · 실패 {fail} — 유료 모델 호출 0회"]
    if fail:
        lines.append("실패 항목을 고친 뒤 다시 실행하세요.")
    return "\n".join(lines)


def main_checks_summary(checks: list[dict]) -> bool:
    """실패가 없으면 True."""
    return not any(c["status"] == "fail" for c in checks)
