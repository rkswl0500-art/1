"""v10 — 출근 60분 전 통합 브리핑(daily_digest)과 v10 통합 E2E 리플레이 테스트."""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from debate import daily_digest, replay_v10
from debate.daily_digest import DigestInputError

KST = daily_digest.KST
NOW = datetime(2026, 12, 27, 19, 0, tzinfo=KST)


def _night_rows(day: int = 27) -> list[dict]:
    start = datetime(2026, 12, day, 8, 0, tzinfo=KST)          # 로깅용 08:00 표기
    return [{"summary": "나이트", "start": {"dateTime": start.isoformat()},
             "end": {"dateTime": (start + timedelta(hours=24)).isoformat()}}]


def test_shift_plan_normalizes_night_logging_to_2000():
    plan = daily_digest.shift_plan(_night_rows(), NOW)
    nxt = plan["next"]
    assert nxt["kind"] == "나이트"
    assert nxt["start"] == datetime(2026, 12, 27, 20, 0, tzinfo=KST)
    assert nxt["end"] == datetime(2026, 12, 28, 8, 0, tzinfo=KST)        # 최대 12시간
    assert nxt["logged_start"] == datetime(2026, 12, 27, 8, 0, tzinfo=KST)
    assert nxt["corrected"] is True
    assert plan["due"] is True and plan["starts_in_min"] == 60
    assert plan["on_shift"] is None

    # 60분 전이 아니면 due 가 아니다
    early = daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 27, 18, 0, tzinfo=KST))
    assert early["due"] is False and early["starts_in_min"] == 120

    # 근무 중(익일 02:00)이면 on_shift
    during = daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 28, 2, 0, tzinfo=KST))
    assert during["on_shift"] is not None and during["on_shift"]["kind"] == "나이트"
    assert during["next"] is None and during["due"] is False

    # 캘린더 없음 → 건너뜀
    assert daily_digest.shift_plan(None, NOW)["provided"] is False


def test_shift_plan_start_end_boundaries():
    # 정확히 출근 시각(20:00): 근무 중이고 브리핑 예정(due)은 아니다
    at_start = daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 27, 20, 0, tzinfo=KST))
    assert at_start["on_shift"] is not None and at_start["due"] is False and at_start["next"] is None
    # 종료 직전(익일 07:59:59)은 근무 중, 종료 시각(08:00)에는 근무가 끝나 다음 근무 없음
    before_end = daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 28, 7, 59, 59, tzinfo=KST))
    assert before_end["on_shift"] is not None
    at_end = daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 28, 8, 0, tzinfo=KST))
    assert at_end["on_shift"] is None and at_end["next"] is None
    # 60분 창 경계: 19:00:01 → 59분 남음(due), 18:59 → 61분 남음(아님)
    assert daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 27, 19, 0, 1, tzinfo=KST))["due"] is True
    assert daily_digest.shift_plan(_night_rows(), datetime(2026, 12, 27, 18, 59, tzinfo=KST))["due"] is False


def test_shift_plan_rejects_bad_rows():
    with pytest.raises(DigestInputError):
        daily_digest.shift_plan({"not": "a list"}, NOW)


def test_card_summary_math_and_warnings():
    summary = daily_digest.card_summary(daily_digest.SAMPLE_CARDS, datetime(2026, 12, 27, 7, 0, tzinfo=KST))
    t = summary["totals"]
    assert t == {"spend": 1022000, "expected_cashback": 38900, "cashback_so_far": 12000,
                 "remaining_cashback": 26900, "fixed_cost_total": 98000, "fixed_cost_overdue": 0,
                 "stale_excluded": 0, "stale_fixed_excluded": 0}   # v25 — 최신성 검증에서 뺀 카드·고정비 수
    assert summary["totals"]["fixed_cost_overdue"] == 0 and summary["overdue_fixed_costs"] == []
    assert summary["today"] == "2026-12-27"
    a, b = summary["cards"]
    assert a["progress_pct"] == 82.4 and a["remaining_to_target"] == 88000
    assert int(a["expected_cashback"]) == 20600 and int(a["remaining_cashback"]) == 8600
    assert b["progress_pct"] == 101.7 and b["remaining_to_target"] == 0
    assert int(b["expected_cashback"]) == 18300                      # 610,000×3% = 18,300 (< 한도 20,000)
    # 7일 안 고정비만: 12/28 통신요금, 12/30 전기요금 (1/20 정기구독 제외)
    assert [f["name"] for f in summary["fixed_costs"]] == ["통신요금(샘플)", "전기요금(샘플)"]
    assert summary["fixed_costs"][0]["autopay"] is True and summary["fixed_costs"][1]["soon"] is True
    joined = " / ".join(summary["warnings"])
    assert "샘플카드A 실적 88,000원 남음" in joined
    assert "전기요금(샘플) 43,000원 12/30 마감 · 자동납부 아님" in joined
    assert "통신요금(샘플) 55,000원 12/28 자동납부 예정" in joined

    # 한도(cap) 반영
    capped = daily_digest.card_summary(
        {"as_of": "2026-12-27T07:00:00+09:00", "cards": [{"name": "C", "spend": 900000, "rate": 0.05, "cap": 20000}]},
        NOW,
    )
    assert int(capped["cards"][0]["expected_cashback"]) == 20000
    assert "캐시백 한도 20,000원 도달" in " / ".join(capped["warnings"])
    # 스냅샷 없음
    assert daily_digest.card_summary(None, NOW)["provided"] is False


def test_card_summary_fixed_costs_use_now_and_boundaries():
    # 스냅샷은 12/20 에 만들었지만 '지금'은 12/27 → 12/28 납부가 임박(1일)으로 잡혀야 한다
    # v25 — 관측 시각이 신선해야 합계에 들어간다(오래된 스냅샷 금액은 제외·경고). 여기서는 납부일 경계만 본다.
    snap = {"as_of": (NOW - timedelta(hours=1)).isoformat(), "cards": [], "fixed_costs": [
        {"name": "old-snap-due", "amount": 10000, "due": "2026-12-28", "autopay": False},
        {"name": "edge-7d", "amount": 20000, "due": "2027-01-03", "autopay": True},      # today+7 포함
        {"name": "beyond-8d", "amount": 40000, "due": "2027-01-04", "autopay": True},   # today+8 제외
        {"name": "overdue", "amount": 30000, "due": "2026-12-26", "autopay": True},     # 경과 → 따로
        {"name": "today", "amount": 5000, "due": "2026-12-27", "autopay": False},
    ]}
    s = daily_digest.card_summary(snap, NOW)
    assert [f["name"] for f in s["fixed_costs"]] == ["today", "old-snap-due", "edge-7d"]
    assert [f["name"] for f in s["overdue_fixed_costs"]] == ["overdue"]
    assert s["totals"]["fixed_cost_total"] == 35000           # 경과·8일 밖 제외
    assert s["totals"]["fixed_cost_overdue"] == 30000
    joined = " / ".join(s["warnings"])
    assert "⚠ old-snap-due 10,000원 12/28 마감 · 자동납부 아님" in joined
    assert "⚠ overdue 30,000원 납부일(2026-12-26) 지남" in joined
    lines = "\n".join(daily_digest._card_lines(s))
    assert "⚠ 미납 overdue 30,000원 · 납부일 12/26 경과" in lines and "미납 30,000원" in lines


def test_card_summary_rejects_string_autopay():
    with pytest.raises(DigestInputError):
        daily_digest.card_summary({"cards": [], "fixed_costs": [
            {"name": "F", "amount": 1000, "due": "2026-12-28", "autopay": "false"}]}, NOW)


def test_cashback_cap_boundary_exact_and_exceeded():
    for spend in (400000, 450000):                            # 400,000×5% = 20,000 = cap (경계) / 초과
        s = daily_digest.card_summary({"cards": [{"name": "C", "spend": spend, "rate": 0.05, "cap": 20000}]}, NOW)
        assert int(s["cards"][0]["expected_cashback"]) == 20000
        assert "캐시백 한도 20,000원 도달" in " / ".join(s["warnings"])
    under = daily_digest.card_summary({"cards": [{"name": "C", "spend": 399000, "rate": 0.05, "cap": 20000}]}, NOW)
    assert int(under["cards"][0]["expected_cashback"]) == 19950
    assert "한도" not in " / ".join(under["warnings"])


@pytest.mark.parametrize("bad", [
    "not a dict",
    {"cards": "not a list"},
    {"cards": [{"spend": 100}]},                                   # name 없음
    {"cards": [{"name": "C", "spend": -1}]},
    {"cards": [{"name": "C", "spend": "abc"}]},
    {"cards": [{"name": "C", "spend": 1, "rate": 1.5}]},           # 비율 범위 초과
    {"cards": [{"name": "C", "spend": 1, "target": 0}]},
    {"fixed_costs": [{"name": "F", "amount": 1000, "due": "2026-13-01"}]},
    {"as_of": "not-a-date"},
])
def test_card_summary_rejects_bad_schema(bad):
    with pytest.raises(DigestInputError):
        daily_digest.card_summary(bad, NOW)


def test_api_section_warnings_thresholds_paused_paid():
    budget = {"day": "2026-12-27", "tokens": 16000, "limit_tokens": 19167,
              "usd": "0", "limit_usd": "1", "paused": False}
    sec = daily_digest.api_section(budget, [{"kind": "API 경고", "summary": "한도 경고 메일"}])
    joined = " / ".join(sec["warnings"])
    assert "무료 토큰 상한 50% 돌파 (83%)" in joined and "무료 토큰 상한 80% 돌파 (83%)" in joined
    assert sec["deferred_count"] == 1 and "보류 알림 1건" in "\n".join(sec["lines"])
    assert "· [API 경고] 한도 경고 메일" in "\n".join(sec["lines"])

    calmer = daily_digest.api_section({"day": "2026-12-27", "tokens": 100, "limit_tokens": 1000,
                                       "usd": "0", "limit_usd": "1"}, None)
    assert calmer["warnings"] == [] and "한도 여유 있음 · 결제 경고 없음" in "\n".join(calmer["lines"])
    assert "예산 스냅샷 없음" in "\n".join(daily_digest.api_section(None, None)["lines"])
    # 유료 허용 경고는 예산 스냅샷 유무와 무관하게 표시된다
    none_paid = daily_digest.api_section(None, None, paid_allowed=True)
    assert any("ALLOW_PAID_API=1" in w for w in none_paid["warnings"])

    paused = daily_digest.api_section(dict(budget, paused=True, usd="1.5"), [], paid_allowed=True)
    joined2 = " / ".join(paused["warnings"])
    assert "호출 중지 상태" in joined2 and "비용 한도 50% 돌파" in joined2
    assert "유료 호출 허용(ALLOW_PAID_API=1)" in joined2


@pytest.mark.parametrize("bad", [
    {},                                                                  # 빈 예산 JSON → 거짓 '여유 있음' 금지
    {"day": "2026-12-27", "tokens": 1, "limit_tokens": 10, "usd": "0"},
    {"day": "2026/12/27", "tokens": 1, "limit_tokens": 10, "usd": "0", "limit_usd": "1"},
    {"day": "2026-12-27", "tokens": "many", "limit_tokens": 10, "usd": "0", "limit_usd": "1"},
    {"day": "2026-12-27", "tokens": 1, "limit_tokens": 0, "usd": "0", "limit_usd": "1"},
    {"day": "2026-12-27", "tokens": 1, "limit_tokens": 10, "usd": "0", "limit_usd": "0"},
    {"day": "2026-12-27", "tokens": 1, "limit_tokens": 10, "usd": "-1", "limit_usd": "1"},
    {"day": "2026-12-27", "tokens": 1, "limit_tokens": 10, "usd": "0", "limit_usd": "1", "paused": "no"},
])
def test_api_section_rejects_bad_budget_snapshot(bad):
    with pytest.raises(DigestInputError):
        daily_digest.api_section(bad, None)


def test_build_digest_sections_blocks_and_escaping():
    digest = daily_digest.build_digest(
        NOW, calendar_rows=_night_rows(),
        cards_snapshot={"as_of": "2026-12-27T07:00:00+09:00",
                        "cards": [{"name": "<script>x</script>&", "spend": 1000, "target": 5000, "rate": 0.1}]},
        budget={"day": "2026-12-27", "tokens": 16000, "limit_tokens": 19167, "usd": "0", "limit_usd": "1"},
        deferred=daily_digest.SAMPLE_DEFERRED, fallback_status="폴백 모드 · 큐 대기 1", mail=["<b>광고</b> 아님"],
    )
    assert digest["due"] is True
    assert digest["title"] == "나이트 출근 60분 전 통합 브리핑 · 12/27 20:00 KST"
    ids = [s["id"] for s in digest["sections"]]
    assert ids == ["shift", "cards", "api", "mail"]
    # 데이터(섹션)에는 원문, 출력(Markdown·Slack Block)에서만 이스케이프한다
    cards_text = "\n".join(next(s for s in digest["sections"] if s["id"] == "cards")["lines"])
    assert "<script>x</script>&" in cards_text

    blocks = daily_digest.render_slack_blocks(digest)
    assert blocks["blocks"][0]["type"] == "header"
    assert all(b["type"] == "section" and len(b["text"]["text"]) <= daily_digest.SLACK_SECTION_LIMIT
               for b in blocks["blocks"][1:])
    assert len(blocks["blocks"]) == 1 + 1 + len(digest["sections"])      # 헤더 + 경고 + 섹션
    assert json.dumps(blocks, ensure_ascii=False)
    slack_all = "\n".join([blocks["text"]] + [b["text"]["text"] for b in blocks["blocks"][1:]])
    assert "<script>" not in slack_all and "&lt;script&gt;x&lt;/script&gt;&amp;" in slack_all
    assert "<b>" not in slack_all and "&lt;b&gt;" in slack_all
    md = daily_digest.render_markdown(digest)
    assert "## 근무 (3교대)" in md and "## 카드·고정비" in md and "## API 한도·비용·결제" in md
    assert "<script>" not in md and "<b>" not in md and "&lt;script&gt;" in md


def test_render_blocks_escapes_channel_mention_and_markdown_images():
    digest = daily_digest.build_digest(
        NOW, calendar_rows=_night_rows(),
        cards_snapshot={"cards": [{"name": "<!channel> ![x](https://evil.example/p.png)", "spend": 1000,
                                   "target": 5000, "rate": 0.1}]},
        budget={"day": "2026-12-27", "tokens": 100, "limit_tokens": 1000, "usd": "0", "limit_usd": "1"},
    )
    blocks = daily_digest.render_slack_blocks(digest)
    slack_all = "\n".join([blocks["text"]] + [b["text"]["text"] for b in blocks["blocks"][1:]])
    assert "<!channel>" not in slack_all and "&lt;!channel&gt;" in slack_all
    md = daily_digest.render_markdown(digest)
    assert "<!channel>" not in md
    assert "![x]" not in md and "![\u200b" in md.replace("\\", "")    # 이미지 문법 무력화(ZWSP 삽입)


def test_write_outputs(tmp_path):
    digest = daily_digest.sample_digest(NOW)
    paths = daily_digest.write_outputs(digest, tmp_path / "digest")
    for key in ("markdown", "json", "slack_blocks"):
        assert Path(paths[key]).is_file()
    data = json.loads(Path(paths["json"]).read_text(encoding="utf8"))
    assert data["schema"] == daily_digest.SCHEMA and data["sample_sources"]
    blocks = json.loads(Path(paths["slack_blocks"]).read_text(encoding="utf8"))
    assert blocks["blocks"][0]["type"] == "header" and blocks["text"]


def test_digest_cli_dry_run_with_samples(tmp_path):
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--digest", "--dry-run"],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "샘플 데이터 사용" in proc.stdout and "근무 (3교대)" in proc.stdout
    assert "카드·고정비" in proc.stdout and "API 한도·비용·결제" in proc.stdout
    assert "Slack Block 호환" in proc.stdout and "외부 호출 0회" in proc.stdout
    assert not (tmp_path / "reports").exists()                      # --dry-run 은 파일을 쓰지 않는다


def test_digest_cli_with_input_files_writes_outputs(tmp_path):
    cal = tmp_path / "cal.json"
    cards = tmp_path / "cards.json"
    budget = tmp_path / "budget.json"
    cal.write_text(json.dumps(_night_rows(), ensure_ascii=False), encoding="utf8")
    cards.write_text(json.dumps({"as_of": "2026-12-27T07:00:00+09:00",
                                 "cards": [{"name": "내카드", "spend": 300000, "target": 500000, "rate": 0.05}],
                                 "fixed_costs": []}, ensure_ascii=False), encoding="utf8")
    budget.write_text(json.dumps({"day": "2026-12-27", "tokens": 100, "limit_tokens": 19167,
                                  "usd": "0", "limit_usd": "1"}), encoding="utf8")
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--digest",
                           "--digest-calendar", str(cal), "--digest-cards", str(cards),
                           "--digest-budget", str(budget), "--out", str(out)],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "샘플 데이터 사용" not in proc.stdout
    assert "내카드 · 300,000원 / 500,000원 (60.0%)" in proc.stdout
    assert (out / "digest.md").is_file() and (out / "digest.json").is_file() and (out / "digest.slack.json").is_file()

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf8")
    proc2 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--digest", "--digest-cards", str(bad), "--dry-run"],
                           cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc2.returncode != 0 and "통합 브리핑 입력 오류" in (proc2.stdout + proc2.stderr)


async def test_replay_v10_runs_and_reports(tmp_path):
    out = tmp_path / "v10"
    report = await replay_v10.run_replay_v10(out)
    assert report["result"]["ok"] is True
    assert report["base_replay"]["ok"] is True and report["base_replay"]["total"] == 24
    assert report["v10_result"]["ok"] is True and report["v10_result"]["total"] == 15
    assert report["result"]["passed"] == report["result"]["total"] == 39
    assert report["external_requests_blocked"] == 0 and report["paid_model_calls"] == 0
    assert report["usage_log_rows"] > 0 and report["total_usd"] in ("0", "0.0")
    md = Path(report["files"]["markdown"])
    js = Path(report["files"]["json"])
    assert md.is_file() and js.is_file()
    text = md.read_text(encoding="utf8")
    assert "v8~v10 통합 검증 항목" in text and "기존 24시간 리플레이 검증 항목" in text
    assert "통합 브리핑" in text and "폴백" in text and "preflight" in text
    saved = json.loads(js.read_text(encoding="utf8"))
    assert saved["v10_result"]["passed"] == 15
    assert (out / "digest" / "digest.md").is_file() and (out / "digest" / "digest.slack.json").is_file()
    names = [a["name"] for a in report["assertions"]]
    assert sum(1 for n in names if n.startswith("통합 브리핑")) == 4
    assert sum(1 for n in names if n.startswith("폴백")) == 2
    assert sum(1 for n in names if n.startswith("preflight")) == 2


def test_api_section_flags_stale_budget_day():
    stale = {"day": "2026-12-26", "tokens": 100, "limit_tokens": 1000, "usd": "0", "limit_usd": "1"}
    sec = daily_digest.api_section(stale, None, today=NOW.date())
    joined = " / ".join(sec["warnings"])
    assert "예산 스냅샷 날짜(2026-12-26)가 오늘이 아닙니다" in joined
    assert "한도 여유 있음" not in "\n".join(sec["lines"])          # 오래된 스냅샷을 지금 예산으로 보이지 않는다
    fresh = daily_digest.api_section(dict(stale, day="2026-12-27"), None, today=NOW.date())
    assert fresh["warnings"] == []
    # build_digest 는 now 날짜를 자동으로 넘긴다
    dg = daily_digest.build_digest(NOW, budget=stale)
    assert any("오늘이 아닙니다" in w for w in dg["api"]["warnings"])


def test_digest_cli_passes_paid_allowed_from_env(tmp_path):
    import os
    env = dict(os.environ, ALLOW_PAID_API="1")
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--digest", "--dry-run"],
                          cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "유료 호출 허용(ALLOW_PAID_API=1)" in proc.stdout
    assert "오늘이 아닙니다" not in proc.stdout                    # 샘플 예산 날짜는 오늘로 맞춰진다
    plain = subprocess.run([sys.executable, "-m", "debate.jarvis", "--digest", "--dry-run"],
                           cwd=tmp_path, env=dict(os.environ, ALLOW_PAID_API="0"),
                           capture_output=True, text=True, encoding="utf8", timeout=120)
    assert "ALLOW_PAID_API=1" not in plain.stdout


async def test_replay_v10_passes_only_after_all_scenarios(tmp_path, monkeypatch):
    import httpx

    orig = replay_v10._digest_scenario

    async def leaky(report_dir, base):
        out = orig(report_dir, base)
        async with httpx.AsyncClient() as client:                  # 나중 시나리오에서 외부 요청 1회 시도
            try:
                await client.get("https://example.invalid/leak")
            except RuntimeError:
                pass
        return out

    monkeypatch.setattr(replay_v10, "_digest_scenario", leaky)
    report = await replay_v10.run_replay_v10(tmp_path / "leak")
    assert report["result"]["ok"] is False
    final = report["assertions"][-1]
    assert final["ok"] is False and "차단된 외부 HTTP 1회" in final["detail"]
    assert report["v10_result"]["ok"] is False


async def test_replay_v10_fails_when_usage_log_is_missing(tmp_path, monkeypatch):
    orig = replay_v10._digest_scenario

    def wipe(report_dir, base):
        out = orig(report_dir, base)
        (report_dir / "base-state" / "logs" / "token_usage.jsonl").unlink()
        return out

    monkeypatch.setattr(replay_v10, "_digest_scenario", wipe)
    report = await replay_v10.run_replay_v10(tmp_path / "nolog")
    assert report["result"]["ok"] is False and report["usage_log_rows"] == 0
    final = report["assertions"][-1]
    assert final["ok"] is False and "사용 로그 없음" in final["detail"]
