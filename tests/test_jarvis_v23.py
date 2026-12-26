"""v23 — 실전 라이브 시그널 어댑터 레지스트리 · 다중 출처 스프레드 · 브리핑 직전 재수집 테스트.

- 다중 출처 환율 스프레드(min/max/spread_pct/conflict) 기록·검증·경고 · 같은 출처 모순은 기존대로 격리
- 레지스트리 엄격 검증(허용 도메인·https·키 화이트리스트·어댑터 수·리다이렉트 가드)
- 템플릿 4종(fx_json · rss · bill_status · json_feed)
- ETag / Last-Modified 조건부 요청 · 304 캐시 · 429/5xx 백오프 · 회로 차단기 재사용
- 오프라인 픽스처 모드(외부 요청 0)
- refresh_before_brief: 성공/실패/타임아웃/429 모두 브리핑을 죽이지 않고 솔직하게 안내
- Daemon AUTO_REFRESH_SIGNALS 기본 OFF · 켜도 실패에 틱이 죽지 않는다
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from debate import weekly_brief, daily_digest, signals, signals_live
from debate.jarvis import Daemon, Demo

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 26, 18, 20, tzinfo=KST)
REPO = Path(__file__).resolve().parents[1]
ENV0 = {"SIGNALS_ENABLED": "0", "ALLOW_PAID_API": "0"}
ENV_LIVE = {"SIGNALS_ENABLED": "1", "ALLOW_PAID_API": "0"}
FX_A_URL = "https://fx.example.com/usd.json"
FX_B_URL = "https://fx.example.com/usd-b.json"


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _fx_item(value, observed, *, source, url="https://example.com/fx/usd", pair="USD/KRW"):
    return {"type": "fx", "pair": pair, "value": value, "observed_at": _iso(observed),
            "source": source, "url": url}


def _registry(adapters=None, *, domains=None, limits=None):
    data = {
        "schema": 1,
        "allowed_domains": domains if domains is not None else ["example.com"],
        "adapters": adapters if adapters is not None else [
            {"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
             "source": "환율 출처 A", "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
        ],
    }
    if limits:
        data["limits"] = limits
    return data


def _write_yaml(path: Path, data) -> Path:
    import yaml

    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf8")
    return path


# ── 다중 출처 스프레드 ────────────────────────────────────────────────────────
def _spread_snap():
    items = [
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 출처 A", url="https://example.com/a"),
        _fx_item(1339.40, NOW - timedelta(minutes=20), source="환율 출처 B", url="https://example.com/b"),
    ]
    return signals.build_snapshot([("다중 출처", items)], now=NOW, env=ENV0)


def _spread_collect():
    items = [
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 출처 A", url="https://example.com/a"),
        _fx_item(1339.40, NOW - timedelta(minutes=20), source="환율 출처 B", url="https://example.com/b"),
    ]
    return signals.collect_payloads([("다중 출처", items)], now=NOW, env=ENV0)


def test_multi_source_fx_spread_recorded_and_warns():
    snap = _spread_snap()
    assert len(snap["signals"]) == 1                       # 거짓 모순으로 버리지 않는다
    rec = snap["signals"][0]
    spread = rec["spread"]
    assert spread["min"] == 1332.78 and spread["max"] == 1339.40
    assert spread["sources"] == 2
    assert spread["min_source"] == "환율 출처 A" and spread["max_source"] == "환율 출처 B"
    assert spread["spread_pct"] == round((1339.40 - 1332.78) / 1332.78 * 100, 3)
    assert spread["threshold_pct"] == 0.3 and spread["conflict"] is True
    assert rec["value"] == 1339.40 and rec["source"] == "환율 출처 B"   # 최신 관측값 유지
    assert any("출처 2곳" in w and "0.497%" in w for w in _spread_collect()["_warnings"])
    summary = signals.validate_signals(snap, now=NOW, env=ENV0)
    assert summary["fresh"] == 1
    assert any("0.497%" in w for w in summary["warnings"])
    assert "출처 2곳 차이" in signals.render_signal_line(rec)
    # 브리핑 시그널 절에도 경고가 실린다
    block = daily_digest.signal_lines(snap, NOW, env=ENV0)
    assert any("출처 2곳" in line and "0.497%" in line for line in block["lines"])
    assert any("출처 간 차이" in w for w in block["warnings"])
    # usable_signals 는 경고를 내지 않고 레코드를 그대로 쓴다
    assert len(signals.usable_signals(snap, now=NOW, env=ENV0)) == 1


def test_small_spread_within_threshold_has_no_conflict_or_warning():
    items = [_fx_item(1332.78, NOW - timedelta(hours=1), source="A"),
             _fx_item(1333.50, NOW - timedelta(minutes=10), source="B")]
    snap = signals.build_snapshot([("x", items)], now=NOW, env=ENV0)
    rec = snap["signals"][0]
    assert rec["spread"]["spread_pct"] == round((1333.50 - 1332.78) / 1332.78 * 100, 3)
    assert rec["spread"]["conflict"] is False
    assert signals.spread_warning(rec) is None
    assert not any("출처" in w for w in signals.validate_signals(snap, now=NOW, env=ENV0)["warnings"])


def test_threshold_env_override_and_invalid_value():
    items = [_fx_item(1332.78, NOW - timedelta(hours=1), source="A"),
             _fx_item(1333.50, NOW - timedelta(minutes=10), source="B")]
    snap = signals.build_snapshot([("x", items)], now=NOW, env={**ENV0, "SIGNALS_FX_SPREAD_WARN_PCT": "0.05"})
    assert snap["signals"][0]["spread"]["threshold_pct"] == 0.05
    assert snap["signals"][0]["spread"]["conflict"] is True
    with pytest.raises(signals.SignalError, match="SIGNALS_FX_SPREAD_WARN_PCT"):
        signals.load_config({"SIGNALS_FX_SPREAD_WARN_PCT": "0"})
    with pytest.raises(signals.SignalError, match="SIGNALS_FX_SPREAD_WARN_PCT"):
        signals.load_config({"SIGNALS_FX_SPREAD_WARN_PCT": "many"})


def test_single_source_has_no_spread_and_old_snapshot_still_valid():
    single = signals.build_snapshot([("x", [_fx_item(1455.0, NOW - timedelta(hours=1), source="A")])],
                                    now=NOW, env=ENV0)
    assert "spread" not in single["signals"][0]
    assert signals.validate_signals(single, now=NOW, env=ENV0)["fresh"] == 1


def test_same_time_contradiction_still_quarantined_but_timed_spread_recorded():
    # 같은 시각(5분 창)에 0.5% 넘게 다르면 출처와 무관하게 기존대로 모순 격리(v20 동작 유지)
    items = [_fx_item(1332.78, NOW - timedelta(minutes=1), source="A", url="https://example.com/1"),
             _fx_item(1345.00, NOW, source="B", url="https://example.com/2")]
    snap = signals.build_snapshot([("x", items)], now=NOW, env=ENV0)
    assert snap["signals"] == []
    assert sorted(q["reason"] for q in snap["quarantined"]) == ["contradictory", "contradictory"]
    # 시각이 다른 여러 출처의 차이는 격리하지 않고 스프레드로 남긴다(주말·갱신 시차)
    timed = [_fx_item(1332.78, NOW - timedelta(hours=10), source="A", url="https://example.com/1"),
             _fx_item(1339.40, NOW - timedelta(minutes=20), source="B", url="https://example.com/2")]
    snap2 = signals.build_snapshot([("x", timed)], now=NOW, env=ENV0)
    assert len(snap2["signals"]) == 1
    assert snap2["signals"][0]["spread"]["conflict"] is True
    assert snap2["signals"][0]["spread"]["sources"] == 2


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(min=1330.0),
    lambda s: s.update(spread_pct=9.9),
    lambda s: s.update(conflict=False),
    lambda s: s.update(threshold_pct=0.5),
    lambda s: s.update(sources=1),
    lambda s: s.update(sources=True),
    lambda s: s.update(max_source=""),
    lambda s: s.pop("max_source"),
    lambda s: s.update(extra=1),
])
def test_spread_tampering_rejected(mutate):
    snap = json.loads(json.dumps(_spread_snap()))
    mutate(snap["signals"][0]["spread"])
    with pytest.raises(signals.SignalError):
        signals.validate_signals(snap, now=NOW, env=ENV0)


def test_spread_value_out_of_range_and_news_spread_rejected():
    snap = json.loads(json.dumps(_spread_snap()))
    snap["signals"][0]["value"] = 1330.0
    with pytest.raises(signals.SignalError, match="min~max"):
        signals.validate_signals(snap, now=NOW, env=ENV0)
    snap2 = signals.build_snapshot([("x", [{"type": "news", "title": "ASML EUV 수출통제", "url": "https://example.com/n",
                                             "published_at": _iso(NOW - timedelta(hours=1)), "observed_at": _iso(NOW),
                                             "source": "wire"}])], now=NOW, env=ENV0)
    snap2["signals"][0]["spread"] = None                   # null 은 허용하지 않는다(news)
    with pytest.raises(signals.SignalError, match="spread"):
        signals.validate_signals(snap2, now=NOW, env=ENV0)


# ── 레지스트리 검증 ───────────────────────────────────────────────────────────
def test_default_registry_yaml_is_valid():
    registry = signals_live.load_registry(REPO / "config" / "signals.yaml")
    assert registry["schema"] == 1
    assert {a["template"] for a in registry["adapters"]} == {"fx_json", "rss", "bill_status"}
    assert any(a["id"] == "fx-usd-krw-a" for a in registry["adapters"])


@pytest.mark.parametrize("adapter,domains", [
    ({"id": "a1", "template": "rss", "url": "http://fx.example.com/rss", "source": "s"}, ["example.com"]),
    ({"id": "a1", "template": "rss", "url": "https://evil.test/rss", "source": "s"}, ["example.com"]),
    ({"id": "a1", "template": "rss", "url": "https://fx.example.com/rss?token=abc", "source": "s"}, ["example.com"]),
    ({"id": "a1", "template": "rss", "url": "https://127.0.0.1/rss", "source": "s"}, ["example.com"]),
    ({"id": "a1", "template": "rss", "url": "https://fx.example.com/rss", "source": ""}, ["example.com"]),
    ({"id": "A BAD", "template": "rss", "url": "https://fx.example.com/rss", "source": "s"}, ["example.com"]),
    ({"id": "a1", "template": "html", "url": "https://fx.example.com/rss", "source": "s"}, ["example.com"]),
    ({"id": "a1", "template": "rss", "url": "https://fx.example.com/rss", "source": "s", "extra": 1}, ["example.com"]),
    ({"id": "a1", "template": "fx_json", "url": "https://fx.example.com/usd", "source": "s", "pair": "EUR/USD"},
     ["example.com"]),
    ({"id": "a1", "template": "fx_json", "url": "https://fx.example.com/usd", "source": "s", "pair": "USD/KRW",
      "unit": "USD/100JPY"}, ["example.com"]),
    ({"id": "a1", "template": "fx_json", "url": "https://fx.example.com/usd", "source": "s", "pair": "USD/KRW",
      "time_format": "epoch"}, ["example.com"]),
    ({"id": "a1", "template": "json_feed", "url": "https://fx.example.com/usd", "source": "s",
      "defaults": {"bogus": 1}}, ["example.com"]),
    ({"id": "a1", "template": "rss", "url": "https://fx.example.com/rss", "source": "s",
      "allowed_domains": ["bad domain"]}, ["example.com"]),
])
def test_registry_rejects_unsafe_or_invalid_adapters(tmp_path, adapter, domains):
    path = _write_yaml(tmp_path / "r.yaml", _registry([adapter], domains=domains))
    with pytest.raises(signals_live.RegistryError):
        signals_live.load_registry(path)


def test_registry_rejects_duplicates_unknown_keys_and_too_many(tmp_path):
    same = {"id": "dup", "template": "rss", "url": "https://fx.example.com/rss", "source": "s"}
    with pytest.raises(signals_live.RegistryError, match="중복"):
        signals_live.load_registry(_write_yaml(tmp_path / "d.yaml", _registry([same, dict(same)])))
    data = _registry()
    data["bogus"] = 1
    with pytest.raises(signals_live.RegistryError, match="알 수 없는 키"):
        signals_live.load_registry(_write_yaml(tmp_path / "u.yaml", data))
    many = [{"id": f"a{i}", "template": "rss", "url": f"https://fx.example.com/{i}", "source": "s"} for i in range(11)]
    with pytest.raises(signals_live.RegistryError, match="최대"):
        signals_live.load_registry(_write_yaml(tmp_path / "m.yaml", _registry(many)))
    with pytest.raises(signals_live.RegistryError, match="limits"):
        signals_live.load_registry(_write_yaml(tmp_path / "l.yaml", _registry(limits={"timeout_s": 999})))
    with pytest.raises(signals_live.RegistryError, match="schema"):
        bad = _registry()
        bad["schema"] = 2
        signals_live.load_registry(_write_yaml(tmp_path / "s.yaml", bad))
    with pytest.raises(signals_live.RegistryError, match="allowed_domains"):
        signals_live.load_registry(_write_yaml(tmp_path / "n.yaml", _registry(domains=[])))
    with pytest.raises(signals_live.RegistryError, match="레지스트리"):
        signals_live.load_registry(tmp_path / "missing.yaml")


def test_registry_subdomain_allowlist_and_disabled_adapter(tmp_path):
    adapters = [
        {"id": "sub", "template": "rss", "url": "https://news.fx.example.com/rss", "source": "s"},
        {"id": "other", "template": "rss", "url": "https://data.other.org/rss", "source": "s",
         "allowed_domains": ["other.org"]},
        {"id": "off", "template": "rss", "url": "http://not-valid", "source": "s", "enabled": False},
    ]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    assert [a["id"] for a in registry["adapters"]] == ["sub", "other"]      # 꺼진 어댑터는 검증 없이 건너뜀
    assert signals_live.domain_allowed("news.fx.example.com", registry["adapters"][0]["domains"])
    assert not signals_live.domain_allowed("notexample.com", ["example.com"])
    assert signals_live.domain_allowed("example.com", ["example.com"])


# ── 템플릿 ────────────────────────────────────────────────────────────────────
def test_templates_fx_rss_bill_and_json_feed(tmp_path):
    adapters = [
        {"id": "fx-iso", "template": "fx_json", "url": "https://fx.example.com/a.json", "source": "환율 A",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at", "time_format": "iso", "unit": "원"},
        {"id": "fx-unix", "template": "fx_json", "url": "https://fx.example.com/b.json", "source": "환율 B",
         "pair": "USD/KRW", "rate_field": "rates.KRW", "time_field": "ts", "time_format": "unix", "unit": "원"},
        {"id": "news-rss", "template": "rss", "url": "https://news.example.com/rss.xml", "source": "뉴스 RSS"},
        {"id": "bill", "template": "bill_status", "url": "https://policy.example.com/bills.json", "source": "법안 상태",
         "items_path": "items", "title_field": "title", "status_field": "status", "date_field": "status_date",
         "url_field": "url"},
        {"id": "feed-json", "template": "json_feed", "url": "https://feed.example.com/signals.json", "source": "피드",
         "defaults": {"category": "news"}},
    ]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    ts = int((NOW - timedelta(minutes=15)).timestamp())
    (fixtures / "fx-iso.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=40))}))
    (fixtures / "fx-unix.json").write_text(json.dumps({"rates": {"KRW": 1339.40}, "ts": ts}))
    (fixtures / "news-rss.xml").write_text(
        "<?xml version='1.0' encoding='utf-8'?><rss version='2.0'><channel><title>t</title>"
        "<item><title>ASML EUV 수출통제 새 규정</title><link>https://news.example.com/1</link>"
        "<pubDate>Sat, 26 Dec 2026 08:00:00 GMT</pubDate></item></channel></rss>", encoding="utf8")
    (fixtures / "bill.json").write_text(json.dumps({"items": [
        {"title": "반도체 수출통제 법안 S.6088", "status": "Presented to President", "status_date": "2026-12-25",
         "url": "https://policy.example.com/bill/1"}]}))
    (fixtures / "feed-json.json").write_text(json.dumps({"observed_at": _iso(NOW - timedelta(minutes=5)),
                                                        "items": [{"title": "SK하이닉스 HBM 증설",
                                                                   "url": "https://feed.example.com/1",
                                                                   "published_at": _iso(NOW - timedelta(hours=2))}]}))
    out = tmp_path / "snap"
    result = signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV0, fixture_dir=fixtures)
    assert result["written"] is True and result["all_failed"] is False
    assert all(a["ok"] for a in result["adapters"])
    snap = result["snapshot"]
    ids = {r["id"]: r for r in snap["signals"]}
    assert ids["fx:usd_krw"]["spread"]["min"] == 1332.78 and ids["fx:usd_krw"]["spread"]["max"] == 1339.40
    assert ids["fx:usd_krw"]["spread"]["conflict"] is True
    assert any(r["category"] == "news" and "ASML" in (r["title"] or "") for r in snap["signals"])
    assert any(r["category"] == "news" and "반도체 수출통제 법안 S.6088 — Presented to President" in (r["title"] or "")
               and r["published_at"].startswith("2026-12-25") for r in snap["signals"])
    assert any(r["category"] == "news" and "SK하이닉스 HBM 증설" in (r["title"] or "")
               and r["source"] == "피드" for r in snap["signals"])
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    signals.validate_signals(saved, now=NOW, env=ENV0)
    assert (out / "signals.json").stat().st_mode & 0o777 == 0o600
    # 픽스처 모드도 마지막 성공 항목 캐시를 남긴다(실패한 출처 복구용) — 외부 호출 0 · etag 없음
    fixture_cache = json.loads((out / signals_live.CACHE_NAME).read_text(encoding="utf8"))
    assert fixture_cache["adapters"] and all(e.get("etag") is None for e in fixture_cache["adapters"].values())


def test_fixture_missing_and_all_failed_keeps_existing_snapshot(tmp_path):
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry()))
    out = tmp_path / "snap"
    ok = signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV0, fixture_dir=tmp_path / "fixtures_ok"
                                       if False else _mk_fixture(tmp_path, "fx-a", {"rate": 1332.78, "updated_at": _iso(NOW)}))
    assert ok["written"] is True
    before = (out / "signals.json").read_text(encoding="utf8")
    empty = tmp_path / "fixtures_empty"
    empty.mkdir()
    failed = signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV0, fixture_dir=empty)
    assert failed["written"] is False and failed["all_failed"] is True
    assert failed["adapters"][0]["error"] == "fixture_missing"
    assert (out / "signals.json").read_text(encoding="utf8") == before


def _mk_fixture(tmp_path, adapter_id, payload):
    d = tmp_path / f"fixtures_{adapter_id}"
    d.mkdir(exist_ok=True)
    (d / f"{adapter_id}.json").write_text(json.dumps(payload), encoding="utf8")
    return d


# ── PublicFetcher: 조건부 요청 · 가드 · 회로 ─────────────────────────────────
class _StubHTTP:
    """4인자 http_get — 조건부 헤더까지 기록한다."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, timeout_s, max_bytes, extra_headers):
        self.calls.append({"url": url, "headers": dict(extra_headers or {})})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _resp(body=b"{}", status=200, ctype="application/json", headers=None):
    return status, {"content-type": ctype, **(headers or {})}, body


def _fetcher(http_get, **kwargs):
    kwargs.setdefault("resolver", lambda _h: ["93.184.216.34"])
    kwargs.setdefault("sleep", lambda _s: None)
    kwargs.setdefault("min_interval_s", 0.0)
    return signals.PublicFetcher(http_get=http_get, **kwargs)


def test_conditional_request_etag_last_modified_and_304_cache(tmp_path):
    adapters = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                 "source": "환율 A", "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    out = tmp_path / "snap"
    body = json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=5))}).encode()
    http = _StubHTTP([_resp(body=body, headers={"etag": '"v1"', "last-modified": "Sat, 26 Dec 2026 08:00:00 GMT"})])
    fetcher = _fetcher(http)
    first = signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV_LIVE, fetcher=fetcher)
    assert first["written"] is True and first["adapters"][0]["status"] == "ok"
    assert http.calls[0]["headers"] == {}
    cache = json.loads((out / signals_live.CACHE_NAME).read_text(encoding="utf8"))
    entry = cache["adapters"]["fx-a"]
    assert entry["etag"] == '"v1"' and entry["last_modified"].startswith("Sat, 26 Dec") and len(entry["items"]) == 1
    assert (out / signals_live.CACHE_NAME).stat().st_mode & 0o777 == 0o600
    # 두 번째 수집: 같은 주소라 If-None-Match·If-Modified-Since 를 보내고 304 → 캐시 항목으로 스냅샷
    http2 = _StubHTTP([_resp(status=304, body=b"", headers={"etag": '"v1"'})])
    second = signals_live.collect_registry(registry, out_dir=out, now=NOW + timedelta(minutes=10), env=ENV_LIVE,
                                          fetcher=_fetcher(http2))
    assert http2.calls[0]["headers"] == {"if-none-match": '"v1"', "if-modified-since": "Sat, 26 Dec 2026 08:00:00 GMT"}
    assert second["adapters"][0]["status"] == "not_modified" and second["adapters"][0]["ok"] is True
    assert second["written"] is True and second["snapshot"]["signals"][0]["value"] == 1332.78
    # 캐시 없이 304 → 실패(not_modified_no_cache) · 조용히 넘기지 않는다
    out2 = tmp_path / "snap2"
    http3 = _StubHTTP([_resp(status=304, body=b"")])
    fetcher3 = _fetcher(http3)
    fetcher3.fetch("https://fx.example.com/usd.json", now=NOW, etag='"x"')
    # 직접 fetch: 304 + 캐시 없음은 캐시 단계에서 처리하므로 첫 요청은 etag 없이 보낸다
    http4 = _StubHTTP([_resp(status=304, body=b"")])
    res4 = signals_live.collect_registry(registry, out_dir=out2, now=NOW, env=ENV_LIVE, fetcher=_fetcher(http4))
    assert res4["adapters"][0]["ok"] is False and res4["adapters"][0]["error"] in ("http_error", "not_modified_no_cache")


def test_stale_304_cache_not_written_and_refresh_reports_stale(tmp_path):
    adapters = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                 "source": "환율 A", "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    out = tmp_path / "snap"
    body = json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}).encode()
    signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV_LIVE,
                                  fetcher=_fetcher(_StubHTTP([_resp(body=body, headers={"etag": '"v1"'})])))
    before = (out / "signals.json").read_text(encoding="utf8")
    later = NOW + timedelta(hours=30)                      # 캐시된 관측 시각이 24시간을 넘어 오래됨
    res = signals_live.refresh_before_brief(registry_path=tmp_path / "r.yaml", out_dir=out, now=later, env=ENV_LIVE,
                                            fetcher=_fetcher(_StubHTTP([_resp(status=304, body=b"")])))
    assert res["written"] is False and res["ok"] is False
    assert any("오래됐" in n for n in res["notices"])
    assert (out / "signals.json").read_text(encoding="utf8") == before      # 기존 스냅샷 보존


def test_redirect_to_non_allowlisted_host_is_blocked(tmp_path):
    adapters = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                 "source": "환율 A", "pair": "USD/KRW"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    http = _StubHTTP([_resp(status=302, headers={"location": "https://evil.test/x.json"})])
    res = signals_live.collect_registry(registry, out_dir=tmp_path / "snap", now=NOW, env=ENV_LIVE, fetcher=_fetcher(http))
    assert res["adapters"][0]["error"] == "domain_not_allowed" and res["written"] is False
    assert http.calls[0]["url"] == "https://fx.example.com/usd.json"        # evil.test 로는 요청을 보내지 않는다


def test_429_backoff_timeout_and_breaker_reuse(tmp_path):
    adapters = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                 "source": "환율 A", "pair": "USD/KRW"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters, limits={
        "timeout_s": 1, "max_attempts": 2, "backoff_s": 0.5, "max_backoff_s": 2})))
    sleeps = []
    body = json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}).encode()
    # 429 → 대기 후 성공
    http = _StubHTTP([_resp(status=429, headers={"retry-after": "1"}), _resp(body=body, headers={"etag": '"e"'})])
    res = signals_live.collect_registry(registry, out_dir=tmp_path / "s1", now=NOW, env=ENV_LIVE,
                                        fetcher=_fetcher(http, sleep=sleeps.append, backoff_s=0.5, max_attempts=2))
    assert res["written"] is True and res["adapters"][0]["attempts"] == 2 and sleeps and sleeps[0] >= 0.5
    # 타임아웃 2회 → 실패(timeout) · 기존 파일 없음 · 브리핑 훅은 예외 없이 안내
    class _AlwaysSlow:
        def __call__(self, url, timeout_s, max_bytes, extra_headers):
            raise TimeoutError("slow")

    http2 = _AlwaysSlow()
    res2 = signals_live.refresh_before_brief(registry_path=tmp_path / "r.yaml", out_dir=tmp_path / "s2", now=NOW,
                                             env=ENV_LIVE, fetcher=_fetcher(http2, sleep=lambda _s: None))
    assert res2["status"] == "refresh_failed" and res2["ok"] is False
    assert any("미수집" in n for n in res2["notices"])
    assert any(a["error"] == "timeout" for a in res2["adapters"])
    # 회로 차단기 재사용 — 500 반복으로 회로가 열리면 다음 수집은 요청 없이 circuit_open
    breaker_path = tmp_path / "state" / "breaker.json"
    breaker_path.parent.mkdir(parents=True, exist_ok=True)
    calls = []

    def always_500(url, timeout_s, max_bytes, extra_headers):
        calls.append(url)
        return _resp(status=500)

    fetcher = _fetcher(always_500, breaker_path=breaker_path, max_attempts=1)
    for i in range(3):
        signals_live.collect_registry(registry, out_dir=tmp_path / f"b{i}", now=NOW, env=ENV_LIVE, fetcher=fetcher)
    before_calls = len(calls)
    res3 = signals_live.collect_registry(registry, out_dir=tmp_path / "b3", now=NOW, env=ENV_LIVE, fetcher=fetcher)
    assert res3["adapters"][0]["error"] == "circuit_open"
    assert len(calls) == before_calls                       # 회로 열림 뒤에는 요청하지 않는다


# ── refresh_before_brief ─────────────────────────────────────────────────────
def test_refresh_requires_signals_enabled_and_never_raises(tmp_path):
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry())
    out = tmp_path / "snap"
    res = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0)
    assert res["status"] == "disabled" and res["adapters"] == [] and res["ok"] is False
    assert any("SIGNALS_ENABLED" in n for n in res["notices"])
    missing = signals_live.refresh_before_brief(tmp_path / "nope.yaml", out, now=NOW, env=ENV0)
    assert missing["status"] == "registry_error" and missing["notices"]
    broken = tmp_path / "broken.yaml"
    broken.write_text("schema: [oops", encoding="utf8")
    res_broken = signals_live.refresh_before_brief(broken, out, now=NOW, env=ENV0)
    assert res_broken["status"] == "registry_error" and "예외" not in json.dumps(res_broken, ensure_ascii=False)


def test_refresh_success_then_failure_falls_back_to_fresh_existing(tmp_path):
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry())
    out = tmp_path / "snap"
    fixture = _mk_fixture(tmp_path, "fx-a", {"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=30))})
    ok = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0, fixture_dir=fixture, check_briefing=True)
    assert ok["ok"] is True and ok["status"] == "refreshed" and ok["written"] is True and ok["usable"] == 1
    assert ok["briefing"]["signals"] is not None and ok["briefing"]["usable"] == 1
    before = (out / "signals.json").read_text(encoding="utf8")
    # 다음 주기: 레지스트리는 그대로인데 픽스처가 사라짐 → 실패해도 기존 신선 스냅샷 사용
    empty = tmp_path / "empty_fixtures"
    empty.mkdir()
    later = NOW + timedelta(minutes=20)
    fallback = signals_live.refresh_before_brief(registry_path, out, now=later, env=ENV0, fixture_dir=empty,
                                                 check_briefing=True)
    assert fallback["written"] is False and fallback["existing_used"] is True and fallback["ok"] is True
    assert any("기존 시그널 스냅샷 사용" in n for n in fallback["notices"])
    assert fallback["briefing"]["signals"] is not None
    assert (out / "signals.json").read_text(encoding="utf8") == before
    text = signals_live.render_refresh(fallback)
    assert "기존 스냅샷" in text and "갱신 실패" in text and "유료 호출 0회" in text


def test_refresh_briefing_view_honest_when_none_or_stale(tmp_path):
    out = tmp_path / "snap"
    none = signals_live.refresh_before_brief(tmp_path / "missing.yaml", out, now=NOW, env=ENV0)
    assert any("미수집" in n for n in none["notices"])
    stale_snap = signals.build_snapshot([("x", [_fx_item(1455.0, NOW - timedelta(hours=30), source="A")])],
                                        now=NOW - timedelta(hours=30), env=ENV0)
    out.mkdir()
    signals.write_snapshot(stale_snap, out)
    res = signals_live.refresh_before_brief(tmp_path / "missing.yaml", out, now=NOW + timedelta(hours=30),
                                            env=ENV0, check_briefing=True)
    assert res["ok"] is False and any("오래됐" in n for n in res["notices"])
    assert res["briefing"]["signals"] is None and "오래됨" in res["briefing"]["notice"]


def test_refresh_cli_offline_fixture_exit_zero(tmp_path):
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry())
    fixture = _mk_fixture(tmp_path, "fx-a", {"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=10))})
    out = tmp_path / "snap"
    cmd = [sys.executable, "-m", "debate.jarvis", "--refresh-before-brief", "--signals-registry", str(registry_path),
           "--signals-fixture-dir", str(fixture), "--signals-out", str(out), "--signals-now", _iso(NOW)]
    proc = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    assert proc.returncode == 0, proc.stderr
    assert "갱신 완료" in proc.stdout and "유료 호출 0회" in proc.stdout
    assert (out / "signals.json").is_file()
    # 레지스트리가 없어도 종료 코드 0 과 솔직한 안내(브리핑을 죽이지 않는다)
    cmd2 = [sys.executable, "-m", "debate.jarvis", "--refresh-before-brief", "--signals-registry",
            str(tmp_path / "nope.yaml"), "--signals-out", str(tmp_path / "snap2"), "--signals-now", _iso(NOW)]
    proc2 = subprocess.run(cmd2, cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    assert proc2.returncode == 0 and "레지스트리 오류" in proc2.stdout


# ── Daemon 훅 ────────────────────────────────────────────────────────────────
class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class _RecWeb:
    def __init__(self):
        self.posts = []

    async def _call(self, method, params):
        if method == "conversations.history":
            return {"ok": True, "messages": [], "has_more": False, "response_metadata": {"next_cursor": ""}}
        raise AssertionError(method)

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None, blocks=None):
        self.posts.append({"text": text, "blocks": blocks, "channel": channel})
        return {"ok": True, "ts": f"{1000 + len(self.posts)}.000100"}


class _Calendar:
    def __init__(self, rows):
        self.rows = rows

    async def events(self, start, end):
        return self.rows


def _d_env(**extra):
    env = {"OLDEST": "0", "WATCH_SLACK": "0", "WATCH_CALENDAR": "1", "WATCH_GMAIL": "0",
           "EXECUTION_MODE": "local", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
           "DIGEST_BRIEFING": "1", "BRIEFING_MINUTES": "60", "ALLOW_PAID_API": "0",
           "SIGNALS_ENABLED": "0", "BOT_COMMANDS_ENABLED": "0", "AUTO_REFRESH_SIGNALS": "0"}
    env.update(extra)
    return env


async def test_daemon_auto_refresh_default_off_and_broken_registry_never_breaks_tick(tmp_path):
    now = datetime(2026, 12, 27, 19, 0, tzinfo=KST)
    rows = [{"summary": "나이트", "start": {"dateTime": _iso(datetime(2026, 12, 27, 8, 0, tzinfo=KST))},
             "end": {"dateTime": _iso(datetime(2026, 12, 28, 9, 0, tzinfo=KST))}}]
    web = _RecWeb()
    app = Daemon(tmp_path / "a", web, Demo(), _d_env(), True, calendar_source=_Calendar(rows), clock=_Clock(now))
    await app.tick()
    assert app.signals_refresh is None                       # 기본 OFF — 재수집 훅을 부르지 않는다

    web2 = _RecWeb()
    app2 = Daemon(tmp_path / "b", web2, Demo(),
                  _d_env(AUTO_REFRESH_SIGNALS="1", SIGNALS_REGISTRY="nope/signals.yaml"),
                  True, calendar_source=_Calendar(rows), clock=_Clock(now))
    await app2.tick()
    assert app2.signals_refresh is not None and app2.signals_refresh["status"] == "registry_error"
    assert any(str(k).startswith("briefing:") for k in app2.state["done"])   # 브리핑은 정상 발송됐다
    assert web2.posts and "통합 브리핑" in "\n".join(p["text"] for p in web2.posts)
    # SIGNALS_ENABLED=0 이면 켜져 있어도 실네트워크로 나가지 않는다(disabled)
    app3 = Daemon(tmp_path / "c", _RecWeb(), Demo(),
                  _d_env(AUTO_REFRESH_SIGNALS="1", SIGNALS_REGISTRY=str(REPO / "config" / "signals.yaml")),
                  True, calendar_source=_Calendar(rows), clock=_Clock(now))
    await app3.tick()
    assert app3.signals_refresh["status"] == "disabled" and app3.signals_refresh["written"] is False


def test_refresh_notices_include_spread_warning(tmp_path):
    adapters = [
        {"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/a.json", "source": "환율 A",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-b", "template": "fx_json", "url": "https://fx.example.com/b.json", "source": "환율 B",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
    ]
    path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(hours=10))}))
    (fixtures / "fx-b.json").write_text(json.dumps({"rate": 1339.40, "updated_at": _iso(NOW - timedelta(minutes=20))}))
    res = signals_live.refresh_before_brief(path, tmp_path / "snap", now=NOW, env=ENV0, fixture_dir=fixtures)
    assert res["written"] is True and res["usable"] == 1
    assert any("출처 2곳" in n and "0.497%" in n for n in res["notices"])
    saved = json.loads((tmp_path / "snap" / "signals.json").read_text(encoding="utf8"))
    assert "_warnings" not in saved and saved["signals"][0]["spread"]["conflict"] is True


# ── v23 리뷰 1 보강 (아스트라 5건) ───────────────────────────────────────────────
def test_real_fetcher_construction_path_works_without_injected_fetcher(tmp_path, monkeypatch):
    """fetcher 를 주입하지 않는 실전 경로(기본 PublicFetcher 생성)에서 AttributeError 없이 동작해야 한다."""
    adapters = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                 "source": "환율 A", "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    body = json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}).encode()
    seen = []

    def fake_get(url, timeout_s, max_bytes, connect_ip, extra_headers=None):
        seen.append((url, connect_ip))
        return 200, {"content-type": "application/json"}, body

    monkeypatch.setattr(signals, "_default_http_get", fake_get)
    monkeypatch.setattr(signals, "_default_resolver", lambda host: ["93.184.216.34"])
    out = tmp_path / "snap"
    res = signals_live.collect_registry(
        registry, out_dir=out, now=NOW,
        env={**ENV_LIVE, "SIGNALS_BREAKER_PATH": str(tmp_path / "state" / "breaker.json")})
    assert res["written"] is True and res["adapters"][0]["status"] == "ok"
    assert seen and seen[0][1] == "93.184.216.34"
    assert (tmp_path / "state" / "breaker.json").parent.is_dir()
    # SIGNALS_BREAKER_PATH 를 안 주면 out_dir 상위 폴더의 breaker.json (state/snapshots → state/breaker.json)
    res2 = signals_live.collect_registry(registry, out_dir=tmp_path / "snap2", now=NOW, env=ENV_LIVE)
    assert res2["written"] is True


def test_dry_run_blocks_network_and_never_writes(tmp_path):
    adapters = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                 "source": "환율 A", "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"}]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    old = signals.build_snapshot([("x", [_fx_item(1300.0, NOW - timedelta(hours=1), source="옛")])], now=NOW, env=ENV0)
    signals.write_snapshot(old, out)
    before = (out / "signals.json").read_text(encoding="utf8")
    called = []

    class _Boom:
        def __call__(self, url, timeout_s, max_bytes, extra_headers):
            called.append(url)
            raise AssertionError("dry-run 에서 실네트워크를 부르면 안 됩니다")

    # 드라이런 + 픽스처 없음: SIGNALS_ENABLED=1 이어도 실네트워크를 쓰지 않고 아무것도 저장하지 않는다
    res = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV_LIVE, fetcher=_fetcher(_Boom()),
                                            dry_run=True)
    assert res["status"] == "dry_run" and res["written"] is False and called == []
    assert any("드라이런" in n for n in res["notices"])
    assert (out / "signals.json").read_text(encoding="utf8") == before
    # 드라이런 + 픽스처: 수집하되 signals.json·캐시 둘 다 쓰지 않는다
    fixture = _mk_fixture(tmp_path, "fx-a", {"rate": 1332.78, "updated_at": _iso(NOW)})
    files_before = sorted(p.name for p in out.iterdir())
    res2 = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV_LIVE, fixture_dir=fixture,
                                             dry_run=True)
    assert res2["status"] == "dry_run" and res2["written"] is False and res2["usable"] == 1
    assert (out / "signals.json").read_text(encoding="utf8") == before
    assert sorted(p.name for p in out.iterdir()) == files_before


def test_cli_fixture_mode_does_not_write_production_snapshot(tmp_path):
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry())
    fixture = _mk_fixture(tmp_path, "fx-a", {"rate": 1332.78, "updated_at": _iso(NOW)})
    prod = tmp_path / "state" / "snapshots"
    prod.mkdir(parents=True)
    sentinel = '{"sentinel": true}'
    (prod / "signals.json").write_text(sentinel, encoding="utf8")
    base = [sys.executable, "-m", "debate.jarvis", "--refresh-before-brief", "--signals-registry", str(registry_path),
            "--signals-fixture-dir", str(fixture), "--signals-now", _iso(NOW)]
    env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0",
           "DIGEST_SNAPSHOT_DIR": str(prod)}
    # --signals-out 없이 픽스처 모드 → 운영 signals.json 에 미저장
    proc = subprocess.run(base, cwd=tmp_path, capture_output=True, text=True, timeout=60, env=env)
    assert proc.returncode == 0, proc.stderr
    assert "운영 signals.json 에 저장하지 않았습니다" in proc.stdout
    assert (prod / "signals.json").read_text(encoding="utf8") == sentinel
    assert not (prod / signals_live.CACHE_NAME).exists()
    # --dry-run + --signals-out → 그 폴더에도 저장하지 않는다
    dry_out = tmp_path / "dry"
    proc2 = subprocess.run(base + ["--dry-run", "--signals-out", str(dry_out)], cwd=tmp_path, capture_output=True,
                           text=True, timeout=60, env=env)
    assert proc2.returncode == 0 and "드라이런" in proc2.stdout
    assert not (dry_out / "signals.json").exists()
    # --signals-out 을 명시하면 그 폴더에만 저장
    proc3 = subprocess.run(base + ["--signals-out", str(dry_out)], cwd=tmp_path, capture_output=True, text=True,
                           timeout=60, env=env)
    assert proc3.returncode == 0 and (dry_out / "signals.json").is_file()
    assert (prod / "signals.json").read_text(encoding="utf8") == sentinel


def test_cache_excludes_pii_items_and_binds_adapter_fingerprint(tmp_path):
    phone = "010-" + "1234-" + "5678"
    adapters = [{"id": "news-a", "template": "json_feed", "url": "https://news.example.com/feed.json", "source": "뉴스 피드"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    out = tmp_path / "snap"
    body = json.dumps({"observed_at": _iso(NOW - timedelta(minutes=5)), "items": [
        {"title": "ASML EUV 수출통제 소식", "url": "https://news.example.com/1",
         "published_at": _iso(NOW - timedelta(hours=1))},
        {"title": f"수출통제 문의 {phone}", "url": "https://news.example.com/2",
         "published_at": _iso(NOW - timedelta(hours=1))},
    ]}).encode()
    http = _StubHTTP([_resp(body=body, headers={"etag": '"n1"'})])
    res = signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV_LIVE, fetcher=_fetcher(http))
    assert res["written"] is True
    assert sorted(q["reason"] for q in res["snapshot"]["quarantined"]) == ["pii"]
    cache_text = (out / signals_live.CACHE_NAME).read_text(encoding="utf8")
    assert phone not in cache_text and "1234" not in cache_text      # 개인정보 항목은 캐시에 남지 않는다
    cache = json.loads(cache_text)
    entry = cache["adapters"]["news-a"]
    assert len(entry["items"]) == 1 and entry["fingerprint"] == signals_live.adapter_fingerprint(registry["adapters"][0])
    # 같은 URL·같은 id 라도 통화쌍이 바뀌면(USD/KRW → JPY/100KRW) 지문 불일치 → 캐시 재사용 금지
    adapters_usd = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                     "source": "환율 A", "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at", "unit": "원"}]
    reg_usd = signals_live.load_registry(_write_yaml(tmp_path / "usd.yaml", _registry(adapters_usd)))
    out2 = tmp_path / "snap2"
    usd_body = json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}).encode()
    signals_live.collect_registry(reg_usd, out_dir=out2, now=NOW, env=ENV_LIVE,
                                  fetcher=_fetcher(_StubHTTP([_resp(body=usd_body, headers={"etag": '"u1"'})])))
    adapters_jpy = [{"id": "fx-a", "template": "fx_json", "url": "https://fx.example.com/usd.json",
                     "source": "환율 A", "pair": "JPY/100KRW", "rate_field": "rate", "time_field": "updated_at",
                     "unit": "원/100엔"}]
    reg_jpy = signals_live.load_registry(_write_yaml(tmp_path / "jpy.yaml", _registry(adapters_jpy)))
    http304 = _StubHTTP([_resp(status=304, body=b"")])
    res2 = signals_live.collect_registry(reg_jpy, out_dir=out2, now=NOW, env=ENV_LIVE, fetcher=_fetcher(http304))
    assert http304.calls[0]["headers"] == {}                    # 지문이 다르면 조건부 헤더 없이 새로 요청
    assert res2["adapters"][0]["ok"] is False                    # 304 를 옛 USD 캐시로 채우지 않는다
    assert res2["snapshot"]["signals"] == []
    # 지문 없는 옛 캐시 항목은 읽지 않는다
    legacy = {"schema": 1, "adapters": {"fx-a": {"url": "https://fx.example.com/usd.json", "etag": '"u1"',
                                                 "items": [{"rate": 1332.78}]}}}
    (out2 / signals_live.CACHE_NAME).write_text(json.dumps(legacy), encoding="utf8")
    assert signals_live.load_cache(out2)["adapters"] == {}


def test_partial_update_keeps_fresh_records_of_failed_source(tmp_path):
    adapters = [
        {"id": "fx-usd", "template": "fx_json", "url": "https://fx.example.com/usd.json", "source": "환율 A",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-jpy", "template": "fx_json", "url": "https://fx.example.com/jpy.json", "source": "환율 B",
         "pair": "JPY/100KRW", "rate_field": "rate", "time_field": "updated_at"},
    ]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-usd.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=30))}))
    (fx1 / "fx-jpy.json").write_text(json.dumps({"rate": 825.58, "updated_at": _iso(NOW - timedelta(minutes=30))}))
    first = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0, fixture_dir=fx1)
    assert first["written"] is True and first["usable"] == 2 and first["partial"] is False
    # 다음 주기: USD 는 새 값, JPY 는 실패(타임아웃/누락) → USD 새 값 + JPY 기존 신선 데이터 유지
    fx2 = tmp_path / "fx2"
    fx2.mkdir()
    (fx2 / "fx-usd.json").write_text(json.dumps({"rate": 1335.10, "updated_at": _iso(NOW)}))
    later = NOW + timedelta(minutes=10)
    second = signals_live.refresh_before_brief(registry_path, out, now=later, env=ENV0, fixture_dir=fx2)
    assert second["written"] is True and second["partial"] is True
    assert any("부분 갱신" in n and "직전 신선 데이터 1건" in n for n in second["notices"])
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    by_id = {r["id"]: r for r in saved["signals"]}
    assert by_id["fx:usd_krw"]["value"] == 1335.10            # 새 값
    assert by_id["fx:jpy_100krw"]["value"] == 825.58           # 실패한 출처 B 의 기존 신선 데이터 유지
    assert by_id["fx:jpy_100krw"]["source"] == "환율 B"
    signals.validate_signals(saved, now=later, env=ENV0)


def test_spread_uses_only_fresh_sources_and_lists_stale_separately():
    items = [
        _fx_item(1200.00, NOW - timedelta(days=100), source="옛 출처", url="https://example.com/old"),
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 A", url="https://example.com/a"),
        _fx_item(1339.40, NOW - timedelta(minutes=20), source="환율 B", url="https://example.com/b"),
    ]
    collected = signals.collect_payloads([("x", items)], now=NOW, env=ENV0)
    rec = collected["signals"][0]
    spread = rec["spread"]
    assert spread["min"] == 1332.78 and spread["max"] == 1339.40 and spread["sources"] == 2
    assert spread["stale_sources"] == ["옛 출처"] and spread["conflict"] is True
    assert any("오래된 출처 1곳은 범위에서 제외" in w for w in collected["_warnings"])
    assert "오래된 출처 1곳 제외" in signals.render_signal_line(rec)
    clean = {k: v for k, v in collected.items() if not k.startswith("_")}
    signals.validate_signals(clean, now=NOW, env=ENV0)
    # 신선한 출처 1곳 + 오래된 출처 1곳 → 범위는 신선한 값 하나(차이 0), 오래된 출처는 따로 안내
    items2 = [items[0], items[2]]
    collected2 = signals.collect_payloads([("x", items2)], now=NOW, env=ENV0)
    rec2 = collected2["signals"][0]
    spread2 = rec2["spread"]
    assert spread2["min"] == spread2["max"] == rec2["value"] == 1339.40
    assert spread2["sources"] == 1 and spread2["spread_pct"] == 0 and spread2["conflict"] is False
    assert spread2["stale_sources"] == ["옛 출처"]
    warning2 = signals.spread_warning(rec2)
    assert warning2.startswith("ℹ") and "오래된 출처 1곳" in warning2
    clean2 = {k: v for k, v in collected2.items() if not k.startswith("_")}
    signals.validate_signals(clean2, now=NOW, env=ENV0)
    assert len(signals.usable_signals(clean2, now=NOW, env=ENV0)) == 1
    # stale_sources 변조는 거부
    bad = json.loads(json.dumps(clean2))
    bad["signals"][0]["spread"]["stale_sources"] = ["a", "a"]
    with pytest.raises(signals.SignalError, match="stale_sources"):
        signals.validate_signals(bad, now=NOW, env=ENV0)
    bad2 = json.loads(json.dumps(clean2))
    bad2["signals"][0]["spread"].pop("stale_sources")
    with pytest.raises(signals.SignalError, match="spread"):
        signals.validate_signals(bad2, now=NOW, env=ENV0)


# ── v23 리뷰 2 보강 (아스트라 3건) ────────────────────────────────────────────────
def test_spread_equal_values_across_two_fresh_sources_is_valid():
    items = [
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 A", url="https://example.com/a"),
        _fx_item(1332.78, NOW - timedelta(minutes=10), source="환율 B", url="https://example.com/b"),
    ]
    collected = signals.collect_payloads([("x", items)], now=NOW, env=ENV0)
    rec = collected["signals"][0]
    assert rec["spread"]["min"] == rec["spread"]["max"] == 1332.78
    assert rec["spread"]["spread_pct"] == 0 and rec["spread"]["conflict"] is False and rec["spread"]["sources"] == 2
    clean = {k: v for k, v in collected.items() if not k.startswith("_")}
    summary = signals.validate_signals(clean, now=NOW, env=ENV0)
    assert summary["signals"] == 1 and not any("차이" in w for w in summary["warnings"])
    # 값이 같은데 차이를 0 이 아닌 값으로 적으면 거부
    bad = json.loads(json.dumps(clean))
    bad["signals"][0]["spread"]["spread_pct"] = 0.5
    with pytest.raises(signals.SignalError, match="spread"):
        signals.validate_signals(bad, now=NOW, env=ENV0)


def test_partial_update_same_pair_keeps_spread_and_is_shown_in_briefing(tmp_path):
    adapters = [
        {"id": "fx-usd-a", "template": "fx_json", "url": "https://fx.example.com/a.json", "source": "환율 A",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-usd-b", "template": "fx_json", "url": "https://fx.example.com/b.json", "source": "환율 B",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
    ]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-usd-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=30))}))
    (fx1 / "fx-usd-b.json").write_text(json.dumps({"rate": 1339.40, "updated_at": _iso(NOW - timedelta(minutes=20))}))
    first = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0, fixture_dir=fx1)
    assert first["written"] is True and first["usable"] == 1 and first["partial"] is False
    saved1 = json.loads((out / "signals.json").read_text(encoding="utf8"))
    assert saved1["signals"][0]["spread"]["conflict"] is True and saved1["signals"][0]["spread"]["sources"] == 2
    # 다음 주기: A 는 새 값 1335.0, B 는 누락(실패) → 같은 통화쌍 B 의 직전 값으로 스프레드를 다시 계산
    fx2 = tmp_path / "fx2"
    fx2.mkdir()
    (fx2 / "fx-usd-a.json").write_text(json.dumps({"rate": 1335.00, "updated_at": _iso(NOW)}))
    later = NOW + timedelta(minutes=10)
    second = signals_live.refresh_before_brief(registry_path, out, now=later, env=ENV0, fixture_dir=fx2)
    assert second["written"] is True and second["partial"] is True
    assert any("부분 갱신" in n and "직전 신선 데이터 1건" in n for n in second["notices"])
    saved2 = json.loads((out / "signals.json").read_text(encoding="utf8"))
    rec = saved2["signals"][0]
    assert rec["value"] == 1335.00
    spread = rec["spread"]
    assert spread["min"] == 1335.00 and spread["max"] == 1339.40 and spread["sources"] == 2
    assert spread["conflict"] is True and spread["stale_sources"] == []
    assert saved2["partial"] == {"sources": ["환율 B"], "fallback_items": 1, "dropped_sources": []}
    summary = signals.validate_signals(saved2, now=later, env=ENV0)
    assert any("부분 갱신" in w for w in summary["warnings"])
    # 부분 갱신 사실이 실제 브리핑(통합·주간)에도 표시된다
    block = daily_digest.signal_lines(saved2, later, env=ENV0)
    text = "\n".join(block["lines"])
    assert "부분 갱신" in text and "출처 1곳" in text and "값 차이가" in text
    assert any("부분 갱신" in w for w in block["warnings"])
    weekly = weekly_brief.build_weekly(later, signals=saved2, env=ENV0)
    weekly_text = "\n".join(next(s for s in weekly["sections"] if s["id"] == "signals")["lines"])
    assert "부분 갱신" in weekly_text and "값 차이가" in weekly_text
    # partial 변조는 거부
    bad = json.loads(json.dumps(saved2))
    bad["partial"] = {"sources": [], "fallback_items": 1}
    with pytest.raises(signals.SignalError, match="partial"):
        signals.validate_signals(bad, now=later, env=ENV0)
    bad2 = json.loads(json.dumps(saved2))
    bad2["partial"] = {"sources": ["x"], "fallback_items": 1, "extra": 1}
    with pytest.raises(signals.SignalError, match="partial"):
        signals.validate_signals(bad2, now=later, env=ENV0)


def test_http200_with_missing_rate_field_is_failure_not_success(tmp_path):
    adapters = [
        {"id": "fx-usd-a", "template": "fx_json", "url": "https://fx.example.com/a.json", "source": "환율 A",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-usd-b", "template": "fx_json", "url": "https://fx.example.com/b.json", "source": "환율 B",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
    ]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-usd-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=30))}))
    (fx1 / "fx-usd-b.json").write_text(json.dumps({"rate": 1339.40, "updated_at": _iso(NOW - timedelta(minutes=30))}))
    assert signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0, fixture_dir=fx1)["written"]
    # A: 200 이지만 rate 필드 없음 → parse 실패로 분류되고, A 의 직전 신선 값이 유지된다(부분 갱신)
    fx2 = tmp_path / "fx2"
    fx2.mkdir()
    (fx2 / "fx-usd-a.json").write_text(json.dumps({"updated_at": _iso(NOW + timedelta(minutes=5))}))
    (fx2 / "fx-usd-b.json").write_text(json.dumps({"rate": 1339.90, "updated_at": _iso(NOW + timedelta(minutes=5))}))
    later = NOW + timedelta(minutes=10)
    second = signals_live.refresh_before_brief(registry_path, out, now=later, env=ENV0, fixture_dir=fx2)
    assert second["written"] is True and second["partial"] is True
    res_a = next(a for a in second["adapters"] if a["id"] == "fx-usd-a")
    assert res_a["ok"] is False and res_a["error"] == "parse"
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    rec = saved["signals"][0]
    assert rec["value"] == 1339.90 and rec["spread"]["min"] == 1332.78 and rec["spread"]["max"] == 1339.90
    assert rec["spread"]["sources"] == 2
    assert saved["partial"] == {"sources": ["환율 A"], "fallback_items": 1, "dropped_sources": []}


def test_304_rechecks_current_denylist_and_scrubs_cache(tmp_path):
    adapters = [{"id": "news-a", "template": "json_feed", "url": "https://news.example.com/feed.json", "source": "뉴스 피드"}]
    registry = signals_live.load_registry(_write_yaml(tmp_path / "r.yaml", _registry(adapters)))
    out = tmp_path / "snap"
    feed = {"observed_at": _iso(NOW - timedelta(minutes=5)), "items": [
        {"title": "알파 수출통제 소식", "url": "https://news.example.com/1", "published_at": _iso(NOW - timedelta(hours=1))},
        {"title": "반도체 수출통제 동향", "url": "https://news.example.com/2", "published_at": _iso(NOW - timedelta(hours=1))},
    ]}
    body = json.dumps(feed).encode()
    first = signals_live.collect_registry(registry, out_dir=out, now=NOW, env=ENV_LIVE,
                                          fetcher=_fetcher(_StubHTTP([_resp(body=body, headers={"etag": '"n1"'})])))
    assert first["written"] is True and len(first["snapshot"]["signals"]) == 2
    assert "알파" in (out / signals_live.CACHE_NAME).read_text(encoding="utf8")
    # 금지어 설정 변경 뒤 304 → 캐시 항목을 지금 금지어로 다시 걸러 쓴다·저장한다
    env_deny = {**ENV_LIVE, "JARVIS_PII_DENYLIST": "알파"}
    http304 = _StubHTTP([_resp(status=304, body=b"")])
    second = signals_live.collect_registry(registry, out_dir=out, now=NOW + timedelta(minutes=5), env=env_deny,
                                            fetcher=_fetcher(http304), write=True)
    entry = second["adapters"][0]
    assert entry["ok"] is True and entry["status"] == "not_modified" and entry["items"] == 1
    assert "알파" not in (out / signals_live.CACHE_NAME).read_text(encoding="utf8")
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    titles = [r["title"] for r in saved["signals"]]
    assert titles == ["반도체 수출통제 동향"] and "알파" not in json.dumps(saved, ensure_ascii=False)
    # 모든 캐시 항목이 금지어에 걸리면 304 로 쓰지 않고 캐시에서도 지운다
    cache = json.loads((out / signals_live.CACHE_NAME).read_text(encoding="utf8"))
    cache["adapters"]["news-a"]["items"].append({"title": "알파 수출통제 단독", "url": "https://news.example.com/3",
                                                  "observed_at": _iso(NOW), "source": "뉴스 피드"})
    (out / signals_live.CACHE_NAME).write_text(json.dumps(cache, ensure_ascii=False), encoding="utf8")
    env_deny2 = {**ENV_LIVE, "JARVIS_PII_DENYLIST": "알파,동향"}
    third = signals_live.collect_registry(registry, out_dir=out, now=NOW + timedelta(minutes=10), env=env_deny2,
                                           fetcher=_fetcher(_StubHTTP([_resp(status=304, body=b"")])), write=True)
    assert third["adapters"][0]["ok"] is False and third["adapters"][0]["error"] == "not_modified_no_cache"
    cache_after = json.loads((out / signals_live.CACHE_NAME).read_text(encoding="utf8"))
    assert "news-a" not in cache_after["adapters"]
    assert "알파" not in (out / signals_live.CACHE_NAME).read_text(encoding="utf8")


def test_spread_warning_hides_stale_source_names_that_fail_pii_scan():
    phone = "010-" + "1234-" + "5678"
    rec = {"label": "USD/KRW", "spread": {"min": 1335.0, "max": 1339.4, "spread_pct": 0.33, "sources": 1,
                                           "min_source": "환율 A", "max_source": "환율 A", "threshold_pct": 0.3,
                                           "conflict": False, "stale_sources": [phone, "환율 B"]}}
    line = signals.spread_warning(rec)
    assert line.startswith("ℹ") and phone not in line and "(이름 숨김)" in line and "오래된 출처 2곳" in line
    rec2 = {**rec, "spread": {**rec["spread"], "stale_sources": ["환율 B", "환율 C"]}}
    line2 = signals.spread_warning(rec2)
    assert "(환율 B, 환율 C)" in line2 and "(이름 숨김)" not in line2
    deny = {**rec, "spread": {**rec["spread"], "stale_sources": ["비밀단어 출처"]}}
    assert "비밀단어" not in signals.spread_warning(deny, env={"JARVIS_PII_DENYLIST": "비밀단어"})


# ── v23 리뷰 3 보강 (아스트라 2건) ────────────────────────────────────────────────
def test_stale_cache_is_not_counted_as_recovered_and_304_stale_fails(tmp_path):
    adapters = [
        {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
         "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-b", "template": "fx_json", "url": FX_B_URL, "source": "환율 B", "pair": "USD/KRW",
         "rate_field": "rate", "time_field": "updated_at"},
    ]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    # 첫 수집: A 만 성공, B 는 실패 → 캐시에는 A 의 신선 항목만
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}))
    first = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0, fixture_dir=fx1)
    assert first["written"] is True and first["usable"] == 1
    # 25시간 뒤: B 는 새 값, A 는 실패 → A 의 캐시는 25시간 지나 오래됨 → 복구 건수 0, dropped 로 명시
    late = NOW + timedelta(hours=25)
    fx2 = tmp_path / "fx2"
    fx2.mkdir()
    (fx2 / "fx-b.json").write_text(json.dumps({"rate": 1339.90, "updated_at": _iso(late)}))
    second = signals_live.refresh_before_brief(registry_path, out, now=late, env=ENV0, fixture_dir=fx2)
    assert second["written"] is True and second["partial"] is True
    assert any("실패한 출처 1곳은 신선한 직전 데이터가 없어" in n and "빠졌습니다" in n for n in second["notices"])
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    rec = saved["signals"][0]
    assert rec["value"] == 1339.90 and rec.get("spread") is None         # 오래된 A 값을 지어 넣지 않는다
    assert saved["partial"] == {"sources": ["환율 A"], "fallback_items": 0, "dropped_sources": ["환율 A"]}
    block = daily_digest.signal_lines(saved, late, env=ENV0)
    assert any("이번 브리핑에서 빠졌습니다" in line for line in block["lines"])
    signals.validate_signals(saved, now=late, env=ENV0)
    # 304 응답이어도 캐시가 현재 오래됐으면 어댑터 성공으로 세지 않는다
    b_adapters = [adapters[0]]
    b_reg = _write_yaml(tmp_path / "b.yaml", _registry(b_adapters))
    out2 = tmp_path / "snap2"
    body = json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}).encode()
    r200 = signals_live.collect_registry(signals_live.load_registry(b_reg), out_dir=out2, now=NOW, env=ENV_LIVE,
                                         fetcher=_fetcher(_StubHTTP([_resp(body=body, headers={"etag": '"v1"'})])))
    assert r200["adapters"][0]["ok"] is True
    r304 = signals_live.collect_registry(signals_live.load_registry(b_reg), out_dir=out2, now=NOW + timedelta(hours=25), env=ENV_LIVE,
                                         fetcher=_fetcher(_StubHTTP([_resp(status=304, body=b"")])))
    assert r304["adapters"][0]["ok"] is False and r304["adapters"][0]["error"] == "not_modified_stale"
    assert r304["written"] is False
    assert "fx-a" not in signals_live.load_cache(out2)["adapters"]          # 오래된 캐시는 버린다
    # 부분 갱신 변조: dropped_sources 가 sources 의 부분집합이 아니거나, 복구 0 인데 dropped 도 없으면 거부
    bad = json.loads(json.dumps(saved))
    bad["partial"] = {"sources": ["환율 A"], "fallback_items": 0, "dropped_sources": []}
    with pytest.raises(signals.SignalError, match="partial"):
        signals.validate_signals(bad, now=late, env=ENV0)
    bad2 = json.loads(json.dumps(saved))
    bad2["partial"]["dropped_sources"] = ["환율 X"]
    with pytest.raises(signals.SignalError, match="dropped_sources"):
        signals.validate_signals(bad2, now=late, env=ENV0)


def test_changed_adapter_url_and_domains_disable_previous_source_recovery(tmp_path):
    a_v1 = {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
            "rate_field": "rate", "time_field": "updated_at"}
    reg1 = _write_yaml(tmp_path / "v1.yaml", _registry([a_v1], domains=["example.com"]))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}))
    first = signals_live.refresh_before_brief(reg1, out, now=NOW, env=ENV0, fixture_dir=fx1)
    assert first["written"] is True and first["usable"] == 1
    # 어댑터 URL·허용 도메인을 바꾼 새 레지스트리 — 지문 불일치 → 이전 도메인 데이터를 복구하지 않는다
    a_v2 = {**a_v1, "url": "https://fx.other-example.org/a.json"}
    reg2 = _write_yaml(tmp_path / "v2.yaml", _registry([a_v2], domains=["other-example.org"]))
    later = NOW + timedelta(minutes=10)
    second = signals_live.refresh_before_brief(reg2, out, now=later, env=ENV0, fixture_dir=tmp_path / "empty")
    assert second["written"] is False and second["partial"] is False and second["usable"] == 0
    assert second["existing_used"] is False and second["ok"] is False
    assert any("어댑터 설정이 바뀌어" in n and "쓰지 않습니다" in n for n in second["notices"])
    # 새 레지스트리의 수집이 실패해도 이전 스냅샷(다른 허용 도메인 출처)을 새 스냅샷으로 다시 저장하지 않는다
    r = signals_live.collect_registry(signals_live.load_registry(reg2), out_dir=out, now=later, env=ENV0,
                                      fixture_dir=tmp_path / "empty")
    assert r["written"] is False and r["snapshot"]["signals"] == []
    assert r["dropped_sources"] == ["환율 A"] and r["failed_sources"] == ["환율 A"]
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    assert saved["generated_at"] == NOW.isoformat()           # 기존 파일 그대로
    # 같은 시나리오인데 다른 정상 출처 B 가 함께 있으면: A 는 복구 불가로 빠지고 B 만 새 스냅샷에 남는다
    b_v2 = {"id": "fx-b", "template": "fx_json", "url": "https://fx.other-example.org/b.json", "source": "환율 B",
            "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"}
    reg3 = _write_yaml(tmp_path / "v3.yaml", _registry([a_v2, b_v2], domains=["other-example.org"]))
    fx3 = tmp_path / "fx3"
    fx3.mkdir()
    (fx3 / "fx-b.json").write_text(json.dumps({"rate": 1339.90, "updated_at": _iso(later)}))
    third = signals_live.refresh_before_brief(reg3, out, now=later, env=ENV0, fixture_dir=fx3)
    assert third["written"] is True and third["partial"] is True
    saved3 = json.loads((out / "signals.json").read_text(encoding="utf8"))
    assert [r["source"] for r in saved3["signals"]] == ["환율 B"]
    assert saved3["signals"][0]["value"] == 1339.90
    assert saved3["partial"] == {"sources": ["환율 A"], "fallback_items": 0, "dropped_sources": ["환율 A"]}
    assert "example.com" not in json.dumps(saved3)


# ── v23 리뷰 4 보강 (아스트라 2건) ────────────────────────────────────────────────
def test_config_change_blocks_old_snapshot_for_briefing_even_when_all_fail(tmp_path):
    a_v1 = {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
            "rate_field": "rate", "time_field": "updated_at"}
    reg1 = _write_yaml(tmp_path / "v1.yaml", _registry([a_v1], domains=["example.com"]))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}))
    assert signals_live.refresh_before_brief(reg1, out, now=NOW, env=ENV0, fixture_dir=fx1)["written"] is True
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    assert saved["adapters"] == {"fx-a": signals_live.adapter_fingerprint(signals_live.load_registry(reg1)["adapters"][0])}
    before = (out / "signals.json").read_bytes()
    # 같은 레지스트리·전부 실패 → 기존 신선 스냅샷 사용(호환)
    same = signals_live.refresh_before_brief(reg1, out, now=NOW + timedelta(minutes=1), env=ENV0,
                                              fixture_dir=tmp_path / "empty")
    assert same["existing_used"] is True and same["usable"] == 1
    # 허용 도메인·URL 이 바뀐 레지스트리·전부 실패 → 기존 파일은 보존하되 쓰지 않는다(usable 0 · existing_used False)
    a_v2 = {**a_v1, "url": "https://fx.other-example.org/a.json"}
    reg2 = _write_yaml(tmp_path / "v2.yaml", _registry([a_v2], domains=["other-example.org"]))
    changed = signals_live.refresh_before_brief(reg2, out, now=NOW + timedelta(minutes=2), env=ENV0,
                                                fixture_dir=tmp_path / "empty")
    assert changed["written"] is False and changed["usable"] == 0 and changed["existing_used"] is False
    assert changed["ok"] is False
    assert any("어댑터 설정이 바뀌어" in n for n in changed["notices"])
    assert (out / "signals.json").read_bytes() == before                 # 파일은 보존
    brief = signals_live.briefing_signals(changed, out_dir=out, now=NOW + timedelta(minutes=2), env=ENV0,
                                           registry=signals_live.load_registry(reg2))
    assert brief["signals"] is None and "어댑터 설정이 바뀌어" in (brief["signals_error"] or "")
    assert brief["usable"] == 0
    # snapshot adapters 변조는 검증기가 거부
    bad = json.loads(json.dumps(saved))
    bad["adapters"] = {"fx-a": "NOT-HEX"}
    with pytest.raises(signals.SignalError, match="adapters"):
        signals.validate_signals(bad, now=NOW, env=ENV0)


def test_daemon_ignores_snapshot_after_registry_config_change_for_briefing_and_proactive(tmp_path):
    from debate.jarvis import Daemon, Demo

    root = tmp_path / "d"
    (root / "config").mkdir(parents=True)
    adapters = [{"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
                 "rate_field": "rate", "time_field": "updated_at"}]
    reg1 = _write_yaml(root / "config" / "signals.yaml", _registry(adapters, domains=["example.com"]))
    out = root / "state" / "snapshots"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=5))}))
    assert signals_live.refresh_before_brief(reg1, out, now=NOW - timedelta(minutes=4), env=ENV0,
                                              fixture_dir=fx1)["written"] is True

    class _Clock:
        def __call__(self):
            return NOW

    env = {"ALLOW_PAID_API": "0", "SIGNALS_ENABLED": "0", "DIGEST_SNAPSHOT_DIR": str(out),
           "SIGNALS_REGISTRY": str(root / "config" / "signals.yaml")}
    app = Daemon(root, _RecWeb(), Demo(), env, True, clock=_Clock())
    data, err = app._digest_signals_state(NOW)
    assert err is None and data is not None and app._digest_signals(NOW) is not None
    # 레지스트리 어댑터 설정 변경 → 옛 스냅샷은 파일이 있어도 브리핑·능동 알림용으로 돌려주지 않는다
    adapters2 = [{**adapters[0], "url": "https://fx.other-example.org/a.json"}]
    _write_yaml(root / "config" / "signals.yaml", _registry(adapters2, domains=["other-example.org"]))
    data2, err2 = app._digest_signals_state(NOW)
    assert data2 is None and "어댑터 설정이 바뀌어" in (err2 or "")
    assert app._digest_signals(NOW) is None
    assert (out / "signals.json").is_file()                               # 파일 자체는 보존


def test_recovery_count_follows_final_integrated_snapshot(tmp_path):
    adapters = [
        {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
         "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-b", "template": "fx_json", "url": FX_B_URL, "source": "환율 B", "pair": "USD/KRW",
         "rate_field": "rate", "time_field": "updated_at"},
    ]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    # 1차(NOW-3분): 두 출처 같은 시각·1.1% 차이 → 모순으로 격리(스냅샷 저장 안 됨)이지만 캐시에는 둘 다 저장
    fx0 = tmp_path / "fx0"
    fx0.mkdir()
    (fx0 / "fx-a.json").write_text(json.dumps({"rate": 1330.00, "updated_at": _iso(NOW - timedelta(minutes=3))}))
    (fx0 / "fx-b.json").write_text(json.dumps({"rate": 1345.00, "updated_at": _iso(NOW - timedelta(minutes=3))}))
    r0 = signals_live.refresh_before_brief(registry_path, out, now=NOW - timedelta(minutes=2), env=ENV0,
                                            fixture_dir=fx0)
    assert r0["written"] is False and r0["usable"] == 0
    # 2차(NOW): A 새 값 1331.0 · B 실패 → B 캐시(3분 전 1345.0) 복구 후보 → 그러나 최종 통합에서 같은 시각 모순 격리
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1331.00, "updated_at": _iso(NOW)}))
    r1 = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=ENV0, fixture_dir=fx1)
    assert r1["written"] is False and r1["usable"] == 0
    assert r1["partial"] is False or r1["usable"] == 0
    collected = signals_live.collect_registry(signals_live.load_registry(registry_path), out_dir=out, now=NOW,
                                              env=ENV0, fixture_dir=fx1)
    assert collected["snapshot"]["signals"] == []                          # 최종 통합 결과 복구 데이터 0건
    assert collected["carried"] == 0                                      # fallback_items 0
    assert collected["dropped_sources"] == ["환율 B"] and collected["failed_sources"] == ["환율 B"]
    assert collected["partial_info"] == {"sources": ["환율 B"], "fallback_items": 0, "dropped_sources": ["환율 B"]}
    assert any("빠졌습니다" in w for w in collected["warnings"])


def test_broken_registry_blocks_fingerprinted_snapshot_but_not_plain_v20_snapshot(tmp_path):
    a_v1 = {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
            "rate_field": "rate", "time_field": "updated_at"}
    reg1 = _write_yaml(tmp_path / "r.yaml", _registry([a_v1]))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}))
    assert signals_live.refresh_before_brief(reg1, out, now=NOW, env=ENV0, fixture_dir=fx1)["written"] is True
    before = (out / "signals.json").read_bytes()
    # 레지스트리가 비거나 손상 → 확인 불가 → 지문 있는 옛 스냅샷은 쓰지 않는다(파일 보존)
    empty_reg = _write_yaml(tmp_path / "empty.yaml", {"schema": 1, "allowed_domains": ["example.com"], "adapters": []})
    broken_reg = tmp_path / "broken.yaml"
    broken_reg.write_text("schema: [not: valid", encoding="utf8")
    for bad in (empty_reg, broken_reg, tmp_path / "missing.yaml"):
        res = signals_live.refresh_before_brief(bad, out, now=NOW + timedelta(minutes=1), env=ENV0,
                                                 fixture_dir=tmp_path / "empty")
        assert res["status"] == "registry_error" and res["written"] is False
        assert res["existing_used"] is False and res["usable"] == 0 and res["ok"] is False
        assert any("레지스트리" in n and ("확인할 수 없어" in n or "오류" in n) for n in res["notices"])
        assert (out / "signals.json").read_bytes() == before
        b = signals_live.briefing_signals(res, out_dir=out, now=NOW + timedelta(minutes=1), env=ENV0,
                                           check_registry=True)
        assert b["signals"] is None and b["usable"] == 0
    # 어댑터 지문이 없는 v20 collect_live 스냅샷은 레지스트리와 무관 — 깨진 레지스트리여도 기존처럼 사용
    out2 = tmp_path / "snap2"
    plain = signals.build_snapshot([("x", [_fx_item(1332.78, NOW - timedelta(minutes=5), source="옛 피드")])],
                                   now=NOW, env=ENV0)
    signals.write_snapshot(plain, out2)
    res2 = signals_live.refresh_before_brief(broken_reg, out2, now=NOW + timedelta(minutes=1), env=ENV0,
                                              fixture_dir=tmp_path / "empty")
    assert res2["existing_used"] is True and res2["usable"] == 1


def test_recovery_attributed_by_adapter_id_not_source_name(tmp_path):
    # 출처 3곳: A 새 값, B(복구) 는 중간값, C 새 값 → B 는 spread 에 포함되지만 min/max_source 가 아니다
    adapters = [
        {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
         "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-b", "template": "fx_json", "url": FX_B_URL, "source": "환율 B", "pair": "USD/KRW",
         "rate_field": "rate", "time_field": "updated_at"},
        {"id": "fx-c", "template": "fx_json", "url": "https://fx.example.com/c.json", "source": "환율 C",
         "pair": "USD/KRW", "rate_field": "rate", "time_field": "updated_at"},
    ]
    registry_path = _write_yaml(tmp_path / "r.yaml", _registry(adapters))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1330.00, "updated_at": _iso(NOW - timedelta(minutes=45))}))
    (fx1 / "fx-b.json").write_text(json.dumps({"rate": 1334.00, "updated_at": _iso(NOW - timedelta(minutes=40))}))
    (fx1 / "fx-c.json").write_text(json.dumps({"rate": 1340.00, "updated_at": _iso(NOW - timedelta(minutes=35))}))
    assert signals_live.refresh_before_brief(registry_path, out, now=NOW - timedelta(minutes=30), env=ENV0,
                                              fixture_dir=fx1)["written"] is True
    fx2 = tmp_path / "fx2"
    fx2.mkdir()
    later = NOW
    (fx2 / "fx-a.json").write_text(json.dumps({"rate": 1331.00, "updated_at": _iso(later - timedelta(minutes=10))}))
    (fx2 / "fx-c.json").write_text(json.dumps({"rate": 1341.00, "updated_at": _iso(later)}))
    res = signals_live.refresh_before_brief(registry_path, out, now=later, env=ENV0, fixture_dir=fx2)
    assert res["written"] is True and res["partial"] is True
    saved = json.loads((out / "signals.json").read_text(encoding="utf8"))
    rec = saved["signals"][0]
    assert rec["spread"]["sources"] == 3 and rec["spread"]["min"] == 1331.00 and rec["spread"]["max"] == 1341.00
    assert rec["spread"]["min_source"] == "환율 A" and rec["spread"]["max_source"] == "환율 C"
    assert saved["partial"] == {"sources": ["환율 B"], "fallback_items": 1, "dropped_sources": []}
    # 같은 출처 이름을 쓰는 다른 어댑터: 복구된 어댑터가 아닌 쪽의 이름만 같다고 복구 성공으로 세지 않는다
    shared = [
        {"id": "news-a", "template": "json_feed", "url": "https://news.example.com/a.json", "source": "뉴스 피드"},
        {"id": "news-b", "template": "json_feed", "url": "https://news.example.com/b.json", "source": "뉴스 피드"},
    ]
    reg_s = _write_yaml(tmp_path / "shared.yaml", _registry(shared))
    out3 = tmp_path / "snap3"
    feed = {"observed_at": _iso(NOW - timedelta(minutes=20)), "items": [
        {"title": "수출통제 A 소식", "url": "https://news.example.com/1",
         "published_at": _iso(NOW - timedelta(hours=1))}]}
    n1 = tmp_path / "n1"
    n1.mkdir()
    (n1 / "news-a.json").write_text(json.dumps(feed), encoding="utf8")
    (n1 / "news-b.json").write_text(json.dumps(feed), encoding="utf8")
    assert signals_live.refresh_before_brief(reg_s, out3, now=NOW - timedelta(minutes=15), env=ENV0,
                                              fixture_dir=n1)["written"] is True
    n2 = tmp_path / "n2"
    n2.mkdir()
    feed2 = {"observed_at": _iso(later), "items": [
        {"title": "수출통제 B 신규", "url": "https://news.example.com/2",
         "published_at": _iso(later - timedelta(hours=1))}]}
    (n2 / "news-a.json").write_text(json.dumps(feed2), encoding="utf8")   # news-b 실패(같은 출처 이름)
    r3 = signals_live.collect_registry(signals_live.load_registry(reg_s), out_dir=out3, now=later, env=ENV0,
                                       fixture_dir=n2)
    assert r3["written"] is True
    saved3 = json.loads((out3 / "signals.json").read_text(encoding="utf8"))
    # 복구된 news-b 의 항목(1번 기사)이 최종 스냅샷에 살아 있으면 복구 1, 없으면 dropped
    has_b_item = any("수출통제 A" in (r.get("title") or "") for r in saved3["signals"])
    if has_b_item:
        assert saved3["partial"]["fallback_items"] == 1 and saved3["partial"]["dropped_sources"] == []
    else:
        assert saved3["partial"]["fallback_items"] == 0 and saved3["partial"]["dropped_sources"] == ["뉴스 피드"]


def test_dry_run_check_briefing_uses_registry_config_check(tmp_path):
    a_v1 = {"id": "fx-a", "template": "fx_json", "url": FX_A_URL, "source": "환율 A", "pair": "USD/KRW",
            "rate_field": "rate", "time_field": "updated_at"}
    reg1 = _write_yaml(tmp_path / "v1.yaml", _registry([a_v1], domains=["example.com"]))
    out = tmp_path / "snap"
    fx1 = tmp_path / "fx1"
    fx1.mkdir()
    (fx1 / "fx-a.json").write_text(json.dumps({"rate": 1332.78, "updated_at": _iso(NOW)}))
    assert signals_live.refresh_before_brief(reg1, out, now=NOW, env=ENV0, fixture_dir=fx1)["written"] is True
    a_v2 = {**a_v1, "url": "https://fx.other-example.org/a.json"}
    reg2 = _write_yaml(tmp_path / "v2.yaml", _registry([a_v2], domains=["other-example.org"]))
    res = signals_live.refresh_before_brief(reg2, out, now=NOW + timedelta(minutes=1), env=ENV0,
                                             fixture_dir=tmp_path / "empty", dry_run=True, check_briefing=True)
    assert res["briefing"]["signals"] is None and "어댑터 설정이 바뀌어" in (res["briefing"]["signals_error"] or "")
