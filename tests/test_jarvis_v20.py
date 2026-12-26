"""v20 — 반도체·환율·뉴스 시그널 자동 수집기 테스트 (외부 호출 0 · 유료 호출 0)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from debate import signals, snapshots

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 26, 17, 0, tzinfo=KST)
REPO = Path(__file__).resolve().parents[1]


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _fx(pair="USD/KRW", value=1455.0, observed=None, *, source="fixture-fx",
        url="https://example.com/fx", **extra):
    item = {"type": "fx", "pair": pair, "value": value,
            "observed_at": _iso(observed or (NOW - timedelta(hours=1))), "source": source, "url": url}
    item.update(extra)
    return item


def _news(title="ASML EUV 수출통제 소식", *, url="https://example.com/news/1",
          published=None, source="wire", **extra):
    item = {"type": "news", "title": title, "url": url,
            "published_at": _iso(published or (NOW - timedelta(hours=2))),
            "observed_at": _iso(NOW), "source": source}
    item.update(extra)
    return item


def _snap(items, *, now=NOW, env=None, previous=None):
    return signals.build_snapshot([("fixture", items)], now=now, env=env or {}, previous=previous)


# ── FX 단계 구간 · 델타 ────────────────────────────────────────────────────────
def test_fx_jpy_default_staging_zones_and_severity():
    cases = [
        (840.0, 0, None, "info"),
        (850.0, 1, 850, "watch"),
        (875.0, 2, 875, "alert"),
        (900.0, 3, 900, "alert"),
    ]
    for value, level, threshold, severity in cases:
        snap = _snap([_fx("JPY/100KRW", value)])
        rec = snap["signals"][0]
        assert rec["id"] == "fx:jpy_100krw" and rec["category"] == "fx"
        assert rec["level"] == level and rec["threshold"] == threshold and rec["severity"] == severity
        assert rec["verified"] is True and rec["stale"] is False and rec["freshness"] == "fresh"


def test_fx_below_direction_and_custom_rules_from_env():
    env = {"SIGNALS_FX_RULES": json.dumps({
        "USD/KRW": {"levels": [1500, 1450, 1400], "direction": "below"},
    })}
    # 위로 돌파 기준은 정렬돼 저장되고, 아래로 돌파는 높은 기준부터 센다.
    snap = _snap([_fx("USD/KRW", 1390.0)], env=env)
    rec = snap["signals"][0]
    assert rec["direction"] == "below" and rec["level"] == 3 and rec["threshold"] == 1400
    assert rec["severity"] == "alert"
    snap2 = _snap([_fx("USD/KRW", 1470.0)], env=env)
    assert snap2["signals"][0]["level"] == 1 and snap2["signals"][0]["threshold"] == 1500


def test_fx_unknown_pair_and_ambiguous_jpy_pair_quarantined():
    snap = _snap([_fx("EUR/KRW", 1600), _fx("JPY/KRW", 880)])
    reasons = [q["reason"] for q in snap["quarantined"]]
    assert reasons == ["unknown_pair", "ambiguous_pair"]
    assert snap["signals"] == []
    # per=100 을 명시하면 JPY/KRW 는 100엔 기준으로 받아들인다
    snap2 = _snap([_fx("JPY/KRW", 880, per=100)])
    assert snap2["signals"][0]["id"] == "fx:jpy_100krw"


def test_fx_delta_from_previous_snapshot_and_same_batch():
    prev = _snap([_fx("USD/KRW", 1450.0, NOW - timedelta(hours=6))])
    snap = _snap([_fx("USD/KRW", 1465.0, NOW - timedelta(hours=1))], previous=prev)
    rec = snap["signals"][0]
    assert rec["delta"] == 15.0 and rec["delta_pct"] == 1.03
    # 같은 묶음의 이전 관측이 있으면 그것을 기준으로
    snap2 = _snap([_fx("USD/KRW", 1440.0, NOW - timedelta(hours=3)),
                   _fx("USD/KRW", 1458.0, NOW - timedelta(hours=1))])
    rec2 = snap2["signals"][0]
    assert rec2["value"] == 1458.0 and rec2["delta"] == 18.0
    assert snap2["stats"]["deduped"] == 1
    # 이전 값이 168시간보다 오래되면 델타를 지어내지 않는다
    old = _snap([_fx("USD/KRW", 1300.0, NOW - timedelta(days=9))], now=NOW - timedelta(days=9))
    snap3 = _snap([_fx("USD/KRW", 1465.0)], previous=old)
    assert snap3["signals"][0]["delta"] is None and snap3["signals"][0]["delta_pct"] is None


def test_contradictory_fx_feeds_same_time_quarantined():
    t = NOW - timedelta(hours=1)
    snap = _snap([_fx("USD/KRW", 1455.0, t, source="a"), _fx("USD/KRW", 1480.0, t, source="b")])
    assert snap["signals"] == []
    assert [q["reason"] for q in snap["quarantined"]] == ["contradictory", "contradictory"]
    # 비슷한 값(오차 0.5% 이내)은 모순이 아니라 중복으로 접는다
    snap2 = _snap([_fx("USD/KRW", 1455.0, t, source="a"), _fx("USD/KRW", 1456.0, t, source="b")])
    assert len(snap2["signals"]) == 1 and snap2["stats"]["deduped"] == 1


# ── 뉴스 키워드 · 중복 ─────────────────────────────────────────────────────────
def test_news_keyword_severity_and_filter():
    snap = _snap([
        _news("EU 수출통제 새 규정 발표", url="https://example.com/n1"),
        _news("ASML 신규 장비 공개", url="https://example.com/n2"),
        _news("오늘의 날씨", url="https://example.com/n3"),
    ])
    by_title = {r["title"]: r for r in snap["signals"]}
    assert by_title["EU 수출통제 새 규정 발표"]["severity"] == "alert"
    assert by_title["ASML 신규 장비 공개"]["severity"] == "watch"
    assert "오늘의 날씨" not in by_title
    assert snap["stats"]["filtered"] == 1
    assert all(r["category"] == "news" and r["value"] is None and r["title"] for r in snap["signals"])
    assert all(r["id"].startswith("news:") and r["dedupe_key"] == r["id"] for r in snap["signals"])


def test_news_dedupe_by_normalized_url_and_keeps_higher_severity():
    a = _news("ASML 장비 소식", url="https://example.com/story?id=1&utm_source=x")
    b = _news("ASML EUV 수출통제 소식", url="https://example.com/story?id=1&fbclid=abc")
    c = _news("ASML 장비 소식", url="https://example.com/story?id=1")
    snap = _snap([a, b, c])
    assert len(snap["signals"]) == 1
    assert snap["signals"][0]["severity"] == "alert"
    assert snap["stats"]["deduped"] == 2


def test_news_explicit_severity_cannot_lower_keyword_severity():
    snap = _snap([_news("반도체 업황", severity="alert", url="https://example.com/x")])
    assert snap["signals"][0]["severity"] == "alert"
    # 키워드가 없어도 피드가 명시한 심각도가 있으면 받는다
    snap2 = _snap([_news("기타 산업 뉴스", severity="watch", url="https://example.com/y")])
    assert snap2["signals"][0]["severity"] == "watch"


# ── 격리(quarantine) — 정직성 규칙 ─────────────────────────────────────────────
@pytest.mark.parametrize("bad,reason", [
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "source": "x", "url": "https://example.com/a"}, "missing_timestamp"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": "not-a-date", "source": "x", "url": "https://example.com/a"}, "invalid_timestamp"),
    ({"type": "fx", "pair": "USD/KRW", "value": "많음", "observed_at": NOW.isoformat(), "source": "x", "url": "https://example.com/a"}, "invalid_value"),
    ({"type": "fx", "pair": "USD/KRW", "value": True, "observed_at": NOW.isoformat(), "source": "x", "url": "https://example.com/a"}, "invalid_value"),
    ({"type": "fx", "pair": "USD/KRW", "value": -1, "observed_at": NOW.isoformat(), "source": "x", "url": "https://example.com/a"}, "invalid_value"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x"}, "missing_url"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x", "url": "http://example.com/a"}, "unsafe_url"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x", "url": "https://localhost/a"}, "unsafe_url"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x", "url": "https://10.0.0.5/a"}, "unsafe_url"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x", "url": "https://user:pw@example.com/a"}, "unsafe_url"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x", "url": "https://example.com:8443/a"}, "unsafe_url"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x", "url": "https://intranet/a"}, "unsafe_url"),
    ({"type": "news", "title": "   ", "url": "https://example.com/a", "observed_at": NOW.isoformat(), "source": "x"}, "missing_title"),
    ({"type": "asset", "symbol": "DOGE", "value": 1, "observed_at": NOW.isoformat(), "source": "x", "url": "https://example.com/a"}, "unknown_symbol"),
    ("not-a-dict", "malformed"),
    ({"type": "unknown", "foo": 1}, "malformed"),
])
def test_invalid_items_are_quarantined_not_fabricated(bad, reason):
    snap = _snap([bad])
    assert snap["signals"] == []
    assert snap["quarantined"][0]["reason"] == reason
    assert snap["stats"]["quarantined"] == 1


def test_stale_and_future_items_quarantined():
    snap = _snap([
        _fx("USD/KRW", 1450, NOW - timedelta(hours=30)),                     # FX 24시간 초과
        _news("ASML 기사", url="https://example.com/old", published=NOW - timedelta(days=5)),  # 뉴스 72시간 초과
        _fx("JPY/100KRW", 880, NOW + timedelta(hours=1)),                    # 미래 시각
    ])
    assert snap["signals"] == []
    reasons = sorted(q["reason"] for q in snap["quarantined"])
    assert reasons == ["future_timestamp", "stale", "stale"]


def test_asset_signal_optional_thresholds_and_value():
    snap = _snap([{"type": "asset", "symbol": "SOX", "value": 5120.5,
                   "observed_at": _iso(NOW - timedelta(hours=1)), "source": "idx",
                   "url": "https://example.com/sox"}])
    rec = snap["signals"][0]
    assert rec["id"] == "asset:sox" and rec["label"] == "SOX" and rec["value"] == 5120.5
    assert rec["severity"] == "info" and rec["threshold"] is None and rec["level"] is None
    env = {"SIGNALS_ASSET_RULES": json.dumps({"SOX": {"levels": [5000, 5500]}})}
    snap2 = _snap([{"type": "asset", "symbol": "SOX", "value": 5120.5,
                    "observed_at": _iso(NOW - timedelta(hours=1)), "source": "idx",
                    "url": "https://example.com/sox"}], env=env)
    assert snap2["signals"][0]["severity"] == "watch" and snap2["signals"][0]["threshold"] == 5000


def test_invalid_env_config_fails_closed():
    with pytest.raises(signals.SignalError):
        signals.load_config({"SIGNALS_FX_RULES": "not json"})
    with pytest.raises(signals.SignalError):
        signals.load_config({"SIGNALS_FX_RULES": json.dumps({"USD/KRW": {"levels": []}})})
    with pytest.raises(signals.SignalError):
        signals.load_config({"SIGNALS_FX_RULES": json.dumps({"USD/KRW": {"levels": [1400], "direction": "up"}})})
    with pytest.raises(signals.SignalError):
        signals.load_config({"SIGNALS_FX_MAX_AGE_HOURS": "0"})
    with pytest.raises(signals.SignalError):
        signals.load_config({"SIGNALS_ASSET_RULES": json.dumps({"NOPE": {"levels": [1]}})})


# ── 스냅샷 검증 · 읽기/쓰기 ────────────────────────────────────────────────────
def test_validate_signal_record_whitelist_and_honesty():
    good = _snap([_fx(), _news()])
    assert signals.validate_signals(good, now=NOW, env={})["fresh"] == 2

    for mutate, expected in [
        (lambda s: s["signals"][0].update(extra_field=1), "화이트리스트"),
        (lambda s: s["signals"][0].update(verified=False), "verified"),
        (lambda s: s["signals"][0].update(stale=True, freshness="stale"), "freshness"),
        (lambda s: s["signals"][0].pop("url"), "필수 필드"),
        (lambda s: s["signals"][0].update(url="http://example.com/x"), "url"),
        (lambda s: s.update(rogue=1), "화이트리스트"),
        (lambda s: s.update(schema=2), "schema"),
        (lambda s: s["quarantined"].append({"reason": "x", "secret": "leak"}), "화이트리스트"),
    ]:
        bad = json.loads(json.dumps(good))
        mutate(bad)
        with pytest.raises(signals.SignalError, match=expected):
            signals.validate_signals(bad, now=NOW, env={})


def test_snapshot_gets_stale_over_time_and_usable_signals_filters_it():
    snap = _snap([_fx("USD/KRW", 1455, NOW - timedelta(hours=1)), _news()])
    assert len(signals.usable_signals(snap, now=NOW, env={})) == 2
    later = NOW + timedelta(hours=30)                      # FX(24h) 는 오래됨, 뉴스(72h) 는 아직 신선
    summary = signals.validate_signals(snap, now=later, env={})
    assert summary["stale"] == 1 and summary["fresh"] == 1
    assert summary["warnings"]
    usable = signals.usable_signals(snap, now=later, env={})
    assert [r["id"] for r in usable] == [r["id"] for r in snap["signals"] if r["category"] == "news"]


def test_write_read_snapshot_atomic_permissions(tmp_path):
    snap = _snap([_fx()])
    path = signals.write_snapshot(dict(snap, _warnings=["내부용"]), tmp_path / "snap")
    assert path == (tmp_path / "snap" / "signals.json").resolve()
    assert (path.stat().st_mode & 0o777) == 0o600
    data = signals.read_snapshot(tmp_path / "snap")
    assert "_warnings" not in data
    assert signals.validate_signals(data, now=NOW, env={})["signals"] == 1
    with pytest.raises(signals.SignalError):
        signals.read_snapshot(tmp_path / "nope")
    (tmp_path / "bad.json").write_text("{oops", encoding="utf8")
    with pytest.raises(signals.SignalError):
        signals.read_snapshot(tmp_path / "bad.json")


# ── snapshots.py 연동 ──────────────────────────────────────────────────────────
def _raw_bundle(tmp_path):
    src = tmp_path / "raw"
    src.mkdir()
    (src / "raw-calendar.json").write_text(json.dumps([]), encoding="utf8")
    (src / "raw-cards.json").write_text(json.dumps({"as_of": _iso(NOW), "cards": [], "fixed_costs": []}), encoding="utf8")
    (src / "raw-budget.json").write_text(json.dumps({"day": "2026-12-26", "tokens": 0, "limit_tokens": 1000,
                                                      "usd": "0", "limit_usd": "1", "paused": False}), encoding="utf8")
    (src / "raw-signals.json").write_text(json.dumps([_fx(), _news()]), encoding="utf8")
    return src


def test_build_snapshots_includes_signals_and_validate(tmp_path):
    src = _raw_bundle(tmp_path)
    out = tmp_path / "snap"
    report = snapshots.build_snapshots(src, out, now=NOW, env={})
    assert report["ok"] is True
    assert "signals.json" in report["built"]
    data = json.loads((out / "signals.json").read_text(encoding="utf8"))
    assert len(data["signals"]) == 2
    val = snapshots.validate_snapshots(out, now=NOW, env={})
    assert val["ok"] is True and "signals.json" in val["checked"]
    assert val["summaries"]["signals"]["signals"] == 2
    # signals.json 이 없는 스냅샷 폴더는 예전과 같이 검증되고 missing 에 signals.json 이 없다
    (out / "signals.json").unlink()
    val2 = snapshots.validate_snapshots(out, now=NOW, env={})
    assert val2["ok"] is True and "signals.json" not in val2["missing"]


def test_invalid_signals_snapshot_fails_validation_and_build_is_all_or_nothing(tmp_path):
    src = _raw_bundle(tmp_path)
    out = tmp_path / "snap"
    assert snapshots.build_snapshots(src, out, now=NOW, env={})["ok"] is True
    before = (out / "signals.json").read_text(encoding="utf8")
    (src / "raw-signals.json").write_text(json.dumps({"signals": "nope"}), encoding="utf8")
    report = snapshots.build_snapshots(src, out, now=NOW, env={})
    assert report["ok"] is False
    assert (out / "signals.json").read_text(encoding="utf8") == before      # 기존 파일 그대로
    # 손으로 망가뜨린 signals.json 은 검증에서 걸린다
    broken = json.loads(before)
    broken["signals"][0]["verified"] = False
    (out / "signals.json").write_text(json.dumps(broken), encoding="utf8")
    val = snapshots.validate_snapshots(out, now=NOW, env={})
    assert val["ok"] is False and any("signals.json" in e for e in val["errors"])


# ── 피드 파서 ────────────────────────────────────────────────────────────────
RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>feed</title>
<item><title>ASML EUV 수출통제</title><link>https://example.com/a</link>
<pubDate>Fri, 26 Dec 2026 02:00:00 GMT</pubDate></item>
<item><title>날씨</title><link>https://example.com/b</link></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>
<entry><title>SK하이닉스 HBM 투자</title><link rel="alternate" href="https://example.com/atom/1"/>
<published>2026-12-26T01:00:00Z</published></entry></feed>"""


def test_parse_rss_and_atom_to_news_items():
    rss = signals.parse_feed(RSS, now=NOW, source_url="https://example.com/feed.xml", source_name="example.com")
    assert len(rss) == 2 and rss[0]["title"] == "ASML EUV 수출통제"
    assert rss[0]["observed_at"] == NOW.isoformat()
    assert rss[0]["published_at"].startswith("2026-12-26T11:00:00")
    atom = signals.parse_feed(ATOM, now=NOW, source_name="example.com")
    assert atom[0]["url"] == "https://example.com/atom/1" and atom[0]["published_at"].startswith("2026-12-26T10:00")
    snap = _snap(rss + atom)
    assert [r["severity"] for r in snap["signals"]] == ["alert", "watch"]


def test_parse_feed_rejects_doctype_entity_and_garbage():
    with pytest.raises(signals.SignalError, match="DOCTYPE"):
        signals.parse_feed("<!DOCTYPE x [<!ENTITY a 'b'>]><rss/>", now=NOW)
    with pytest.raises(signals.SignalError, match="XML"):
        signals.parse_feed("<not xml", now=NOW)
    with pytest.raises(signals.SignalError):
        signals.parse_feed(123, now=NOW)


def test_parse_json_feed_envelope_and_defaults():
    data = {"observed_at": _iso(NOW - timedelta(hours=2)),
            "signals": [{"type": "fx", "pair": "USD/KRW", "value": 1460}]}
    items = signals.parse_json_feed(data, now=NOW, source_url="https://example.com/feed.json", source_name="example.com")
    assert items[0]["source"] == "example.com" and items[0]["url"] == "https://example.com/feed.json"
    assert items[0]["observed_at"] == _iso(NOW - timedelta(hours=2))
    with pytest.raises(signals.SignalError):
        signals.parse_json_feed({"nope": []}, now=NOW)


# ── live-safe fetcher ────────────────────────────────────────────────────────
class StubHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, timeout_s, max_bytes):
        self.calls.append(url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _resp(body=b"{}", status=200, ctype="application/json", headers=None):
    return status, {"content-type": ctype, **(headers or {})}, body


def test_fetcher_rejects_unsafe_urls_before_any_request():
    http = StubHTTP([])
    fetcher = signals.PublicFetcher(http_get=http, sleep=lambda s: None)
    for url in ["http://example.com/f", "https://localhost/f", "https://127.0.0.1/f", "https://10.1.2.3/f",
                "https://169.254.169.254/latest", "https://u:p@example.com/f", "https://example.com:8443/f",
                "https://[::1]/f", "https://foo.local/f", "ftp://example.com/f", "not a url"]:
        with pytest.raises(signals.FetchError) as exc:
            fetcher.fetch(url, now=NOW)
        assert exc.value.kind == "unsafe_url"
    assert http.calls == []


def test_fetcher_429_backoff_then_success():
    sleeps = []
    http = StubHTTP([_resp(status=429, headers={"retry-after": "2"}), _resp(status=503), _resp(body=b'{"signals": []}')])
    fetcher = signals.PublicFetcher(http_get=http, sleep=sleeps.append, backoff_s=1.0)
    result = fetcher.fetch("https://example.com/feed.json", now=NOW)
    assert result["status"] == 200 and result["attempts"] == 3
    assert sleeps == [2.0, 2.0]          # Retry-After 2초 → 503 백오프 1.0*2 = 2


def test_fetcher_429_exhausted_then_breaker_opens_after_threshold(tmp_path):
    http = StubHTTP([_resp(status=429)] * 3 * 3)
    fetcher = signals.PublicFetcher(http_get=http, sleep=lambda s: None,
                                   breaker_path=tmp_path / "breaker.json")
    for _ in range(2):
        with pytest.raises(signals.FetchError) as exc:
            fetcher.fetch("https://example.com/feed.json", now=NOW)
        assert exc.value.kind == "rate_limited" and exc.value.status == 429
    assert len(http.calls) == 6            # 회로는 아직 닫힘
    with pytest.raises(signals.FetchError):
        fetcher.fetch("https://example.com/feed.json", now=NOW)   # 3번째 실패 → 회로 열림
    calls_after_open = len(http.calls)
    with pytest.raises(signals.FetchError) as exc:
        fetcher.fetch("https://example.com/feed.json", now=NOW)
    assert exc.value.kind == "circuit_open" and len(http.calls) == calls_after_open


def test_fetcher_timeout_server_error_redirect_content_type_size():
    # 타임아웃 → 재시도 후 네트워크 오류
    http = StubHTTP([TimeoutError("t"), TimeoutError("t"), TimeoutError("t")])
    fetcher = signals.PublicFetcher(http_get=http, sleep=lambda s: None)
    with pytest.raises(signals.FetchError) as exc:
        fetcher.fetch("https://example.com/f", now=NOW)
    assert exc.value.kind == "timeout" and len(http.calls) == 3
    # 5xx → 재시도 후 실패
    http2 = StubHTTP([_resp(status=502), _resp(status=500), _resp(status=503)])
    fetcher2 = signals.PublicFetcher(http_get=http2, sleep=lambda s: None)
    with pytest.raises(signals.FetchError) as exc2:
        fetcher2.fetch("https://example.com/f", now=NOW)
    assert exc2.value.kind == "server_error" and exc2.value.status == 503
    # 리다이렉트 → 공개 https 면 따라가고, 사설/비 https 면 거부
    loc = _resp(status=302, headers={"location": "https://cdn.example.com/feed.json"})
    ok = signals.PublicFetcher(http_get=StubHTTP([loc, _resp()]), sleep=lambda s: None)
    res = ok.fetch("https://example.com/f", now=NOW)
    assert res["final_url"] == "https://cdn.example.com/feed.json" and res["redirects"] == 1
    for bad_loc in ("http://cdn.example.com/f", "https://127.0.0.1/f", "https://user@example.com/f"):
        f = signals.PublicFetcher(http_get=StubHTTP([_resp(status=302, headers={"location": bad_loc})]),
                                  sleep=lambda s: None)
        with pytest.raises(signals.FetchError) as e:
            f.fetch("https://example.com/f", now=NOW)
        assert e.value.kind == "unsafe_redirect"
    too_many = [_resp(status=301, headers={"location": "https://example.com/loop"})] * 4
    f2 = signals.PublicFetcher(http_get=StubHTTP(too_many), sleep=lambda s: None, max_redirects=3)
    with pytest.raises(signals.FetchError) as e2:
        f2.fetch("https://example.com/f", now=NOW)
    assert e2.value.kind == "redirect"
    # 내용 유형 · 크기 상한
    f3 = signals.PublicFetcher(http_get=StubHTTP([_resp(body=b"<html>", ctype="text/html")]), sleep=lambda s: None)
    with pytest.raises(signals.FetchError) as e3:
        f3.fetch("https://example.com/f", now=NOW)
    assert e3.value.kind == "content_type"
    f4 = signals.PublicFetcher(http_get=StubHTTP([_resp(body=b"x" * 200)]), sleep=lambda s: None, max_bytes=100)
    with pytest.raises(signals.FetchError) as e4:
        f4.fetch("https://example.com/f", now=NOW)
    assert e4.value.kind == "size"


def test_fetcher_throttles_same_host():
    sleeps = []
    times = iter([0.0, 0.0, 0.2, 1.0])
    fetcher = signals.PublicFetcher(http_get=StubHTTP([_resp(), _resp()]), sleep=sleeps.append,
                                   monotonic=lambda: next(times, 10.0), min_interval_s=1.0)
    fetcher.fetch("https://example.com/a", now=NOW)
    fetcher.fetch("https://example.com/b", now=NOW)
    assert len(sleeps) == 1 and pytest.approx(sleeps[0], abs=1e-6) == 0.8


# ── live 수집 ────────────────────────────────────────────────────────────────
def test_collect_live_requires_signals_enabled_flag():
    with pytest.raises(PermissionError):
        signals.collect_live(["https://example.com/feed.xml"], now=NOW, env={"SIGNALS_ENABLED": "0"})
    with pytest.raises(PermissionError):
        signals.collect_live(["https://example.com/feed.xml"], now=NOW, env={})


def test_collect_live_with_stub_fetcher_logs_sources_and_continues_on_failure():
    http = StubHTTP([
        _resp(body=json.dumps({"observed_at": _iso(NOW - timedelta(hours=1)), "signals": [
            {"type": "fx", "pair": "USD/KRW", "value": 1462.0}]}).encode(), ctype="application/json"),
        _resp(body=RSS.encode(), ctype="application/rss+xml"),
        _resp(status=503), _resp(status=503), _resp(status=503),
    ])
    fetcher = signals.PublicFetcher(http_get=http, sleep=lambda s: None)
    snap = signals.collect_live(
        ["https://example.com/fx.json", "https://example.com/rss.xml", "https://example.com/broken.xml"],
        now=NOW, env={"SIGNALS_ENABLED": "1"}, fetcher=fetcher,
    )
    ids = {r["id"] for r in snap["signals"]}
    assert "fx:usd_krw" in ids and any(i.startswith("news:") for i in ids)
    log = snap["fetch_log"]
    assert [entry["ok"] for entry in log] == [True, True, False]
    assert log[2]["error"] == "server_error"
    assert snap["stats"]["accepted"] == len(snap["signals"]) >= 2
    # 저장 가능한 모양이고 안전한 스냅샷으로 검증된다
    clean = {k: v for k, v in snap.items() if not k.startswith("_")}
    assert signals.validate_signals(clean, now=NOW, env={"SIGNALS_ENABLED": "1"})["fresh"] == len(snap["signals"])


def test_collect_live_refuses_unsafe_url_without_request():
    http = StubHTTP([])
    fetcher = signals.PublicFetcher(http_get=http, sleep=lambda s: None)
    snap = signals.collect_live(["http://example.com/feed.xml"], now=NOW,
                                env={"SIGNALS_ENABLED": "1"}, fetcher=fetcher)
    assert snap["signals"] == [] and snap["fetch_log"][0]["error"] == "unsafe_url"
    assert http.calls == []


# ── CLI ─────────────────────────────────────────────────────────────────────
def _run_cli(*args, cwd=None):
    return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=cwd or REPO,
                          capture_output=True, text=True, timeout=120)


def test_cli_collect_signals_dry_run_and_write_and_validate(tmp_path):
    fixture = tmp_path / "raw-signals.json"
    fixture.write_text(json.dumps([_fx(), _news()]), encoding="utf8")
    out = tmp_path / "snap"
    p = _run_cli("--collect-signals", "--signals-fixture", str(fixture), "--signals-dry-run",
                 "--signals-out", str(out), "--signals-now", NOW.isoformat())
    assert p.returncode == 0, p.stderr
    assert "검증된 시그널" in p.stdout and "드라이런" in p.stdout
    assert not out.exists()

    p = _run_cli("--collect-signals", "--signals-fixture", str(fixture),
                 "--signals-out", str(out), "--signals-now", NOW.isoformat())
    assert p.returncode == 0, p.stderr
    assert (out / "signals.json").is_file()

    v = _run_cli("--validate-signals", str(out), "--signals-now", NOW.isoformat())
    assert v.returncode == 0, v.stderr
    assert "검증 통과" in v.stdout

    # 기준 시각이 48시간 뒤면 FX 는 오래되어 경고가 나오지만 검증 자체는 통과(구조·정직성 검사)
    v2 = _run_cli("--validate-signals", str(out / "signals.json"),
                  "--signals-now", (NOW + timedelta(hours=48)).isoformat())
    assert v2.returncode == 0 and "오래된 항목" in v2.stdout

    (tmp_path / "broken.json").write_text("{not json", encoding="utf8")
    bad = _run_cli("--validate-signals", str(tmp_path / "broken.json"))
    assert bad.returncode == 2


def test_cli_collect_signals_live_gate_and_input_errors(tmp_path):
    p = _run_cli("--collect-signals", "--signals-url", "https://example.com/feed.xml")
    assert p.returncode == 2 and "--signals-live" in p.stderr
    p2 = _run_cli("--collect-signals", "--signals-url", "https://example.com/feed.xml", "--signals-live")
    assert p2.returncode == 2 and "SIGNALS_ENABLED" in p2.stderr
    p3 = _run_cli("--collect-signals")
    assert p3.returncode == 2
    p4 = _run_cli("--collect-signals", "--signals-fixture", str(tmp_path / "missing.json"))
    assert p4.returncode == 2
