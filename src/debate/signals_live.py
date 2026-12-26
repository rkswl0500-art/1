"""v23 — 실전 라이브 시그널 어댑터 레지스트리 & 브리핑 직전 자동 재수집 (읽기 전용 · 유료 호출 0).

무엇을 하나
  - `config/signals.yaml` **허용 도메인 레지스트리**에 적은 공개 https 피드만 읽는다. 도메인 허용 목록
    (`allowed_domains`) 밖으로는 요청하지 않으며, **리다이렉트 매 홉**도 같은 허용 목록으로 다시 검사한다.
  - 피드 템플릿 4종: `json_feed`(기존 원본 피드 JSON) · `fx_json`(단일 환율 JSON) ·
    `rss`(RSS 2.0/Atom 뉴스) · `bill_status`(공개 정책·법안 상태 JSON → 뉴스 시그널).
  - 실제 가져오기는 v20 `signals.PublicFetcher` 를 그대로 쓴다 — 공개 IP 핀 고정 연결·TLS 검증·타임아웃·
    응답 크기 상한·429/5xx 백오프 재시도·회로 차단기(`state/breaker.json`)·리다이렉트 상한 재사용.
  - **ETag / Last-Modified 조건부 요청**: 받은 값을 `signals-cache.json`(0600)에 저장하고 다음 수집에서
    `If-None-Match` / `If-Modified-Since` 로 보낸다. 304(변경 없음)면 캐시한 항목으로 스냅샷을 만든다.
  - **오프라인 픽스처 모드**(`fixture_dir`): 네트워크를 전혀 쓰지 않고 `fixture_dir/<adapter_id>.json|xml` 을
    읽어 같은 경로로 스냅샷을 만든다(리플레이·테스트·드라이런용).

브리핑 직전 재수집 (`refresh_before_brief`)
  - 실패해도 **예외를 밖으로 던지지 않는다**(브리핑을 절대 죽이지 않는다).
    · 갱신 성공 → 새 스냅샷을 원자적으로 교체
    · 갱신 실패(타임아웃·429·회로 열림·레지스트리 오류 등) → 기존 `signals.json` 을 **건드리지 않고** 그대로 사용.
      기존 스냅샷이 신선하면 그걸 쓰고, 오래됐거나 없으면 "오래됨/미수집" 안내만 남긴다.
  - 실네트워크 수집은 `SIGNALS_ENABLED=1` 일 때만. 픽스처 모드는 이 스위치 없이 동작한다.
  - 데몬 자동 재수집은 `AUTO_REFRESH_SIGNALS=0` 이 기본 OFF.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import archive, pii_guard, signals
from .watchers.calendar import KST

REGISTRY_SCHEMA = 1
TEMPLATES = ("json_feed", "fx_json", "rss", "bill_status")
MAX_ADAPTERS = signals.MAX_LIVE_URLS          # 한 번에 10개 URL 까지(v20 제한과 동일)
DEFAULT_REGISTRY_PATH = "config/signals.yaml"
CACHE_NAME = "signals-cache.json"
CACHE_SCHEMA = 1
CACHE_MAX_ITEMS = 50
CACHE_MAX_BYTES = 512 * 1024
DEFAULT_LIMITS = {
    "timeout_s": 10.0, "max_bytes": signals.MAX_FEED_BYTES, "max_attempts": signals.MAX_ATTEMPTS,
    "backoff_s": 1.0, "max_backoff_s": 30.0, "min_interval_s": 1.0, "max_redirects": signals.MAX_REDIRECTS,
}
_TOP_KEYS = {"schema", "allowed_domains", "limits", "adapters"}
_COMMON_KEYS = {"id", "template", "url", "source", "allowed_domains", "enabled"}
_TEMPLATE_KEYS = {
    "json_feed": {"defaults"},
    "fx_json": {"pair", "rate_field", "time_field", "time_format", "unit"},
    "rss": set(),
    "bill_status": {"items_path", "title_field", "status_field", "date_field", "url_field"},
}
_DEFAULT_FIELD_KEYS = {"category", "pair", "symbol", "unit", "source", "url"}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
_TIME_FORMATS = ("iso", "unix")


class RegistryError(ValueError):
    """레지스트리 파일이 규칙과 맞지 않을 때(값 없이 사유만 담는다)."""


# ── 레지스트리 로드·검증 ──────────────────────────────────────────────────────
def _domain_ok(domain) -> bool:
    return isinstance(domain, str) and 3 <= len(domain) <= 253 and bool(_DOMAIN_RE.fullmatch(domain))


def _norm_domains(raw, field: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise RegistryError(f"{field}: 도메인 목록(list)이 필요합니다")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise RegistryError(f"{field}: 문자열 도메인만 허용합니다")
        dom = item.strip().lower().rstrip(".")
        if not _domain_ok(dom):
            raise RegistryError(f"{field}: 도메인 형식이 아닙니다")
        if dom not in out:
            out.append(dom)
    return out


def domain_allowed(host: str, domains) -> bool:
    """호스트가 허용 도메인과 같거나 그 하위 도메인인가(예: a.example.com ⊆ example.com)."""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return False
    for dom in domains:
        dom = str(dom).strip().lower().rstrip(".")
        if host == dom or host.endswith("." + dom):
            return True
    return False


def _short_text(value, field: str, limit: int = signals.MAX_SOURCE) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise RegistryError(f"{field}: 비어 있지 않은 짧은 문자열(최대 {limit}자)이 필요합니다")
    return " ".join(value.split())


def _number(value, field: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RegistryError(f"{field}: 숫자가 필요합니다")
    number = float(value)
    if math.isnan(number) or math.isinf(number) or not low <= number <= high:
        raise RegistryError(f"{field}: {low:g}~{high:g} 범위의 숫자가 필요합니다")
    return number


def _validate_adapter(raw, index: int, global_domains: list[str]) -> dict:
    if not isinstance(raw, dict):
        raise RegistryError(f"adapters[{index}]: 객체가 필요합니다")
    if raw.get("enabled") is False:
        return {}                                  # 꺼 둔 어댑터 — 검증하지 않고 건너뛴다
    adapter_id = raw.get("id")
    if not isinstance(adapter_id, str) or not _ID_RE.fullmatch(adapter_id):
        raise RegistryError(f"adapters[{index}].id: 영소문자·숫자·-·_ 로 된 2~41자 id 가 필요합니다")
    template = raw.get("template")
    if template not in TEMPLATES:
        raise RegistryError(f"adapters[{index}].template: {', '.join(TEMPLATES)} 중 하나여야 합니다")
    allowed_keys = _COMMON_KEYS | _TEMPLATE_KEYS[template]
    unknown = sorted(k for k in raw if k not in allowed_keys)
    if unknown:
        raise RegistryError(f"adapters[{index}]: 알 수 없는 키 {', '.join(unknown)}")
    url = raw.get("url")
    try:
        signals.validate_public_url(url)
    except signals.SignalError:
        raise RegistryError(f"adapters[{index}].url: 공개 https URL 이 아닙니다") from None
    host = (urlsplit(url).hostname or "").lower()
    adapter_domains = _norm_domains(raw.get("allowed_domains"), f"adapters[{index}].allowed_domains")
    domains = list(global_domains) + [d for d in adapter_domains if d not in global_domains]
    if not domains or not domain_allowed(host, domains):
        raise RegistryError(f"adapters[{index}].url: 허용 도메인(allowed_domains) 밖의 호스트입니다")
    out: dict = {
        "id": adapter_id, "template": template, "url": url, "source": _short_text(raw.get("source"), f"adapters[{index}].source"),
        "domains": domains, "host": host,
    }
    if template == "json_feed":
        defaults = raw.get("defaults")
        if defaults is not None:
            if not isinstance(defaults, dict) or not defaults:
                raise RegistryError(f"adapters[{index}].defaults: 객체가 필요합니다")
            bad = sorted(k for k in defaults if k not in _DEFAULT_FIELD_KEYS)
            if bad:
                raise RegistryError(f"adapters[{index}].defaults: 알 수 없는 키 {', '.join(bad)}")
            cleaned: dict = {}
            for key, value in defaults.items():
                if key == "url":
                    try:
                        signals.validate_public_url(value)
                    except signals.SignalError:
                        raise RegistryError(f"adapters[{index}].defaults.url: 공개 https URL 이 아닙니다") from None
                    cleaned[key] = value
                elif key == "category":
                    if value not in signals.CATEGORIES:
                        raise RegistryError(f"adapters[{index}].defaults.category: fx/asset/news 만 허용합니다")
                    cleaned[key] = value
                else:
                    cleaned[key] = _short_text(value, f"adapters[{index}].defaults.{key}", 80)
            out["defaults"] = cleaned
    elif template == "fx_json":
        pair, why = signals._normalize_pair(raw.get("pair"))
        if pair is None or pair not in signals.DEFAULT_FX_RULES:
            raise RegistryError(f"adapters[{index}].pair: 지원하지 않는 통화쌍입니다({why or 'unknown_pair'})")
        out["pair"] = pair
        out["rate_field"] = _short_text(raw.get("rate_field") or "rate", f"adapters[{index}].rate_field", 80)
        if raw.get("time_field") is not None:
            out["time_field"] = _short_text(raw["time_field"], f"adapters[{index}].time_field", 80)
        fmt = raw.get("time_format") or "iso"
        if fmt not in _TIME_FORMATS:
            raise RegistryError(f"adapters[{index}].time_format: iso 또는 unix 만 허용합니다")
        out["time_format"] = fmt
        if raw.get("unit") is not None:
            unit = _short_text(raw["unit"], f"adapters[{index}].unit", 12)
            allowed_units = {signals._normalize_unit(u) for u in signals.UNIT_ALLOWED.get(pair, ())}
            if allowed_units and signals._normalize_unit(unit) not in allowed_units:
                raise RegistryError(f"adapters[{index}].unit: {pair} 에 허용되지 않는 단위입니다")
            out["unit"] = unit
    elif template == "bill_status":
        for key, default in (("items_path", ""), ("title_field", "title"), ("status_field", "status"),
                             ("date_field", "date"), ("url_field", "url")):
            value = raw.get(key, default)
            if key == "items_path" and (value is None or str(value).strip() == ""):
                out[key] = ""
            else:
                out[key] = _short_text(value, f"adapters[{index}].{key}", 80)
    return out


def load_registry(path: Path | str) -> dict:
    """레지스트리 YAML 을 읽어 엄격하게 검증한다(모르는 키·허용 도메인 밖 URL·중복 id 거부)."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        raise RegistryError(f"레지스트리 파일을 읽을 수 없습니다: {p}") from None
    if len(text.encode("utf8", "ignore")) > 256 * 1024:
        raise RegistryError("레지스트리 파일이 너무 큽니다 (256KB 상한)")
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        raise RegistryError("레지스트리: YAML 형식이 아닙니다") from None
    if not isinstance(raw, dict):
        raise RegistryError("레지스트리: 최상위가 매핑이어야 합니다")
    unknown = sorted(k for k in raw if k not in _TOP_KEYS)
    if unknown:
        raise RegistryError(f"레지스트리: 알 수 없는 키 {', '.join(unknown)}")
    if raw.get("schema") != REGISTRY_SCHEMA:
        raise RegistryError(f"레지스트리.schema: {REGISTRY_SCHEMA} 여야 합니다")
    global_domains = _norm_domains(raw.get("allowed_domains"), "allowed_domains")
    if not global_domains:
        raise RegistryError("allowed_domains: 허용 도메인을 하나 이상 적으세요")
    limits = dict(DEFAULT_LIMITS)
    limits_raw = raw.get("limits")
    if limits_raw is not None:
        if not isinstance(limits_raw, dict):
            raise RegistryError("limits: 매핑이어야 합니다")
        bad = sorted(k for k in limits_raw if k not in DEFAULT_LIMITS)
        if bad:
            raise RegistryError(f"limits: 알 수 없는 키 {', '.join(bad)}")
        bounds = {
            "timeout_s": (1.0, 30.0), "max_bytes": (1024.0, float(signals.MAX_FEED_BYTES)),
            "max_attempts": (1.0, 5.0), "backoff_s": (0.0, 30.0), "max_backoff_s": (0.0, 120.0),
            "min_interval_s": (0.0, 60.0), "max_redirects": (0.0, 5.0),
        }
        for key, value in limits_raw.items():
            low, high = bounds[key]
            number = _number(value, f"limits.{key}", low, high)
            limits[key] = int(number) if key in ("max_bytes", "max_attempts", "max_redirects") else number
        if limits["max_backoff_s"] < limits["backoff_s"]:
            raise RegistryError("limits.max_backoff_s: backoff_s 보다 작을 수 없습니다")
    adapters_raw = raw.get("adapters")
    if not isinstance(adapters_raw, list) or not adapters_raw:
        raise RegistryError("adapters: 어댑터 목록(list)이 필요합니다")
    adapters: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(adapters_raw):
        adapter = _validate_adapter(item, index, global_domains)
        if not adapter:
            continue
        if adapter["id"] in seen:
            raise RegistryError(f"adapters[{index}].id: 중복 id ({adapter['id']})")
        seen.add(adapter["id"])
        adapters.append(adapter)
    if not adapters:
        raise RegistryError("adapters: 켜진 어댑터가 없습니다")
    if len(adapters) > MAX_ADAPTERS:
        raise RegistryError(f"adapters: 한 번에 최대 {MAX_ADAPTERS}개 어댑터까지")
    return {"schema": REGISTRY_SCHEMA, "allowed_domains": global_domains, "limits": limits, "adapters": adapters}


def registry_guard(adapter: dict):
    """어댑터 하나의 허용 도메인 가드(PublicFetcher.url_guard 로 넘긴다)."""
    def guard(url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        if not domain_allowed(host, adapter["domains"]):
            raise signals.SignalError("domain_not_allowed")
    return guard


# ── 템플릿 변환 ──────────────────────────────────────────────────────────────
def _dig(obj, path: str):
    cur = obj
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def _time_value(raw, fmt: str) -> datetime | None:
    """ISO 또는 unix(초) 시각 → KST datetime. 깨진 값은 None(지어내지 않는다)."""
    if raw is None or isinstance(raw, bool):
        return None
    if fmt == "unix":
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number) or number <= 0 or number > 4102444800:   # 2100-01-01 전까지만
            return None
        return datetime.fromtimestamp(number, tz=timezone.utc).astimezone(KST)
    return signals._parse_iso(raw)


def template_items(adapter: dict, *, data, text: str, now: datetime, url: str) -> list:
    """어댑터 응답(JSON/XML) → 시그널 원본 항목 목록."""
    tpl = adapter["template"]
    source = adapter["source"]
    if tpl == "rss":
        return signals.parse_feed(text, now=now, source_url=url, source_name=source)
    if tpl == "json_feed":
        items = signals.parse_json_feed(data, now=now, source_url=url, source_name=source)
        defaults = adapter.get("defaults") or {}
        for item in items:
            if isinstance(item, dict):
                for key, value in defaults.items():
                    item.setdefault(key, value)
        return items
    if tpl == "fx_json":
        rate = _dig(data, adapter["rate_field"])
        time_raw = None
        if adapter.get("time_field"):
            time_raw = _dig(data, adapter["time_field"])
        elif isinstance(data, dict):
            for key in ("observed_at", "as_of", "updated_at", "updated", "time", "date", "timestamp"):
                value = _dig(data, key)
                if value is not None:
                    time_raw = value
                    break
        if rate is None:
            raise signals.SignalError("fx_json: rate_missing")      # 200 이어도 환율 값이 없으면 실패로 본다
        observed = _time_value(time_raw, adapter.get("time_format", "iso"))
        item: dict = {"type": "fx", "pair": adapter["pair"], "value": rate, "source": source, "url": url}
        if observed is not None:
            item["observed_at"] = observed.isoformat()
        if adapter.get("unit"):
            item["unit"] = adapter["unit"]
        return [item]
    if tpl == "bill_status":
        rows = _dig(data, adapter["items_path"]) if adapter.get("items_path") else None
        if rows is None and isinstance(data, dict):
            for key in ("items", "results", "bills", "signals"):
                if isinstance(data.get(key), list):
                    rows = data[key]
                    break
        if not isinstance(rows, list):
            raise signals.SignalError("bill_status: 항목 목록이 필요합니다")
        out: list = []
        for row in rows[: signals.MAX_ITEMS]:
            if not isinstance(row, dict):
                out.append(row)
                continue
            title = _dig(row, adapter["title_field"])
            status = _dig(row, adapter["status_field"])
            date_raw = _dig(row, adapter["date_field"])
            link = _dig(row, adapter["url_field"])
            parts = []
            for value in (title, status):
                if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
                    parts.append(" ".join(str(value).split())[:120])
            full_title = " — ".join(parts) if parts else None
            observed = _time_value(date_raw, "iso")
            item = {"type": "news", "title": full_title,
                    "url": link if isinstance(link, str) and link.strip() else url,
                    "observed_at": now.isoformat(), "source": source}
            if observed is not None:
                item["published_at"] = observed.isoformat()
            out.append(item)
        return out
    raise signals.SignalError("unknown_template")


# ── 조건부 요청 캐시(ETag / Last-Modified) ────────────────────────────────────
def _empty_cache() -> dict:
    return {"schema": CACHE_SCHEMA, "adapters": {}}


def adapter_fingerprint(adapter: dict) -> str:
    """어댑터 설정 지문 — 같은 URL 이라도 통화쌍·필드·템플릿이 바뀌면 캐시를 재사용하지 않는다."""
    # URL·허용 도메인·파싱 설정을 모두 포함 — 하나라도 바뀌면 이전 캐시·직전 데이터를 복구에 쓰지 않는다
    relevant = {k: v for k, v in adapter.items() if k != "host"}
    blob = json.dumps(relevant, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf8")).hexdigest()[:16]


def _clean_cache_items(items, denylist=()) -> list:
    """캐시에 넣을 항목 정제 — 개인정보(PII) 검사에서 걸리는 항목은 **저장하지 않는다**.

    항목 전체(중첩 문자열 포함)를 직렬화해 `pii_guard.scan_text` 로 검사한다. 숫자·형식 검증은 다시 할 때
    signals 정규화가 하므로 여기서는 개인정보가 캐시 파일에 남지 않게 하는 것만 맡는다.
    """
    out: list = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            blob = json.dumps(item, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            continue
        if pii_guard.scan_text(blob, denylist=denylist, source="signal-cache"):
            continue
        out.append(item)
        if len(out) >= CACHE_MAX_ITEMS:
            break
    return out


def load_cache(out_dir: Path | str) -> dict:
    """signals-cache.json 읽기 — 없거나 깨졌거나 모양이 다르면 빈 캐시(절대 실패하지 않는다)."""
    path = Path(out_dir) / CACHE_NAME
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > CACHE_MAX_BYTES:
            return _empty_cache()
        raw = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return _empty_cache()
    if not isinstance(raw, dict) or raw.get("schema") != CACHE_SCHEMA or not isinstance(raw.get("adapters"), dict):
        return _empty_cache()
    out = _empty_cache()
    for adapter_id, entry in raw["adapters"].items():
        if not isinstance(adapter_id, str) or not _ID_RE.fullmatch(adapter_id) or not isinstance(entry, dict):
            continue
        url = entry.get("url")
        try:
            signals.validate_public_url(url)
        except signals.SignalError:
            continue
        fingerprint = entry.get("fingerprint")
        if not isinstance(fingerprint, str) or not 8 <= len(fingerprint) <= 64:
            continue                                    # 지문 없는 옛 캐시는 재사용하지 않는다
        etag = entry.get("etag") if isinstance(entry.get("etag"), str) and len(entry["etag"]) <= 512 else None
        last_mod = (entry.get("last_modified") if isinstance(entry.get("last_modified"), str)
                    and len(entry["last_modified"]) <= 128 else None)
        items = entry.get("items") if isinstance(entry.get("items"), list) else None
        if items is None or len(items) > CACHE_MAX_ITEMS:
            continue
        out["adapters"][adapter_id] = {
            "url": url, "fingerprint": fingerprint, "etag": etag, "last_modified": last_mod,
            "fetched_at": entry.get("fetched_at") if isinstance(entry.get("fetched_at"), str) else None,
            "items": items,
        }
    return out


def save_cache(out_dir: Path | str, cache: dict) -> Path | None:
    """캐시를 0600 원자적으로 저장. 크기 상한을 넘으면 항목을 줄이고, 그래도 넘으면 저장하지 않는다."""
    path = Path(out_dir) / CACHE_NAME
    data = {"schema": CACHE_SCHEMA, "adapters": dict(cache.get("adapters") or {})}
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if len(text.encode("utf8")) > CACHE_MAX_BYTES:
        trimmed = copy.deepcopy(data)
        for entry in trimmed["adapters"].values():
            if isinstance(entry, dict) and isinstance(entry.get("items"), list):
                entry["items"] = entry["items"][:10]
        text = json.dumps(trimmed, ensure_ascii=False, indent=2)
        if len(text.encode("utf8")) > CACHE_MAX_BYTES:
            return None
    try:
        out = archive.ensure_safe_out(Path(out_dir))
        out.mkdir(parents=True, exist_ok=True, mode=0o700)
        archive._atomic_text(path, text)
    except (OSError, ValueError):
        return None
    return path


# ── 레지스트리 수집 (live / fixture) ──────────────────────────────────────────
def _fetch_log_entry(url: str, *, ok: bool, error: str | None, items: int, attempts: int) -> dict:
    return {"url": signals.redact_url(url), "ok": ok, "error": error, "items": int(items), "attempts": int(attempts)}


def _fixture_text(fixture_dir: Path, adapter: dict) -> tuple[str, str] | None:
    suffixes = (".xml", ".json") if adapter["template"] == "rss" else (".json", ".xml")
    for suffix in suffixes:
        path = fixture_dir / f"{adapter['id']}{suffix}"
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_size > signals.MAX_FEED_BYTES:
                return None
            return path.read_text(encoding="utf-8-sig"), path.name
        except (OSError, UnicodeDecodeError):
            return None
    return None


def _item_passes_pii(item: dict, denylist) -> bool:
    try:
        blob = json.dumps(item, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return False
    return not pii_guard.scan_text(blob, denylist=denylist, source="signal-fallback")


def _record_fp(rec: dict) -> str:
    """통합 참여 비교용 레코드 지문 — 값·시각·출처·스프레드(출처 수·범위 포함)까지."""
    return json.dumps([rec.get("category"), rec.get("id") or rec.get("dedupe_key"), rec.get("value"),
                       rec.get("observed_at"), rec.get("source"), rec.get("title"), rec.get("spread")],
                      ensure_ascii=False, sort_keys=True, default=str)


def collect_registry(registry: dict, *, out_dir: Path | str, now: datetime | None = None, env=None,
                     fixture_dir: Path | str | None = None, fetcher=None, write: bool = True,
                     allow_network: bool = True) -> dict:
    """레지스트리의 어댑터를 차례로 읽어 스냅샷을 만든다. 네트워크는 live 모드에서만 쓴다.

    write=False(드라이런)면 signals.json·캐시 어느 것도 저장하지 않는다. allow_network=False 면 live 모드도 거부한다.
    반환: {"snapshot", "adapters", "written", "path", "all_failed", "cache_saved", "partial", "carried", "failed_sources"}
    """
    now = signals._kst(now)
    env = dict(os.environ) if env is None else dict(env)
    out_dir = Path(out_dir)
    live = fixture_dir is None
    if live and not allow_network:
        raise PermissionError("실네트워크 수집이 꺼져 있습니다 — 드라이런에서는 픽스처만 씁니다")
    if live and not signals._flag(env.get("SIGNALS_ENABLED", "0")):
        raise PermissionError("SIGNALS_ENABLED=1 이 필요합니다 — 실네트워크 시그널 수집은 기본 꺼짐입니다")
    limits = registry["limits"]
    if live and fetcher is None:
        raw_breaker = (env.get("SIGNALS_BREAKER_PATH") or "").strip()
        breaker_path = Path(raw_breaker) if raw_breaker else (out_dir.parent / "breaker.json")
        try:
            breaker_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        fetcher = signals.PublicFetcher(
            breaker_path=breaker_path, timeout_s=limits["timeout_s"], max_bytes=int(limits["max_bytes"]),
            max_attempts=int(limits["max_attempts"]), backoff_s=limits["backoff_s"],
            max_backoff_s=limits["max_backoff_s"], min_interval_s=limits["min_interval_s"],
            max_redirects=int(limits["max_redirects"]),
        )
    denylist = pii_guard.load_denylist(env)
    cache = load_cache(out_dir)
    cache_changed = False
    payloads: list[tuple[str, list]] = []
    fetch_log: list[dict] = []
    statuses: list[dict] = []
    fixture_root = Path(fixture_dir) if fixture_dir is not None else None
    for adapter in registry["adapters"]:
        log_url = signals.redact_url(adapter["url"])
        fingerprint = adapter_fingerprint(adapter)
        status = {"id": adapter["id"], "template": adapter["template"], "source": adapter["source"], "url": log_url,
                  "ok": False, "status": "failed", "error": None, "items": 0, "attempts": 0}
        items: list | None = None
        if not live:
            loaded = _fixture_text(fixture_root, adapter)
            if loaded is None:
                status["error"] = "fixture_missing"
                fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="fixture_missing", items=0, attempts=0))
                statuses.append(status)
                continue
            text, _name = loaded
            status["attempts"] = 0
            attempts = 0
        else:
            cached = cache["adapters"].get(adapter["id"])
            entry = (cached if isinstance(cached, dict) and cached.get("url") == adapter["url"]
                     and cached.get("fingerprint") == fingerprint else None)
            etag = entry.get("etag") if entry else None
            last_mod = entry.get("last_modified") if entry else None
            fetcher.url_guard = registry_guard(adapter)
            try:
                result = fetcher.fetch(adapter["url"], now=now, etag=etag, last_modified=last_mod)
            except signals.FetchError as exc:
                status["error"] = exc.kind
                fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error=exc.kind, items=0, attempts=0))
                statuses.append(status)
                continue
            attempts = int(result.get("attempts") or 1)
            status["attempts"] = attempts
            if result.get("not_modified"):
                if entry is None or not entry.get("items"):
                    status["error"] = "not_modified_no_cache"
                    fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="not_modified_no_cache",
                                                      items=0, attempts=attempts))
                    statuses.append(status)
                    continue
                # 304 라도 지금 금지어(JARVIS_PII_DENYLIST) 기준으로 다시 걸러낸 뒤 쓴다·저장한다
                items = _clean_cache_items(copy.deepcopy(entry["items"]), denylist)
                if not items:
                    cache["adapters"].pop(adapter["id"], None)      # 금지어에 걸린 캐시는 디스크에서도 지운다
                    cache_changed = True
                    status["error"] = "not_modified_no_cache"
                    fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="not_modified_no_cache",
                                                      items=0, attempts=attempts))
                    statuses.append(status)
                    continue
                # 304 여도 지금 신선도·검증을 통과하는 항목만 성공으로 본다(오래된 캐시를 성공으로 세지 않는다)
                try:
                    probe304 = signals.collect_payloads([(adapter["source"], items)], now=now, env=env)
                except signals.SignalError:
                    probe304 = None
                if probe304 is None or not probe304["signals"]:
                    cache["adapters"].pop(adapter["id"], None)
                    cache_changed = True
                    status["error"] = "not_modified_stale"
                    fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="not_modified_stale",
                                                      items=0, attempts=attempts))
                    statuses.append(status)
                    continue
                cache["adapters"][adapter["id"]] = {**entry, "items": items,
                                                    "etag": result.get("etag") or entry.get("etag"),
                                                    "last_modified": result.get("last_modified") or entry.get("last_modified")}
                cache_changed = True
                status.update({"ok": True, "status": "not_modified", "items": len(items)})
                payloads.append((adapter["source"], items))
                fetch_log.append(_fetch_log_entry(adapter["url"], ok=True, error=None, items=len(items), attempts=attempts))
                statuses.append(status)
                continue
            try:
                text = result["body"].decode("utf-8-sig")
            except UnicodeDecodeError:
                status["error"] = "encoding"
                fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="encoding", items=0, attempts=attempts))
                statuses.append(status)
                continue
        data = None
        try:
            if adapter["template"] == "rss":
                items = template_items(adapter, data=None, text=text, now=now, url=adapter["url"])
            else:
                data = json.loads(text)
                items = template_items(adapter, data=data, text=text, now=now, url=adapter["url"])
        except (signals.SignalError, ValueError):
            status["error"] = "parse"
            fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="parse", items=0, attempts=attempts))
            statuses.append(status)
            continue
        if not items:
            # 200 이어도 항목이 없으면 성공으로 치지 않는다 — 직전 데이터를 유지하도록 실패로 보낸다
            status["error"] = "no_items"
            fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error="no_items", items=0, attempts=attempts))
            statuses.append(status)
            continue
        # 출처별 데이터 검증 — 이 어댑터의 항목만으로 정규화·검증을 통과하는 레코드가 하나도 없으면 실패로 본다
        try:
            probe = signals.collect_payloads([(adapter["source"], items)], now=now, env=env)
        except signals.SignalError:
            probe = None
        if probe is None or not probe["signals"]:
            reasons = sorted({str(q.get("reason")) for q in (probe or {}).get("quarantined") or [] if q.get("reason")})
            status["error"] = "no_accepted" + (f":{reasons[0]}" if reasons else "")
            fetch_log.append(_fetch_log_entry(adapter["url"], ok=False, error=status["error"], items=len(items),
                                              attempts=attempts))
            statuses.append(status)
            continue
        status.update({"ok": True, "status": "ok", "items": len(items)})
        payloads.append((adapter["source"], items))
        fetch_log.append(_fetch_log_entry(adapter["url"], ok=True, error=None, items=len(items), attempts=attempts))
        # live·픽스처 모두 마지막 성공 항목을 캐시에 남긴다 — 실패한 출처의 직전 신선 데이터 복구용
        result = result if live else None
        cache["adapters"][adapter["id"]] = {
            "url": adapter["url"], "fingerprint": fingerprint,
            "etag": result.get("etag") if result else None,
            "last_modified": result.get("last_modified") if result else None,
            "fetched_at": now.isoformat(), "items": _clean_cache_items(items, denylist),
        }
        cache_changed = True
        statuses.append(status)

    previous = None
    existing = out_dir / "signals.json"
    if existing.is_file() and not existing.is_symlink():
        try:
            candidate = signals.read_snapshot(existing)
            signals.validate_signals(candidate, now=now, env=env)
            previous = candidate
        except signals.SignalError:
            previous = None
    all_failed = bool(fetch_log) and not any(entry["ok"] for entry in fetch_log)
    # v23 리뷰 — 부분 갱신: 실패한 어댑터의 출처는 **같은 설정 지문(URL·허용 도메인·파싱 설정)의 신선 캐시**만
    #   원본 항목으로 되돌려 다시 비교한다. 지문이 다르거나(설정 변경) 현재 신선도 검증을 못 넘으면 복구하지 않고
    #   dropped_sources 로 "복구 불가"를 명시한다.
    failed_sources: set[str] = set()
    primary_payloads = list(payloads)
    fallbacks: list[tuple[dict, list]] = []        # (어댑터, 항목) — 최종 통합 참여를 어댑터 ID 로 판정한다
    for adapter, st in zip(registry["adapters"], statuses):
        if st["ok"]:
            continue
        failed_sources.add(adapter["source"])
        cached = cache["adapters"].get(adapter["id"])
        if not (isinstance(cached, dict) and cached.get("url") == adapter["url"]
                and cached.get("fingerprint") == adapter_fingerprint(adapter)):
            continue
        chosen = _clean_cache_items(cached.get("items"), denylist)
        if not chosen:
            continue
        try:
            probe_fb = signals.collect_payloads([(adapter["source"], chosen)], now=now, env=env)
        except signals.SignalError:
            probe_fb = None
        if probe_fb is None or not probe_fb["signals"]:
            continue                                   # 오래된 캐시는 복구 후보에도 넣지 않는다
        fallbacks.append((adapter, chosen))
        payloads.append((adapter["source"], chosen))
    snapshot = signals.collect_payloads(payloads, now=now, env=env, previous=previous, fetch_log=fetch_log)
    clean = {k: v for k, v in snapshot.items() if not k.startswith("_")}
    # v23 리뷰 — 복구 여부·건수는 **어댑터 ID 와 최종 통합 결과**로 확정한다:
    #   이 어댑터의 직전 항목을 빼고 최종 통합을 다시 하면 결과가 줄어드는(새 레코드·바뀐 레코드가 생기는)
    #   경우에만 복구로 본다. 개별 검증을 통과했어도 최종에서 모순 격리로 사라지면 복구 0·dropped.
    final_fp = {_record_fp(r) for r in clean.get("signals") or []}
    primary_fp = {_record_fp(r) for r in signals.collect_payloads(primary_payloads, now=now, env=env,
                                                                   previous=previous, fetch_log=fetch_log)["signals"]}
    recovered_sources: set[str] = set()
    for idx, (adapter, _items) in enumerate(fallbacks):
        without = list(primary_payloads) + [(a["source"], its) for j, (a, its) in enumerate(fallbacks) if j != idx]
        wo = signals.collect_payloads(without, now=now, env=env, previous=previous, fetch_log=fetch_log)
        if final_fp - {_record_fp(r) for r in wo["signals"]}:
            recovered_sources.add(adapter["source"])
    fallback_items = len(final_fp - primary_fp)
    clean["adapters"] = {a["id"]: adapter_fingerprint(a) for a in registry["adapters"]}
    warnings = list(snapshot.get("_warnings") or [])
    failed_list = sorted(failed_sources)
    dropped_list = sorted(failed_sources - recovered_sources)
    partial_info = None
    if failed_list and not all_failed:
        partial_info = {"sources": failed_list[: signals.MAX_ITEMS], "fallback_items": fallback_items,
                        "dropped_sources": dropped_list[: signals.MAX_ITEMS]}
        clean["partial"] = partial_info
        warnings.append(signals.partial_warning(partial_info))
    partial = partial_info is not None
    written = False
    saved_path = None
    if write and clean.get("signals") and not all_failed:
        try:
            signals.validate_signals(clean, now=now, env=env)
            saved_path = signals.write_snapshot(clean, out_dir)
            written = True
        except (signals.SignalError, ValueError, OSError) as exc:
            for status in statuses:
                if status["ok"]:
                    status.update({"ok": False, "status": "failed", "error": f"save:{type(exc).__name__}"})
            written = False
            partial = False
            partial_info = None
            clean.pop("partial", None)
            fallback_items = 0
    cache_saved = save_cache(out_dir, cache) if (cache_changed and write) else None
    return {"snapshot": clean, "adapters": statuses, "written": written, "path": str(saved_path) if saved_path else None,
            "all_failed": all_failed, "warnings": warnings, "partial": partial, "carried": fallback_items,
            "partial_info": partial_info, "failed_sources": failed_list, "dropped_sources": dropped_list,
            "cache_saved": str(cache_saved) if cache_saved else None}


# ── 브리핑 직전 재수집 훅 ─────────────────────────────────────────────────────
def config_mismatch(snapshot, registry, *, registry_ok: bool = True) -> str | None:
    """v23 — 스냅샷의 어댑터 설정 지문이 현재 레지스트리와 다르면 사유(한국어). 같거나 레지스트리 스냅샷이 아니면 None.

    레지스트리 스냅샷(`adapters` 기록 있음)은 어댑터 URL·허용 도메인·파싱 설정이 하나라도 바뀌면
    기존 파일을 보존하되 브리핑·능동 알림에 쓰지 않는다. 레지스트리 자체를 읽지 못해도(없음·손상) 확인 불가로 차단한다.
    """
    if not isinstance(snapshot, dict) or "adapters" not in snapshot:
        return None
    if not registry_ok or not isinstance(registry, dict):
        return ("시그널 어댑터 레지스트리를 확인할 수 없어 기존 스냅샷을 쓰지 않습니다 — "
                "레지스트리를 고친 뒤 다시 수집이 필요해요")
    recorded = snapshot.get("adapters")
    if not isinstance(recorded, dict):
        return "시그널 스냅샷의 어댑터 기록이 손상되었습니다 — 다시 수집이 필요해요"
    current = {a["id"]: adapter_fingerprint(a) for a in registry.get("adapters") or []}
    if recorded == current:
        return None
    changed = sorted(k for k in set(recorded) | set(current) if recorded.get(k) != current.get(k))
    return (f"시그널 어댑터 설정이 바뀌어 기존 스냅샷을 쓰지 않습니다 — 다시 수집이 필요해요 "
            f"(변경: {', '.join(changed[:5])})")


def _existing_view(out_dir: Path, now: datetime, env, registry=None, *, check_registry: bool = False) -> dict:
    """기존 signals.json 의 브리핑 사용 가능 여부(없음·손상·설정 불일치·오래됨·신선을 구분)."""
    path = out_dir / "signals.json"
    view = {"exists": path.is_file() and not path.is_symlink(), "valid": False, "usable": 0, "stale": 0,
            "error": None, "snapshot": None, "mismatch": None}
    if not view["exists"]:
        return view
    try:
        data = signals.read_snapshot(path)
        summary = signals.validate_signals(data, now=now, env=env)
        mismatch = (config_mismatch(data, registry, registry_ok=registry is not None) if check_registry else None)
        if mismatch:
            view["error"] = "config_mismatch"
            view["mismatch"] = mismatch
            return view
        view.update({"valid": True, "snapshot": data, "stale": summary["stale"], "usable": summary["fresh"]})
    except signals.SignalError as exc:
        view["error"] = str(exc)[:120]
    return view


def refresh_before_brief(registry_path: Path | str, out_dir: Path | str, *, now: datetime | None = None, env=None,
                         fixture_dir: Path | str | None = None, fetcher=None,
                         check_briefing: bool = False, dry_run: bool = False) -> dict:
    """브리핑 직전에 시그널을 한 번 더 모은다. **어떤 실패에도 예외를 던지지 않는다.**

    dry_run=True 면 실네트워크도 쓰지 않고(픽스처만) signals.json·캐시 어느 것도 저장하지 않는다.
    반환: {"ok": bool, "status": str, "written": bool, "snapshot": dict|None, "adapters": [...],
           "notices": [한국어 안내], "usable": int, "existing_used": bool, "partial": bool, "briefing": ...}
    """
    now = signals._kst(now)
    env = dict(os.environ) if env is None else dict(env)
    out_dir = Path(out_dir)
    result: dict = {"ok": False, "status": "failed", "written": False, "snapshot": None, "adapters": [],
                    "notices": [], "usable": 0, "existing_used": False, "partial": False, "dry_run": bool(dry_run),
                    "registry": str(registry_path),
                    "fixture_dir": str(fixture_dir) if fixture_dir is not None else None}
    notices = result["notices"]
    try:
        registry = load_registry(registry_path)
    except RegistryError as exc:
        result["status"] = "registry_error"
        notices.append(f"시그널 레지스트리 오류 — 갱신하지 않았어요 ({str(exc)[:120]})")
        registry = None
    except Exception as exc:  # noqa: BLE001 - 브리핑을 절대 죽이지 않는다
        result["status"] = "registry_error"
        notices.append(f"시그널 레지스트리 오류 — 갱신하지 않았어요 ({type(exc).__name__})")
        registry = None
    if registry is not None:
        try:
            collected = collect_registry(registry, out_dir=out_dir, now=now, env=env, fixture_dir=fixture_dir,
                                          fetcher=fetcher, write=not dry_run, allow_network=not dry_run)
        except PermissionError:
            if dry_run and fixture_dir is None:
                result["status"] = "dry_run"
                notices.append("드라이런 — --signals-fixture-dir 없이 실네트워크를 쓰지 않아 수집하지 않았습니다 "
                               "(signals.json·캐시 저장 0)")
            else:
                result["status"] = "disabled"
                notices.append("실시간 시그널 갱신이 꺼져 있어요 (SIGNALS_ENABLED=1 필요) — 기존 스냅샷으로 계속합니다")
            collected = None
        except Exception as exc:  # noqa: BLE001 - 브리핑을 절대 죽이지 않는다
            result["status"] = "failed"
            notices.append(f"시그널 갱신 실패 — 기존 스냅샷으로 계속합니다 ({type(exc).__name__})")
            collected = None
        if collected is not None:
            result["adapters"] = collected["adapters"]
            result["partial"] = bool(collected.get("partial"))
            ok_adapters = sum(1 for a in collected["adapters"] if a["ok"])
            failed = [a for a in collected["adapters"] if not a["ok"]]
            if dry_run:
                result["status"] = "dry_run"
                usable = 0
                try:
                    usable = len(signals.usable_signals(collected["snapshot"], now=now, env=env))
                except signals.SignalError:
                    usable = 0
                result["snapshot"] = collected["snapshot"]
                result["usable"] = usable
                result["ok"] = bool(usable)
                notices.append(f"드라이런 — 수집 결과 신선 {usable}건 (어댑터 {ok_adapters}/"
                               f"{len(collected['adapters'])} 성공) · signals.json·캐시 저장하지 않았습니다 · 외부 호출 0")
            elif collected["written"]:
                result.update({"status": "refreshed", "written": True, "snapshot": collected["snapshot"]})
                notices.append(f"브리핑 직전 시그널 갱신 완료 — 신선 {len(collected['snapshot']['signals'])}건 "
                               f"(어댑터 {ok_adapters}/{len(collected['adapters'])} 성공)")
            else:
                result["status"] = "refresh_failed" if (collected["all_failed"] or failed) else "refresh_empty"
                notices.append(f"시그널 갱신이 새로울 값이 없어 기존 스냅샷을 유지합니다 (어댑터 {ok_adapters}/"
                               f"{len(collected['adapters'])} 성공)")
            if failed:
                kinds = ", ".join(f"{a['id']}({a['error']})" for a in failed[:5])
                notices.append(f"갱신 실패 어댑터 {len(failed)}개: {kinds}")
                if collected.get("partial_info"):
                    notices.append(signals.partial_warning(collected["partial_info"]))
            elif collected.get("dropped_sources") and not collected.get("all_failed"):
                notices.append(f"부분 갱신 — 실패한 출처 {len(collected['dropped_sources'])}곳은 신선한 직전 데이터가 "
                               "없어 이번 스냅샷에서 빠졌습니다")
            for warning in collected.get("warnings") or []:
                if "차이" in warning or "제외" in warning or "부분 갱신" in warning:
                    notices.append(warning)

    if dry_run:
        # 드라이런은 아무것도 저장하지 않았다 — 기존 파일 상태만 정직하게 덧붙인다.
        view = _existing_view(out_dir, now, env, registry=registry, check_registry=True)
        if view.get("mismatch"):
            notices.append(f"{view['mismatch']} — 기존 파일은 보존하고 쓰지 않습니다")
        elif view["valid"] and view["usable"] > 0:
            notices.append(f"기존 운영 스냅샷은 그대로입니다 — 신선 {view['usable']}건 (변경 0)")
        elif view["exists"]:
            notices.append("기존 운영 스냅샷은 그대로입니다 (검증 실패 또는 오래됨 — 변경 0)")
        else:
            notices.append("기존 운영 스냅샷 없음 — 변경 0")
        if check_briefing:
            result["briefing"] = briefing_signals(result, out_dir=out_dir, now=now, env=env, registry=registry,
                                                   check_registry=True)
        return result
    view = _existing_view(out_dir, now, env, registry=registry, check_registry=True)
    if result["written"]:
        try:
            result["usable"] = len(signals.usable_signals(result["snapshot"], now=now, env=env))
        except signals.SignalError:
            result["usable"] = 0
        result["ok"] = True
    elif view["valid"] and view["usable"] > 0:
        result["existing_used"] = True
        result["usable"] = view["usable"]
        result["snapshot"] = view["snapshot"]
        result["ok"] = True
        notices.append(f"기존 시그널 스냅샷 사용 — 신선 {view['usable']}건 "
                       f"(갱신 시각 {str(view['snapshot'].get('generated_at'))[:16].replace('T', ' ')})")
    elif view["valid"]:
        notices.append(f"시그널이 오래됐거나 없어요 — 신선 0건(오래됨 {view['stale']}건). 브리핑은 '오래됨' 안내와 함께 계속합니다")
    elif view.get("mismatch"):
        notices.append(f"{view['mismatch']} — 기존 파일은 보존하고 브리핑에는 쓰지 않습니다")
    elif view["exists"]:
        notices.append(f"기존 시그널 스냅샷이 검증을 통과하지 못했어요 — 쓰지 않고 브리핑을 계속합니다 ({view['error']})")
    else:
        notices.append("시그널 미수집 — 스냅샷이 없어 브리핑에서 시그널 절을 비웁니다")
    if check_briefing:
        result["briefing"] = briefing_signals(result, out_dir=out_dir, now=now, env=env, registry=registry,
                                               check_registry=True)
    return result


def briefing_signals(refresh: dict, *, out_dir: Path | str, now: datetime, env, registry=None,
                     check_registry: bool = False) -> dict:
    """refresh_before_brief 결과 → 브리핑(build_digest/build_weekly)에 넘길 (signals, signals_error, notice).

    신선한 스냅샷이 있으면 그것을, 없으면 None + 솔직한 안내 문구를 돌려준다(숫자를 지어내지 않는다).
    """
    env = dict(os.environ) if env is None else dict(env)
    view = _existing_view(Path(out_dir), now, env, registry=registry,
                          check_registry=check_registry or registry is not None)
    if view.get("mismatch"):
        return {"signals": None, "signals_error": view["mismatch"], "notice": None, "usable": 0}
    if view["valid"] and view["usable"] > 0:
        return {"signals": view["snapshot"], "signals_error": None, "notice": None, "usable": view["usable"]}
    if view["valid"]:
        return {"signals": None, "signals_error": None,
                "notice": f"시그널 오래됨({view['stale']}건) — 다시 수집이 필요해요", "usable": 0}
    if view["exists"]:
        return {"signals": None, "signals_error": view["error"] or "검증 실패", "notice": None, "usable": 0}
    return {"signals": None, "signals_error": None, "notice": "시그널 미수집", "usable": 0}


def render_refresh(result: dict) -> str:
    """--refresh-before-brief 사람용 요약(외부 호출 0 · 비밀값 없음)."""
    mark = {"refreshed": "갱신 완료", "disabled": "꺼짐", "registry_error": "레지스트리 오류",
            "refresh_failed": "갱신 실패", "refresh_empty": "새 값 없음", "failed": "실패",
            "dry_run": "드라이런(저장 0)"}.get(result.get("status"), result.get("status"))
    lines = [f"시그널 브리핑 직전 재수집: {mark} · 브리핑 사용 가능 {result.get('usable', 0)}건"
             + (" (기존 스냅샷)" if result.get("existing_used") else "")]
    for notice in result.get("notices") or []:
        lines.append(f"- ℹ {notice}")
    adapters = result.get("adapters") or []
    if adapters:
        lines.append("- 어댑터:")
        for item in adapters:
            state = "성공" if item["ok"] else f"실패({item['error']})"
            extra = " · 변경 없음(304)" if item.get("status") == "not_modified" else ""
            lines.append(f"  · [{item['id']}] {item['template']} — {state}{extra} · 항목 {item['items']} · 시도 {item['attempts']}")
    lines.append("- 외부 요청은 허용 도메인 공개 https 피드만 · 유료 호출 0회 · 실패해도 브리핑은 계속됩니다")
    return "\n".join(lines)
