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


def _public_dns(_host):
    return ["93.184.216.34"]


def _fetcher(**kwargs):
    kwargs.setdefault("resolver", _public_dns)
    kwargs.setdefault("sleep", lambda _s: None)
    return signals.PublicFetcher(**kwargs)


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
    assert snap2["signals"][0]["unit"] == "원/100엔"


def test_fx_unit_conflicts_and_implausible_range_rejected():
    # 100엔 기준에 1엔 단위(per=1) 값 8.8 — 통과하면 안 된다(리뷰 P1)
    bad = [
        _fx("JPY/100KRW", 8.8, per=1),
        _fx("JPY/KRW", 8.8, per=1),
        _fx("JPY/100KRW", 880, unit="원"),             # 100 표시 없는 단위
        _fx("JPY/100KRW", 880, unit="USD/100JPY"),      # 다른 통화 단위 — 예전 검사는 '100' 만 보고 통과시켰다
        _fx("USD/KRW", 1450, unit="원/100엔"),
        _fx("USD/KRW", 1450, per=100),
        _fx("JPY/100KRW", 8.8),                        # 단위가 틀린 모양의 값 — 범위 밖
        _fx("USD/KRW", 99999),                          # 범위 밖
    ]
    reasons = [q["reason"] for q in _snap(bad)["quarantined"]]
    assert reasons == ["unit_conflict"] * 6 + ["out_of_range", "out_of_range"]
    # 올바른 단위 표기는 받는다
    ok = _snap([_fx("JPY/100KRW", 880, unit="원/100엔", per=100),
                _fx("JPY/100KRW", 880, unit="KRW/100JPY"),
                _fx("USD/KRW", 1450, unit="원", per=1)])
    assert all(r["id"] in {"fx:jpy_100krw", "fx:usd_krw"} for r in ok["signals"])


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


def test_delta_ignores_invalid_previous_snapshot():
    """이전 스냅샷이 구조·단위·범위 검증을 통과하지 못하면 델타를 쓰지 않는다(리뷰 3)."""
    prev_ok = _snap([_fx("JPY/100KRW", 870.0, NOW - timedelta(hours=6))])
    good = _snap([_fx("JPY/100KRW", 880.5)], previous=prev_ok)
    assert good["signals"][0]["delta"] == 10.5 and good["signals"][0]["delta_pct"] == 1.21
    # 잘못된 이전 엔화 값 1 을 넣어도 +87,900% 같은 델타가 나오면 안 된다
    bad_prev = json.loads(json.dumps(prev_ok))
    bad_prev["signals"][0].update(value=1.0, level=0, threshold=None, severity="info")
    collected = signals.collect_payloads([("fixture", [_fx("JPY/100KRW", 880.5)])], now=NOW, env={},
                                         previous=bad_prev)
    assert collected["signals"][0]["delta"] is None and collected["signals"][0]["delta_pct"] is None
    assert any("이전 시그널 스냅샷" in w for w in collected["_warnings"])
    # 단위가 다른 이전 스냅샷도 델타에 쓰지 않는다
    bad_unit = json.loads(json.dumps(prev_ok))
    bad_unit["signals"][0]["unit"] = "USD/100JPY"
    collected2 = signals.collect_payloads([("fixture", [_fx("JPY/100KRW", 880.5)])], now=NOW, env={},
                                         previous=bad_unit)
    assert collected2["signals"][0]["delta"] is None


def test_delta_requires_strictly_earlier_observation():
    """같은 시각의 관측값 여럿은 실제 가격 변동이 아니다 — 엄격히 이전 시각만 델타에 쓴다(리뷰 4)."""
    t = NOW - timedelta(hours=1)
    same_time = _snap([_fx("JPY/100KRW", 880.0, t), _fx("JPY/100KRW", 882.0, t)])
    rec = same_time["signals"][0]
    assert rec["value"] == 882.0 and rec["delta"] is None and rec["delta_pct"] is None
    assert same_time["stats"]["deduped"] == 1
    # 더 이른 관측이 있으면 그것을 기준으로
    earlier = _snap([_fx("JPY/100KRW", 875.0, t - timedelta(hours=2)),
                     _fx("JPY/100KRW", 880.0, t), _fx("JPY/100KRW", 882.0, t)])
    rec2 = earlier["signals"][0]
    assert rec2["value"] == 882.0 and rec2["delta"] == 7.0
    # 이전 스냅샷 관측 시각이 같으면(동시각) 델타 없음
    prev_same = _snap([_fx("JPY/100KRW", 870.0, t)])
    snap = _snap([_fx("JPY/100KRW", 882.0, t)], previous=prev_same)
    assert snap["signals"][0]["delta"] is None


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
    ({"type": "news", "title": "ASML EUV 소식", "url": "https://example.com/a", "observed_at": NOW.isoformat(),
      "source": "x"}, "missing_published"),
    ({"type": "fx", "pair": "USD/KRW", "value": 1450, "observed_at": NOW.isoformat(), "source": "x",
      "url": "https://example.com/a?token=abc123"}, "unsafe_url"),
    ({"type": "news", "title": "   ", "url": "https://example.com/a", "observed_at": NOW.isoformat(),
      "published_at": NOW.isoformat(), "source": "x"}, "missing_title"),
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


def test_news_with_wrong_or_missing_publish_date_is_not_fresh():
    # RSS 발행일이 없거나 깨져도 수집 시각으로 신선한 척하면 안 된다(리뷰 P1)
    rss = ("<rss version='2.0'><channel>"
           "<item><title>ASML EUV 소식</title><link>https://example.com/n1</link></item>"
           "<item><title>SK하이닉스 HBM</title><link>https://example.com/n2</link><pubDate>not-a-date</pubDate></item>"
           "</channel></rss>")
    items = signals.parse_feed(rss, now=NOW, source_name="example.com")
    assert all(item["published_at"] is None for item in items)
    snap = _snap(items)
    assert snap["signals"] == []
    assert [q["reason"] for q in snap["quarantined"]] == ["missing_published", "missing_published"]
    # 신선도 계산도 수집 시각이 아니라 발행 시각으로만 — 오래된 발행일은 usable 에서 빠진다
    snap2 = _snap([_news("ASML 기사", published=NOW - timedelta(hours=2),
                         url="https://example.com/fresh")])
    assert signals.usable_signals(snap2, now=NOW + timedelta(hours=80), env={}) == []


def test_asset_signal_optional_thresholds_and_value():
    snap = _snap([{"type": "asset", "symbol": "SOX", "value": 5120.5,
                   "observed_at": _iso(NOW - timedelta(hours=1)), "source": "idx",
                   "url": "https://example.com/sox"}])
    rec = snap["signals"][0]
    assert rec["id"] == "asset:sox" and rec["label"] == "SOX" and rec["value"] == 5120.5
    assert rec["severity"] == "info" and rec["threshold"] is None and rec["level"] is None
    assert rec["unit"] == "pt"                               # SOX 단위 고정
    env = {"SIGNALS_ASSET_RULES": json.dumps({"SOX": {"levels": [5000, 5500]}})}
    snap2 = _snap([{"type": "asset", "symbol": "SOX", "value": 5120.5,
                    "observed_at": _iso(NOW - timedelta(hours=1)), "source": "idx",
                    "url": "https://example.com/sox"}], env=env)
    assert snap2["signals"][0]["severity"] == "watch" and snap2["signals"][0]["threshold"] == 5000
    # GOLD 는 USD/oz 단위 고정 — 다른 단위는 거부
    gold = {"type": "asset", "symbol": "GOLD", "value": 2650.0, "unit": "USD/oz",
            "observed_at": _iso(NOW - timedelta(hours=1)), "source": "idx", "url": "https://example.com/gold"}
    assert _snap([gold])["signals"][0]["unit"] == "USD/oz"
    wrong_unit = dict(gold, unit="KRW/g")
    assert _snap([wrong_unit])["quarantined"][0]["reason"] == "unit_conflict"
    no_unit = {k: v for k, v in gold.items() if k != "unit"}
    assert _snap([no_unit])["signals"][0]["unit"] == "USD/oz"
    # 단계 기준(SIGNALS_ASSET_RULES)을 설정하지 않아도 기본 단위 범위는 강제한다
    for bad_value in (1.0, 999999.0):
        assert _snap([dict(gold, value=bad_value)])["quarantined"][0]["reason"] == "out_of_range"
    assert _snap([{"type": "asset", "symbol": "SOX", "value": 1e8, "observed_at": _iso(NOW - timedelta(hours=1)),
                   "source": "idx", "url": "https://example.com/sox"}])["quarantined"][0]["reason"] == "out_of_range"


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
    # 알려진 지표의 단위는 설정으로도 바꿀 수 없다(리뷰 3) — 허용 단위 동의어만 통과하고 정본 단위로 저장된다
    with pytest.raises(signals.SignalError, match="단위"):
        signals.load_config({"SIGNALS_FX_RULES": json.dumps({
            "JPY/100KRW": {"levels": [850, 875, 900], "unit": "USD/100JPY"}})})
    with pytest.raises(signals.SignalError, match="단위"):
        signals.load_config({"SIGNALS_ASSET_RULES": json.dumps({"GOLD": {"levels": [2500], "unit": "KRW/g"}})})
    ok = signals.load_config({"SIGNALS_FX_RULES": json.dumps({
        "JPY/100KRW": {"levels": [850, 875, 900], "unit": "KRW/100JPY"}})})
    assert ok["fx_rules"]["jpy_100krw"]["unit"] == "원/100엔"          # 정본 단위 고정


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


def test_validate_recomputes_fx_asset_rules_and_news_severity():
    """저장된 레코드의 값·단위·단계·심각도를 수집 때와 같은 규칙으로 다시 검증한다(리뷰 2)."""
    good = _snap([_fx("USD/KRW", 1455.0), _news("EU 수출통제 새 규정", url="https://example.com/n1")])
    assert signals.validate_signals(good, now=NOW, env={})["signals"] == 2
    fx_index = next(i for i, r in enumerate(good["signals"]) if r["category"] == "fx")
    news_index = next(i for i, r in enumerate(good["signals"]) if r["category"] == "news")
    tamper = [
        (lambda s: s["signals"][fx_index].update(value=1420.0), "기준"),          # 값만 바꿔 기준·단계 불일치
        (lambda s: s["signals"][fx_index].update(value=99999.0, level=0, threshold=None, severity="info"),
         "범위"),
        (lambda s: s["signals"][fx_index].update(unit="USD/100JPY"), "단위"),
        (lambda s: s["signals"][fx_index].update(severity="watch"), "심각도"),
        (lambda s: s["signals"][fx_index].update(threshold=1400), "기준"),
        (lambda s: s["signals"][fx_index].update(level=1, severity="watch"), "단계"),
        (lambda s: s["signals"][fx_index].update(label="다른 라벨"), "label"),
        (lambda s: s["signals"][fx_index].update(id="fx:eur_krw", dedupe_key="fx:eur_krw"), "통화쌍"),
        (lambda s: s["signals"][news_index].update(severity="info"), "키워드 기준"),
    ]
    for mutate, expected in tamper:
        bad = json.loads(json.dumps(good))
        mutate(bad)
        with pytest.raises(signals.SignalError, match=expected):
            signals.validate_signals(bad, now=NOW, env={})
    # 설정 규칙을 바꾸면 옛 스냅샷은 통과하지 못한다(다시 수집해야 함)
    env = {"SIGNALS_FX_RULES": json.dumps({"USD/KRW": {"levels": [1300, 1500]}})}
    with pytest.raises(signals.SignalError):
        signals.validate_signals(good, now=NOW, env=env)
    # GOLD/자산 규칙도 다시 검증한다
    asset = _snap([{"type": "asset", "symbol": "GOLD", "value": 2650.0,
                    "observed_at": _iso(NOW - timedelta(hours=1)), "source": "idx",
                    "url": "https://example.com/gold"}])
    assert signals.validate_signals(asset, now=NOW, env={})["signals"] == 1
    bad_asset = json.loads(json.dumps(asset))
    bad_asset["signals"][0]["unit"] = "KRW/g"
    with pytest.raises(signals.SignalError, match="단위"):
        signals.validate_signals(bad_asset, now=NOW, env={})
    bad_asset2 = json.loads(json.dumps(asset))
    bad_asset2["signals"][0]["value"] = 999999.0
    with pytest.raises(signals.SignalError, match="범위"):
        signals.validate_signals(bad_asset2, now=NOW, env={})


def test_snapshot_gets_stale_over_time_and_usable_signals_filters_it():
    snap = _snap([_fx("USD/KRW", 1455, NOW - timedelta(hours=1)), _news()])
    assert len(signals.usable_signals(snap, now=NOW, env={})) == 2
    later = NOW + timedelta(hours=30)                      # FX(24h) 는 오래됨, 뉴스(72h) 는 아직 신선
    summary = signals.validate_signals(snap, now=later, env={})
    assert summary["stale"] == 1 and summary["fresh"] == 1
    assert summary["warnings"]
    usable = signals.usable_signals(snap, now=later, env={})
    assert [r["id"] for r in usable] == [r["id"] for r in snap["signals"] if r["category"] == "news"]


def test_future_observed_at_is_rejected_even_with_valid_published_at():
    """뉴스 발행 시각이 정상이어도 관측 시각이 미래면 검증에서 빠져야 한다(리뷰 3)."""
    snap = _snap([_fx(), _news()])
    news_idx = next(i for i, r in enumerate(snap["signals"]) if r["category"] == "news")
    tampered = json.loads(json.dumps(snap))
    tampered["signals"][news_idx]["observed_at"] = _iso(NOW + timedelta(days=2))
    summary = signals.validate_signals(tampered, now=NOW, env={})
    assert summary["future"] == 1 and any("미래" in w for w in summary["warnings"])
    usable = signals.usable_signals(tampered, now=NOW, env={})
    assert [r["category"] for r in usable] == ["fx"]
    # 반대로 수집 시 observed_at 이 미래면 이미 격리된다
    assert _snap([_fx("USD/KRW", 1455, NOW + timedelta(hours=1))])["quarantined"][0]["reason"] == "future_timestamp"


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


def test_parse_atom_separates_published_from_updated():
    # updated 가 published 보다 먼저 나와도 발행 시각은 published — 30일 전 뉴스가 신선해지면 안 된다(리뷰 2)
    old = NOW - timedelta(days=30)
    atom = ("<?xml version='1.0' encoding='utf-8'?>"
            "<feed xmlns='http://www.w3.org/2005/Atom'><title>t</title>"
            f"<entry><title>ASML EUV 수출통제</title><link rel='alternate' href='https://example.com/old'/>"
            f"<updated>{_iso(NOW - timedelta(hours=1))}</updated><published>{_iso(old)}</published></entry>"
            "<entry><title>SK하이닉스 HBM</title><link href='https://example.com/only-updated'/>"
            f"<updated>{_iso(NOW - timedelta(hours=1))}</updated></entry></feed>")
    items = signals.parse_feed(atom, now=NOW, source_name="example.com")
    assert items[0]["published_at"] == old.isoformat() and items[1]["published_at"] is None
    snap = _snap(items)
    assert snap["signals"] == []
    assert sorted(q["reason"] for q in snap["quarantined"]) == ["missing_published", "stale"]


def test_parse_feed_rejects_doctype_entity_and_unsupported_structure():
    with pytest.raises(signals.SignalError, match="DOCTYPE"):
        signals.parse_feed("<!DOCTYPE x [<!ENTITY a 'b'>]><rss/>", now=NOW)
    with pytest.raises(signals.SignalError, match="XML"):
        signals.parse_feed("<not xml", now=NOW)
    with pytest.raises(signals.SignalError):
        signals.parse_feed(123, now=NOW)
    # HTTP 200 이어도 RSS/Atom 이 아닌 XML 은 성공(빈 피드)이 아니라 파싱 실패다(리뷰 3)
    with pytest.raises(signals.SignalError, match="XML 구조"):
        signals.parse_feed("<error>not a feed</error>", now=NOW)
    # 구조가 맞는 빈 피드는 오류가 아니라 정상적으로 빈 목록
    assert signals.parse_feed("<rss version='2.0'><channel><title>x</title></channel></rss>", now=NOW) == []
    # 필수 구조가 빠진 RSS/Atom 는 가짜 빈 피드로 통과시키지 않는다(리뷰 4)
    for bad_xml in ("<rss><error>upstream failed</error></rss>",
                    "<rss version='2.0'></rss>",
                    "<feed xmlns='http://www.w3.org/2005/Atom'><error/></feed>",
                    "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'></rdf:RDF>"):
        with pytest.raises(signals.SignalError, match="feed:"):
            signals.parse_feed(bad_xml, now=NOW)


def test_collect_live_non_feed_xml_marks_failure_and_all_failed():
    http = StubHTTP([_resp(body=b"<error>not a feed</error>", ctype="text/xml")])
    snap = signals.collect_live(["https://example.com/bad.xml"], now=NOW, env={"SIGNALS_ENABLED": "1"},
                                fetcher=_fetcher(http_get=http))
    assert snap["signals"] == [] and snap["_all_failed"] is True
    assert snap["fetch_log"][0]["ok"] is False and snap["fetch_log"][0]["error"] == "parse"
    # 진짜 빈 RSS 는 성공(항목 0)으로 본다
    empty = StubHTTP([_resp(body=b"<rss version='2.0'><channel><title>x</title></channel></rss>",
                            ctype="application/rss+xml")])
    snap2 = signals.collect_live(["https://example.com/empty.xml"], now=NOW, env={"SIGNALS_ENABLED": "1"},
                                 fetcher=_fetcher(http_get=empty))
    assert snap2["fetch_log"][0]["ok"] is True and snap2["_all_failed"] is False
    # <rss><error>…</error></rss> 도 실패 — 기존 스냅샷을 덮어쓰지 않는다
    http2 = StubHTTP([_resp(body=b"<rss><error>upstream failed</error></rss>", ctype="text/xml")])
    snap3 = signals.collect_live(["https://example.com/bad2.xml"], now=NOW, env={"SIGNALS_ENABLED": "1"},
                                 fetcher=_fetcher(http_get=http2))
    assert snap3["_all_failed"] is True and snap3["fetch_log"][0]["error"] == "parse"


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
    fetcher = _fetcher(http_get=http)
    for url in ["http://example.com/f", "https://localhost/f", "https://127.0.0.1/f", "https://10.1.2.3/f",
                "https://169.254.169.254/latest", "https://u:p@example.com/f", "https://example.com:8443/f",
                "https://[::1]/f", "https://foo.local/f", "ftp://example.com/f", "not a url",
                "https://example.com/f?token=abc"]:
        with pytest.raises(signals.FetchError) as exc:
            fetcher.fetch(url, now=NOW)
        assert exc.value.kind == "unsafe_url"
    assert http.calls == []


def test_fetcher_ssrf_dns_resolution_and_rebinding_blocked():
    # 호스트 이름은 정상이지만 DNS 가 사설/루프백/링크로컬/CGNAT/매핑 IPv6 IP 를 주면 거부한다
    http = StubHTTP([])
    for bad_ips in (["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["93.184.216.34", "192.168.0.1"],
                    ["::1"], ["fe80::1"], ["not-an-ip"], ["100.64.0.1"], ["100.127.255.254"],
                    ["::ffff:127.0.0.1"], ["::ffff:10.0.0.5"]):
        fetcher = _fetcher(http_get=http, resolver=lambda _h, ips=bad_ips: list(ips))
        with pytest.raises(signals.FetchError) as exc:
            fetcher.fetch("https://feeds.example.com/rss.xml", now=NOW)
        assert exc.value.kind == "unsafe_ip"
    assert http.calls == []
    # 공인 IPv4 매핑 IPv6 는 통과
    ok = _fetcher(http_get=StubHTTP([_resp()]), resolver=lambda _h: ["::ffff:93.184.216.34"])
    assert ok.fetch("https://feeds.example.com/rss.xml", now=NOW)["status"] == 200
    # DNS 실패는 dns_failed 로 닫힌다
    def broken(_host):
        raise OSError("dns down")
    with pytest.raises(signals.FetchError) as exc:
        _fetcher(http_get=StubHTTP([]), resolver=broken).fetch("https://feeds.example.com/rss.xml", now=NOW)
    assert exc.value.kind == "dns_failed"
    # 리다이렉트 대상 호스트도 다시 확인한다 — 공개 IP → 사설 IP 로 튀면 거부
    replies = {"feeds.example.com": ["93.184.216.34"], "internal.example.com": ["10.0.0.9"]}
    f = _fetcher(http_get=StubHTTP([_resp(status=302, headers={"location": "https://internal.example.com/x"})]),
                 resolver=lambda h: list(replies[h]))
    with pytest.raises(signals.FetchError) as exc2:
        f.fetch("https://feeds.example.com/rss.xml", now=NOW)
    assert exc2.value.kind == "unsafe_ip"


def test_default_http_get_connects_to_pinned_ip_with_host_sni(monkeypatch):
    seen = {}

    class FakeResp:
        status = 200
        def getheaders(self):
            return [("Content-Type", "application/json")]
        def read(self, _n=0):
            return b"" if seen.get("done") else seen.setdefault("done", True) and b'{"signals": []}'

    class FakeConn:
        def __init__(self, host, connect_ip, *, timeout_s, context):
            seen["host"], seen["ip"] = host, connect_ip
        def request(self, method, target, headers=None):
            seen["target"] = target
        def getresponse(self):
            return FakeResp()
        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(signals, "_PinnedHTTPSConnection", FakeConn)
    status, _headers, body = signals._default_http_get("https://feeds.example.com/rss.xml?x=1", 5.0, 1000,
                                                        "93.184.216.34")
    assert status == 200 and body.startswith(b"{")
    assert seen["host"] == "feeds.example.com" and seen["ip"] == "93.184.216.34"
    assert seen["target"] == "/rss.xml?x=1" and seen["closed"] is True


def test_fetcher_uses_resolved_ip_through_injected_transport():
    order = []

    def resolver(host):
        order.append(host)
        return ["93.184.216.34"]

    fetcher = _fetcher(http_get=StubHTTP([_resp()]), resolver=resolver)
    assert fetcher.fetch("https://feeds.example.com/rss.xml", now=NOW)["status"] == 200
    assert order == ["feeds.example.com"]


def test_fetcher_429_backoff_then_success():
    sleeps = []
    http = StubHTTP([_resp(status=429, headers={"retry-after": "2"}), _resp(status=503), _resp(body=b'{"signals": []}')])
    fetcher = _fetcher(http_get=http, sleep=sleeps.append, backoff_s=1.0)
    result = fetcher.fetch("https://example.com/feed.json", now=NOW)
    assert result["status"] == 200 and result["attempts"] == 3
    assert sleeps == [2.0, 2.0]          # Retry-After 2초 → 503 백오프 1.0*2 = 2


def test_fetcher_429_exhausted_then_breaker_opens_after_threshold(tmp_path):
    http = StubHTTP([_resp(status=429)] * 3 * 3)
    fetcher = _fetcher(http_get=http, breaker_path=tmp_path / "breaker.json")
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
    fetcher = _fetcher(http_get=http)
    with pytest.raises(signals.FetchError) as exc:
        fetcher.fetch("https://example.com/f", now=NOW)
    assert exc.value.kind == "timeout" and len(http.calls) == 3
    # 5xx → 재시도 후 실패
    http2 = StubHTTP([_resp(status=502), _resp(status=500), _resp(status=503)])
    fetcher2 = _fetcher(http_get=http2)
    with pytest.raises(signals.FetchError) as exc2:
        fetcher2.fetch("https://example.com/f", now=NOW)
    assert exc2.value.kind == "server_error" and exc2.value.status == 503
    # 리다이렉트 → 공개 https 면 따라가고, 사설/비 https 면 거부
    loc = _resp(status=302, headers={"location": "https://cdn.example.com/feed.json"})
    ok = _fetcher(http_get=StubHTTP([loc, _resp()]))
    res = ok.fetch("https://example.com/f", now=NOW)
    assert res["final_url"] == "https://cdn.example.com/feed.json" and res["redirects"] == 1
    for bad_loc in ("http://cdn.example.com/f", "https://127.0.0.1/f", "https://user@example.com/f"):
        f = _fetcher(http_get=StubHTTP([_resp(status=302, headers={"location": bad_loc})]))
        with pytest.raises(signals.FetchError) as e:
            f.fetch("https://example.com/f", now=NOW)
        assert e.value.kind == "unsafe_redirect"
    too_many = [_resp(status=301, headers={"location": "https://example.com/loop"})] * 4
    f2 = _fetcher(http_get=StubHTTP(too_many), max_redirects=3)
    with pytest.raises(signals.FetchError) as e2:
        f2.fetch("https://example.com/f", now=NOW)
    assert e2.value.kind == "redirect"
    # 내용 유형 · 크기 상한
    f3 = _fetcher(http_get=StubHTTP([_resp(body=b"<html>", ctype="text/html")]))
    with pytest.raises(signals.FetchError) as e3:
        f3.fetch("https://example.com/f", now=NOW)
    assert e3.value.kind == "content_type"
    f4 = _fetcher(http_get=StubHTTP([_resp(body=b"x" * 200)]), max_bytes=100)
    with pytest.raises(signals.FetchError) as e4:
        f4.fetch("https://example.com/f", now=NOW)
    assert e4.value.kind == "size"


def test_fetcher_throttles_same_host():
    sleeps = []
    times = iter([0.0, 0.0, 0.2, 1.0])
    fetcher = _fetcher(http_get=StubHTTP([_resp(), _resp()]), sleep=sleeps.append,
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
    fetcher = _fetcher(http_get=http)
    snap = signals.collect_live(
        ["https://example.com/fx.json", "https://example.com/rss.xml", "https://example.com/broken.xml"],
        now=NOW, env={"SIGNALS_ENABLED": "1"}, fetcher=fetcher,
    )
    ids = {r["id"] for r in snap["signals"]}
    assert "fx:usd_krw" in ids and any(i.startswith("news:") for i in ids)
    log = snap["fetch_log"]
    assert [entry["ok"] for entry in log] == [True, True, False]
    assert log[2]["error"] == "server_error"
    assert snap["_all_failed"] is False
    # 저장 가능한 모양이고 안전한 스냅샷으로 검증된다
    clean = {k: v for k, v in snap.items() if not k.startswith("_")}
    assert signals.validate_signals(clean, now=NOW, env={"SIGNALS_ENABLED": "1"})["fresh"] == len(snap["signals"])


def test_collect_live_all_failed_flagged_and_does_not_leave_bad_log():
    http = StubHTTP([_resp(status=503)] * 3)
    snap = signals.collect_live(["https://example.com/feed.xml"], now=NOW, env={"SIGNALS_ENABLED": "1"},
                                fetcher=_fetcher(http_get=http))
    assert snap["_all_failed"] is True and snap["signals"] == []


def test_collect_live_refuses_unsafe_url_and_redacts_fetch_log():
    http = StubHTTP([])
    fetcher = _fetcher(http_get=http)
    secret_url = "https://user:s3cr3t@example.com/feed.xml?api_key=SUPERSECRET"
    encoded_url = "https://example.com/feed.xml?%74oken=ENC_SECRET"
    encoded_url2 = "https://example.com/feed.xml?to%256ben=DOUBLE_ENC"
    snap = signals.collect_live([secret_url, encoded_url, encoded_url2, "http://example.com/plain.xml"], now=NOW,
                                env={"SIGNALS_ENABLED": "1"}, fetcher=fetcher)
    assert snap["signals"] == [] and len(http.calls) == 0
    assert [e["error"] for e in snap["fetch_log"]] == ["unsafe_url"] * 4
    assert [e["url"] for e in snap["fetch_log"]] == ["https://example.com/feed.xml", "https://example.com/feed.xml",
                                                        "https://example.com/feed.xml", ""]
    dumped = json.dumps(snap)
    for secret in ("s3cr3t", "SUPERSECRET", "api_key", "ENC_SECRET", "DOUBLE_ENC", "%74oken"):
        assert secret not in dumped
    clean = {k: v for k, v in snap.items() if not k.startswith("_")}
    assert signals.validate_signals(clean, now=NOW, env={})["quarantined"] == 0


def test_fetch_log_validation_rejects_unredacted_urls():
    snap = _snap([_fx()])
    snap["fetch_log"] = [{"url": "https://user:pw@example.com/feed.xml", "ok": False, "error": "unsafe_url",
                          "items": 0, "attempts": 0}]
    with pytest.raises(signals.SignalError, match="인증정보"):
        signals.validate_signals(snap, now=NOW, env={})
    snap["fetch_log"] = [{"url": "https://example.com/feed.xml?token=x", "ok": True, "error": None,
                          "items": 0, "attempts": 1}]
    with pytest.raises(signals.SignalError):
        signals.validate_signals(snap, now=NOW, env={})
    snap["fetch_log"] = [{"url": "https://example.com/feed.xml", "ok": True, "error": None,
                          "items": 0, "attempts": 1}]
    assert signals.validate_signals(snap, now=NOW, env={})["signals"] == 1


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
    assert "외부 호출 0회" in p.stdout and "형식·신선도" in p.stdout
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


def test_cli_dry_run_flag_is_honored_for_signals(tmp_path):
    fixture = tmp_path / "raw-signals.json"
    fixture.write_text(json.dumps([_fx()]), encoding="utf8")
    out = tmp_path / "snap"
    p = _run_cli("--dry-run", "--collect-signals", "--signals-fixture", str(fixture),
                 "--signals-out", str(out), "--signals-now", NOW.isoformat())
    assert p.returncode == 0, p.stderr
    assert "드라이런" in p.stdout and not out.exists()
    p2 = _run_cli("--dry-run", "--collect-signals", "--signals-url", "https://example.com/feed.xml",
                  "--signals-live")
    assert p2.returncode == 2 and ("--dry-run" in p2.stderr or "드라이런" in p2.stderr)


def test_cli_collect_signals_live_gate_and_input_errors(tmp_path):
    p = _run_cli("--collect-signals", "--signals-url", "https://example.com/feed.xml")
    assert p.returncode == 2 and "--signals-live" in p.stderr
    p2 = _run_cli("--collect-signals", "--signals-url", "https://example.com/feed.xml", "--signals-live")
    assert p2.returncode == 2 and "SIGNALS_ENABLED" in p2.stderr
    p3 = _run_cli("--collect-signals")
    assert p3.returncode == 2
    p4 = _run_cli("--collect-signals", "--signals-fixture", str(tmp_path / "missing.json"))
    assert p4.returncode == 2
    p5 = _run_cli("--collect-signals", "--signals-url", "https://example.com/feed.xml", "--signals-live",
                  "--signals-dry-run")
    assert p5.returncode == 2 and "픽스처" in p5.stderr


def test_cli_all_feeds_failed_keeps_existing_snapshot(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import debate.jarvis as jarvis
    from debate import signals as sigs

    out = tmp_path / "snap"
    fixture = tmp_path / "raw-signals.json"
    fixture.write_text(json.dumps([_fx()]), encoding="utf8")
    good = _run_cli("--collect-signals", "--signals-fixture", str(fixture),
                    "--signals-out", str(out), "--signals-now", NOW.isoformat())
    assert good.returncode == 0, good.stderr
    before = (out / "signals.json").read_text(encoding="utf8")

    monkeypatch.setenv("SIGNALS_ENABLED", "1")
    fake = {"schema": 1, "generated_at": NOW.isoformat(), "signals": [], "quarantined": [],
            "stats": {"received": 0, "accepted": 0, "quarantined": 0, "deduped": 0, "filtered": 0, "superseded": 0},
            "sources": [], "fetch_log": [{"url": "https://example.com/f.xml", "ok": False, "error": "server_error",
                                          "items": 0, "attempts": 3}], "_all_failed": True, "_warnings": []}
    monkeypatch.setattr(sigs, "collect_live", lambda *a, **k: dict(fake))
    args = SimpleNamespace(validate_signals=None, collect_signals=True, signals_fixture=None,
                           signals_url=["https://example.com/f.xml"], signals_live=True,
                           signals_dry_run=False, signals_out=str(out), signals_now=NOW.isoformat(),
                           dry_run=False)
    with pytest.raises(SystemExit) as exc:
        jarvis.signals_cli(args)
    assert exc.value.code == 2
    assert (out / "signals.json").read_text(encoding="utf8") == before


def test_build_snapshots_keeps_existing_signals_when_only_budget_updates(tmp_path):
    # 리뷰 P1 — 기존 signals.json 이 있는 상태에서 예산만 갱신해도 빌드가 통과해야 한다
    src = _raw_bundle(tmp_path)
    out = tmp_path / "snap"
    assert snapshots.build_snapshots(src, out, now=NOW, env={})["ok"] is True
    signals_before = (out / "signals.json").read_text(encoding="utf8")
    (src / "raw-signals.json").unlink()
    budget = json.loads((src / "raw-budget.json").read_text(encoding="utf8"))
    budget["tokens"] = 10
    (src / "raw-budget.json").write_text(json.dumps(budget), encoding="utf8")
    report = snapshots.build_snapshots(src, out, now=NOW, env={})
    assert report["ok"] is True, report["errors"]
    assert (out / "signals.json").read_text(encoding="utf8") == signals_before
    assert "signals.json" in snapshots.validate_snapshots(out, now=NOW, env={})["checked"]
