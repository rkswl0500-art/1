"""v20 — 반도체·환율·뉴스 시그널 자동 수집기 (읽기 전용 · 유료 호출 0 · 기본은 로컬 픽스처).

무엇을 하나
  - **환율 신호(FX)**: `USD/KRW` · `JPY/100KRW` 의 값·방향·델타를 읽고, 설정된 단계 구간
    (staging zone)으로 `info` / `watch` / `alert` 를 매긴다. 기본 예시 기준은
    JPY/100KRW 850 · 875 · 900 (위로 돌파할 때 단계가 올라간다). 기준은 환경변수
    `SIGNALS_FX_RULES` JSON 으로 바꾼다 — 개인 잔고 같은 값은 코드·설정에 두지 않는다.
  - **반도체·정책/뉴스 신호**: 공개 RSS/Atom 또는 JSON 피드에서 제목·링크·발행 시각만 꺼내
    키워드(수출통제·ASML·Samsung·SK Hynix·SOX 등)로 주제를 고르고 `info`/`watch`/`alert` 를 매긴다.
  - **자산/지수 신호(선택)**: SOX·GOLD 같은 읽기 전용 숫자 지표(검증된 출처가 줄 때만).

원칙 (모든 레코드 공통)
  - 레코드마다 `source` · `observed_at` · `published_at` · `url` · `freshness` · `stale` · `verified`
    를 반드시 담는다. **없는 숫자·시각·출처를 지어내지 않는다.**
  - 오래됨(stale) · 형식 오류(malformed) · 출처/URL 없음(unverifiable) · 서로 모순(contradictory)인
    항목은 `signals` 가 아니라 `quarantined` 로 보내고 사유 코드를 남기며 경고를 올린다.
  - 스냅샷에는 **신선하고 검증된 레코드만** `signals` 에 들어간다(`validate_signals` 가 거부).
  - 쓰기는 `archive.ensure_safe_out` (Git 저장소 안이면 무시된 경로만) + 0600 원자적 쓰기.

실네트워크 수집(live)
  - `PublicFetcher` 만 바깥으로 나간다: https 공개 호스트만(사설·루프백·링크로컬·userinfo·443 외 포트 거부),
    타임아웃 · 응답 크기 상한(기본 512KB) · 호스트별 최소 간격 · 429/5xx 백오프 재시도 · 리다이렉트
    최대 3회(매 홉 URL 재검증) · 회로 차단기 재사용(`breaker.Breaker`) · XML DOCTYPE/ENTITY 거부.
  - live 수집은 `.env` `SIGNALS_ENABLED=1` 이고 CLI `--signals-live` 를 명시할 때만 실행한다(기본 OFF).
    유료 API 호출은 없다.

CLI
  python -m debate.jarvis --collect-signals --signals-fixture FILE [--signals-dry-run]
  python -m debate.jarvis --collect-signals --signals-url URL --signals-live [--signals-out DIR]
  python -m debate.jarvis --validate-signals PATH

스냅샷 모양(signals.json):
  {"schema": 1, "generated_at": ISO, "signals": [record...], "quarantined": [{index, id?, reason}...],
   "stats": {...}, "sources": ["..."], "fetch_log": [{url, ok, error, items, attempts}...]?}
"""

from __future__ import annotations

import copy
import email.utils
import hashlib
import html
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote_plus, urljoin, urlsplit, urlunsplit

from . import archive, breaker, pii_guard
from .watchers.calendar import KST

SIGNAL_SCHEMA = 1
CATEGORIES = ("fx", "asset", "news")
SEVERITIES = ("info", "watch", "alert")
SEVERITY_RANK = {"alert": 0, "watch": 1, "info": 2}
DIRECTIONS = ("above", "below")
FRESHNESS = ("fresh", "stale")

FX_MAX_AGE_HOURS = 24.0
NEWS_MAX_AGE_HOURS = 72.0
ASSET_MAX_AGE_HOURS = 24.0
MAX_AGE_LIMITS_HOURS = 720.0
FUTURE_SKEW_MINUTES = 5.0
DELTA_MAX_AGE_HOURS = 168.0
CONTRADICTION_WINDOW_MINUTES = 5.0
CONTRADICTION_TOLERANCE_PCT = 0.5
MAX_ITEMS = 200
MAX_QUARANTINE = 400
MAX_TITLE = 200
MAX_URL = 2048
MAX_SOURCE = 80
MAX_LABEL = 80
MAX_ID = 100
MAX_FEED_BYTES = 512 * 1024
MAX_REDIRECTS = 3
MAX_ATTEMPTS = 3
MAX_LIVE_URLS = 10

DEFAULT_FX_RULES = {
    "usd_krw": {"label": "USD/KRW", "unit": "원", "levels": [1400, 1450, 1500], "direction": "above",
                "min": 500.0, "max": 5000.0},
    # JPY/100KRW — **100 JPY 당 KRW** (원/100엔). 통화 단위가 다르면(per=1 등) 거부한다.
    "jpy_100krw": {"label": "JPY/100KRW", "unit": "원/100엔", "levels": [850, 875, 900], "direction": "above",
                   "min": 300.0, "max": 2000.0},
}
#: 자산/지수 단위 고정 — 통화·중량이 다르면 거부한다.
ASSET_SPECS = {
    "SOX": {"label": "SOX", "unit": "pt", "min": 100.0, "max": 50000.0},
    "GOLD": {"label": "GOLD", "unit": "USD/oz", "min": 100.0, "max": 20000.0},
}
VERIFICATION_LEVELS = ("format",)          # 자동 검증은 '형식·신선도'까지만 — 출처 내용의 사실 검증이 아니다
DEFAULT_ALERT_KEYWORDS = (
    "export control", "export controls", "수출통제", "수출 통제", "entity list", "sanction", "제재",
    "관세", "tariff", "수출 규제", "수출규제",
)
DEFAULT_WATCH_KEYWORDS = (
    "asml", "samsung", "삼성전자", "sk hynix", "sk하이닉스", "hbm", "sox", "semiconductor", "반도체",
    "euv", "파운드리", "foundry", "nap", "메모리",
)
DEFAULT_ASSET_SYMBOLS = ("SOX", "GOLD")

PARTIAL_KEYS = ("sources", "fallback_items", "dropped_sources")
RECORD_KEYS = (
    "id", "category", "label", "value", "unit", "direction", "threshold", "level", "severity",
    "delta", "delta_pct", "title", "url", "source", "published_at", "observed_at",
    "freshness", "stale", "verified", "verification", "dedupe_key",
)
#: v23 — 있으면 검증하는 **선택** 필드(없어도 기존 스냅샷처럼 유효). 지금은 출처 간 값 범위(`spread`)뿐이다.
OPTIONAL_RECORD_KEYS = ("spread",)
#: v23 다중 출처 값 범위 — 같은 지표를 여러 출처가 줄 때 최저·최고·차이(%)를 숨기지 않고 기록한다.
#: min/max/spread_pct 는 **신선한 출처의 최신값만**으로 계산하고, 오래된 출처는 stale_sources 로 따로 적는다.
SPREAD_KEYS = ("min", "max", "spread_pct", "sources", "min_source", "max_source", "threshold_pct",
               "conflict", "stale_sources")
SPREAD_WARN_PCT_DEFAULT = 0.3
SPREAD_WARN_PCT_MAX = 50.0
QUARANTINE_KEYS = ("index", "id", "reason")
TOP_KEYS = ("schema", "generated_at", "signals", "quarantined", "stats", "sources", "fetch_log",
            "partial", "adapters")
STAT_KEYS = ("received", "accepted", "quarantined", "deduped", "filtered", "superseded")
FETCH_LOG_KEYS = ("url", "ok", "error", "items", "attempts")
ALLOWED_CONTENT_TYPES = (
    "application/rss+xml", "application/atom+xml", "application/xml", "text/xml",
    "application/json", "application/feed+json", "application/x-feed+json",
)
_TRACKING_PARAMS = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "ref_src")
#: 민감 쿼리 파라미터 이름(정규화: 영소문자·영숫자만) — URL 인코딩을 풀어서도 검사한다.
_SENSITIVE_PARAM_NAMES = {
    "key", "sig", "auth", "authorization", "authorisation", "pwd", "sid", "apikey", "token",
    "secret", "password", "passwd", "credential", "credentials", "session", "sessionid", "signature",
}
_SENSITIVE_PARAM_SUFFIXES = (
    "token", "secret", "password", "passwd", "apikey", "credential", "session", "signature",
    "secretkey", "accesskey", "privatekey", "authkey",
)
#: 통화광 규칙별 허용 단위(정규화 비교) — JPY/100KRW 는 '원/100엔'(100엔당 원) 만.
UNIT_ALLOWED = {
    "usd_krw": ("원", "krw", "원/krw", "krw/usd", "원/usd"),
    "jpy_100krw": ("원/100엔", "krw/100jpy", "krw/100yen", "원/100jpy", "krw/100엔", "원(100엔당)",
                   "원/100yen"),
}
_TAG_RE = re.compile(r"<[^>]*>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


def _normalize_unit(unit: str) -> str:
    return re.sub(r"\s+", "", str(unit or "")).lower().replace("（", "(").replace("）", ")")


def _sensitive_query(query: str) -> bool:
    """쿼리 파라미터 이름이 민감한지 — URL 인코딩(반복 포함)을 풀어서 검사한다."""
    for piece in query.split("&"):
        if not piece:
            continue
        name = piece.split("=", 1)[0]
        for _ in range(3):
            decoded = unquote_plus(name)
            if decoded == name:
                break
            name = decoded
        norm = re.sub(r"[^a-z0-9]", "", name.lower())
        if not norm:
            continue
        if norm in _SENSITIVE_PARAM_NAMES or norm.endswith(_SENSITIVE_PARAM_SUFFIXES):
            return True
    return False


class SignalError(ValueError):
    """시그널 입력·스냅샷이 규칙과 맞지 않을 때(노출 값 없이 사유만 담는다)."""


class FetchError(Exception):
    """공개 피드 가져오기 실패. kind 로 원인을 구분한다."""

    def __init__(self, kind: str, detail: str = "", *, status: int | None = None):
        self.kind = kind
        self.status = status
        super().__init__(detail or kind)


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _parse_iso(value) -> datetime | None:
    """엄격한 ISO 시각 해석 — tz 없으면 KST 로 본다(코드베이스 공통 규칙). 깨진 값은 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _flag(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _clean_text(value, limit: int) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = _TAG_RE.sub(" ", text)
    text = _CTRL_RE.sub(" ", text)
    return " ".join(text.split())[:limit]


def _finite(value) -> float | None:
    """숫자만 인정한다(bool·NaN·Inf·'inf'·빈 문자열 거부). 문자열은 순수 십진수만 허용."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        raw = value.strip().replace(",", "")
        if not _NUM_RE.match(raw):
            return None
        number = float(raw)
    else:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


# ── 설정 ────────────────────────────────────────────────────────────────────
def _normalize_pair(raw, *, per=None) -> tuple[str | None, str | None]:
    """"USD/KRW" · "usd_krw" → usd_krw, "JPY/100KRW" → jpy_100krw. 모호하면 사유 코드를 돌려준다."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "unknown_pair"
    compact = re.sub(r"[^A-Z0-9]", "", raw.upper())
    if compact == "USDKRW":
        return "usd_krw", None
    if compact in {"JPY100KRW", "JPY100"}:
        return "jpy_100krw", None
    if compact in {"JPYKRW", "JPY"}:
        if per == 100 or str(per).strip() == "100":
            return "jpy_100krw", None
        return None, "ambiguous_pair"
    return None, "unknown_pair"


def _sanitize_fx_rule(pair: str, rule) -> dict:
    if not isinstance(rule, dict):
        raise SignalError(f"SIGNALS_FX_RULES.{pair}: 객체가 필요합니다")
    direction = str(rule.get("direction") or "above").strip().lower()
    if direction not in DIRECTIONS:
        raise SignalError(f"SIGNALS_FX_RULES.{pair}.direction: above 또는 below 만 허용합니다")
    levels_raw = rule.get("levels")
    if not isinstance(levels_raw, list) or not 1 <= len(levels_raw) <= 6:
        raise SignalError(f"SIGNALS_FX_RULES.{pair}.levels: 1~6개 숫자 목록이 필요합니다")
    levels: list[float] = []
    for item in levels_raw:
        number = _finite(item)
        if number is None or number <= 0:
            raise SignalError(f"SIGNALS_FX_RULES.{pair}.levels: 0 보다 큰 숫자만 허용합니다")
        if number in levels:
            raise SignalError(f"SIGNALS_FX_RULES.{pair}.levels: 중복 기준이 있습니다")
        levels.append(number)
    defaults = DEFAULT_FX_RULES.get(pair) or ASSET_SPECS.get(str(pair).upper()) or {}

    def bound(key: str):
        raw = rule.get(key)
        if raw is None:
            return defaults.get(key)
        number = _finite(raw)
        if number is None or number <= 0:
            raise SignalError(f"SIGNALS_FX_RULES.{pair}.{key}: 0 보다 큰 숫자가 필요합니다")
        return number

    low, high = bound("min"), bound("max")
    if low is not None and high is not None and low >= high:
        raise SignalError(f"SIGNALS_FX_RULES.{pair}: min 은 max 보다 작아야 합니다")
    default_label = defaults.get("label", pair.upper())
    label = _clean_text(rule.get("label") or default_label, MAX_LABEL) or default_label
    allowed_units = {_normalize_unit(u) for u in UNIT_ALLOWED.get(pair, ())}
    spec = ASSET_SPECS.get(str(pair).upper())
    if spec is not None:
        allowed_units = {_normalize_unit(spec["unit"])}
    if rule.get("unit") is not None:
        given = _clean_text(rule.get("unit"), 12)
        if allowed_units and _normalize_unit(given) not in allowed_units:
            raise SignalError(f"SIGNALS_FX_RULES.{pair}.unit: 허용되지 않는 단위입니다")  # 예: USD/100JPY
        if not allowed_units and not given:
            raise SignalError(f"SIGNALS_FX_RULES.{pair}.unit: 비어 있습니다")
    unit_default = defaults.get("unit") if defaults.get("unit") else (rule.get("unit") or "")
    unit = _clean_text(unit_default, 12)                     # 알려진 지표는 정본 단위로 고정
    return {"label": label, "unit": unit, "levels": sorted(levels), "direction": direction,
            "min": low, "max": high}


def _parse_keywords(raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = raw.replace("\n", ",").split(",")
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise SignalError("SIGNALS_*_KEYWORDS: 쉼표로 구분한 문자열이 필요합니다")
    out: list[str] = []
    for part in parts:
        word = _clean_text(part, 60).lower()
        if word and word not in out:
            out.append(word)
    if len(out) > 50:
        raise SignalError("SIGNALS_*_KEYWORDS: 키워드가 너무 많습니다(최대 50)")
    return tuple(out)


def load_config(env=None) -> dict:
    """환경변수 → 시그널 설정. 잘못된 값은 SignalError(조용히 기본값으로 바꾸지 않는다)."""
    env = dict(os.environ) if env is None else dict(env)
    rules = copy.deepcopy(DEFAULT_FX_RULES)
    if "SIGNALS_FX_RULES" in env and str(env.get("SIGNALS_FX_RULES") or "").strip():
        try:
            raw = json.loads(env["SIGNALS_FX_RULES"])
        except ValueError:
            raise SignalError("SIGNALS_FX_RULES: JSON 이 아닙니다") from None
        if not isinstance(raw, dict):
            raise SignalError("SIGNALS_FX_RULES: 객체가 필요합니다")
        for key, rule in raw.items():
            pair, why = _normalize_pair(key)
            if pair is None or pair not in DEFAULT_FX_RULES:
                raise SignalError(f"SIGNALS_FX_RULES: 모르는 통화쌍({why or 'unknown'})")
            rules[pair] = _sanitize_fx_rule(pair, rule)
    alert_kw = (_parse_keywords(env.get("SIGNALS_ALERT_KEYWORDS"))
                if "SIGNALS_ALERT_KEYWORDS" in env else tuple(DEFAULT_ALERT_KEYWORDS))
    watch_kw = (_parse_keywords(env.get("SIGNALS_WATCH_KEYWORDS"))
                if "SIGNALS_WATCH_KEYWORDS" in env else tuple(DEFAULT_WATCH_KEYWORDS))
    symbols = tuple(s.strip().upper() for s in DEFAULT_ASSET_SYMBOLS)
    if "SIGNALS_ASSET_SYMBOLS" in env:
        symbols = tuple(sorted({_clean_text(s, 24).upper() for s in str(env["SIGNALS_ASSET_SYMBOLS"]).split(",")
                                if _clean_text(s, 24)}))
    asset_rules: dict[str, dict] = {}
    if str(env.get("SIGNALS_ASSET_RULES") or "").strip():
        try:
            raw = json.loads(env["SIGNALS_ASSET_RULES"])
        except ValueError:
            raise SignalError("SIGNALS_ASSET_RULES: JSON 이 아닙니다") from None
        if not isinstance(raw, dict):
            raise SignalError("SIGNALS_ASSET_RULES: 객체가 필요합니다")
        for key, rule in raw.items():
            sym = _clean_text(key, 24).upper()
            if sym not in symbols:
                raise SignalError("SIGNALS_ASSET_RULES: SIGNALS_ASSET_SYMBOLS 에 없는 기호입니다")
            asset_rules[sym] = _sanitize_fx_rule(sym, rule)

    def max_age(name: str, default: float) -> float:
        raw = env.get(name)
        if raw is None or str(raw).strip() == "":
            return default
        number = _finite(raw)
        if number is None or not 1 <= number <= MAX_AGE_LIMITS_HOURS:
            raise SignalError(f"{name}: 1~{int(MAX_AGE_LIMITS_HOURS)} 시간 숫자가 필요합니다")
        return number

    # v23 — 다중 출처 값 차이 경고 기준(%). 넘으면 conflict=true 와 경고를 남긴다.
    spread_raw = env.get("SIGNALS_FX_SPREAD_WARN_PCT")
    spread_warn_pct = SPREAD_WARN_PCT_DEFAULT
    if spread_raw is not None and str(spread_raw).strip() != "":
        number = _finite(spread_raw)
        if number is None or not 0 < number <= SPREAD_WARN_PCT_MAX:
            raise SignalError(f"SIGNALS_FX_SPREAD_WARN_PCT: 0 보다 크고 {SPREAD_WARN_PCT_MAX:g} 이하인 숫자가 필요합니다")
        spread_warn_pct = number

    return {
        "fx_rules": rules,
        "alert_keywords": alert_kw,
        "watch_keywords": watch_kw,
        "asset_symbols": symbols,
        "asset_rules": asset_rules,
        "denylist": pii_guard.load_denylist(env),          # JARVIS_PII_DENYLIST — 수집 단계 PII 검사에 같이 쓴다
        "spread_warn_pct": spread_warn_pct,
        "max_age": {
            "fx": max_age("SIGNALS_FX_MAX_AGE_HOURS", FX_MAX_AGE_HOURS),
            "news": max_age("SIGNALS_NEWS_MAX_AGE_HOURS", NEWS_MAX_AGE_HOURS),
            "asset": max_age("SIGNALS_ASSET_MAX_AGE_HOURS", ASSET_MAX_AGE_HOURS),
        },
    }


# ── URL 안전 검증 ────────────────────────────────────────────────────────────
def _host_is_public(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host or host == "localhost":
        return False
    if host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".lan")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # IP 처럼 숫자로 끝나는 이름(a.127.0.0.1 · 2130706433 같은 변형)은 거부한다.
        if not re.search(r"[a-z]", host) or host.split(".")[-1].isdigit():
            return False
        return "." in host
    return _ip_is_public(ip)


def _ip_is_public(ip) -> bool:
    # IPv4 매핑 IPv6(::ffff:127.0.0.1 등)는 원래 IPv4 를 꺼내서 검사한다.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global:
        return False            # CGNAT(100.64/10) 같은 비공인 대역 포함
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified or getattr(ip, "is_site_local", False))


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def resolve_public_ips(host: str, *, resolver=None) -> list[str]:
    """호스트 → 공인 IP 목록. DNS 가 사설·루프백·링크로컬 IP 를 하나라도 주면 거부한다(SSRF·DNS 재바인딩 방지)."""
    host = host.strip().lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not _ip_is_public(ip):
            raise FetchError("unsafe_ip")
        return [str(ip)]
    try:
        addrs = (resolver or _default_resolver)(host)
    except (OSError, ValueError):
        raise FetchError("dns_failed") from None
    ips: list[str] = []
    for raw in addrs or []:
        try:
            ip = ipaddress.ip_address(str(raw).split("%", 1)[0])
        except ValueError:
            raise FetchError("unsafe_ip") from None
        if not _ip_is_public(ip):
            raise FetchError("unsafe_ip")
        if str(ip) not in ips:
            ips.append(str(ip))
    if not ips:
        raise FetchError("dns_failed")
    return ips


def validate_public_url(url) -> str:
    """공개 https URL 만 허용한다. 아니면 SignalError('unsafe_url...') — 값은 메시지에 넣지 않는다."""
    if not isinstance(url, str) or not url or url != url.strip():
        raise SignalError("unsafe_url")
    if len(url) > MAX_URL or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in url):
        raise SignalError("unsafe_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise SignalError("unsafe_url") from None
    if parts.scheme != "https" or not parts.hostname:
        raise SignalError("unsafe_url")
    if parts.username is not None or parts.password is not None:
        raise SignalError("unsafe_url")
    if port not in (None, 443):
        raise SignalError("unsafe_url")
    if not _host_is_public(parts.hostname):
        raise SignalError("unsafe_url")
    if _sensitive_query(parts.query):
        raise SignalError("unsafe_url")             # 토큰·키 같은 민감 쿼리(인코딩 포함)는 받지 않는다
    return url


def redact_url(url) -> str:
    """로그·출력용 URL — userinfo·쿼리·조각을 버리고 scheme://host/path 만 남긴다. 안전한 https 가 아니면 빈 문자열."""
    if not isinstance(url, str) or not url.strip() or len(url) > MAX_URL:
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    if parts.scheme != "https" or not parts.hostname or not _host_is_public(parts.hostname):
        return ""
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    path = _CTRL_RE.sub("", parts.path or "/")[:1000]
    return f"https://{host}{path}"


def _normalize_news_url(url: str) -> str:
    """뉴스 중복 판정용 URL — 추적 파라미터를 떼고 조각(fragment)을 버린다."""
    parts = urlsplit(url)
    query = "&".join(
        piece for piece in parts.query.split("&")
        if piece and not piece.split("=", 1)[0].lower().startswith(_TRACKING_PARAMS)
    )
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", query, ""))


# ── 개별 항목 정규화 ──────────────────────────────────────────────────────────
def _severity_from_level(level: int) -> str:
    if level <= 0:
        return "info"
    if level == 1:
        return "watch"
    return "alert"


def _staging(rule: dict, value: float) -> tuple[float | None, int, str]:
    """단계 구간 판정 — (마지막으로 넘은 기준, 단계 수, 방향).

    위로 돌파는 낮은 기준부터, 아래로 돌파는 높은 기준부터 차례로 넘는다.
    """
    levels = list(rule["levels"])
    direction = rule["direction"]
    if direction == "above":
        crossed = [lv for lv in levels if value >= lv]          # 오름차순 — 마지막이 가장 최근 돌파
    else:
        crossed = [lv for lv in reversed(levels) if value <= lv]  # 내림차순 — 마지막이 가장 최근 돌파
    threshold = crossed[-1] if crossed else None
    return threshold, len(crossed), direction


def _categorize(item: dict) -> str | None:
    raw = str(item.get("category") or item.get("type") or "").strip().lower()
    if raw in {"fx", "asset", "news"}:
        return raw
    if raw in {"index", "quote"} and item.get("symbol") is not None:
        return "asset"
    if item.get("pair") is not None:
        return "fx"
    if item.get("symbol") is not None and item.get("title") is None:
        return "asset"
    if item.get("title") is not None:
        return "news"
    return None


def _news_severity(title_lower: str, explicit, cfg: dict) -> str | None:
    """키워드로 매긴 심각도와 피드가 명시한 심각도 중 더 높은(무거운) 쪽. 주제가 아니면 None."""
    severity = None
    if any(word in title_lower for word in cfg["alert_keywords"]):
        severity = "alert"
    elif any(word in title_lower for word in cfg["watch_keywords"]):
        severity = "watch"
    if isinstance(explicit, str) and explicit.strip().lower() in SEVERITIES:
        given = explicit.strip().lower()
        if severity is None or SEVERITY_RANK[given] < SEVERITY_RANK[severity]:
            severity = given
    return severity


def _normalize_item(item, index: int, *, now: datetime, cfg: dict, default_source: str,
                    default_observed: datetime | None) -> tuple[dict | None, str | None, str]:
    """원본 항목 하나 → (레코드, 격리 사유 코드, 상태 'accepted'|'quarantined'|'filtered')."""
    if not isinstance(item, dict):
        return None, "malformed", "quarantined"
    category = _categorize(item)
    if category is None:
        return None, "malformed", "quarantined"

    # 관측 시각 — 항목에 없으면 피드 봉투(envelope)의 관측 시각만 쓴다. 둘 다 없으면 격리(지어내지 않음).
    observed_raw = item.get("observed_at")
    if observed_raw is not None:
        observed = _parse_iso(observed_raw)
        if observed is None:
            return None, "invalid_timestamp", "quarantined"
    elif default_observed is not None:
        observed = default_observed
    else:
        return None, "missing_timestamp", "quarantined"
    if observed > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
        return None, "future_timestamp", "quarantined"

    published = None
    if item.get("published_at") is not None:
        published = _parse_iso(item.get("published_at"))
        if published is None:
            return None, "invalid_timestamp", "quarantined"
        if published > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
            return None, "future_timestamp", "quarantined"

    # URL · 출처
    url_raw = item.get("url") if item.get("url") is not None else item.get("link")
    if url_raw is None or (isinstance(url_raw, str) and not url_raw.strip()):
        return None, "missing_url", "quarantined"
    try:
        url = validate_public_url(url_raw if isinstance(url_raw, str) else None)
    except SignalError:
        return None, "unsafe_url", "quarantined"

    source_raw = item.get("source") if item.get("source") is not None else default_source
    source = _clean_text(source_raw, MAX_SOURCE)
    if not source:
        return None, "missing_source", "quarantined"
    # 외부 피드 텍스트에 개인정보가 섞여 있으면 받지 않는다 — 발송 경로(브리핑·능동 알림)로 새지 않게
    raw_text = " ".join(str(item.get(k) or "") for k in ("title", "summary", "url", "link", "source"))
    if pii_guard.scan_text(raw_text + " " + url, denylist=cfg.get("denylist") or (), source="signal-feed"):
        return None, "pii", "quarantined"

    base = {
        "category": category, "value": None, "unit": "", "direction": None, "threshold": None,
        "level": None, "severity": "info", "delta": None, "delta_pct": None, "title": None,
        "url": url, "source": source, "published_at": published.isoformat() if published else None,
        "observed_at": observed.isoformat(), "freshness": "fresh", "stale": False, "verified": True,
        "verification": "format",
    }

    if category in {"fx", "asset"}:
        item_unit = _clean_text(item.get("unit"), 12) if item.get("unit") is not None else ""
        if category == "fx":
            pair = item.get("pair") if item.get("pair") is not None else item.get("id")
            if isinstance(pair, str) and pair.lower().startswith("fx:"):
                pair = pair[3:]
            per = item.get("per")
            if per is not None and str(per).strip() != "100" and _normalize_pair(pair)[0] is None:
                return None, "unit_conflict", "quarantined"       # JPY/KRW with per=1 같은 단위 충돌
            canonical, why = _normalize_pair(pair, per=per)
            if canonical is None or canonical not in cfg["fx_rules"]:
                return None, why or "unknown_pair", "quarantined"
            rule = cfg["fx_rules"][canonical]
            if per is not None:
                expected_per = "100" if canonical == "jpy_100krw" else "1"
                if str(per).strip() not in {expected_per}:
                    return None, "unit_conflict", "quarantined"
            if item_unit:
                allowed_units = {_normalize_unit(u) for u in UNIT_ALLOWED.get(canonical, ())}
                if _normalize_unit(item_unit) not in allowed_units:
                    return None, "unit_conflict", "quarantined"   # 100엔당 원 기준 — 다른 단위(USD/100JPY 등) 거부
            sid = f"fx:{canonical}"
            label, unit = rule["label"], rule["unit"]
            title = None
        else:
            symbol = _clean_text(item.get("symbol"), 24).upper()
            if not symbol or symbol not in cfg["asset_symbols"]:
                return None, "unknown_symbol", "quarantined"
            sid = f"asset:{symbol.lower()}"
            rule = cfg["asset_rules"].get(symbol)
            spec = ASSET_SPECS.get(symbol)
            if spec:
                label, unit = spec["label"], spec["unit"]
                if item_unit and item_unit.lower() != spec["unit"].lower():
                    return None, "unit_conflict", "quarantined"   # GOLD 는 USD/oz 고정 등
            else:
                if not item_unit:
                    return None, "missing_unit", "quarantined"
                label, unit = symbol, item_unit
            title = None
        value = _finite(item.get("value"))
        if value is None or value <= 0 or value >= 1e9:
            return None, "invalid_value", "quarantined"
        bounds = rule or (ASSET_SPECS.get(symbol) if category == "asset" else None) or {}
        low, high = bounds.get("min"), bounds.get("max")
        if (low is not None and value < low) or (high is not None and value > high):
            return None, "out_of_range", "quarantined"            # 단위가 틀린 값(예: 100엔 기준에 8.8) 거부
        if rule:
            threshold, level, direction = _staging(rule, value)
            severity = _severity_from_level(level)
        else:
            threshold, level, direction, severity = None, None, None, "info"
        base.update({"id": sid, "label": label, "value": value, "unit": unit, "direction": direction,
                     "threshold": threshold, "level": level, "severity": severity,
                     "dedupe_key": sid})
        return base, None, "accepted"

    # news — 발행 시각은 필수다(수집 시각으로 신선한 척하지 않는다)
    if published is None:
        return None, "missing_published", "quarantined"
    title = _clean_text(item.get("title"), MAX_TITLE)
    if not title:
        return None, "missing_title", "quarantined"
    severity = _news_severity(title.lower(), item.get("severity"), cfg)
    if severity is None:
        return None, None, "filtered"
    normalized_url = _normalize_news_url(url)
    digest = hashlib.sha256(normalized_url.encode("utf8")).hexdigest()[:16]
    dedupe_key = f"news:{digest}"
    base.update({"id": dedupe_key, "label": "뉴스", "value": None, "unit": "", "direction": None,
                 "threshold": None, "level": None, "severity": severity, "title": title,
                 "dedupe_key": dedupe_key})
    return base, None, "accepted"


def _freshness_ref(record: dict) -> datetime:
    """신선도 기준 시각 — 뉴스는 발행 시각만, 환율·자산은 관측 시각."""
    if record["category"] == "news":
        published = _parse_iso(record.get("published_at"))
        return published or datetime.min.replace(tzinfo=KST)
    observed = _parse_iso(record.get("observed_at"))
    return observed or datetime.min.replace(tzinfo=KST)


def _is_stale(record: dict, now: datetime, cfg: dict) -> bool:
    ref = _freshness_ref(record)
    return (now - ref) > timedelta(hours=cfg["max_age"][record["category"]])


def _record_future(record: dict, now: datetime) -> bool:
    """observed_at 과 published_at **둘 다** 미래 시각(5분 초과)인지 검사한다."""
    limit = now + timedelta(minutes=FUTURE_SKEW_MINUTES)
    observed = _parse_iso(record.get("observed_at"))
    if observed is not None and observed > limit:
        return True
    published = _parse_iso(record.get("published_at"))
    return published is not None and published > limit


def _valid_previous(previous, *, now: datetime, env, cfg: dict) -> dict | None:
    """델타 계산용 이전 스냅샷 — 구조·단위·범위·단계를 지금 규칙으로 온전히 검증한 것만 쓴다."""
    if previous is None or not isinstance(previous, dict):
        return None
    try:
        validate_signals(previous, now=now, env=env)
    except SignalError:
        return None
    return previous


def _previous_value(previous, sid: str, category: str) -> tuple[float, datetime] | None:
    """이전 스냅샷에서 같은 id·같은 분류의 값과 관측 시각(검증된 스냅샷만 넘어온다)."""
    if previous is None:
        return None
    records = previous.get("signals")
    if not isinstance(records, list):
        return None
    for rec in records:
        if not isinstance(rec, dict) or rec.get("id") != sid or rec.get("category") != category:
            continue
        if rec.get("verified") is not True or rec.get("stale") is not False:
            continue
        value = _finite(rec.get("value"))
        observed = _parse_iso(rec.get("observed_at"))
        if value is not None and observed is not None:
            return value, observed
    return None


def _spread_summary(group: list[dict], cfg: dict, now: datetime) -> dict | None:
    """v23 — 같은 지표를 서로 다른 출처가 2곳 이상 줬을 때 최저·최고·차이(%)를 계산한다.

    - 출처별로 **최신 관측 하나**만 쓰고, 그 중에서도 지금 신선한(관신도 기준 이내) 값만 비교한다.
      오래된 출처(예: 100일 전 관측)는 범위 계산에서 빼고 `stale_sources` 로 따로 적는다.
    - 출처가 하나뿐이면 None. 차이는 **최저값 대비** %(소수점 3자리)이고,
      기준(`SIGNALS_FX_SPREAD_WARN_PCT`, 기본 0.3%)을 넘으면 conflict=true 로 정직하게 경고한다.
    """
    latest_by_source: dict[str, tuple[dict, datetime]] = {}
    for rec in group:
        value = _finite(rec.get("value"))
        observed = _parse_iso(rec.get("observed_at"))
        if value is None or value <= 0 or observed is None:
            continue
        current = latest_by_source.get(rec["source"])
        if current is None or observed >= current[1]:
            latest_by_source[rec["source"]] = (rec, observed)
    if len(latest_by_source) < 2:
        return None
    category = group[-1]["category"]
    max_age = timedelta(hours=cfg["max_age"][category])
    fresh: list[dict] = []
    stale_sources: list[str] = []
    for source, (rec, observed) in sorted(latest_by_source.items()):
        if (now - observed) > max_age:
            stale_sources.append(source)
        else:
            fresh.append(rec)
    if not fresh:
        return None
    low_rec = min(fresh, key=lambda r: r["value"])
    high_rec = max(fresh, key=lambda r: r["value"])
    low, high = float(low_rec["value"]), float(high_rec["value"])
    spread_pct = round((high - low) / low * 100, 3)
    threshold = cfg["spread_warn_pct"]
    return {
        "min": low, "max": high, "spread_pct": spread_pct, "sources": len(fresh),
        "min_source": low_rec["source"], "max_source": high_rec["source"],
        "threshold_pct": threshold, "conflict": spread_pct > threshold,
        "stale_sources": sorted(stale_sources),
    }


def _safe_source_names(names: list, denylist=()) -> list[str]:
    """출처 이름 중 개인정보(PII·금지어) 검사를 통과한 것만 — 걸리면 이름을 숨긴다(개수만 알린다)."""
    safe = []
    for name in names:
        text = str(name)
        if pii_guard.scan_text(text, denylist=denylist, source="spread-source"):
            continue
        safe.append(text)
    return safe


def spread_warning(rec: dict, *, env=None, denylist=None) -> str | None:
    """v23 — 출처 간 차이·오래된 출처 제외를 알리는 한 줄(아니면 None). 출처 이름은 PII 검사를 통과한 것만 보여 준다."""
    spread = rec.get("spread")
    if not isinstance(spread, dict):
        return None
    stale = spread.get("stale_sources") or []
    if spread.get("conflict") is True:
        line = (f"⚠ {rec.get('label')} 출처 {spread.get('sources')}곳 값 차이가 {spread.get('spread_pct'):g}% "
                f"({spread.get('min'):g}~{spread.get('max'):g}) — 기준 {spread.get('threshold_pct'):g}% 초과, "
                "한 숫자만 믿지 말고 범위로 보세요")
        if stale:
            line += f" · 오래된 출처 {len(stale)}곳은 범위에서 제외"
        return line
    if stale:
        if denylist is None:
            denylist = pii_guard.load_denylist(env)
        safe = _safe_source_names(stale, denylist)
        shown = f"({', '.join(safe[:2])})" if len(safe) == len(stale) else "(이름 숨김)"
        return (f"ℹ {rec.get('label')} 오래된 출처 {len(stale)}곳{shown}은 값 비교에서 제외 — "
                f"신선한 출처 {spread.get('sources')}곳만 범위 계산")
    return None


def partial_warning(partial: dict) -> str:
    """v23 — 부분 갱신 한 줄(복구 못 한 출처도 정직하게)."""
    sources = partial.get("sources") or []
    fb = int(partial.get("fallback_items") or 0)
    dropped = partial.get("dropped_sources") or []
    if fb and not dropped:
        return f"시그널 부분 갱신 — 실패한 출처 {len(sources)}곳은 직전 신선 데이터 {fb}건으로 유지 (값이 다소 오래될 수 있음)"
    if fb and dropped:
        return (f"시그널 부분 갱신 — 실패한 출처 {len(sources)}곳 중 {fb}건은 직전 신선 데이터로 유지, "
                f"복구 불가 {len(dropped)}곳은 이번 브리핑에서 빠졌습니다")
    return (f"시그널 부분 갱신 — 실패한 출처 {len(dropped)}곳은 신선한 직전 데이터가 없어 "
            "이번 브리핑에서 빠졌습니다")


def collect_payloads(payloads, *, now: datetime | None = None, env=None, previous=None,
                     fetch_log=None) -> dict:
    """원본 항목 묶음 → 신선·검증 레코드와 격리 목록. 네트워크를 쓰지 않는다(순수 함수).

    payloads: (source_name, data) 목록. data 는 항목 list 또는 {"signals": [...]} / {"items": [...]}.
    previous: 이전 signals 스냅샷(델타 계산용 — 168시간 안의 같은 id 값만 쓴다).
    """
    now = _kst(now)
    cfg = load_config(env)
    prev_invalid = previous is not None and not isinstance(previous, dict)
    if isinstance(previous, dict):
        checked_prev = _valid_previous(previous, now=now, env=env, cfg=cfg)
        prev_invalid = checked_prev is None
        previous = checked_prev
    quarantined: list[dict] = []
    candidates: list[dict] = []
    filtered = deduped = 0
    index = 0
    total = 0
    for source_name, data in payloads:
        if isinstance(data, dict):
            envelope_observed = _parse_iso(data.get("observed_at") or data.get("as_of"))
            items = None
            for key in ("signals", "items", "results"):
                if key in data:
                    if not isinstance(data[key], list):
                        raise SignalError(f"payload.{key}: 목록이 필요합니다")   # 망가진 봉투는 조용히 넘기지 않는다
                    items = data[key]
                    break
            if items is None:
                if data.get("type") or data.get("category") or data.get("pair"):
                    items = [data]                     # 항목 하나를 그대로 온 dict
                else:
                    raise SignalError("payload: 목록 또는 {signals: [...]} 객체가 필요합니다")
        elif isinstance(data, list):
            items, envelope_observed = data, None
        else:
            raise SignalError("payload: 목록 또는 객체가 필요합니다")
        default_observed = envelope_observed
        if default_observed is not None and default_observed > now + timedelta(minutes=FUTURE_SKEW_MINUTES):
            for _ in items[:MAX_ITEMS * 4]:
                quarantined.append({"index": index, "reason": "future_timestamp"})
                total += 1
                index += 1
            continue
        for item in items:
            if total >= MAX_ITEMS * 4:
                break
            record, reason, status = _normalize_item(
                item, index, now=now, cfg=cfg, default_source=str(source_name or ""),
                default_observed=default_observed,
            )
            total += 1
            if status == "accepted":
                candidates.append(record)
            elif status == "filtered":
                filtered += 1
            else:
                entry = {"index": index, "reason": reason or "malformed"}
                if isinstance(item, dict):
                    raw_id = item.get("id") or item.get("pair") or item.get("symbol")
                    if isinstance(raw_id, str) and raw_id.strip():
                        entry["id"] = _clean_text(raw_id, MAX_ID)
                quarantined.append(entry)
            index += 1

    # ── 같은 id(환율·자산) 묶기: 모순 → 격리 / 최신 관측 → 레코드(델타 계산) ─────────
    by_id: dict[str, list[dict]] = {}
    news: dict[str, dict] = {}
    for rec in candidates:
        if rec["category"] == "news":
            prev = news.get(rec["dedupe_key"])
            if prev is None:
                news[rec["dedupe_key"]] = rec
            else:
                deduped += 1
                # 같은 URL — 더 무거운 심각도(동률이면 더 최신 발행)를 남긴다.
                old_rank, new_rank = SEVERITY_RANK[prev["severity"]], SEVERITY_RANK[rec["severity"]]
                if new_rank < old_rank or (new_rank == old_rank and rec["published_at"]
                                           and (not prev["published_at"] or rec["published_at"] > prev["published_at"])):
                    news[rec["dedupe_key"]] = rec
        else:
            by_id.setdefault(rec["id"], []).append(rec)

    accepted: list[dict] = []
    for sid, group in sorted(by_id.items()):
        group.sort(key=lambda r: r["observed_at"])
        # v23 — 같은 시각(5분 창)에 0.5% 넘게 다른 값은 기존대로 모순으로 격리한다(한 순간의 상반된 값).
        #    반면 시각이 다른 여러 출처의 값 차이(주말·갱신 시차)는 버리지 않고 아래에서
        #    최저·최고·차이(spread)로 기록하고 기준(기본 0.3%)을 넘을 때만 경고한다.
        contradiction = False
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                ta, tb = _parse_iso(a["observed_at"]), _parse_iso(b["observed_at"])
                if ta is None or tb is None:
                    continue
                if abs((ta - tb).total_seconds()) <= CONTRADICTION_WINDOW_MINUTES * 60:
                    base_value = max(abs(a["value"]), abs(b["value"]), 1e-9)
                    if abs(a["value"] - b["value"]) / base_value * 100 > CONTRADICTION_TOLERANCE_PCT:
                        contradiction = True
                        break
            if contradiction:
                break
        if contradiction:
            for rec in group:
                quarantined.append({"index": index, "id": rec["id"], "reason": "contradictory"})
                index += 1
            continue
        latest = dict(group[-1])
        spread = _spread_summary(group, cfg, now)
        if spread is not None:
            latest["spread"] = spread
        if len(group) > 1:
            deduped += len(group) - 1
        latest_time = _parse_iso(latest["observed_at"])
        # 델타 — **엄격하게 이전 시각**의 관측만 쓴다(같은 시각의 중복 관측은 가격 변동이 아니다).
        ref_unit = None
        for rec in reversed(group[:-1]):
            rec_time = _parse_iso(rec["observed_at"])
            if latest_time is not None and rec_time is not None and rec_time < latest_time:
                ref_unit = (rec["value"], rec_time)
                break
        if ref_unit is None:
            ref_unit = _previous_value(previous, sid, latest["category"])
            if ref_unit is not None and latest_time is not None and ref_unit[1] >= latest_time:
                ref_unit = None                    # 이전 스냅샷 값이 같거나 뒤 시각이면 쓰지 않는다
        if ref_unit is not None and ref_unit[0] and ref_unit[1] is not None:
            if (latest_time - ref_unit[1]) <= timedelta(hours=DELTA_MAX_AGE_HOURS):
                delta = latest["value"] - ref_unit[0]
                latest["delta"] = round(delta, 6)
                latest["delta_pct"] = round(delta / abs(ref_unit[0]) * 100, 2)
        if _is_stale(latest, now, cfg):
            quarantined.append({"index": index, "id": latest["id"], "reason": "stale"})
            index += 1
            continue
        accepted.append(latest)

    for rec in news.values():
        if _is_stale(rec, now, cfg):
            quarantined.append({"index": index, "id": rec["id"], "reason": "stale"})
            index += 1
            continue
        accepted.append(rec)

    accepted.sort(key=lambda r: (SEVERITY_RANK[r["severity"]], CATEGORIES.index(r["category"]), r["id"]))
    accepted = accepted[:MAX_ITEMS]
    if len(quarantined) > MAX_QUARANTINE:
        quarantined = quarantined[:MAX_QUARANTINE]

    reasons: dict[str, int] = {}
    for q in quarantined:
        reasons[q["reason"]] = reasons.get(q["reason"], 0) + 1
    warnings = []
    if quarantined:
        detail = ", ".join(f"{k} {v}" for k, v in sorted(reasons.items()))
        warnings.append(f"시그널 {len(quarantined)}건을 검증에서 제외했어요 ({detail})")
    for rec in accepted:
        warning = spread_warning(rec, denylist=cfg.get("denylist") or ())
        if warning:
            warnings.append(warning)
    if prev_invalid:
        warnings.append("이전 시그널 스냅샷이 검증을 통과하지 못해 델타를 쓰지 않았습니다")
    if not accepted:
        warnings.append("신선하고 검증된 시그널이 없습니다")
    sources = sorted({r["source"] for r in accepted} | {str(name) for name, _ in payloads if name})

    snapshot = {
        "schema": SIGNAL_SCHEMA,
        "generated_at": now.isoformat(),
        "signals": accepted,
        "quarantined": quarantined,
        "stats": {
            "received": total, "accepted": len(accepted), "quarantined": len(quarantined),
            "deduped": deduped, "filtered": filtered, "superseded": 0,
        },
        "sources": [s for s in sources if s][:50],
    }
    if fetch_log is not None:
        snapshot["fetch_log"] = fetch_log[:MAX_LIVE_URLS]
    snapshot["_warnings"] = warnings          # 내부용 — 스냅샷에 저장하지 않는다
    return snapshot


def build_snapshot(payloads, *, now: datetime | None = None, env=None, previous=None,
                   fetch_log=None) -> dict:
    """collect_payloads 결과에서 저장용 스냅샷만 꺼낸다(_warnings 제거)."""
    snap = collect_payloads(payloads, now=now, env=env, previous=previous, fetch_log=fetch_log)
    snap.pop("_warnings", None)
    return snap


# ── 피드 파서 (RSS/Atom XML · JSON) ───────────────────────────────────────────
def _local(tag) -> str:
    return str(tag).rsplit("}", 1)[-1].lower()


def _rss_date(raw) -> str | None:
    if not raw or not str(raw).strip():
        return None
    try:
        dt = email.utils.parsedate_to_datetime(str(raw).strip())
    except (TypeError, ValueError, IndexError):
        dt = _parse_iso(str(raw))
        return dt.isoformat() if dt else None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST).isoformat()


def parse_feed(raw, *, now: datetime | None = None, source_url: str = "",
               source_name: str = "rss") -> list[dict]:
    """RSS 2.0 / Atom XML → 뉴스 원본 항목 목록. DOCTYPE·ENTITY 가 있으면 거부한다."""
    now = _kst(now)
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SignalError("feed: UTF-8 이 아닙니다") from None
    elif isinstance(raw, str):
        text = raw.lstrip("\ufeff")
    else:
        raise SignalError("feed: 문자열 또는 바이트가 필요합니다")
    if len(text.encode("utf8", "ignore")) > MAX_FEED_BYTES:
        raise SignalError("feed: 응답이 너무 큽니다")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise SignalError("feed: DOCTYPE/ENTITY 금지(XML 안전)")
    try:
        root = ET.fromstring(text)            # noqa: S314 - DOCTYPE·ENTITY 를 위에서 이미 거부
    except ET.ParseError:
        raise SignalError("feed: XML 형식이 아닙니다") from None

    observed = now.isoformat()
    items: list[dict] = []
    root_name = _local(root.tag)
    nodes = []
    if root_name == "rss":
        channel = next((child for child in root if _local(child.tag) == "channel"), None)
        if channel is None:
            raise SignalError("feed: RSS channel 이 없습니다")     # <rss><error>…</error></rss> 같은 오류 응답
        nodes = [n for n in channel if _local(n.tag) == "item"]
    elif root_name == "feed":
        if not any(_local(child.tag) in {"id", "title"} for child in root):
            raise SignalError("feed: Atom 필수 구조(id/title)가 없습니다")
        nodes = [n for n in root if _local(n.tag) == "entry"]
    elif root_name == "rdf":
        if not any(_local(child.tag) == "channel" for child in root):
            raise SignalError("feed: RSS channel 이 없습니다")
        nodes = [n for n in root if _local(n.tag) == "item"]
    else:
        raise SignalError("feed: 지원하지 않는 XML 구조입니다 (RSS/Atom 만)")     # <error> 등은 실패로 본다
    if not nodes:
        return []

    for node in nodes[:MAX_ITEMS]:
        title = None
        link = None
        published = None
        for field in node:
            name = _local(field.tag)
            if name == "title" and title is None:
                title = "".join(field.itertext())
            elif name == "link" and link is None:
                href = field.get("href")
                if href and (field.get("rel") in (None, "alternate")):
                    link = href
                elif field.text and field.text.strip():
                    link = field.text.strip()
            elif name in {"pubdate", "published", "date"} and published is None:
                raw_date = (field.text or "").strip()
                if name == "pubdate":
                    published = _rss_date(raw_date)
                else:
                    dt = _parse_iso(raw_date)
                    published = dt.isoformat() if dt else None
            # 'updated'(수정 시각)는 발행 시각이 아니다 — 출처가 수정 시각만 주면 published_at 없음 → 격리
        if not title or not link:
            # 제목·링크가 없는 항목은 원본 그대로 넘겨 정규화 단계에서 격리되게 한다.
            items.append({"type": "news", "title": title, "url": link, "published_at": published,
                          "observed_at": observed, "source": source_name})
            continue
        items.append({"type": "news", "title": title, "url": link, "published_at": published,
                      "observed_at": observed, "source": source_name})
    return items


def parse_json_feed(data, *, now: datetime | None = None, source_url: str = "",
                    source_name: str = "json") -> list[dict]:
    """JSON 피드({"signals"|"items"|"results": [...]} 또는 목록) → 원본 항목 목록."""
    now = _kst(now)
    envelope_observed = None
    if isinstance(data, dict):
        for key in ("observed_at", "as_of"):
            parsed = _parse_iso(data.get(key))
            if parsed is not None:
                envelope_observed = parsed
                break
        items = None
        for key in ("signals", "items", "results"):
            if key in data:
                items = data.get(key)
                break
        if not isinstance(items, list):
            raise SignalError("json feed: signals/items/results 목록이 필요합니다")
    elif isinstance(data, list):
        items = data
    else:
        raise SignalError("json feed: 목록 또는 객체가 필요합니다")
    out: list[dict] = []
    for item in items[:MAX_ITEMS]:
        if not isinstance(item, dict):
            out.append(item)
            continue
        copied = dict(item)
        if copied.get("source") in (None, ""):
            copied["source"] = source_name
        if copied.get("url") in (None, "") and source_url:
            copied["url"] = source_url
        if copied.get("observed_at") in (None, "") and envelope_observed is not None:
            copied["observed_at"] = envelope_observed.isoformat()
        out.append(copied)
    return out


# ── 공개 피드 가져오기 (live-safe · 핀 고정 IP 연결) ─────────────────────────────
class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """DNS 로 확인·검증한 공인 IP 에 직접 연결한다 — 연결 직전 DNS 재바인딩으로 사설 IP로 바뀌는 우회를 막는다.

    TLS SNI·인증서 검증은 원래 호스트 이름으로 한다. 환경 프록시(http_proxy 등)는 쓰지 않는다.
    """

    def __init__(self, host: str, connect_ip: str, *, timeout_s: float, context):
        super().__init__(host, 443, timeout=timeout_s, context=context)
        self._connect_ip = connect_ip

    def connect(self):
        sock = socket.create_connection((self._connect_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


CONDITIONAL_HEADERS = ("if-none-match", "if-modified-since")


def _default_http_get(url: str, timeout_s: float, max_bytes: int, connect_ip: str, extra_headers=None):
    """공인 IP 핀 고정 HTTPS GET — 리다이렉트 자동 추적 없음, 응답 크기 상한, 프록시 환경변수 무시.

    v23 — `extra_headers` 로 If-None-Match·If-Modified-Since (ETag/Last-Modified 조건부 요청)만 허용한다.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    headers = {
        "User-Agent": "jarvis-daemon-signals/23 (read-only)",
        "Accept": "application/json, application/xml, application/rss+xml, application/atom+xml, text/xml;q=0.9",
        "Connection": "close",
    }
    for raw_name, raw_value in (extra_headers or {}).items():
        name = str(raw_name).strip().lower()
        value = str(raw_value)
        if name not in CONDITIONAL_HEADERS or not value or len(value) > 512 or re.search(r"[\r\n]", value):
            continue
        headers[{"if-none-match": "If-None-Match", "if-modified-since": "If-Modified-Since"}[name]] = value
    conn = _PinnedHTTPSConnection(host, connect_ip, timeout_s=timeout_s, context=ssl.create_default_context())
    try:
        conn.request("GET", target, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        merged = {k.lower(): v for k, v in resp.getheaders()}
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise FetchError("size")
            chunks.append(chunk)
        return status, merged, b"".join(chunks)
    except FetchError:
        raise
    except (socket.timeout, TimeoutError):
        raise FetchError("timeout") from None
    except (ssl.SSLError, OSError, http.client.HTTPException):
        raise FetchError("network") from None
    finally:
        conn.close()


def _retry_after_seconds(value, default: float) -> float:
    if value is None:
        return default
    text = str(value).strip()
    if text.isdigit():
        return max(0.0, min(60.0, float(text)))
    try:
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return default
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    wait = (dt - datetime.now(KST)).total_seconds()
    return max(0.0, min(60.0, wait))


class PublicFetcher:
    """공개 https 피드 하나를 안전하게 읽는 도구(타임아웃·크기 상한·백오프·회로 차단기·호스트 간격)."""

    def __init__(self, *, breaker_path: Path | str | None = None, timeout_s: float = 10.0,
                 max_bytes: int = MAX_FEED_BYTES, max_attempts: int = MAX_ATTEMPTS,
                 backoff_s: float = 1.0, max_backoff_s: float = 30.0, min_interval_s: float = 1.0,
                 max_redirects: int = MAX_REDIRECTS, http_get=None, resolver=None, sleep=time.sleep,
                 monotonic=time.monotonic, url_guard=None):
        if not 1 <= max_attempts <= 5 or max_redirects < 0 or max_redirects > 5:
            raise ValueError("fetcher config")
        if min_interval_s < 0 or backoff_s < 0:
            raise ValueError("fetcher config")
        self.breaker = breaker.Breaker(Path(breaker_path), threshold=3, cooldown_s=600) if breaker_path else None
        self.timeout_s, self.max_bytes = float(timeout_s), int(max_bytes)
        self.max_attempts, self.backoff_s, self.max_backoff_s = int(max_attempts), float(backoff_s), float(max_backoff_s)
        self.min_interval_s, self.max_redirects = float(min_interval_s), int(max_redirects)
        self._custom_get = http_get                     # 테스트·리플레이용 주입(실운영은 None → 핀 고정 IP 연결)
        self.resolver = resolver                        # 호스트 → IP 목록(기본 socket.getaddrinfo)
        self.sleep, self.monotonic = sleep, monotonic
        self.url_guard = url_guard                      # v23 — 어댑터 레지스트리 허용 도메인 검사(모든 리다이렉트 홉에 적용)
        self._last: dict[str, float] = {}
        self.calls = 0
        self._custom_get_headers = False
        if http_get is not None:
            try:
                import inspect

                self._custom_get_headers = len(inspect.signature(http_get).parameters) >= 4
            except (TypeError, ValueError):
                self._custom_get_headers = False

    def _do_get(self, url: str, connect_ip: str, extra_headers=None):
        if self._custom_get is not None:
            if self._custom_get_headers:
                return self._custom_get(url, self.timeout_s, self.max_bytes, dict(extra_headers or {}))
            return self._custom_get(url, self.timeout_s, self.max_bytes)
        return _default_http_get(url, self.timeout_s, self.max_bytes, connect_ip, extra_headers)

    def _check_guard(self, url: str, provider: str, host: str, now: datetime) -> None:
        """v23 — 허용 도메인 가드. 거부하면 회로 실패로 세지 않고 FetchError('domain_not_allowed') 로 멈짓는다."""
        if self.url_guard is None:
            return
        try:
            self.url_guard(url)
        except SignalError:
            raise self._fail(provider, host, now, "domain_not_allowed", count=False) from None

    def _resolve_host(self, host: str, provider: str, now: datetime) -> str:
        """호스트 → 검증된 공인 IP. DNS 가 사설·루프백·링크로컬 IP 를 주면 거부(SSRF·재바인딩 방지)."""
        try:
            ips = resolve_public_ips(host, resolver=self.resolver)
        except FetchError as exc:
            if self.breaker is not None:
                self.breaker.record_failure(provider, now, error=exc.kind)
            raise FetchError(exc.kind) from None
        return ips[0]

    def _throttle(self, host: str) -> None:
        if self.min_interval_s <= 0:
            return
        current = self.monotonic()
        last = self._last.get(host)
        if last is not None:
            wait = self.min_interval_s - (current - last)
            if wait > 0:
                self.sleep(wait)
        self._last[host] = self.monotonic()

    def _provider(self, host: str) -> str:
        return f"signals:{host}"

    def _fail(self, provider: str, host: str, now: datetime, kind: str, *, status=None, count=True) -> FetchError:
        if self.breaker is not None and count:
            self.breaker.record_failure(provider, now, error=kind)
        return FetchError(kind, status=status)

    def fetch(self, url: str, *, now: datetime | None = None, etag: str | None = None,
              last_modified: str | None = None) -> dict:
        now = _kst(now)
        try:
            current = validate_public_url(url)
        except SignalError:
            raise FetchError("unsafe_url") from None
        host = (urlsplit(current).hostname or "").lower()
        provider = self._provider(host)
        self._check_guard(current, provider, host, now)
        if self.breaker is not None and self.breaker.is_open(provider, now):
            raise FetchError("circuit_open")
        self._throttle(host)
        connect_ip = self._resolve_host(host, provider, now)
        attempts = redirects = 0
        last_error = "network"
        extra_headers = {}
        if isinstance(etag, str) and etag.strip():
            extra_headers["if-none-match"] = etag.strip()[:512]
        if isinstance(last_modified, str) and last_modified.strip():
            extra_headers["if-modified-since"] = last_modified.strip()[:128]
        while attempts < self.max_attempts:
            attempts += 1
            self.calls += 1
            try:
                status, headers, body = self._do_get(current, connect_ip, extra_headers)
            except FetchError as exc:
                last_error = exc.kind
                if exc.kind == "size":
                    raise self._fail(provider, host, now, "size", count=False) from None
                if attempts < self.max_attempts:
                    self.sleep(min(self.backoff_s * (2 ** (attempts - 1)), self.max_backoff_s))
                    continue
                raise self._fail(provider, host, now, last_error) from None
            except (TimeoutError, OSError):
                last_error = "timeout"
                if attempts < self.max_attempts:
                    self.sleep(min(self.backoff_s * (2 ** (attempts - 1)), self.max_backoff_s))
                    continue
                raise self._fail(provider, host, now, last_error) from None
            if not isinstance(headers, dict):
                headers = {}

            if status in (301, 302, 303, 307, 308):
                location = headers.get("location") or headers.get("Location")
                if not location or redirects >= self.max_redirects:
                    raise self._fail(provider, host, now, "redirect", count=False)
                nxt = urljoin(current, str(location))
                try:
                    nxt = validate_public_url(nxt)
                except SignalError:
                    raise self._fail(provider, host, now, "unsafe_redirect", count=False) from None
                redirects += 1
                attempts -= 1                       # 리다이렉트는 재시도 횟수를 쓰지 않는다
                current = nxt
                new_host = (urlsplit(current).hostname or "").lower()
                if new_host != host:
                    host = new_host
                    provider = self._provider(host)
                    self._throttle(host)
                self._check_guard(current, provider, host, now)        # 리다이렉트 목적지도 허용 도메인이어야 한다
                connect_ip = self._resolve_host(host, provider, now)   # 매 홉 DNS 새로 확인·공인 IP 만
                continue

            if status == 304 and extra_headers:
                # v23 — 조건부 요청 결과 바뀐 내용 없음. 본문 없음 · 회로는 성공으로 닫는다.
                if self.breaker is not None:
                    self.breaker.record_success(provider)
                return {"url": url, "final_url": current, "status": 304, "not_modified": True,
                        "content_type": "", "body": b"", "attempts": attempts, "redirects": redirects,
                        "etag": headers.get("etag") or headers.get("ETag"),
                        "last_modified": headers.get("last-modified") or headers.get("Last-Modified")}
            if status == 429:
                if attempts < self.max_attempts:
                    wait = _retry_after_seconds(headers.get("retry-after") or headers.get("Retry-After"),
                                                min(self.backoff_s * 2 ** (attempts - 1), self.max_backoff_s))
                    self.sleep(wait)
                    continue
                raise self._fail(provider, host, now, "rate_limited", status=429) from None
            if 500 <= status <= 599:
                if attempts < self.max_attempts:
                    self.sleep(min(self.backoff_s * 2 ** (attempts - 1), self.max_backoff_s))
                    continue
                raise self._fail(provider, host, now, "server_error", status=status) from None
            if status != 200:
                raise self._fail(provider, host, now, "http_error", status=status) from None
            content_type = str(headers.get("content-type") or headers.get("Content-Type") or "")
            media = content_type.split(";")[0].strip().lower()
            if media not in ALLOWED_CONTENT_TYPES:
                raise self._fail(provider, host, now, "content_type", count=False)
            if not body or len(body) > self.max_bytes:
                raise self._fail(provider, host, now, "empty" if not body else "size", count=False)
            if self.breaker is not None:
                self.breaker.record_success(provider)
            return {"url": url, "final_url": current, "status": 200, "content_type": media, "body": body,
                    "attempts": attempts, "redirects": redirects,
                    "etag": headers.get("etag") or headers.get("ETag"),
                    "last_modified": headers.get("last-modified") or headers.get("Last-Modified")}
        raise self._fail(provider, host, now, last_error)


def collect_live(urls, *, now: datetime | None = None, env=None, fetcher: PublicFetcher | None = None,
                 previous=None) -> dict:
    """공개 피드 URL 목록을 읽어 스냅샷으로 묶는다. `SIGNALS_ENABLED=1` 이 없으면 거부한다."""
    now = _kst(now)
    env = dict(os.environ) if env is None else dict(env)
    if not _flag(env.get("SIGNALS_ENABLED", "0")):
        raise PermissionError("SIGNALS_ENABLED=1 이 필요합니다 — 실네트워크 시그널 수집은 기본 꺼짐입니다")
    if not isinstance(urls, (list, tuple)) or not urls:
        raise SignalError("수집할 URL 이 없습니다")
    if len(urls) > MAX_LIVE_URLS:
        raise SignalError(f"한 번에 {MAX_LIVE_URLS}개 URL 까지만 수집합니다")
    fetcher = fetcher or PublicFetcher()
    payloads: list[tuple[str, list]] = []
    fetch_log: list[dict] = []
    for raw_url in urls:
        if not isinstance(raw_url, str) or not raw_url.strip():
            fetch_log.append({"url": "", "ok": False, "error": "unsafe_url", "items": 0, "attempts": 0})
            continue
        url = raw_url.strip()
        log_url = redact_url(url)                      # 로그에는 인증정보·쿼리를 남기지 않는다
        try:
            host = (urlsplit(validate_public_url(url)).hostname or "").lower()
        except SignalError:
            fetch_log.append({"url": log_url, "ok": False, "error": "unsafe_url", "items": 0, "attempts": 0})
            continue
        before_calls = fetcher.calls
        try:
            result = fetcher.fetch(url, now=now)
        except FetchError as exc:
            fetch_log.append({"url": log_url, "ok": False, "error": exc.kind, "items": 0,
                              "attempts": fetcher.calls - before_calls})
            continue
        attempts = max(1, fetcher.calls - before_calls)
        try:
            text = result["body"].decode("utf-8-sig")
        except UnicodeDecodeError:
            fetch_log.append({"url": log_url, "ok": False, "error": "encoding", "items": 0, "attempts": attempts})
            continue
        try:
            if result["content_type"].endswith("json"):
                data = json.loads(text)
                items = parse_json_feed(data, now=now, source_url=url, source_name=host)
            else:
                items = parse_feed(text, now=now, source_url=url, source_name=host)
        except (SignalError, ValueError):
            fetch_log.append({"url": log_url, "ok": False, "error": "parse", "items": 0, "attempts": attempts})
            continue
        payloads.append((host, items))
        fetch_log.append({"url": log_url, "ok": True, "error": None, "items": len(items), "attempts": attempts})

    snapshot = build_snapshot(payloads, now=now, env=env, previous=previous, fetch_log=fetch_log)
    snapshot["_warnings"] = _collection_warnings(snapshot, fetch_log)
    snapshot["_all_failed"] = bool(fetch_log) and not any(entry.get("ok") for entry in fetch_log)
    return snapshot


def _collection_warnings(snapshot: dict, fetch_log: list[dict]) -> list[str]:
    warnings: list[str] = []
    failed = [f["error"] for f in fetch_log if not f.get("ok")]
    if failed:
        counts: dict[str, int] = {}
        for kind in failed:
            counts[str(kind)] = counts.get(str(kind), 0) + 1
        warnings.append("피드 수집 실패 " + ", ".join(f"{k} {v}건" for k, v in sorted(counts.items())))
    reasons: dict[str, int] = {}
    for q in snapshot.get("quarantined") or []:
        reasons[q["reason"]] = reasons.get(q["reason"], 0) + 1
    if reasons:
        warnings.append("시그널 " + str(len(snapshot.get("quarantined") or [])) + "건을 검증에서 제외했어요 ("
                        + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())) + ")")
    if not snapshot.get("signals"):
        warnings.append("신선하고 검증된 시그널이 없습니다")
    return warnings


# ── 검증 ────────────────────────────────────────────────────────────────────
def _check_record(rec, idx: int, cfg: dict) -> None:
    if not isinstance(rec, dict):
        raise SignalError(f"signals[{idx}]: 객체가 필요합니다")
    extra = sorted(k for k in rec if k not in RECORD_KEYS and k not in OPTIONAL_RECORD_KEYS)
    missing = [k for k in RECORD_KEYS if k not in rec]
    if extra:
        raise SignalError(f"signals[{idx}]: 화이트리스트 밖 필드 {', '.join(extra)}")
    if missing:
        raise SignalError(f"signals[{idx}]: 필수 필드 누락 {', '.join(missing)}")
    for key, limit in (("id", MAX_ID), ("label", MAX_LABEL), ("source", MAX_SOURCE), ("dedupe_key", 120)):
        value = rec.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise SignalError(f"signals[{idx}].{key}: 비어 있거나 너무 긴 문자열")
    category = rec.get("category")
    if category not in CATEGORIES:
        raise SignalError(f"signals[{idx}].category: fx/asset/news 만 허용합니다")
    prefix = {"fx": "fx:", "asset": "asset:", "news": "news:"}[category]
    if not rec["id"].startswith(prefix):
        raise SignalError(f"signals[{idx}].id: {prefix} 로 시작해야 합니다")
    if rec.get("severity") not in SEVERITIES:
        raise SignalError(f"signals[{idx}].severity: info/watch/alert 만 허용합니다")
    if rec.get("freshness") != "fresh":
        raise SignalError(f"signals[{idx}].freshness: 신선(fresh) 레코드만 signals 에 넣습니다")
    if rec.get("stale") is not False:
        raise SignalError(f"signals[{idx}].stale: 오래된 레코드는 quarantined 로 보내세요")
    if rec.get("verified") is not True:
        raise SignalError(f"signals[{idx}].verified: 검증된(true) 레코드만 signals 에 넣습니다")
    if rec.get("verification") not in VERIFICATION_LEVELS:
        raise SignalError(f"signals[{idx}].verification: 'format' 만 허용합니다(자동 형식 검증)")
    try:
        validate_public_url(rec.get("url"))
    except SignalError:
        raise SignalError(f"signals[{idx}].url: 공개 https URL 이 아닙니다") from None
    for key in ("observed_at",):
        if _parse_iso(rec.get(key)) is None:
            raise SignalError(f"signals[{idx}].{key}: ISO 시각이 아닙니다")
    if rec.get("published_at") is not None and _parse_iso(rec.get("published_at")) is None:
        raise SignalError(f"signals[{idx}].published_at: ISO 시각이 아닙니다")
    if not isinstance(rec.get("unit"), str) or len(rec["unit"]) > 12:
        raise SignalError(f"signals[{idx}].unit: 짧은 문자열이 필요합니다")
    delta, delta_pct = rec.get("delta"), rec.get("delta_pct")
    if (delta is None) != (delta_pct is None):
        raise SignalError(f"signals[{idx}]: delta 와 delta_pct 는 함께 있거나 함께 없어야 합니다")
    for key, value in (("delta", delta), ("delta_pct", delta_pct)):
        if value is not None and _finite(value) is None:
            raise SignalError(f"signals[{idx}].{key}: 유한한 숫자 또는 null")
    if category in {"fx", "asset"}:
        value = _finite(rec.get("value"))
        if value is None or value <= 0 or value >= 1e9:
            raise SignalError(f"signals[{idx}].value: 0 보다 큰 유한한 숫자가 필요합니다")
        if rec.get("title") is not None:
            raise SignalError(f"signals[{idx}].title: 환율·자산 레코드는 null 이어야 합니다")
        if rec.get("direction") not in (None, *DIRECTIONS):
            raise SignalError(f"signals[{idx}].direction: above/below/null 만 허용합니다")
        if rec.get("threshold") is not None and _finite(rec["threshold"]) is None:
            raise SignalError(f"signals[{idx}].threshold: 숫자 또는 null")
        level = rec.get("level")
        if level is not None and (isinstance(level, bool) or not isinstance(level, int) or level < 0 or level > 10):
            raise SignalError(f"signals[{idx}].level: 0~10 정수 또는 null")
        _check_market_rules(rec, idx, category, value, level, cfg)
        _check_spread(rec, idx, category, value, cfg)
    else:  # news
        if "spread" in rec:
            raise SignalError(f"signals[{idx}].spread: 뉴스 레코드는 spread 를 가질 수 없습니다")
        if rec.get("published_at") is None:
            raise SignalError(f"signals[{idx}].published_at: 뉴스 레코드는 발행 시각이 필수입니다")
        title = rec.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
            raise SignalError(f"signals[{idx}].title: 뉴스 제목이 필요합니다")
        if rec.get("value") is not None:
            raise SignalError(f"signals[{idx}].value: 뉴스 레코드는 null 이어야 합니다")
        for key in ("direction", "threshold", "level", "delta", "delta_pct"):
            if rec.get(key) is not None:
                raise SignalError(f"signals[{idx}].{key}: 뉴스 레코드는 null 이어야 합니다")
        lower = title.lower()
        keyword_sev = ("alert" if any(word in lower for word in cfg["alert_keywords"])
                       else "watch" if any(word in lower for word in cfg["watch_keywords"]) else "info")
        if keyword_sev != "info" and SEVERITY_RANK[rec["severity"]] > SEVERITY_RANK[keyword_sev]:
            raise SignalError(f"signals[{idx}].severity: 제목 키워드 기준({keyword_sev})보다 낮은 심각도는 거부합니다")


def _check_market_rules(rec: dict, idx: int, category: str, value: float, level, cfg: dict) -> None:
    """저장된 환율·자산 레코드를 수집 때와 **같은 규칙**(단위·범위·단계·심각도)으로 다시 검증한다."""
    if rec.get("dedupe_key") != rec.get("id"):
        raise SignalError(f"signals[{idx}].dedupe_key: id 와 같아야 합니다")
    if category == "fx":
        pair = rec["id"][3:]
        rule = cfg["fx_rules"].get(pair)
        if rule is None:
            raise SignalError(f"signals[{idx}].id: 설정에 없는 통화쌍입니다")
        if rec.get("label") != rule["label"]:
            raise SignalError(f"signals[{idx}].label: 설정 규칙과 다릅니다")
        if rec.get("unit") != rule["unit"]:
            raise SignalError(f"signals[{idx}].unit: 설정 규칙 단위({rule['unit']})와 다릅니다")
        spec = None
    else:
        symbol = rec["id"][6:].upper()
        if symbol not in cfg["asset_symbols"]:
            raise SignalError(f"signals[{idx}].id: 설정에 없는 자산 기호입니다")
        spec = ASSET_SPECS.get(symbol)
        rule = cfg["asset_rules"].get(symbol)
        if spec is not None:
            if rec.get("unit") != spec["unit"]:
                raise SignalError(f"signals[{idx}].unit: {symbol} 단위는 {spec['unit']} 고정입니다")
            if rec.get("label") != spec["label"]:
                raise SignalError(f"signals[{idx}].label: {symbol} 라벨이 규칙과 다릅니다")
        elif not rec.get("unit"):
            raise SignalError(f"signals[{idx}].unit: 비어 있습니다")
    bounds = rule or spec or {}
    low, high = bounds.get("min"), bounds.get("max")
    if (low is not None and value < low) or (high is not None and value > high):
        raise SignalError(f"signals[{idx}].value: 설정 범위를 벗어난 값입니다")
    if rule:
        threshold, expected_level, direction = _staging(rule, value)
        expected_sev = _severity_from_level(expected_level)
        recorded_threshold = _finite(rec.get("threshold")) if rec.get("threshold") is not None else None
        if (rec.get("threshold") is not None and recorded_threshold is None) or recorded_threshold != threshold:
            raise SignalError(f"signals[{idx}].threshold: 규칙에서 계산한 기준({threshold})과 다릅니다")
        if direction != rec.get("direction"):
            raise SignalError(f"signals[{idx}].direction: 규칙({direction})과 다릅니다")
        if expected_level != level:
            raise SignalError(f"signals[{idx}].level: 규칙에서 계산한 단계({expected_level})와 다릅니다")
        if rec.get("severity") != expected_sev:
            raise SignalError(f"signals[{idx}].severity: 규칙에서 계산한 심각도({expected_sev})와 다릅니다")
    else:
        if rec.get("threshold") is not None or rec.get("direction") is not None or level is not None:
            raise SignalError(f"signals[{idx}]: 기준이 없는 지표는 threshold/direction/level 이 null 이어야 합니다")
        if rec.get("severity") != "info":
            raise SignalError(f"signals[{idx}].severity: 기준이 없는 지표는 info 여야 합니다")


def _check_spread(rec: dict, idx: int, category: str, value: float, cfg: dict) -> None:
    """v23 — 선택 필드 `spread` 검증: 키·범위·차이 계산·기준/conflict 일치를 수집 때와 같은 규칙으로 다시 본다."""
    if "spread" not in rec or rec.get("spread") is None:
        return
    spread = rec["spread"]
    if not isinstance(spread, dict):
        raise SignalError(f"signals[{idx}].spread: 객체가 필요합니다")
    keys = set(spread)
    if keys != set(SPREAD_KEYS):
        raise SignalError(f"signals[{idx}].spread: 키가 {', '.join(SPREAD_KEYS)} 와 정확히 같아야 합니다")
    low, high = _finite(spread.get("min")), _finite(spread.get("max"))
    if low is None or high is None or low <= 0 or high <= 0 or low > high:
        raise SignalError(f"signals[{idx}].spread: min/max 는 0 보다 큰 숫자이고 min <= max 여야 합니다")
    if not (low <= value <= high):
        raise SignalError(f"signals[{idx}].spread: value 가 min~max 범위 밖입니다")
    pct = _finite(spread.get("spread_pct"))
    expected_pct = round((high - low) / low * 100, 3)
    if pct is None or pct < 0 or abs(pct - expected_pct) > 1e-9:
        raise SignalError(f"signals[{idx}].spread.spread_pct: min/max 로 계산한 {expected_pct} 와 다릅니다")
    sources = spread.get("sources")
    if isinstance(sources, bool) or not isinstance(sources, int) or sources < 1 or sources > MAX_ITEMS:
        raise SignalError(f"signals[{idx}].spread.sources: 1 이상의 정수(신선한 출처 수)가 필요합니다")
    if sources == 1 and not (low == high == value and pct == 0):
        raise SignalError(f"signals[{idx}].spread: 신선한 출처가 1곳이면 min=max=value 이고 차이 0 이어야 합니다")
    if sources >= 2 and low == high and (pct != 0 or not (low == value)):
        raise SignalError(f"signals[{idx}].spread: 출처 여러 곳의 값이 같으면 차이 0·value=그 값이어야 합니다")
    stale = spread.get("stale_sources")
    if not isinstance(stale, list) or len(stale) > MAX_ITEMS:
        raise SignalError(f"signals[{idx}].spread.stale_sources: 출처 이름 목록이 필요합니다")
    seen_stale: set[str] = set()
    for name in stale:
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_SOURCE or name in seen_stale:
            raise SignalError(f"signals[{idx}].spread.stale_sources: 비어 있지 않은 짧은 출처 이름만(중복 금지)")
        seen_stale.add(name)
    if sources + len(seen_stale) > MAX_ITEMS:
        raise SignalError(f"signals[{idx}].spread: 출처 수가 너무 많습니다")
    for key in ("min_source", "max_source"):
        src = spread.get(key)
        if not isinstance(src, str) or not src.strip() or len(src) > MAX_SOURCE:
            raise SignalError(f"signals[{idx}].spread.{key}: 출처 이름(짧은 문자열)이 필요합니다")
    threshold = _finite(spread.get("threshold_pct"))
    if threshold is None or threshold != cfg["spread_warn_pct"]:
        raise SignalError(f"signals[{idx}].spread.threshold_pct: 현재 기준({cfg['spread_warn_pct']:g})과 다릅니다")
    if spread.get("conflict") is not bool(pct > threshold):
        raise SignalError(f"signals[{idx}].spread.conflict: 차이 {pct}% > 기준 {threshold:g}% 판정과 다릅니다")


def validate_signals(data, *, now: datetime | None = None, env=None) -> dict:
    """signals.json 검증 + '지금' 기준 신선도 재계산. 구조 오류는 SignalError, 오래됨은 경고."""
    now = _kst(now)
    cfg = load_config(env)
    if not isinstance(data, dict):
        raise SignalError("signals: 객체가 필요합니다")
    extra = sorted(k for k in data if k not in TOP_KEYS)
    if extra:
        raise SignalError(f"signals: 화이트리스트 밖 필드 {', '.join(extra)}")
    if data.get("schema") != SIGNAL_SCHEMA:
        raise SignalError("signals.schema: 1 이어야 합니다")
    if _parse_iso(data.get("generated_at")) is None:
        raise SignalError("signals.generated_at: ISO 시각이 아닙니다")
    records = data.get("signals")
    if not isinstance(records, list) or len(records) > MAX_ITEMS:
        raise SignalError(f"signals.signals: 목록(최대 {MAX_ITEMS})이 필요합니다")
    for idx, rec in enumerate(records):
        _check_record(rec, idx, cfg)
    quarantined = data.get("quarantined", [])
    if not isinstance(quarantined, list) or len(quarantined) > MAX_QUARANTINE:
        raise SignalError(f"signals.quarantined: 목록(최대 {MAX_QUARANTINE})이 필요합니다")
    for idx, q in enumerate(quarantined):
        if not isinstance(q, dict):
            raise SignalError(f"quarantined[{idx}]: 객체가 필요합니다")
        extra_q = sorted(k for k in q if k not in QUARANTINE_KEYS)
        if extra_q:
            raise SignalError(f"quarantined[{idx}]: 화이트리스트 밖 필드 {', '.join(extra_q)}")
        reason = q.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 40:
            raise SignalError(f"quarantined[{idx}].reason: 사유 코드가 필요합니다")
        if "index" in q and (isinstance(q["index"], bool) or not isinstance(q["index"], int) or q["index"] < 0):
            raise SignalError(f"quarantined[{idx}].index: 0 이상 정수")
        if "id" in q and (not isinstance(q["id"], str) or len(q["id"]) > MAX_ID):
            raise SignalError(f"quarantined[{idx}].id: 짧은 문자열")
    stats = data.get("stats", {})
    if not isinstance(stats, dict):
        raise SignalError("signals.stats: 객체가 필요합니다")
    for key, value in stats.items():
        if key not in STAT_KEYS or isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SignalError(f"signals.stats.{key}: 알 수 없는 정수 항목")
    sources = data.get("sources", [])
    if not isinstance(sources, list) or len(sources) > 50:
        raise SignalError("signals.sources: 문자열 목록(최대 50)")
    for src in sources:
        if not isinstance(src, str) or not src.strip() or len(src) > MAX_SOURCE:
            raise SignalError("signals.sources: 비어 있지 않은 짧은 문자열만")
    fetch_log = data.get("fetch_log")
    if fetch_log is not None:
        if not isinstance(fetch_log, list) or len(fetch_log) > MAX_LIVE_URLS:
            raise SignalError("signals.fetch_log: 목록(최대 10)")
        for idx, entry in enumerate(fetch_log):
            if not isinstance(entry, dict):
                raise SignalError(f"fetch_log[{idx}]: 객체가 필요합니다")
            bad = sorted(k for k in entry if k not in FETCH_LOG_KEYS)
            if bad:
                raise SignalError(f"fetch_log[{idx}]: 화이트리스트 밖 필드 {', '.join(bad)}")
            log_url = entry.get("url", "")
            if not isinstance(log_url, str) or len(log_url) > MAX_URL:
                raise SignalError(f"fetch_log[{idx}].url: 문자열(최대 {MAX_URL})")
            if entry.get("ok") is True:
                try:
                    validate_public_url(log_url)
                except SignalError:
                    raise SignalError(f"fetch_log[{idx}].url: 공개 https URL 이 아닙니다") from None
                # 로그에는 인증정보·쿼리를 남기지 않는다(redact_url 모양만 허용).
                if urlsplit(log_url).query or log_url != redact_url(log_url):
                    raise SignalError(f"fetch_log[{idx}].url: 인증정보·쿼리를 지운 주소만 남기세요")
            elif log_url:
                if urlsplit(log_url).query or log_url != redact_url(log_url):
                    raise SignalError(f"fetch_log[{idx}].url: 인증정보·쿼리를 지운 주소만 남기세요")
            if entry.get("ok") is not True and entry.get("ok") is not False:
                raise SignalError(f"fetch_log[{idx}].ok: true/false 가 필요합니다")
            if not isinstance(entry.get("items", 0), int) or isinstance(entry.get("items", 0), bool):
                raise SignalError(f"fetch_log[{idx}].items: 정수")
            if entry.get("error") is not None and (not isinstance(entry["error"], str) or len(entry["error"]) > 40):
                raise SignalError(f"fetch_log[{idx}].error: 짧은 문자열 또는 null")
            if "attempts" in entry and (not isinstance(entry["attempts"], int) or isinstance(entry["attempts"], bool)
                                        or entry["attempts"] < 0):
                raise SignalError(f"fetch_log[{idx}].attempts: 0 이상 정수")

    fresh = stale = future = 0
    for idx, rec in enumerate(records):
        if _record_future(rec, now):
            future += 1
            continue
        ref = _freshness_ref(rec)
        if (now - ref) > timedelta(hours=cfg["max_age"][rec["category"]]):
            stale += 1
        else:
            fresh += 1
    adapters_map = data.get("adapters")
    if adapters_map is not None:
        if not isinstance(adapters_map, dict) or not 1 <= len(adapters_map) <= MAX_ITEMS:
            raise SignalError("signals.adapters: 어댑터 id → 설정 지문 객체가 필요합니다")
        for key, value in adapters_map.items():
            if (not isinstance(key, str) or not 1 <= len(key) <= 40
                    or not all(ch.isalnum() or ch in "_-." for ch in key)):
                raise SignalError("signals.adapters: 어댑터 id 가 올바르지 않습니다")
            if not isinstance(value, str) or not 8 <= len(value) <= 64 or any(c not in "0123456789abcdef" for c in value):
                raise SignalError("signals.adapters: 설정 지문(소문자 hex)이 필요합니다")
    warnings: list[str] = []
    partial = data.get("partial")
    if partial is not None:
        if (not isinstance(partial, dict) or not {"sources", "fallback_items"} <= set(partial)
                or not set(partial) <= set(PARTIAL_KEYS)):
            raise SignalError("signals.partial: sources·fallback_items·dropped_sources 만 있어야 합니다")
        p_sources = partial["sources"]
        if (not isinstance(p_sources, list) or not 1 <= len(p_sources) <= MAX_ITEMS
                or any(not isinstance(x, str) or not x.strip() or len(x) > MAX_SOURCE for x in p_sources)
                or len(set(p_sources)) != len(p_sources)):
            raise SignalError("signals.partial.sources: 출처 이름 목록(중복 없음)이 필요합니다")
        fb = partial["fallback_items"]
        if isinstance(fb, bool) or not isinstance(fb, int) or not 0 <= fb <= MAX_ITEMS * 4:
            raise SignalError("signals.partial.fallback_items: 0 이상의 정수가 필요합니다")
        dropped = partial.get("dropped_sources", [])
        if (not isinstance(dropped, list) or len(dropped) > MAX_ITEMS
                or any(not isinstance(x, str) or not x.strip() or len(x) > MAX_SOURCE for x in dropped)
                or len(set(dropped)) != len(dropped) or not set(dropped) <= set(p_sources)):
            raise SignalError("signals.partial.dropped_sources: sources 의 부분집합(중복 없음)이어야 합니다")
        if fb == 0 and not dropped:
            raise SignalError("signals.partial: 복구 건수 0 이면 dropped_sources 가 있어야 합니다")
        warnings.append(partial_warning(partial))
    if stale:
        warnings.append(f"시그널 스냅샷에 오래된 항목 {stale}건이 있습니다 — 쓰지 마세요(다시 수집)")
    if future:
        warnings.append(f"시그널 스냅샷에 미래 시각 항목 {future}건이 있습니다 — 검증할 수 없어 제외합니다")
    for rec in records:
        warning = spread_warning(rec, denylist=cfg.get("denylist") or ())
        if warning:
            warnings.append(warning)
    return {"signals": len(records), "fresh": fresh, "stale": stale, "future": future,
            "quarantined": len(quarantined), "warnings": warnings}


def usable_signals(data, *, now: datetime | None = None, env=None) -> list[dict]:
    """지금 쓸 수 있는(검증됨 · 신선 · 미래 아님) 레코드만 — 검증 실패는 SignalError."""
    now = _kst(now)
    validate_signals(data, now=now, env=env)
    cfg = load_config(env)
    out = []
    for rec in data.get("signals") or []:
        if _record_future(rec, now):
            continue
        ref = _freshness_ref(rec)
        if (now - ref) > timedelta(hours=cfg["max_age"][rec["category"]]):
            continue
        out.append(rec)
    return out


def stale_count(data, *, now: datetime | None = None, env=None) -> int:
    """스냅샷에서 지금 기준으로 오래된 신호 수(검증 실패는 SignalError)."""
    return validate_signals(data, now=now, env=env)["stale"]


# ── 읽기 · 쓰기 · 사람용 요약 ─────────────────────────────────────────────────
def is_snapshot_shaped(data) -> bool:
    """스냅샷 형태인가(스키마·구조가 올바른지와 무관) — 이런 입력은 스냅샷으로만 검증하고 다른 유형으로 재해석하지 않는다.

    예: schema 를 99 로 바꿨거나 signals 가 객체인 손상 스냅샷을 원본 피드·기존 임계치로 다시 읽어 통과시키는 우회 방지.
    """
    if not isinstance(data, dict):
        return False
    return any(key in data for key in ("schema", "generated_at", "quarantined", "stats"))


def looks_like_snapshot(data) -> bool:
    """signals.json 스냅샷 모양인가(schema·generated_at·signals·quarantined·stats)."""
    if not isinstance(data, dict) or data.get("schema") != SIGNAL_SCHEMA:
        return False
    if not isinstance(data.get("generated_at"), str) or not isinstance(data.get("signals"), list):
        return False
    records = data["signals"]
    return all(isinstance(rec, dict) and "verified" in rec for rec in records[:5]) and "quarantined" in data


def looks_like_signal_feed(data) -> bool:
    """v20 원본 피드(raw-signals.json 모양: type/category/pair/symbol/title 항목)인가.

    스냅샷 형태(스키마가 틀렸어도)는 피드가 아니다 — 검증 실패로 곧바로 끝난다.
    """
    if is_snapshot_shaped(data):
        return False

    def _items(value):
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in ("signals", "items", "results"):
                if isinstance(value.get(key), list):
                    return value[key]
            if value.get("type") or value.get("category") or value.get("pair"):
                return [value]
        return []

    items = _items(data)
    for item in items[:10]:
        if isinstance(item, dict) and any(k in item for k in ("type", "category", "pair", "symbol", "title",
                                                                "published_at", "observed_at")):
            return True
    return False


def read_snapshot(path: Path | str) -> dict:
    """signals.json (또는 그 폴더) 읽기 — 없거나 깨졌으면 SignalError."""
    p = Path(path)
    if p.is_dir():
        p = p / "signals.json"
    try:
        raw = p.read_text(encoding="utf8")
    except OSError:
        raise SignalError("signals.json: 읽을 수 없습니다") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise SignalError("signals.json: JSON 이 아닙니다") from None
    if not isinstance(data, dict):
        raise SignalError("signals.json: 객체가 필요합니다")
    return data


def read_fixture(path: Path | str):
    """로컬 픽스처(JSON) 읽기 — 파일 경로·형식 오류는 SignalError."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf8")
    except OSError:
        raise SignalError("fixture: 파일을 읽을 수 없습니다") from None
    try:
        return json.loads(raw)
    except ValueError:
        raise SignalError("fixture: JSON 이 아닙니다") from None


def write_snapshot(snapshot: dict, out_dir: Path | str) -> Path:
    """signals.json 저장 — Git 저장소 안이면 무시된 경로만 · 0600 원자적 쓰기."""
    data = {k: v for k, v in snapshot.items() if not k.startswith("_")}
    out = archive.ensure_safe_out(out_dir)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        out.chmod(0o700)
    except OSError:
        pass
    target = out / "signals.json"
    if target.is_symlink() or target.is_dir():
        raise ValueError("signals.json 경로가 심볼릭 링크이거나 폴더입니다")
    archive._atomic_text(target, json.dumps(data, ensure_ascii=False, indent=2))
    return target


def render_signal_line(rec: dict) -> str:
    """레코드 한 줄 요약(사람용 · 이스케이프 전 원문 — 출력 직전에 escape 할 것)."""
    sev = {"alert": "‼", "watch": "!", "info": "·"}.get(rec["severity"], "·")
    when = rec.get("published_at") or rec.get("observed_at") or "-"
    if rec["category"] in {"fx", "asset"}:
        value = rec["value"]
        number = str(int(value)) if float(value).is_integer() else f"{value:g}"
        head = f"[{sev} {rec['severity']}] {rec['label']} {number}{rec.get('unit') or ''}"
        if rec.get("threshold") is not None:
            head += f" · 기준 {rec['threshold']:g} 돌파(레벨 {rec.get('level')})"
        if rec.get("delta") is not None:
            sign = "+" if rec["delta"] >= 0 else ""
            head += f" · 변동 {sign}{rec['delta']:g} ({sign}{rec['delta_pct']:g}%)"
        spread = rec.get("spread")
        if isinstance(spread, dict):
            if spread.get("conflict"):
                head += (f" · ⚠ 출처 {spread.get('sources')}곳 차이 {spread.get('spread_pct'):g}% "
                         f"({spread.get('min'):g}~{spread.get('max'):g})")
            if spread.get("stale_sources"):
                head += f" · 오래된 출처 {len(spread['stale_sources'])}곳 제외"
    else:
        head = f"[{sev} {rec['severity']}] {rec.get('title') or '(제목 없음)'}"
    head += f" · 출처 {rec['source']} · {str(when)[:16].replace('T', ' ')} · {rec['url']}"
    return head


def safe_signal_line(rec: dict, env=None) -> str:
    """출력 직전 안전 한 줄 — 개인정보(기본 규칙 + JARVIS_PII_DENYLIST)로 보이는 값이 있으면 본문을 숨긴다."""
    line = render_signal_line(rec)
    if pii_guard.scan_text(line, denylist=pii_guard.load_denylist(env), source="signal-line"):
        return f"[{rec.get('category')}] 개인정보로 보일 수 있는 값이 있어 표시하지 않았어요"
    return line


def render_report(snapshot: dict, *, now: datetime | None = None, env=None) -> str:
    """수집·검증 결과 사람용 요약 (외부 호출 0)."""
    now = _kst(now)
    lines = [f"시그널 수집 결과 — 기준 {now:%Y-%m-%d %H:%M} KST"]
    for warning in snapshot.get("_warnings") or []:
        lines.append(f"- ⚠ {warning}")
    stats = snapshot.get("stats") or {}
    lines.append(f"- 받은 항목 {stats.get('received', 0)} · 신선·검증 {stats.get('accepted', len(snapshot.get('signals') or []))} · "
                 f"격리 {stats.get('quarantined', len(snapshot.get('quarantined') or []))} · "
                 f"중복 {stats.get('deduped', 0)} · 주제 아님 {stats.get('filtered', 0)}")
    signals = snapshot.get("signals") or []
    if signals:
        lines.append("- 검증된 시그널:")
        for rec in signals:
            lines.append(f"  · {render_signal_line(rec)}")
    else:
        lines.append("- 신선하고 검증된 시그널이 없습니다.")
    quarantined = snapshot.get("quarantined") or []
    if quarantined:
        counts: dict[str, int] = {}
        for q in quarantined:
            counts[str(q.get("reason"))] = counts.get(str(q.get("reason")), 0) + 1
        lines.append("- 검증에서 제외(quarantine): " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if now is not None and signals:
        try:
            summary = validate_signals(snapshot, now=now, env=env)
            for warning in summary.get("warnings") or []:
                lines.append(f"  · ⚠ {warning}")
        except SignalError:
            pass
    fetch_log = snapshot.get("fetch_log") or []
    if fetch_log:
        lines.append("- 피드:")
        for entry in fetch_log:
            state = "성공" if entry.get("ok") else f"실패({entry.get('error')})"
            lines.append(f"  · {entry.get('url') or '-'} — {state} · 항목 {entry.get('items', 0)}")
        attempts = sum(int(entry.get("attempts") or 0) for entry in fetch_log)
        lines.append(f"- 외부 호출: 공개 피드 GET 시도 {attempts}회 · 유료 호출 0회")
    else:
        lines.append("- 외부 호출 0회 · 유료 호출 0회")
    lines.append("- verified=true 는 형식·신선도 검증 통과를 뜻함 — 출처 내용의 사실 검증은 아님")
    return "\n".join(lines)
