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


def test_shift_plan_rejects_bad_rows():
    with pytest.raises(DigestInputError):
        daily_digest.shift_plan({"not": "a list"}, NOW)


def test_card_summary_math_and_warnings():
    summary = daily_digest.card_summary(daily_digest.SAMPLE_CARDS, datetime(2026, 12, 27, 7, 0, tzinfo=KST))
    t = summary["totals"]
    assert t == {"spend": 1022000, "expected_cashback": 38900, "cashback_so_far": 12000,
                 "remaining_cashback": 26900, "fixed_cost_total": 98000}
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

    paused = daily_digest.api_section(dict(budget, paused=True, usd="1.5"), [], paid_allowed=True)
    joined2 = " / ".join(paused["warnings"])
    assert "호출 중지 상태" in joined2 and "비용 한도 50% 돌파" in joined2
    assert "유료 호출 허용(ALLOW_PAID_API=1)" in joined2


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
    cards_text = "\n".join(next(s for s in digest["sections"] if s["id"] == "cards")["lines"])
    assert "&lt;script&gt;x&lt;/script&gt;&amp;" in cards_text and "<script>" not in cards_text
    mail_text = "\n".join(next(s for s in digest["sections"] if s["id"] == "mail")["lines"])
    assert "&lt;b&gt;" in mail_text

    blocks = daily_digest.render_slack_blocks(digest)
    assert blocks["blocks"][0]["type"] == "header"
    assert all(b["type"] == "section" and len(b["text"]["text"]) <= daily_digest.SLACK_SECTION_LIMIT
               for b in blocks["blocks"][1:])
    assert len(blocks["blocks"]) == 1 + 1 + len(digest["sections"])      # 헤더 + 경고 + 섹션
    assert json.dumps(blocks, ensure_ascii=False)
    md = daily_digest.render_markdown(digest)
    assert "## 근무 (3교대)" in md and "## 카드·고정비" in md and "## API 한도·비용·결제" in md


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
