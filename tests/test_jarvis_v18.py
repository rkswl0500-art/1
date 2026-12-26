"""v18 — 읽기 전용 드라이런 파이프라인 회귀 테스트.

외부 게시·시트 쓰기·유료 API 호출 0 을 지키면서
(선택) export → 스냅샷 → 주간/통합/능동/대시보드 → 보고서 가 한 번에 이어지는지,
단계 오류 격리·오래된 스냅샷 fail-closed·개인정보 비노출·원자적 쓰기를 검증한다.
"""

import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from debate import archive, pipeline
from debate.pipeline import coverage_range, run_pipeline
from debate.watchers import calendar

KST = ZoneInfo("Asia/Seoul")
REPO = Path(__file__).resolve().parent.parent
SUNDAY = datetime(2026, 12, 27, 21, 0, tzinfo=KST)          # 일요일 21:00 주간 브리핑 창
COVERAGE = coverage_range(SUNDAY, 168)                       # [12/20 21:00, 1/3 21:00]
PERSONAL = "수민이 치과 예약"


def _event(summary, start, end, *, eid=None, updated="u1", status=None):
    row = {"summary": summary, "id": eid or summary, "updated": updated,
           "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()}}
    if status:
        row["status"] = status
    return row


def _make_raw(tmp_path, *, now=SUNDAY, cards_as_of=None, budget_day=None, personal=PERSONAL, cards=None):
    src = tmp_path / "raw"
    src.mkdir(parents=True, exist_ok=True)
    rows = [
        # 원본 08:00 로깅 나이트 → 정규화 12/21 20:00~12/22 08:00 (12h, 지난 7일 안)
        _event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST)),
        # 다음 주 데이 → 정규화 12/29 08:00~20:00 (12h)
        _event("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 20, 0, tzinfo=KST)),
        # 다음 주 근무(데이 12/29 08:00~20:00)와 겹치는 일반 일정 — 제목은 익명화돼야 한다
        _event(personal, datetime(2026, 12, 29, 10, 0, tzinfo=KST), datetime(2026, 12, 29, 11, 0, tzinfo=KST)),
    ]
    (src / "raw-calendar.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")
    card_doc = cards if cards is not None else {
        "as_of": (cards_as_of or (now - timedelta(hours=1))).isoformat(),
        "cards": [{"name": "카드A", "spend": 200000, "target": 300000, "rate": 0.667, "cap": 100000,
                   "cashback_so_far": 10000, "deadline": "2026-12-31"}],
        "fixed_costs": [],
    }
    (src / "raw-cards.json").write_text(json.dumps(card_doc, ensure_ascii=False), encoding="utf8")
    day = budget_day if budget_day is not None else (now.date().isoformat() if isinstance(now, datetime) else str(now))
    if isinstance(day, date):
        day = day.isoformat()
    budget = {"day": day, "tokens": 0, "limit_tokens": 100000, "usd": "0", "limit_usd": "1", "paused": False}
    (src / "raw-budget.json").write_text(json.dumps(budget, ensure_ascii=False), encoding="utf8")
    return src


def _env():
    return {"CALENDAR_WINDOW_HOURS": "168", "ALLOW_PAID_API": "0"}


def test_pipeline_end_to_end_dry_run_ok_and_outputs(tmp_path):
    src = _make_raw(tmp_path)
    out = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["ok"] is True
    st = report["stages"]
    assert st["export"]["skipped"] is True                      # export 안 켬
    for name in ("snapshots", "inputs", "weekly", "digest", "proactive", "status"):
        assert st[name]["ok"] is True and not st[name].get("skipped"), name
    assert report["external"] == {"paid_api_calls": 0, "slack_posts": 0, "sheet_writes": 0, "cloud_deploys": 0}
    assert report["coverage"] == [COVERAGE[0].isoformat(), COVERAGE[1].isoformat()]
    for name in ("calendar.json", "cards.json", "budget.json"):
        assert (out / "snapshots" / name).is_file()
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "지난 7일 근무 12.0시간" in weekly_md                    # 08:00 로깅 나이트 → 20:00 보정 포함
    assert "합계 1교대 · 12.0시간" in weekly_md                     # 다음 주 3교대 전체 합계
    assert "일부만 보일 수 있음" not in weekly_md
    assert "⚠ 근무 충돌" in weekly_md
    digest_md = (out / "digest" / "digest.md").read_text(encoding="utf8")
    assert "근무" in digest_md and "카드" in digest_md
    triggers = json.loads((out / "proactive" / "proactive.json").read_text(encoding="utf8"))
    assert isinstance(triggers, list) and any(t.get("id", "").startswith("card:") for t in triggers)
    assert "능동" in (out / "proactive" / "proactive.txt").read_text(encoding="utf8") or triggers
    html = (out / "status.html").read_text(encoding="utf8")
    assert "자비스 상태 대시보드" in html and "최근 7일" in html
    saved = json.loads((out / "pipeline-report.json").read_text(encoding="utf8"))
    assert saved["ok"] is True and saved["version"] == "v18"
    assert "드라이런 파이프라인 보고서" in (out / "pipeline-report.md").read_text(encoding="utf8")
    # 결과 파일 권한 0600 · 로컬 전용
    assert (out / "pipeline-report.json").stat().st_mode & 0o777 == 0o600


def test_pipeline_never_leaks_personal_titles_in_outputs(tmp_path):
    src = _make_raw(tmp_path)
    out = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["ok"] is True
    texts = []
    for path in out.rglob("*"):
        if path.is_file() and path.suffix in {".md", ".json", ".txt", ".html"}:
            texts.append((path.name, path.read_text(encoding="utf8")))
    assert texts
    for name, text in texts:
        assert "수민이" not in text and "치과" not in text, name      # 스냅샷 단계에서 제목 익명화
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "12/29 10:00~12/29 11:00 일정 (데이 근무와 겹침)" in weekly_md
    # 명시적으로 원문을 켜도 스냅샷에서 이미 익명화된 제목이라 원문이 나오지 않는다
    out2 = tmp_path / "out2"
    report2 = run_pipeline(src_dir=src, out_dir=out2, now=SUNDAY, env=_env(), coverage=COVERAGE, show_titles=True)
    assert report2["ok"] is True
    assert "수민이" not in (out2 / "weekly" / "weekly.md").read_text(encoding="utf8")


def test_pipeline_error_isolation_invalid_raw_cards_keeps_other_stages(tmp_path):
    src = _make_raw(tmp_path, cards={"as_of": SUNDAY.isoformat(), "cards": [{"name": "카드A", "spent": 1}],
                                     "secret_field": "x"})
    out = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)
    st = report["stages"]
    assert report["ok"] is False
    assert st["snapshots"]["ok"] is False and "cards" in st["snapshots"]["error"]
    assert st["inputs"]["skipped"] is True
    assert not (out / "snapshots" / "calendar.json").exists()     # 검증 실패 → 아무 스냅샷도 안 씀(fail-closed)
    # 한 단계가 실패해도 나머지는 계속 돈다 — 빈 입력으로 정직하게 '없음' 표시
    for name in ("weekly", "digest", "proactive", "status"):
        assert st[name]["ok"] is True and not st[name].get("skipped"), name
    assert "캘린더 없음" in (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "카드·고정비 스냅샷 없음" in (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert any("스냅샷 단계 실패" in n for n in report["notes"])
    saved = json.loads((out / "pipeline-report.json").read_text(encoding="utf8"))
    assert saved["ok"] is False


def test_pipeline_stale_inputs_are_excluded_fail_closed(tmp_path):
    src = _make_raw(tmp_path, cards_as_of=SUNDAY - timedelta(days=5), budget_day="2026-12-26")
    out = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["ok"] is True
    assert report["stages"]["inputs"]["detail"] == {"calendar": True, "cards": False, "budget": False}
    notes = "\n".join(report["notes"])
    assert "카드 스냅샷 오래됨" in notes and "예산 스냅샷 오래됨" in notes
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "카드·고정비 스냅샷 없음 — 건너뜀" in weekly_md and "예산 스냅샷 없음 — 건너뜀" in weekly_md
    assert "지난 7일 근무 12.0시간" in weekly_md                     # 신선한 캘린더는 그대로 쓴다
    triggers = json.loads((out / "proactive" / "proactive.json").read_text(encoding="utf8"))
    ids = [str(t.get("id")) for t in triggers]
    assert not any(i.startswith(("card:", "fixed:", "budget:")) for i in ids)
    html = (out / "status.html").read_text(encoding="utf8")
    assert "카드 스냅샷 없음" in html or "카드" in html


def test_pipeline_report_write_is_atomic_and_preserves_previous_on_failure(tmp_path, monkeypatch):
    src = _make_raw(tmp_path)
    out = tmp_path / "out"
    assert run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)["ok"] is True
    before = (out / "pipeline-report.json").read_text(encoding="utf8")
    weekly_before = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    real = archive._atomic_text

    def flaky(path, text):
        if Path(path).name == "pipeline-report.json":
            raise OSError("disk full (simulated)")
        return real(path, text)

    monkeypatch.setattr(pipeline.archive, "_atomic_text", flaky)
    with pytest.raises(OSError):
        run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert (out / "pipeline-report.json").read_text(encoding="utf8") == before      # 이전 보고서 보존
    assert (out / "weekly" / "weekly.md").read_text(encoding="utf8") == weekly_before
    leftovers = [p.name for p in out.rglob("*.tmp")]
    assert leftovers == []                                                          # 임시 파일 잔여 없음
    # 원자적 교체(os.replace)가 실패해도 대상은 이전 내용 그대로 · 임시 파일 정리
    target = tmp_path / "a.json"
    real(target, "old")
    monkeypatch.setattr(archive.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError):
        archive._atomic_text(target, "new")
    assert target.read_text(encoding="utf8") == "old"
    assert list(tmp_path.glob("*.tmp")) == []


def test_pipeline_export_stage_is_readonly_and_sets_coverage(tmp_path):
    src = tmp_path / "raw"
    calls = []

    class Result:
        def __init__(self, stdout):
            self.stdout = stdout

    def fake_runner(argv):
        calls.append(list(argv))
        rows = [_event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST))]
        return Result(json.dumps({"ok": True, "data": {"result": rows}}, ensure_ascii=False))

    out = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), export=True, runner=fake_runner)
    assert len(calls) == 1
    argv = calls[0]
    assert argv[:2] == ["gog", "--readonly"] and "calendar" in argv and "events" in argv
    assert "--from" in argv and "--to" in argv and "--all" in argv
    start, end = calendar.query_range(SUNDAY, 168)                 # 요청 범위는 여유(±24h) 포함
    assert argv[argv.index("--from") + 1] == start.isoformat() and argv[argv.index("--to") + 1] == end.isoformat()
    assert (src / "raw-calendar.json").is_file() and (src / "export-meta.json").is_file()
    assert report["stages"]["export"]["ok"] is True
    # export 메타가 coverage_range 를 덮으므로 명시 없이도 검증 범위가 잡힌다
    assert report["coverage"] == [COVERAGE[0].isoformat(), COVERAGE[1].isoformat()]
    assert report["ok"] is True
    # export 실패는 그 단계만 실패하고 나머지는 계속(남는 raw-cards/budget 이 있으면)
    out2 = tmp_path / "out2"
    report2 = run_pipeline(src_dir=tmp_path / "raw_fail", out_dir=out2, now=SUNDAY, env=_env(), export=True,
                           runner=lambda argv: (_ for _ in ()).throw(subprocess.CalledProcessError(1, argv)),
                           coverage=COVERAGE)
    assert report2["stages"]["export"]["ok"] is False and report2["coverage"] == [COVERAGE[0].isoformat(),
                                                                                 COVERAGE[1].isoformat()]
    assert report2["stages"]["weekly"]["ok"] is True and report2["ok"] is False


def test_pipeline_coverage_outside_export_range_is_dropped(tmp_path):
    src = _make_raw(tmp_path)
    meta = {"from": (SUNDAY - timedelta(days=7)).isoformat(), "to": SUNDAY.isoformat(), "events": 3}
    (src / "export-meta.json").write_text(json.dumps(meta), encoding="utf8")
    out = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["coverage"] is None
    assert any("export 범위 밖" in n for n in report["notes"])
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "일부만 보일 수 있음" in weekly_md or "계산 불가" in weekly_md


def test_pipeline_cli_end_to_end(tmp_path):
    src = _make_raw(tmp_path)
    out = tmp_path / "out"
    argv = [sys.executable, "-m", "debate.jarvis", "--pipeline-dry-run", "--pipeline-src", str(src),
            "--pipeline-out", str(out), "--pipeline-now", SUNDAY.isoformat(),
            "--pipeline-coverage-start", COVERAGE[0].isoformat(), "--pipeline-coverage-end", COVERAGE[1].isoformat()]
    proc = subprocess.run(argv, cwd=str(tmp_path), capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "드라이런 파이프라인 보고서" in proc.stdout
    assert (out / "pipeline-report.json").is_file() and (out / "status.html").is_file()
    assert (out / "weekly" / "weekly.md").is_file()
    saved = json.loads((out / "pipeline-report.json").read_text(encoding="utf8"))
    assert saved["ok"] is True and saved["external"]["slack_posts"] == 0
