"""v18 — 읽기 전용 드라이런 파이프라인 회귀 테스트.

외부 게시·시트 쓰기·유료 API 호출 0 을 지키면서
(선택) export → 스냅샷 → 주간/통합/능동/대시보드 → 보고서 가 한 번에 이어지는지,
단계 오류 격리 · 오래된/불신 입력 fail-closed · export-meta(해시·조회 시각) 검증 ·
근무시간 12시간 규칙 · 개인정보 비노출 · 원자적 쓰기 · write=False 무저장 · 실행별 독립 폴더를 검증한다.
"""

import hashlib
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from debate import archive, briefing, pipeline, snapshots
from debate.pipeline import coverage_range, run_pipeline
from debate.watchers import calendar

KST = ZoneInfo("Asia/Seoul")
SUNDAY = datetime(2026, 12, 27, 21, 0, tzinfo=KST)          # 일요일 21:00 주간 브리핑 창
COVERAGE = coverage_range(SUNDAY, 168)                       # [12/20 21:00, 1/3 21:00]
QUERY = calendar.query_range(SUNDAY, 168)                     # export 요청 범위(±24h 여유)
PERSONAL = "정기검진 예약"


def _event(summary, start, end, *, eid=None, updated="u1", status=None):
    row = {"summary": summary, "id": eid or summary, "updated": updated,
           "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()}}
    if status:
        row["status"] = status
    return row


def _write_meta(src, *, fetched_at, from_dt=None, to_dt=None, sha_override=None):
    raw_text = (src / "raw-calendar.json").read_text(encoding="utf8")
    meta = {"from": (from_dt or QUERY[0]).isoformat(), "to": (to_dt or QUERY[1]).isoformat(),
            "fetched_at": fetched_at.isoformat(), "readonly": True,
            "events": len(json.loads(raw_text)),
            "sha256": sha_override or hashlib.sha256(raw_text.encode("utf8")).hexdigest()}
    (src / "export-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8")


def _make_raw(tmp_path, *, now=SUNDAY, cards_as_of=None, budget_day=None, personal=PERSONAL, cards=None,
              fetched_at=None, calendar_rows=None, window_hours=168):
    src = tmp_path / "raw"
    src.mkdir(parents=True, exist_ok=True)
    rows = calendar_rows if calendar_rows is not None else [
        # 원본 08:00 로깅 나이트 → 정규화 12/21 20:00~12/22 08:00 (12h, 지난 7일 안)
        _event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST)),
        # 다음 주 데이 → 정규화 12/29 08:00~20:00 (12h)
        _event("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 20, 0, tzinfo=KST)),
        # 다음 주 근무(데이 12/29 08:00~20:00)와 겹치는 일반 일정 — 제목은 익명화돼야 한다
        _event(personal, datetime(2026, 12, 29, 10, 0, tzinfo=KST), datetime(2026, 12, 29, 11, 0, tzinfo=KST)),
    ]
    (src / "raw-calendar.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")
    q = calendar.query_range(now, window_hours)
    _write_meta(src, fetched_at=fetched_at or (now - timedelta(minutes=30)), from_dt=q[0], to_dt=q[1])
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
    out_root = tmp_path / "out"
    report = run_pipeline(src_dir=src, out_dir=out_root, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["ok"] is True and report["outcome"] == "ok"
    st = report["stages"]
    assert st["export"]["skipped"] is True                      # export 안 켬
    for name in ("snapshots", "inputs", "weekly", "digest", "proactive", "status"):
        assert st[name]["ok"] is True and not st[name].get("skipped"), name
    assert report["external"] == {"paid_api_calls": 0, "slack_posts": 0, "sheet_writes": 0, "cloud_deploys": 0}
    assert report["coverage"] == [COVERAGE[0].isoformat(), COVERAGE[1].isoformat()]
    out = Path(report["run_dir"])                              # 실행마다 독립 run-<시각>-<hex> 폴더
    assert out.parent == out_root and out.name.startswith("run-")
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
    assert (out / "proactive" / "proactive.txt").is_file()
    html = (out / "status.html").read_text(encoding="utf8")
    assert "자비스 상태 대시보드" in html and "최근 7일" in html
    saved = json.loads((out / "pipeline-report.json").read_text(encoding="utf8"))
    assert saved["ok"] is True and saved["outcome"] == "ok" and saved["version"] == "18"
    assert "드라이런 파이프라인 보고서" in (out / "pipeline-report.md").read_text(encoding="utf8")
    assert (out / "pipeline-report.json").stat().st_mode & 0o777 == 0o600
    # 실행별 독립 폴더 — 두 번째 실행은 새 폴더에 쓰고 첫 폴더는 그대로
    report2 = run_pipeline(src_dir=src, out_dir=out_root, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report2["run_dir"] != report["run_dir"] and Path(report2["run_dir"]).is_dir()
    assert (out / "pipeline-report.json").is_file()


def test_pipeline_never_leaks_personal_titles_in_outputs(tmp_path):
    src = _make_raw(tmp_path)
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["outcome"] == "ok"
    out = Path(report["run_dir"])
    texts = []
    for path in out.rglob("*"):
        if path.is_file() and path.suffix in {".md", ".json", ".txt", ".html"}:
            texts.append((path.name, path.read_text(encoding="utf8")))
    assert texts
    for name, text in texts:
        assert "정기검진" not in text and "예약" not in text, name      # 스냅샷 단계에서 제목 익명화
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "12/29 10:00~12/29 11:00 일정 (데이 근무와 겹침)" in weekly_md
    # 명시적으로 원문을 켜도 스냅샷에서 이미 익명화된 제목이라 원문이 나오지 않는다
    report2 = run_pipeline(src_dir=src, out_dir=tmp_path / "out2", now=SUNDAY, env=_env(), coverage=COVERAGE,
                           show_titles=True)
    assert report2["outcome"] == "ok"
    assert "정기검진" not in (Path(report2["run_dir"]) / "weekly" / "weekly.md").read_text(encoding="utf8")


def test_pipeline_error_isolation_invalid_raw_cards_keeps_other_stages(tmp_path):
    src = _make_raw(tmp_path, cards={"as_of": SUNDAY.isoformat(), "cards": [{"name": "카드A", "spent": 1}],
                                     "secret_field": "x"})
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), coverage=COVERAGE)
    st = report["stages"]
    assert report["outcome"] == "failed" and report["ok"] is False
    assert st["snapshots"]["ok"] is False and "cards" in st["snapshots"]["error"]
    assert st["inputs"]["skipped"] is True
    out = Path(report["run_dir"])
    assert not (out / "snapshots" / "calendar.json").exists()     # 검증 실패 → 아무 스냅샷도 안 씀(fail-closed)
    # 한 단계가 실패해도 나머지는 계속 돈다 — 빈 입력으로 정직하게 '없음' 표시
    for name in ("weekly", "digest", "proactive", "status"):
        assert st[name]["ok"] is True and not st[name].get("skipped"), name
    assert "캘린더 없음" in (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "카드·고정비 스냅샷 없음" in (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert any("스냅샷 단계 실패" in n for n in report["notes"])
    saved = json.loads((out / "pipeline-report.json").read_text(encoding="utf8"))
    assert saved["ok"] is False and saved["outcome"] == "failed"


def test_pipeline_stale_inputs_are_excluded_fail_closed_and_outcome_partial(tmp_path):
    src = _make_raw(tmp_path, cards_as_of=SUNDAY - timedelta(days=5), budget_day="2026-12-26")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), coverage=COVERAGE)
    # 입력 검증/최신성 실패는 '정상'으로 PASS 되지 않는다 — 부분 성공으로 구분
    assert report["outcome"] == "partial" and report["ok"] is False
    assert report["degraded_inputs"] == ["cards", "budget"]
    assert report["stages"]["inputs"]["detail"] == {"calendar": True, "cards": False, "budget": False,
                                                    "degraded": ["cards", "budget"]}
    notes = "\n".join(report["notes"])
    assert "카드 스냅샷 오래됨" in notes and "예산 스냅샷 오래됨" in notes
    out = Path(report["run_dir"])
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "카드·고정비 스냅샷 없음 — 건너뜀" in weekly_md and "예산 스냅샷 없음 — 건너뜀" in weekly_md
    assert "지난 7일 근무 12.0시간" in weekly_md                     # 신선한 캘린더는 그대로 쓴다
    triggers = json.loads((out / "proactive" / "proactive.json").read_text(encoding="utf8"))
    ids = [str(t.get("id")) for t in triggers]
    assert not any(i.startswith(("card:", "fixed:", "budget:")) for i in ids)


def test_pipeline_calendar_untrusted_meta_or_stale_fetch_drops_calendar_and_coverage(tmp_path):
    # ① export-meta 해시 불일치 → 캘린더·coverage 모두 쓰지 않는다(파일 mtime 이 새로워도)
    src = _make_raw(tmp_path / "a")
    _write_meta(src, fetched_at=SUNDAY - timedelta(minutes=30), sha_override="0" * 64)
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out_a", now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["outcome"] == "partial" and report["degraded_inputs"] == ["calendar"]
    assert report["coverage"] is None
    assert any("해시 불일치" in n for n in report["notes"])
    assert "캘린더 없음" in (Path(report["run_dir"]) / "weekly" / "weekly.md").read_text(encoding="utf8")
    # ② export-meta 조회 시각이 168시간 넘게 지남 → 스냅샷을 새로 만들어 mtime 이 새로워도 쓰지 않는다
    src2 = _make_raw(tmp_path / "b", fetched_at=SUNDAY - timedelta(days=8))
    report2 = run_pipeline(src_dir=src2, out_dir=tmp_path / "out_b", now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report2["outcome"] == "partial" and "calendar" in report2["degraded_inputs"]
    assert report2["coverage"] is None
    assert any("조회 시각 오래됨" in n for n in report2["notes"])
    # ③ export-meta 자체가 없으면 최신성·coverage 검증 불가 → 캘린더 제외
    src3 = _make_raw(tmp_path / "c")
    (src3 / "export-meta.json").unlink()
    report3 = run_pipeline(src_dir=src3, out_dir=tmp_path / "out_c", now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report3["outcome"] == "partial" and "calendar" in report3["degraded_inputs"]
    assert report3["coverage"] is None
    assert any("export-meta.json 없음" in n for n in report3["notes"])


def test_pipeline_shift_hours_use_explicit_12h_rule_and_flag_long_logs(tmp_path):
    # 실제 캘린더처럼 '데이'가 08:00~익일 09:00(25시간), '나이트'가 08:00~익일 09:00 으로 기록돼 있어도
    # 교대 근무는 최대 12시간(데이 08:00~20:00, 나이트 20:00~08:00)으로 보정하고 표시한다.
    now = SUNDAY
    rows = [
        _event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST)),
        _event("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 9, 0, tzinfo=KST)),
        _event("데이", datetime(2027, 1, 8, 8, 0, tzinfo=KST), datetime(2027, 1, 10, 9, 0, tzinfo=KST)),
    ]
    src = _make_raw(tmp_path, now=now, calendar_rows=rows, cards_as_of=now - timedelta(days=5),
                    budget_day="2026-12-26")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=now, env=_env(), coverage=COVERAGE)
    out = Path(report["run_dir"])
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "데이 12/28 08:00~12/28 20:00 KST (12.0시간)" in weekly_md
    assert "로그 종료 12/29 09:00 → 최대 12시간 보정" in weekly_md
    assert "25.0시간" not in weekly_md
    assert "합계 1교대 · 12.0시간" in weekly_md                     # 다음 주(12/27 21:00~1/3 21:00)는 데이 12/28 한 교대
    assert "지난 7일 근무 12.0시간" in weekly_md
    # 49시간짜리 데이 블록도 12시간으로 capping 되고 이상 표시가 붙는다
    norm = briefing.schedule(rows)
    day = [e for e in norm if e[3] == "데이" and e[0].day == 8][0]
    assert day[0] == datetime(2027, 1, 8, 8, 0, tzinfo=KST) and day[1] == datetime(2027, 1, 8, 20, 0, tzinfo=KST)
    from debate import shifts
    merged = shifts.normalize(rows)
    night = [s for s in merged if s["kind"] == "나이트"][0]
    assert (night["start"], night["end"], night["hours"]) == (
        datetime(2026, 12, 21, 20, 0, tzinfo=KST), datetime(2026, 12, 22, 8, 0, tzinfo=KST), 12.0)
    assert night["corrected"] is True and night["capped"] is False      # 나이트는 20:00 보정(12시간 상한은 원래 규칙)
    day_s = [s for s in merged if s["kind"] == "데이" and s["start"].day == 28][0]
    assert day_s["hours"] == 12.0 and day_s["capped"] is True and day_s["logged_end"] == datetime(2026, 12, 29, 9, 0, tzinfo=KST)
    # 현장 digest 에도 보정 안내가 나온다
    digest_md = (out / "digest" / "digest.md").read_text(encoding="utf8")
    assert "최대 12시간 보정" in digest_md or "12시간" in digest_md


def test_pipeline_snapshot_margin_keeps_boundary_night_shift(tmp_path):
    # 원본 종료 12/20 16:00 은 '지난 7일' 시작(12/20 21:00)보다 앞서지만, 20:00 보정 나이트(20:00~12/21 04:00)는
    # 창 안에 7시간이 걸친다 — 스냅샷 필터의 ±24시간 여유가 이 행을 남겨야 한다.
    now = SUNDAY
    night = _event("나이트", datetime(2026, 12, 20, 8, 0, tzinfo=KST), datetime(2026, 12, 20, 16, 0, tzinfo=KST))
    kept, _ = snapshots.sanitize_calendar([night], now=now)
    assert len(kept) == 1
    dropped, _ = snapshots.sanitize_calendar([night], now=now, margin_hours=0)   # 여유 없으면 원본 시각으로 잘려 빠진다
    assert dropped == []
    src = _make_raw(tmp_path, now=now, calendar_rows=[night], cards_as_of=now - timedelta(days=5),
                    budget_day="2026-12-26")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=now, env=_env(), coverage=COVERAGE)
    weekly_md = (Path(report["run_dir"]) / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "지난 7일 근무 7.0시간" in weekly_md


def test_pipeline_export_refuses_unsanitized_git_paths(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    src = repo / "raw"
    with pytest.raises(ValueError):
        pipeline.export_calendar(src, now=SUNDAY, window_hours=168,
                                 runner=lambda argv: type("R", (), {"stdout": json.dumps({"ok": True, "data": {"result": []}})}))
    assert not (repo / "raw").exists()                          # 쓰기 전에 거부 — 원본이 저장되지 않는다
    with pytest.raises(ValueError):
        run_pipeline(src_dir=tmp_path / "x", out_dir=repo / "out", now=SUNDAY, env=_env(), write=True)


def test_pipeline_report_write_is_atomic_and_preserves_previous_on_failure(tmp_path, monkeypatch):
    src = _make_raw(tmp_path)
    out_root = tmp_path / "out"
    first = run_pipeline(src_dir=src, out_dir=out_root, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert first["outcome"] == "ok"
    first_dir = Path(first["run_dir"])
    before = (first_dir / "pipeline-report.json").read_text(encoding="utf8")
    real = archive._atomic_text

    def flaky(path, text):
        if Path(path).name == "pipeline-report.json":
            raise OSError("disk full (simulated)")
        return real(path, text)

    monkeypatch.setattr(pipeline.archive, "_atomic_text", flaky)
    second = run_pipeline(src_dir=src, out_dir=out_root, now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert second["outcome"] == "failed" and second["ok"] is False
    assert "report_error" in second and "disk full" in second["report_error"]
    assert not (Path(second["run_dir"]) / "pipeline-report.json").exists()      # 반쪽 파일 없음
    assert (first_dir / "pipeline-report.json").read_text(encoding="utf8") == before   # 이전 보고서 보존
    assert [p.name for p in Path(second["run_dir"]).rglob("*.tmp")] == []
    # 원자적 교체(os.replace)가 실패해도 대상은 이전 내용 그대로 · 임시 파일 정리
    target = tmp_path / "a.json"
    real(target, "old")
    monkeypatch.setattr(archive.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError):
        archive._atomic_text(target, "new")
    assert target.read_text(encoding="utf8") == "old"
    assert list(tmp_path.glob("*.tmp")) == []


def test_pipeline_write_false_writes_nothing_anywhere(tmp_path):
    src = _make_raw(tmp_path)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), coverage=COVERAGE,
                          write=False)
    assert report["written"] is False and report["outputs"] == {} and report["run_dir"] is None
    assert report["outcome"] == "ok"
    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after == before                                       # src·out 어디에도 파일이 생기지 않는다
    # write=False + export=True 도 raw-calendar.json·export-meta.json 을 건드리지 않는다
    src_text = (src / "raw-calendar.json").read_text(encoding="utf8")
    report2 = run_pipeline(src_dir=src, out_dir=tmp_path / "out2", now=SUNDAY, env=_env(), export=True,
                           write=False, runner=lambda argv: (_ for _ in ()).throw(OSError("no gog")))
    assert report2["stages"]["export"]["ok"] is False and report2["outcome"] == "failed"
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before
    assert (src / "raw-calendar.json").read_text(encoding="utf8") == src_text


def test_pipeline_export_stage_is_readonly_hashes_raw_and_sets_coverage(tmp_path):
    src = tmp_path / "raw"
    calls = []

    class Result:
        def __init__(self, stdout):
            self.stdout = stdout

    def fake_runner(argv):
        calls.append(list(argv))
        rows = [_event("나이트", datetime(2026, 12, 21, 8, 0, tzinfo=KST), datetime(2026, 12, 22, 9, 0, tzinfo=KST))]
        return Result(json.dumps({"ok": True, "data": {"result": rows}}, ensure_ascii=False))

    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), export=True,
                          runner=fake_runner, clock=lambda: SUNDAY)
    assert len(calls) == 1
    argv = calls[0]
    assert argv[:2] == ["gog", "--readonly"] and "calendar" in argv and "events" in argv
    assert "--from" in argv and "--to" in argv and "--all" in argv
    assert argv[argv.index("--from") + 1] == QUERY[0].isoformat() and argv[argv.index("--to") + 1] == QUERY[1].isoformat()
    assert (src / "raw-calendar.json").is_file() and (src / "export-meta.json").is_file()
    meta = json.loads((src / "export-meta.json").read_text(encoding="utf8"))
    raw_bytes = (src / "raw-calendar.json").read_bytes()
    assert meta["sha256"] == hashlib.sha256(raw_bytes).hexdigest()     # 저장된 바이트 해시 == 메타 해시
    assert b"\r\n" not in raw_bytes                                   # 줄바꿈 변환 없음(Windows 안전)
    assert meta["fetched_at"] == SUNDAY.isoformat()                      # clock 주입 = 실제 조회 시각
    assert report["stages"]["export"]["ok"] is True
    assert report["coverage"] == [COVERAGE[0].isoformat(), COVERAGE[1].isoformat()]   # export 범위가 검증 범위를 덮음
    # 카드·예산 raw 가 없어 입력은 제외되지만(부분 성공), export·snapshots·weekly 는 정상
    assert report["outcome"] == "partial" and report["degraded_inputs"] == ["cards", "budget"]
    assert report["stages"]["weekly"]["ok"] is True
    # export 실패 — 그 단계만 실패하고 이전 원본(raw-calendar.json)은 쓰지 않는다
    src2 = _make_raw(tmp_path / "f")
    report2 = run_pipeline(src_dir=src2, out_dir=tmp_path / "out2", now=SUNDAY, env=_env(), export=True,
                           runner=lambda argv: (_ for _ in ()).throw(subprocess.CalledProcessError(1, argv)))
    assert report2["stages"]["export"]["ok"] is False
    assert report2["stages"]["snapshots"]["skipped"] is True and report2["stages"]["inputs"]["skipped"] is True
    assert report2["coverage"] is None
    assert report2["degraded_inputs"] == ["calendar", "cards", "budget"]
    assert report2["stages"]["weekly"]["ok"] is True and report2["outcome"] == "failed"
    assert "캘린더 없음" in (Path(report2["run_dir"]) / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert any("이전 원본" in n for n in report2["notes"])


def test_pipeline_coverage_outside_export_range_is_dropped(tmp_path):
    src = _make_raw(tmp_path)
    _write_meta(src, fetched_at=SUNDAY - timedelta(minutes=30), from_dt=SUNDAY - timedelta(days=7), to_dt=SUNDAY)
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["coverage"] is None
    assert any("실제 export 범위" in n for n in report["notes"])
    weekly_md = (Path(report["run_dir"]) / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "일부만 보일 수 있음" in weekly_md or "계산 불가" in weekly_md


def test_pipeline_cli_end_to_end(tmp_path):
    src = _make_raw(tmp_path)
    out = tmp_path / "out"
    argv = [sys.executable, "-m", "debate.jarvis", "--pipeline-dry-run", "--pipeline-src", str(src),
            "--pipeline-out", str(out), "--pipeline-now", SUNDAY.isoformat(),
            "--pipeline-coverage-start", COVERAGE[0].isoformat(), "--pipeline-coverage-end", COVERAGE[1].isoformat()]
    proc = subprocess.run(argv, cwd=str(tmp_path), capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-800:]
    assert "드라이런 파이프라인 보고서" in proc.stdout and "✓ 정상" in proc.stdout
    runs = sorted(out.glob("run-*"))
    assert len(runs) == 1
    run_dir = runs[0]
    assert (run_dir / "pipeline-report.json").is_file() and (run_dir / "status.html").is_file()
    assert (run_dir / "weekly" / "weekly.md").is_file()
    saved = json.loads((run_dir / "pipeline-report.json").read_text(encoding="utf8"))
    assert saved["outcome"] == "ok" and saved["external"]["slack_posts"] == 0


def test_export_fetched_at_is_actual_fetch_time_not_rehearsal_now_and_rejects_null(tmp_path):
    src = tmp_path / "raw"

    class Result:
        def __init__(self, stdout):
            self.stdout = stdout

    def fake_runner(stdout_doc):
        return lambda argv: Result(json.dumps(stdout_doc))

    before = datetime.now(KST) - timedelta(seconds=5)
    out = pipeline.export_calendar(src, now=SUNDAY, window_hours=168,
                                   runner=fake_runner({"ok": True, "data": {"result": []}}))
    after = datetime.now(KST) + timedelta(seconds=5)
    meta = json.loads((src / "export-meta.json").read_text(encoding="utf8"))
    fetched = datetime.fromisoformat(meta["fetched_at"])
    assert before <= fetched <= after and meta["fetched_at"] != SUNDAY.isoformat()   # 리허설 now 가 아니라 실제 조회 시각
    assert meta["from"] == QUERY[0].isoformat() and meta["to"] == QUERY[1].isoformat() and meta["events"] == 0
    assert out["sha256"] == meta["sha256"] == hashlib.sha256((src / "raw-calendar.json").read_bytes()).hexdigest()
    # null 응답은 '정상 빈 일정'이 아니다 — 오류로 거부하고 파일을 바꾸지 않는다
    prev = (src / "raw-calendar.json").read_bytes()
    with pytest.raises(ValueError):
        pipeline.export_calendar(src, now=SUNDAY, window_hours=168, runner=fake_runner({"ok": True, "data": {"result": None}}))
    with pytest.raises(ValueError):
        pipeline.export_calendar(src, now=SUNDAY, window_hours=168, runner=fake_runner({"ok": True, "data": {}}))
    assert (src / "raw-calendar.json").read_bytes() == prev
    # meta 시각이 null 이면 지금 시각으로 대신하지 않고 거부한다
    meta["fetched_at"] = None
    (src / "export-meta.json").write_text(json.dumps(meta), encoding="utf8")
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out", now=SUNDAY, env=_env(), coverage=COVERAGE)
    assert report["outcome"] == "partial" and "calendar" in report["degraded_inputs"]
    assert report["coverage"] is None
    assert any("시각 없음/형식 오류" in n for n in report["notes"])


def test_pipeline_calendar_window_hours_reach_sanitizer_and_coverage_needs_margin(tmp_path):
    now = SUNDAY
    rows = [
        _event("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 20, 0, tzinfo=KST)),
        _event("데이", datetime(2027, 1, 8, 8, 0, tzinfo=KST), datetime(2027, 1, 8, 20, 0, tzinfo=KST)),   # now+11.5일
    ]
    # 기본 168시간 창: 미래 8일(+24h) 밖이라 1/8 은 버려진다
    src = _make_raw(tmp_path / "w168", now=now, calendar_rows=rows, cards_as_of=now - timedelta(days=5),
                    budget_day="2026-12-26")
    r168 = run_pipeline(src_dir=src, out_dir=tmp_path / "out168", now=now, env=_env(), window_hours=168)
    saved168 = json.loads((Path(r168["run_dir"]) / "snapshots" / "calendar.json").read_text(encoding="utf8"))
    assert not any(r["start"].get("dateTime", "").startswith("2027-01-08") for r in saved168)
    # 336시간(14일) 창: 정제 단계에도 창이 전달되어 1/8 이 보존되고, coverage 도 14일을 덮는다
    src2 = _make_raw(tmp_path / "w336", now=now, calendar_rows=rows, cards_as_of=now - timedelta(days=5),
                     budget_day="2026-12-26", window_hours=336)
    r336 = run_pipeline(src_dir=src2, out_dir=tmp_path / "out336", now=now, env=_env(), window_hours=336)
    saved336 = json.loads((Path(r336["run_dir"]) / "snapshots" / "calendar.json").read_text(encoding="utf8"))
    assert any(r["start"].get("dateTime", "").startswith("2027-01-08") for r in saved336)
    assert r336["window_hours"] == 336
    assert r336["coverage"] == [COVERAGE[0].isoformat(), (now + timedelta(hours=336)).isoformat()]
    assert r336["stages"]["weekly"]["detail"]["coverage"] is True
    # coverage 검증은 양쪽 24시간 여유를 요구 — 메타 범위가 정확히 coverage_range 뿐이면(여유 없음) coverage 를 쓰지 않는다
    src3 = _make_raw(tmp_path / "narrow", now=now, calendar_rows=rows, cards_as_of=now - timedelta(days=5),
                     budget_day="2026-12-26")
    _write_meta(src3, fetched_at=now - timedelta(minutes=30), from_dt=COVERAGE[0], to_dt=COVERAGE[1])
    r3 = run_pipeline(src_dir=src3, out_dir=tmp_path / "out_narrow", now=now, env=_env(), coverage=COVERAGE)
    assert r3["coverage"] is None and any("±24시간 여유 포함" in n for n in r3["notes"])


def test_pipeline_coverage_limited_to_snapshot_retention_range(tmp_path):
    # window_hours=48 이면 스냅샷에는 지금+48h(+24h 여유)까지만 남는다 — export 범위가 7일을 덮어도
    # 명시적 7일 coverage 는 승인하면 안 된다(스냅샷에 없는 6일 뒤 근무를 '전체 합계'로 속이게 된다).
    now = SUNDAY
    rows = [
        _event("데이", datetime(2026, 12, 29, 8, 0, tzinfo=KST), datetime(2026, 12, 29, 20, 0, tzinfo=KST)),   # 창 안(now+36h)
        _event("데이", datetime(2027, 1, 2, 8, 0, tzinfo=KST), datetime(2027, 1, 2, 20, 0, tzinfo=KST)),     # now+6일 — 창 밖
    ]
    src = _make_raw(tmp_path / "w48", now=now, calendar_rows=rows, cards_as_of=now - timedelta(days=5),
                    budget_day="2026-12-26", window_hours=168)      # export 메타는 7일(+여유)을 덮는 최신 상태
    report = run_pipeline(src_dir=src, out_dir=tmp_path / "out48", now=now, env=_env(),
                          window_hours=48, coverage=COVERAGE)       # 명시적 7일 coverage
    assert report["coverage"] is None
    assert any("스냅샷 보존 범위" in n for n in report["notes"])
    out = Path(report["run_dir"])
    saved = json.loads((out / "snapshots" / "calendar.json").read_text(encoding="utf8"))
    assert not any(r["start"].get("dateTime", "").startswith("2027-01-02") for r in saved)
    weekly_md = (out / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "일부만 보일 수 있음" in weekly_md or "계산 불가" in weekly_md
    # 같은 조건이라도 coverage 가 창 안(향후 48시간)이면 승인된다
    win_cov = (now - timedelta(days=7), now + timedelta(hours=48))
    report2 = run_pipeline(src_dir=src, out_dir=tmp_path / "out48b", now=now, env=_env(),
                           window_hours=48, coverage=win_cov)
    assert report2["coverage"] == [win_cov[0].isoformat(), win_cov[1].isoformat()]
    assert report2["stages"]["weekly"]["detail"]["coverage"] is True
    weekly2 = (Path(report2["run_dir"]) / "weekly" / "weekly.md").read_text(encoding="utf8")
    assert "데이 12/29 08:00~12/29 20:00 KST (12.0시간)" in weekly2
    assert "일부만 보일 수 있음" in weekly2      # 48시간 창은 다음 주 7일을 다 덮지 못한다 — 정직하게 부분 표시
