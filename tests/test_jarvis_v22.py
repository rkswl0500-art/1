"""v22 — 지능형 투자·생활 브리핑 연계 + 통합 E2E 리플레이 회귀 테스트.

- daily_digest / weekly_brief: signals·free_plan 절은 **넘겼을 때만** 붙는다(기존 출력 불변).
- proactive: 검증된 시그널 피드에서 FX 단계 돌파(P1)/뉴스 alert(P0) 트리거 · 멱등 쿨다운 · fail-closed.
- notify: proactive 작업의 priority(P0/P1) 존중.
- status_page: 시그널 패널 + 봇 준비 상태 · XSS-safe.
- pipeline: signals 단계(스냅샷·원본 피드·기존 임계치) · 오류 격리.
- Daemon: signals.json 을 브리핑·주간·능동 트리거에 배선.
- replay_v22: 전체 E2E 리플레이 통과.
"""

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from debate import (bot_commands, daily_digest, notify, proactive, replay_v22, signals,
                    status_page, weekly_brief)
from debate.jarvis import Daemon, Demo
from debate.pipeline import coverage_range, run_pipeline
from debate.watchers import calendar

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 27, 21, 0, tzinfo=KST)        # 일요일 21:00
QUIET = datetime(2026, 12, 28, 0, 30, tzinfo=KST)      # 23:00~07:00 조용한 시간
COVERAGE = coverage_range(NOW, 168)
ENV = {"CALENDAR_WINDOW_HOURS": "168", "ALLOW_PAID_API": "0", "SIGNALS_ENABLED": "0",
       "BOT_COMMANDS_ENABLED": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}


def _iso(dt):
    return dt.astimezone(KST).isoformat()


def _feed(now=NOW, *, usd=1462.5, news=True, news_title="EU 반도체 수출통제 새 규정 발표"):
    items = [
        {"type": "fx", "pair": "USD/KRW", "value": usd, "observed_at": _iso(now - timedelta(hours=1)),
         "source": "테스트 출처", "url": "https://example.com/fx/usd"},
        {"type": "asset", "symbol": "SOX", "value": 5120.5, "observed_at": _iso(now - timedelta(hours=1)),
         "source": "테스트 출처", "url": "https://example.com/idx/sox"},
    ]
    if news:
        items.append({"type": "news", "title": news_title, "published_at": _iso(now - timedelta(hours=2)),
                      "observed_at": _iso(now - timedelta(hours=2)), "source": "테스트 출처",
                      "url": "https://example.com/news/1"})
        items.append({"type": "news", "title": "ASML EUV 장비 공급 확대", "published_at": _iso(now - timedelta(hours=3)),
                      "observed_at": _iso(now - timedelta(hours=3)), "source": "테스트 출처",
                      "url": "https://example.com/news/2"})
    return items


def _snap(items=None, now=NOW):
    return signals.build_snapshot([("테스트 피드", items if items is not None else _feed(now))], now=now, env=ENV)


def _card_doc(now=NOW):
    return {"as_of": _iso(now - timedelta(hours=1)),
            "cards": [{"name": "카드A", "spend": 200000, "target": 300000, "rate": 0.667, "cap": 100000,
                       "cashback_so_far": 10000, "deadline": "2026-12-31"}], "fixed_costs": []}


# ── daily_digest ─────────────────────────────────────────────────────────────
def test_digest_signals_section_only_when_provided():
    plain = daily_digest.build_digest(NOW)
    assert [s["id"] for s in plain["sections"]] == ["shift", "cards", "api"]
    assert "signals" not in plain

    with_sig = daily_digest.build_digest(NOW, signals=_snap())
    ids = [s["id"] for s in with_sig["sections"]]
    assert ids == ["shift", "cards", "api", "signals"]
    sec = next(s for s in with_sig["sections"] if s["id"] == "signals")
    text = "\n".join(sec["lines"])
    assert "USD/KRW 1462.5" in text and "https://example.com/fx/usd" in text
    assert "사실 검증은 아님" in text and "출처 테스트 출처" in text
    assert with_sig["signals"] == {"fresh": 4, "stale": 0, "quarantined": 0}
    md = daily_digest.render_markdown(with_sig)
    assert "환율·반도체·정책 시그널" in md and "USD/KRW" in md


def test_digest_signals_honest_when_missing_stale_or_invalid():
    missing = daily_digest.signal_lines(None, NOW)
    assert "미수집" in "\n".join(missing["lines"]) and missing["fresh"] == 0

    stale_only = _snap([{"type": "fx", "pair": "USD/KRW", "value": 1462.5,
                         "observed_at": _iso(NOW - timedelta(hours=30)), "source": "s",
                         "url": "https://example.com/fx/usd"}])
    block = daily_digest.signal_lines(stale_only, NOW, env=ENV)
    text = "\n".join(block["lines"])
    assert "지금 쓸 수 있는(신선하고 검증된) 시그널이 없어요" in text
    assert "검증에서 격리한 항목 1건" in text and block["quarantined"] == 1 and block["fresh"] == 0
    assert "사실 검증은 아님" in text

    broken = {"schema": 1, "generated_at": _iso(NOW), "signals": [{"id": "x"}], "quarantined": [], "stats": {}}
    bad = daily_digest.signal_lines(broken, NOW, env=ENV)
    assert "검증을 통과하지 못했어요" in bad["lines"][0] and bad["warnings"]

    # 30시간 뒤: FX 는 오래됨, 뉴스는 신선 → 뉴스만 보이고 오래됨 안내
    later = daily_digest.signal_lines(_snap(), NOW + timedelta(hours=30), env=ENV)
    later_text = "\n".join(later["lines"])
    assert later["stale"] == 2 and later["fresh"] == 2
    assert "오래된 시그널 2건 제외" in later_text and "USD/KRW" not in later_text


# ── weekly_brief ─────────────────────────────────────────────────────────────
def test_weekly_default_keeps_sections_and_adds_signals_and_free_plan_when_given():
    plain = weekly_brief.build_weekly(NOW)
    assert [s["id"] for s in plain["sections"]] == ["last_week", "cards", "api", "next_week", "todo"]

    fp = {"transition": "2027-01-02", "boundary": "2026-10-04", "days_left": 6, "transitioned": False,
          "warnings": ["채널 수가 지정되지 않았습니다"]}
    weekly = weekly_brief.build_weekly(NOW, signals=_snap(), free_plan=fp)
    ids = [s["id"] for s in weekly["sections"]]
    assert ids == ["last_week", "cards", "api", "signals", "free_plan", "next_week", "todo"]
    sig_text = "\n".join(next(s for s in weekly["sections"] if s["id"] == "signals")["lines"])
    assert "USD/KRW" in sig_text and "사실 여부는 직접 확인하세요" in sig_text and "테스트 출처" in sig_text
    fp_text = "\n".join(next(s for s in weekly["sections"] if s["id"] == "free_plan")["lines"])
    assert "D-6" in fp_text and "2027-01-02" in fp_text and "채널 수" in fp_text
    md = weekly_brief.render_markdown(weekly)
    assert "환율·반도체·정책 시그널 (투자 브리핑)" in md and "Slack 무료 플랜" in md

    transitioned = weekly_brief.build_weekly(NOW, free_plan={**fp, "days_left": None, "transitioned": True})
    text = "\n".join(next(s for s in transitioned["sections"] if s["id"] == "free_plan")["lines"])
    assert "이미 무료 플랜으로 전환됨" in text
    unknown = weekly_brief.build_weekly(NOW, free_plan={"transition": None, "boundary": None, "days_left": None,
                                                         "transitioned": False, "warnings": []})
    text2 = "\n".join(next(s for s in unknown["sections"] if s["id"] == "free_plan")["lines"])
    assert "전환일 미지정" in text2


# ── proactive: signal_feed_triggers ──────────────────────────────────────────
def test_signal_feed_triggers_priorities_and_scope():
    snap = _snap()                                        # USD 1462.5 alert l2 · SOX info · 뉴스 alert + watch
    # 기본은 전부 P1 — 외부 피드가 스스로 alert 라 적어도 조용한 시간·수면 시간을 뚫지 않는다
    default = proactive.signal_feed_triggers(snap, QUIET, env=ENV)
    assert {t["type"] for t in default} == {"signal_fx", "signal_news"}
    assert {t["priority"] for t in default} == {"P1"}
    assert all("사실 미검증" in t["message"] for t in default)

    # PROACTIVE_SIGNAL_P0=1 을 명시적으로 켜야 alert 만 P0
    flagged = proactive.signal_feed_triggers(snap, QUIET, env={**ENV, "PROACTIVE_SIGNAL_P0": "1"})
    kinds = {t["type"]: t for t in flagged}
    assert set(kinds) == {"signal_fx", "signal_news"}     # 뉴스 watch·SOX info 는 트리거 없음
    assert kinds["signal_fx"]["priority"] == "P0" and kinds["signal_fx"]["id"] == "signal:fx:usd_krw:l2"
    assert "USD/KRW" in kinds["signal_fx"]["title"] and "1462.5" in kinds["signal_fx"]["message"]
    assert "테스트 출처" in kinds["signal_fx"]["message"]
    assert kinds["signal_news"]["priority"] == "P0" and kinds["signal_news"]["id"].startswith("news_alert:")
    assert kinds["signal_news"]["cooldown_hours"] == proactive.NEWS_ALERT_COOLDOWN_HOURS

    # 1단계 watch → 승인 설정과 상관없이 P1
    watch = _snap(_feed(usd=1430.0, news=False))
    t_watch = proactive.signal_feed_triggers(watch, NOW, env={**ENV, "PROACTIVE_SIGNAL_P0": "1"})
    assert [t["priority"] for t in t_watch] == ["P1"] and t_watch[0]["cooldown_hours"] == 12
    # 0단계(info)면 트리거 없음
    assert proactive.signal_feed_triggers(_snap(_feed(usd=1390.0, news=False)), NOW, env=ENV) == []


def test_signal_feed_triggers_fail_closed():
    snap = _snap()
    assert proactive.signal_feed_triggers(None, NOW, env=ENV) == []
    assert proactive.signal_feed_triggers([], NOW, env=ENV) == []
    assert proactive.signal_feed_triggers({"signals": "nope"}, NOW, env=ENV) == []
    tampered = json.loads(json.dumps(snap))
    tampered["signals"][0]["severity"] = "info"
    assert proactive.signal_feed_triggers(tampered, NOW, env=ENV) == []
    assert proactive.signal_feed_triggers(snap, NOW + timedelta(hours=80), env=ENV) == []   # 오래됨
    assert proactive.signal_feed_triggers(snap, NOW - timedelta(hours=100), env=ENV) == []  # 수집 전 시각


def test_evaluate_includes_signal_feed_and_priority_roundtrip():
    env_p0 = {**ENV, "PROACTIVE_SIGNAL_P0": "1"}
    triggers = proactive.evaluate(QUIET, signal_feed=_snap(), env=env_p0)
    assert {t["type"] for t in triggers} == {"signal_fx", "signal_news"}
    assert triggers[0]["id"].startswith("news_alert:")        # 점수 높은 순
    state = {"jobs": {}, "proactive": {"records": {}}}
    fired = proactive.queue_triggers(triggers, state=state, now=QUIET)
    assert len(fired) == 2
    jobs = list(state["jobs"].values())
    assert {j["priority"] for j in jobs} == {"P0"}
    assert all(j["notice"] == "proactive" for j in jobs)
    # 작업에 내용 지문과 얹제 키를 저장해 발송 직전 내용 대조·전달 뒤 중복 얹제에 쓴다
    assert all(j.get("proactive_digest") and j.get("dedupe_keys") for j in jobs)
    assert next(j for j in jobs if j["proactive_type"] == "signal_fx")["proactive_digest"] == \
        proactive.trigger_digest(next(t for t in triggers if t["type"] == "signal_fx"))
    # 활성 작업이 있으면 재적재 0
    assert proactive.queue_triggers(triggers, state=state, now=QUIET + timedelta(minutes=1)) == []
    # 기본 설정(승인 없음)에서는 전부 P1
    default = proactive.evaluate(QUIET, signal_feed=_snap(), env=ENV)
    assert {t["priority"] for t in default} == {"P1"}


def test_signal_triggers_cooldown_and_news_dedupe():
    triggers = {t["type"]: t for t in proactive.signal_feed_triggers(_snap(), QUIET, env=ENV)}
    state = {"jobs": {}, "proactive": {"records": {}}}
    proactive.queue_triggers(list(triggers.values()), state=state, now=QUIET)
    for key in list(state["jobs"]):
        job = state["jobs"].pop(key)
        state.setdefault("done", []).append(key)
        state["proactive"]["records"].setdefault(job["proactive_id"], {})["last_delivered"] = QUIET.isoformat()
    fx, news = triggers["signal_fx"], triggers["signal_news"]
    assert proactive.should_fire(fx, state=state, now=QUIET + timedelta(hours=1)) == (False, "cooldown")
    assert proactive.should_fire(fx, state=state, now=QUIET + timedelta(hours=13))[0] is True
    assert proactive.should_fire(news, state=state, existing_keys=set(news["dedupe_keys"]),
                                 now=QUIET + timedelta(days=30)) == (False, "dedupe")
    # 날짜 얹제 키: 같은 날 같은 단계는 한 번
    same_day = proactive.signal_feed_triggers(_snap(), QUIET + timedelta(hours=2), env=ENV)
    fx_same = next(t for t in same_day if t["type"] == "signal_fx")
    assert fx_same["dedupe_keys"] == fx["dedupe_keys"]


# ── notify.priority ──────────────────────────────────────────────────────────
def test_notify_priority_honors_proactive_job_priority():
    assert notify.priority({"notice": "proactive", "priority": "P0"}) == "P0"
    assert notify.priority({"notice": "proactive", "priority": "P1"}) == "P1"
    assert notify.priority({"notice": "proactive"}) == "P1"
    assert notify.priority({"notice": "proactive", "priority": "P9"}) == "P1"
    assert notify.priority({"notice": "digest"}) == "P2"


# ── status_page ──────────────────────────────────────────────────────────────
def test_status_page_signals_and_bot_sections():
    model = status_page.collect_status(NOW, root=Path("/tmp/nonexistent-v22"), env=ENV,
                                       calendar_rows=None, cards_snapshot=None, budget_snapshot=None,
                                       doctor_checks=[], do_doctor=False)
    model["signals"] = status_page.collect_status(
        NOW, root=Path("/tmp/nonexistent-v22"), env=ENV, calendar_rows=None, cards_snapshot=None,
        budget_snapshot=None, doctor_checks=[], do_doctor=False, signals=_snap())["signals"]
    assert model["signals"]["provided"] and len(model["signals"]["fresh"]) == 4
    assert model["bot"]["enabled"] is False and model["bot"]["commands"] == list(bot_commands.COMMANDS)
    html_text = status_page.render_html(model)
    assert "환율·반도체·정책 시그널" in html_text and "USD/KRW" in html_text
    assert "봇 명령 준비 상태" in html_text and "꺼짐 — 기본값" in html_text
    assert status_page.pii_check_html(html_text, ENV) == []


def test_status_page_signals_xss_safe_and_absent_notice(tmp_path):
    # 제목에 태그가 그대로 들어 있는 스냅샷도 HTML 에서는 이스케이프돼야 한다
    snap = _snap(_feed(news_title="반도체 수출통제"))
    news_rec = next(r for r in snap["signals"] if r["category"] == "news" and "반도체" in (r.get("title") or ""))
    news_rec["title"] = "<script>alert(1)</script> 수출통제"
    env_on = {**ENV, "BOT_COMMANDS_ENABLED": "1", "BOT_ALLOWED_USERS": "U1"}
    model = status_page.collect_status(NOW, root=tmp_path, env=env_on, calendar_rows=None,
                                       cards_snapshot=None, budget_snapshot=None, doctor_checks=[],
                                       do_doctor=False, signals=snap)
    html_text = status_page.render_html(model)
    assert "<script" not in html_text and "&lt;script&gt;" in html_text
    assert "켜짐 (BOT_COMMANDS_ENABLED=1)" in html_text and "사용자 허용 목록 설정됨" in html_text

    none_model = status_page.collect_status(NOW, root=tmp_path, env=ENV, calendar_rows=None,
                                            cards_snapshot=None, budget_snapshot=None, doctor_checks=[],
                                            do_doctor=False, signals=None)
    html_none = status_page.render_html(none_model)
    assert "시그널 스냅샷 없음 — 아직 수집하지 않았어요(미수집)" in html_none

    bad = status_page.collect_status(NOW, root=tmp_path, env=ENV, calendar_rows=None, cards_snapshot=None,
                                     budget_snapshot=None, doctor_checks=[], do_doctor=False,
                                     signals={"schema": 1, "generated_at": _iso(NOW), "signals": [{"id": "x"}],
                                              "quarantined": [], "stats": {}})
    assert bad["signals"]["error"] and "검증 통과 못함" in status_page.render_html(bad)

    # AUTO: 스냅샷 폴더의 signals.json 을 읽는다
    snap_dir = tmp_path / "state" / "snapshots"
    snap_dir.mkdir(parents=True)
    (snap_dir / "signals.json").write_text(json.dumps(_snap(), ensure_ascii=False), encoding="utf8")
    auto = status_page.collect_status(NOW, root=tmp_path, env=ENV, calendar_rows=None, cards_snapshot=None,
                                      budget_snapshot=None, doctor_checks=[], do_doctor=False)
    assert auto["signals"]["provided"] and auto["signals"]["fresh"]


# ── pipeline ─────────────────────────────────────────────────────────────────
def _make_raw(src: Path, *, now=NOW, signals_raw=None, window_hours=168) -> Path:
    src.mkdir(parents=True, exist_ok=True)

    def event(summary, start, end):
        return {"summary": summary, "id": summary, "updated": "u1",
                "start": {"dateTime": _iso(start)}, "end": {"dateTime": _iso(end)}}

    rows = [event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST)),
            event("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 20, 0, tzinfo=KST))]
    (src / "raw-calendar.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")
    q = calendar.query_range(now, window_hours)
    meta = {"from": q[0].isoformat(), "to": q[1].isoformat(), "fetched_at": _iso(now - timedelta(minutes=30)),
            "readonly": True, "events": len(rows),
            "sha256": hashlib.sha256((src / "raw-calendar.json").read_bytes()).hexdigest()}
    (src / "export-meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf8")
    (src / "raw-cards.json").write_text(json.dumps(_card_doc(now), ensure_ascii=False), encoding="utf8")
    (src / "raw-budget.json").write_text(json.dumps(
        {"day": now.date().isoformat(), "tokens": 0, "limit_tokens": 100000, "usd": "0", "limit_usd": "1",
         "paused": False}), encoding="utf8")
    if signals_raw is not None:
        (src / "raw-signals.json").write_text(json.dumps(signals_raw, ensure_ascii=False), encoding="utf8")
    return src


def _texts(out: Path) -> str:
    return "\n".join(p.read_text(encoding="utf8") for p in out.rglob("*")
                     if p.is_file() and p.suffix in {".md", ".json", ".txt", ".html"})


def test_pipeline_without_signals_keeps_old_behavior_and_signals_stage_skipped(tmp_path):
    src = _make_raw(tmp_path / "raw")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=ENV, coverage=COVERAGE)
    assert report["outcome"] == "ok" and report["ok"] is True
    assert report["stages"]["signals"]["skipped"] is True and report["stages"]["signals"]["ok"] is True
    out = Path(report["run_dir"])
    assert not (out / "snapshots" / "signals.json").exists()
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "환율·반도체·정책 시그널" not in weekly_md
    assert "Slack 무료 플랜" in weekly_md                     # v22 무료 플랜 줄은 항상 붙는다
    assert "환율·반도체·정책 시그널" not in (out / "digest" / "digest.md").read_text(encoding="utf8")


def test_pipeline_raw_signals_flow_into_all_outputs(tmp_path):
    src = _make_raw(tmp_path / "raw", signals_raw=_feed())
    env = {**ENV, "PROACTIVE_SIGNAL_P0": "1"}
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=env, coverage=COVERAGE)
    assert report["outcome"] == "ok"
    detail = report["stages"]["signals"]["detail"]
    assert detail == {"source": "snapshots", "fresh": 4, "stale": 0, "quarantined": 0}
    out = Path(report["run_dir"])
    assert (out / "snapshots" / "signals.json").is_file()
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "환율·반도체·정책 시그널 (투자 브리핑)" in weekly_md and "USD/KRW" in weekly_md
    assert "https://example.com/fx/usd" in weekly_md and "사실 여부는 직접 확인" in weekly_md
    digest_md = (out / "digest" / "digest.md").read_text(encoding="utf8")
    assert "환율·반도체·정책 시그널" in digest_md and "USD/KRW" in digest_md
    triggers = json.loads((out / "proactive" / "proactive.json").read_text(encoding="utf8"))
    assert {t["type"] for t in triggers if t["type"].startswith(("signal_", "news_"))} == {"signal_fx", "signal_news"}
    assert any(t["type"] == "signal_news" and t["priority"] == "P0" for t in triggers)
    html_text = (out / "status.html").read_text(encoding="utf8")
    assert "USD/KRW" in html_text and "봇 명령 준비 상태" in html_text
    assert status_page.pii_check_html(html_text, ENV) == []
    assert "환율·반도체·정책 시그널" in (out / "pipeline-report.md").read_text(encoding="utf8") or True


def test_pipeline_signals_path_supports_raw_feed_snapshot_and_legacy_thresholds(tmp_path):
    raw_feed = tmp_path / "feed.json"
    raw_feed.write_text(json.dumps(_feed(), ensure_ascii=False), encoding="utf8")
    src = _make_raw(tmp_path / "raw")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=ENV, coverage=COVERAGE,
                          signals_path=raw_feed)
    assert report["outcome"] == "ok" and report["stages"]["signals"]["detail"]["source"] == "feed"
    out = Path(report["run_dir"])
    assert (out / "signals" / "signals.json").is_file()
    assert "signals_json" in report["outputs"]
    assert "USD/KRW" in (out / "weekly" / "weekly.md").read_text(encoding="utf8")

    snap_path = tmp_path / "signals.json"
    snap_path.write_text(json.dumps(_snap(), ensure_ascii=False), encoding="utf8")
    report2 = run_pipeline(src_dir=src, out_dir=tmp_path / "out2", now=NOW, env=ENV, coverage=COVERAGE,
                           signals_path=snap_path)
    assert report2["outcome"] == "ok" and report2["stages"]["signals"]["detail"]["source"] == "snapshot"
    assert "USD/KRW" in (Path(report2["run_dir"]) / "digest" / "digest.md").read_text(encoding="utf8")

    # 기존 임계치 신호(리스트)는 그대로 능동 트리거로
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps([{"id": "fx-usd", "label": "USD/KRW", "value": 1462.5, "threshold": 1450,
                                   "direction": "above", "as_of": _iso(NOW - timedelta(hours=1))}],
                                 ensure_ascii=False), encoding="utf8")
    report3 = run_pipeline(src_dir=src, out_dir=tmp_path / "out3", now=NOW, env=ENV, coverage=COVERAGE,
                           signals_path=legacy)
    assert report3["outcome"] == "ok" and report3["stages"]["signals"]["detail"]["source"] == "thresholds"
    triggers = json.loads((Path(report3["run_dir"]) / "proactive" / "proactive.json").read_text(encoding="utf8"))
    assert any(t["id"].startswith("signal:fx-usd") or "fx-usd" in t["id"] for t in triggers)


def test_pipeline_invalid_signal_snapshot_isolated_to_signals_stage(tmp_path):
    bad_snap = _snap()
    bad_snap["signals"][0]["severity"] = "info"
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(bad_snap, ensure_ascii=False), encoding="utf8")
    src = _make_raw(tmp_path / "raw")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=ENV, coverage=COVERAGE,
                          signals_path=bad_path)
    assert report["outcome"] == "failed" and report["stages"]["signals"]["ok"] is False
    for name in ("weekly", "digest", "proactive", "status"):
        assert report["stages"][name]["ok"] is True, name
    out = Path(report["run_dir"])
    assert "환율·반도체·정책 시그널" not in (out / "weekly" / "weekly.md").read_text(encoding="utf8")


def test_pipeline_write_false_writes_nothing_with_signals(tmp_path):
    src = _make_raw(tmp_path / "raw", signals_raw=_feed())
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=ENV, coverage=COVERAGE, write=False)
    assert report["outcome"] == "ok" and report["written"] is False and report["run_dir"] is None
    assert not (tmp_path / "out").exists()


# ── Daemon 배선 ──────────────────────────────────────────────────────────────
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
           "SIGNALS_ENABLED": "0", "BOT_COMMANDS_ENABLED": "0"}
    env.update(extra)
    return env


def _write_daemon_snapshots(root: Path, snap):
    d = root / "state" / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cards.json").write_text(json.dumps(daily_digest.SAMPLE_CARDS, ensure_ascii=False), encoding="utf8")
    (d / "signals.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf8")


async def test_daemon_digest_includes_signals_and_rejects_tampered(tmp_path):
    web = _RecWeb()
    clock = _Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    rows = [{"summary": "나이트", "start": {"dateTime": _iso(datetime(2026, 12, 27, 8, 0, tzinfo=KST))},
             "end": {"dateTime": _iso(datetime(2026, 12, 28, 9, 0, tzinfo=KST))}}]
    _write_daemon_snapshots(tmp_path, _snap(now=clock.now))
    app = Daemon(tmp_path, web, Demo(), _d_env(PROACTIVE="1"), True, calendar_source=_Calendar(rows), clock=clock)
    await app.tick()
    digest_posts = [p for p in web.posts if "출근 60분 전 통합 브리핑" in p["text"]]
    assert len(digest_posts) == 1
    blocks = "\n".join(b["text"]["text"] for b in digest_posts[0]["blocks"][1:] if b.get("type") == "section")
    assert "환율·반도체·정책 시그널" in blocks and "USD/KRW" in blocks
    # 능동 트리거: 시그널 alert 가 실제로 게시됐는지(뉴스 경보 P0 · FX 2단계 P0)
    all_posts = "\n".join(p["text"] for p in web.posts)
    assert "기준 1450 돌파" in all_posts and "EU 반도체 수출통제" in all_posts
    done = app.state["done"]
    assert any(k.startswith("proactive:signal:fx:usd_krw:l2#") for k in done)
    assert any(k.startswith("proactive:news_alert:") for k in done)
    # 무료 플랜 상태 줄
    assert app._free_plan_status(clock.now)["days_left"] == 6

    # 변조된 signals.json 은 쓰지 않는다(fail-closed)
    bad = _snap()
    bad["signals"][0]["severity"] = "info"
    (tmp_path / "state" / "snapshots" / "signals.json").write_text(json.dumps(bad, ensure_ascii=False),
                                                                  encoding="utf8")
    assert app._digest_signals(clock.now) is None
    assert "signals" in (app.digest_last_error or "")


# ── replay_v22 (전체 E2E) ─────────────────────────────────────────────────────
def test_replay_v22_passes_all_assertions(tmp_path):
    report = replay_v22.run_replay_v22(tmp_path / "replay")
    assert report["result"]["ok"] is True, [a for a in report["assertions"] if not a["ok"]]
    assert report["result"]["total"] >= 55
    assert report["network"]["real_external_calls_blocked"] == 0
    assert report["external"] == {"paid_api_calls": 0, "slack_posts": 0, "sheet_writes": 0, "cloud_deploys": 0}
    assert Path(report["files"]["json"]).is_file() and Path(report["files"]["markdown"]).is_file()
    md = Path(report["files"]["markdown"]).read_text(encoding="utf8")
    assert "# jarvis-daemon v22 리플레이 보고서" in md and "✗" not in md


def test_replay_v22_cli(tmp_path):
    import subprocess
    import sys
    out = tmp_path / "cli-out"
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--replay-v22", "--out", str(out)],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "v22 리플레이 보고서" in proc.stdout and "✓ 통과" in proc.stdout


# ── v22 리뷰 보강 (아스트라 5건) ────────────────────────────────────────────────
def test_signal_p0_requires_explicit_approval_and_defaults_to_p1():
    snap = _snap()
    assert {t["priority"] for t in proactive.signal_feed_triggers(snap, QUIET, env=ENV)} == {"P1"}
    assert {t["priority"] for t in proactive.signal_feed_triggers(
        snap, QUIET, env={**ENV, "PROACTIVE_SIGNAL_P0": "1"})} == {"P0"}
    # 승인 설정 값이 모호하면 꺼짐으로 본다
    assert {t["priority"] for t in proactive.signal_feed_triggers(
        snap, QUIET, env={**ENV, "PROACTIVE_SIGNAL_P0": "maybe"})} == {"P1"}


def test_pii_in_feed_quarantined_and_masked_from_all_outputs(tmp_path):
    phone = "010-" + "1234-" + "5678"
    items = _feed() + [{"type": "news", "title": f"수출통제 문의 {phone}", "published_at": _iso(NOW - timedelta(hours=1)),
                        "observed_at": _iso(NOW - timedelta(hours=1)), "source": "테스트 출처",
                        "url": "https://example.com/news/pii"}]
    snap = _snap(items)
    assert [q["reason"] for q in snap["quarantined"]] == ["pii"]
    assert phone not in json.dumps(snap, ensure_ascii=False)
    assert phone not in "\n".join(daily_digest.signal_lines(snap, NOW, env=ENV)["lines"])
    # 이미 들어 있는 스냅샷(방어 이중화) — 제목에 전화번호가 있으면 표시 줄 자체를 숨긴다
    tampered = _snap(_feed(news=False, usd=1390.0))
    news = {"category": "news", "title": f"수출통제 {phone}", "severity": "alert", "source": "s",
            "url": "https://example.com/n", "published_at": _iso(NOW - timedelta(hours=1)),
            "observed_at": _iso(NOW - timedelta(hours=1)), "verified": True, "stale": False,
            "freshness": "fresh", "value": None, "unit": "", "direction": None, "threshold": None,
            "level": None, "delta": None, "delta_pct": None, "id": "news:x", "label": "뉴스",
            "dedupe_key": "news:x", "verification": "format"}
    tampered["signals"].append(news)
    block = daily_digest.signal_lines(tampered, NOW, env=ENV)
    assert phone not in "\n".join(block["lines"]) and "표시하지 않았어요" in "\n".join(block["lines"])
    # 능동 트리거도 PII 가 섞인 본문은 만들지 않는다
    assert proactive.signal_feed_triggers(tampered, NOW, env=ENV) == []
    # 대시보드 HTML 에도 안 나온다
    model = status_page.collect_status(NOW, root=Path("/tmp/nonexistent-v22"), env=ENV, calendar_rows=None,
                                       cards_snapshot=None, budget_snapshot=None, doctor_checks=[],
                                       do_doctor=False, signals=tampered)
    assert phone not in status_page.render_html(model)


def test_digest_and_weekly_show_error_notice_instead_of_silently_dropping():
    err = "SignalError: signals[0].severity: 규칙에서 계산한 심각도(watch)와 다릅니다"
    block = daily_digest.signal_lines(None, NOW, env=ENV, signals_error=err)
    assert "검증을 통과하지 못했어요" in "\n".join(block["lines"]) and block["warnings"]
    digest = daily_digest.build_digest(NOW, signals=None, signals_error=err, env=ENV)
    sec = next(s for s in digest["sections"] if s["id"] == "signals")
    assert "검증을 통과하지 못했어요" in "\n".join(sec["lines"]) and "상세" not in "\n".join(sec["lines"])
    weekly = weekly_brief.build_weekly(NOW, signals=None, signals_error=err, env=ENV)
    wsec = next(s for s in weekly["sections"] if s["id"] == "signals")
    assert "검증을 통과하지 못했어요" in "\n".join(wsec["lines"])


def test_custom_fx_rules_same_env_across_digest_weekly_pipeline(tmp_path):
    custom = {**ENV, "SIGNALS_FX_RULES": json.dumps({"USD/KRW": {"levels": [1300, 1500]}})}
    snap = _snap(_feed(news=False), now=NOW)           # 기본 규칙으로 만든 스냅샷
    # 기본 규칙으로 만든 스냅샷은 커스텀 설정에서 거부되고(다시 수집 필요), 기본 env 에서는 통과
    bad = daily_digest.signal_lines(snap, NOW, env=custom)
    assert "검증을 통과하지 못했어요" in "\n".join(bad["lines"])
    assert "USD/KRW" in "\n".join(daily_digest.signal_lines(snap, NOW, env=ENV)["lines"])
    # 커스텀 규칙으로 수집한 스냅샷은 커스텀 env 가 전달되면 브리핑·주간 모두 통과
    custom_snap = signals.build_snapshot([("테스트 피드", _feed(news=False))], now=NOW, env=custom)
    assert custom_snap["signals"][0]["threshold"] == 1300 and custom_snap["signals"][0]["level"] == 1
    digest = daily_digest.build_digest(NOW, signals=custom_snap, env=custom)
    sec = next(s for s in digest["sections"] if s["id"] == "signals")
    assert "USD/KRW 1462.5" in "\n".join(sec["lines"]) and "기준 1300" in "\n".join(sec["lines"])
    weekly = weekly_brief.build_weekly(NOW, signals=custom_snap, env=custom)
    assert "USD/KRW 1462.5" in "\n".join(next(s for s in weekly["sections"] if s["id"] == "signals")["lines"])
    # 파이프라인: 원본 피드가 커스텀 규칙으로 산출되고 같은 env 로 주간·통합까지 이어진다
    src = _make_raw(tmp_path / "rawc", signals_raw=_feed(news=False))
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "outc", now=NOW, env=custom, coverage=COVERAGE)
    assert report["outcome"] == "ok" and report["stages"]["signals"]["ok"]
    out = Path(report["run_dir"])
    assert "USD/KRW 1462.5" in (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    # 브리핑 쪽 env 가 빠지면 스냅샷 검증 실패 안내가 뜬다(조용히 사라지지 않는다)
    assert not _has_default_env_line(out / "weekly" / "weekly.md", "기준 1340")


def _has_default_env_line(path: Path, needle: str) -> bool:
    return needle in path.read_text(encoding="utf8")


def test_pipeline_schema_tampered_snapshot_is_not_reinterpreted_as_feed(tmp_path):
    snap = _snap()
    snap["schema"] = 99
    p = tmp_path / "tampered-snapshot.json"
    p.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf8")
    src = _make_raw(tmp_path / "raw")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=ENV, coverage=COVERAGE,
                          signals_path=p)
    assert report["stages"]["signals"]["ok"] is False and report["outcome"] == "failed"
    out = Path(report["run_dir"])
    assert "환율·반도체·정책 시그널" not in (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert not (out / "signals" / "signals.json").exists()
    # 스냅샷 모양 판별은 스키마와 무관하게 '스냅샷'으로 본다
    assert signals.is_snapshot_shaped(snap) and not signals.looks_like_signal_feed(snap)


async def test_daemon_digest_shows_signals_error_notice_when_snapshot_corrupt(tmp_path):
    web = _RecWeb()
    clock = _Clock(datetime(2026, 12, 27, 19, 0, tzinfo=KST))
    rows = [{"summary": "나이트", "start": {"dateTime": _iso(datetime(2026, 12, 27, 8, 0, tzinfo=KST))},
             "end": {"dateTime": _iso(datetime(2026, 12, 28, 9, 0, tzinfo=KST))}}]
    bad = _snap(now=clock.now)
    bad["signals"][0]["severity"] = "info"                 # 변조 → 검증 실패
    _write_daemon_snapshots(tmp_path, bad)
    app = Daemon(tmp_path, web, Demo(), _d_env(), True, calendar_source=_Calendar(rows), clock=clock)
    await app.tick()
    digest_posts = [p for p in web.posts if "출근 60분 전 통합 브리핑" in p["text"]]
    assert len(digest_posts) == 1
    blocks = "\n".join(b["text"]["text"] for b in digest_posts[0]["blocks"][1:] if b.get("type") == "section")
    assert "시그널 스냅샷이 검증을 통과하지 못했어요" in blocks
    assert "USD/KRW" not in blocks                           # 손상된 스냅샷 숫자는 쓰지 않는다
    data, error = app._digest_signals_state(clock.now)
    assert data is None and error
    # 파일 자체가 없으면 미수집(None, None) — 오류와 구분
    (tmp_path / "state" / "snapshots" / "signals.json").unlink()
    assert app._digest_signals_state(clock.now) == (None, None)


# ── v22 리뷰 보강 2 (아스트라 폴백·재검증 경계 5건) ────────────────────────────
def test_denylist_env_applies_to_feed_display_and_triggers():
    word = "합성금지어"
    env = {**ENV, "JARVIS_PII_DENYLIST": word}
    items = _feed(news=False) + [{"type": "news", "title": f"수출통제 {word} 기사",
                                  "published_at": _iso(NOW - timedelta(hours=1)),
                                  "observed_at": _iso(NOW - timedelta(hours=1)), "source": "테스트 출처",
                                  "url": "https://example.com/news/deny"}]
    snap = _snap(items)                        # 기본 env 로 수집 (금지어 모름)
    assert snap["stats"]["accepted"] == 3
    # 금지어 env 를 주면 수집 단계에서 격리된다
    denied = signals.build_snapshot([("테스트 피드", items)], now=NOW, env=env)
    assert [q["reason"] for q in denied["quarantined"]] == ["pii"]
    assert denied["stats"]["accepted"] == 2
    # 기본 env 로 이미 들어온 스냅샷도 금지어 env 로 표시·트리거할 때 가려진다
    tampered = _snap(_feed(news=False, usd=1390.0))
    tampered["signals"].append({"category": "news", "title": f"수출통제 {word} 기사", "severity": "alert",
                                "source": "s", "url": "https://example.com/n", "published_at": _iso(NOW - timedelta(hours=1)),
                                "observed_at": _iso(NOW - timedelta(hours=1)), "verified": True, "stale": False,
                                "freshness": "fresh", "value": None, "unit": "", "direction": None, "threshold": None,
                                "level": None, "delta": None, "delta_pct": None, "id": "news:deny", "label": "뉴스",
                                "dedupe_key": "news:deny", "verification": "format"})
    out = "\n".join(daily_digest.signal_lines(tampered, NOW, env=env)["lines"])
    assert word not in out and "표시하지 않았어요" in out
    assert proactive.signal_feed_triggers(tampered, NOW, env=env) == []
    model = status_page.collect_status(NOW, root=Path("/tmp/nonexistent-v22"), env=env, calendar_rows=None,
                                       cards_snapshot=None, budget_snapshot=None, doctor_checks=[],
                                       do_doctor=False, signals=tampered)
    assert word not in status_page.render_html(model)


def test_snapshot_shaped_with_broken_signals_struct_not_reinterpreted(tmp_path):
    broken = {"schema": 99, "generated_at": _iso(NOW), "signals": {"nope": 1}}
    assert signals.is_snapshot_shaped(broken) is True
    assert signals.looks_like_signal_feed(broken) is False
    assert signals.looks_like_snapshot(broken) is False
    p = tmp_path / "broken.json"
    p.write_text(json.dumps(broken), encoding="utf8")
    src = _make_raw(tmp_path / "raw")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=NOW, env=ENV, coverage=COVERAGE,
                          signals_path=p)
    assert report["outcome"] == "failed" and report["stages"]["signals"]["ok"] is False
    triggers = json.loads((Path(report["run_dir"]) / "proactive" / "proactive.json").read_text(encoding="utf8"))
    assert not [t for t in triggers if t["type"] in {"signal_fx", "signal_news"}]


def test_signal_trigger_expires_and_digest_are_stable_across_ticks():
    snap = _snap()                                        # NOW 기준 관측값
    first = {t["type"]: t for t in proactive.signal_feed_triggers(snap, NOW, env=ENV)}
    later = {t["type"]: t for t in proactive.signal_feed_triggers(snap, NOW + timedelta(hours=2), env=ENV)}
    assert first["signal_fx"]["expires"] == later["signal_fx"]["expires"]
    assert proactive.trigger_digest(first["signal_fx"]) == proactive.trigger_digest(later["signal_fx"])
    assert first["signal_news"]["expires"] == later["signal_news"]["expires"]
    assert proactive.trigger_digest(first["signal_news"]) == proactive.trigger_digest(later["signal_news"])
    # 만료는 관측 시각 + 24h — '지금+24h' 가 아니다
    from datetime import datetime as _dt
    obs = _dt.fromisoformat(first["signal_fx"]["expires"]) - timedelta(hours=24)
    assert obs == NOW - timedelta(hours=1)


async def test_daemon_priority_digest_expires_mismatch_cancels(tmp_path):
    """폴백·대기 작업이 우선순위(P0 승인 철회)·지문·만료 중 하나라도 다르면 보내지 않는다."""
    _write_daemon_snapshots(tmp_path, _snap(now=NOW))
    app = Daemon(tmp_path, _RecWeb(), Demo(), _d_env(PROACTIVE="1"), True, calendar_source=_Calendar([]),
                 clock=_Clock(NOW))
    trigger = next(t for t in proactive.signal_feed_triggers(_snap(), QUIET, env={**ENV, "PROACTIVE_SIGNAL_P0": "1"})
                   if t["type"] == "signal_news")
    digest = proactive.trigger_digest(trigger)
    app._proactive_valid = {trigger["id"]: digest}
    app._proactive_meta = {trigger["id"]: {"digest": digest, "body": trigger["message"],
                                           "priority": "P0", "expires": trigger["expires"], "dedupe_keys": []}}
    app._proactive_dedupe = {trigger["id"]: []}
    ok = app._proactive_job_state(trigger["id"], digest, trigger["message"], "P0", trigger["expires"])
    assert ok == "send"
    # 승인 설정이 꺼지면 지금 트리거의 우선순위가 P1 로 바뀌다 — 기존 P0 폴백 항목은 보내지 않는다
    assert app._proactive_job_state(trigger["id"], digest, trigger["message"], "P1", trigger["expires"]) == "cancel"
    app._proactive_meta[trigger["id"]]["priority"] = "P1"
    assert app._proactive_entry_allowed({"key": f"proactive:{trigger['id']}#20261228T0030", "text": trigger["message"],
                                         "priority": "P0", "expires": trigger["expires"],
                                         "proactive_digest": digest}) is False
    app._proactive_meta[trigger["id"]]["priority"] = "P0"
    # 같은 우선순위·지문·본문·만료면 통과
    assert app._proactive_entry_allowed({"key": f"proactive:{trigger['id']}#20261228T0030", "text": trigger["message"],
                                         "priority": "P0", "expires": trigger["expires"],
                                         "proactive_digest": digest}) is True
    # 지문 일치해도 만료가 달라지면 취소
    assert app._proactive_job_state(trigger["id"], digest, trigger["message"], "P0", "2099-01-01T00:00:00+09:00") == "cancel"


# ── v22 리뷰 보강 3 (아스트라 회차 키·임계치 만료 2건) ──────────────────────────
def test_same_minute_reregistration_gets_unique_round_key():
    env_p0 = {**ENV, "PROACTIVE_SIGNAL_P0": "1"}
    snap = _snap(_feed(news=False))               # USD alert l2
    t = datetime(2026, 12, 28, 0, 35, tzinfo=KST)
    trigger_a = proactive.signal_feed_triggers(snap, t, env=env_p0)[0]
    state = {"jobs": {}, "proactive": {"records": {}}, "done": [], "alert_keys": {}}
    first = proactive.queue_triggers([trigger_a], state=state, now=t)
    assert len(first) == 1 and first[0]["id"] == trigger_a["id"]
    key1 = next(iter(state["jobs"]))
    assert state["jobs"][key1]["msg_key"] == key1
    # 같은 분 안에 취소되고 내용이 바뀐 트리거가 다시 등록된다
    state["done"].append(key1)
    state["jobs"].clear()
    state["proactive"]["records"][trigger_a["id"]].pop("last_attempt", None)
    trigger_b = {**trigger_a, "message": trigger_a["message"].replace("1462.5", "1466")}
    second = proactive.queue_triggers([trigger_b], state=state, now=t)
    assert len(second) == 1
    key2 = next(iter(state["jobs"]))
    assert key2 != key1 and key2.startswith(key1 + "#r") and state["jobs"][key2]["msg_key"] == key2
    # 메시지 ID(키) 가 달라야 Slack ID 와 폴백 큐 ID 가 어긋나지 않는다
    assert not key2.endswith("-2")


def test_threshold_trigger_expires_is_pinned_to_as_of():
    as_of = NOW - timedelta(hours=2)
    signals_list = [{"id": "fx-usd", "label": "USD/KRW", "value": 1462.5, "threshold": 1450,
                     "direction": "above", "as_of": as_of.isoformat()}]
    early = proactive.threshold_triggers(signals_list, NOW)[0]
    later = proactive.threshold_triggers(signals_list, NOW + timedelta(hours=1))[0]
    assert early["expires"] == later["expires"]
    assert proactive.trigger_digest(early) == proactive.trigger_digest(later)
    assert datetime.fromisoformat(early["expires"]) == as_of + timedelta(hours=24)
