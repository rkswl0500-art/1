"""v12 — 통합 브리핑 입력 스냅샷 어댑터·검증기(snapshots) 테스트."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from debate import daily_digest, snapshots
from debate.snapshots import SnapshotError

KST = daily_digest.KST
NOW = datetime(2027, 2, 1, 7, 0, tzinfo=KST)
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "snapshots"
RAW_EXAMPLES = EXAMPLES / "raw"


def _event(summary, start, end, **extra):
    row = {"summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end}}
    row.update(extra)
    return row


def test_sanitize_calendar_keeps_whitelist_only_and_drops_personal_fields():
    raw = [
        _event("데이", "2027-02-01T08:00:00+09:00", "2027-02-01T09:00:00+09:00",
               id="ev1", updated="u1", location="고객사 사이트", description="회의 링크 https://meet.example/abc",
               attendees=[{"email": "a@example.invalid"}], organizer={"email": "o@example.invalid"},
               conferenceData={"entryPoints": [{"uri": "https://meet.example/abc"}]}),
        _event("취소된 일정", "2027-02-01T10:00:00+09:00", "2027-02-01T11:00:00+09:00", status="cancelled"),
        _event("먼 일정", "2027-03-01T10:00:00+09:00", "2027-03-01T11:00:00+09:00"),      # 8일 창 밖
        {"summary": "종일", "start": {"date": "2027-02-02"}, "end": {"date": "2027-02-03"}, "visibility": "private"},
    ]
    rows, dropped = snapshots.sanitize_calendar(raw, now=NOW)
    # 근무(교대) 이름만 남기고, 근무 외 일정 제목(이름·장소·회의 URL 이 섞일 수 있음)은 '일정' 으로 익명화한다
    assert [r["summary"] for r in rows] == ["데이", snapshots.ANON_TITLE]
    for row in rows:
        assert set(row) == {"summary", "start", "end"}
        assert set(row["start"]) <= {"dateTime", "date"} and set(row["end"]) <= {"dateTime", "date"}
    text = json.dumps(rows, ensure_ascii=False)
    for secret in ("고객사", "meet.example", "a@example.invalid", "o@example.invalid", "ev1", "visibility", "종일"):
        assert secret not in text
    assert any("attendees" in f for f in dropped) and any("description" in f for f in dropped)
    assert any("location" in f for f in dropped) and any("conferenceData" in f for f in dropped)
    assert any("summary(익명화)" in f for f in dropped)
    # 문자열이 아닌 summary(객체·숫자)는 거부
    with pytest.raises(SnapshotError):
        snapshots.sanitize_calendar([{"summary": {"name": "예시"}, "start": {"dateTime": "2027-02-01T08:00:00+09:00"},
                                      "end": {"dateTime": "2027-02-01T09:00:00+09:00"}}], now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.sanitize_calendar([{"summary": 1234, "start": {"dateTime": "2027-02-01T08:00:00+09:00"},
                                      "end": {"dateTime": "2027-02-01T09:00:00+09:00"}}], now=NOW)


def test_sanitize_calendar_accepts_gog_wrapper_and_rejects_bad_shapes():
    wrapped = {"ok": True, "data": {"result": [
        _event("나이트", "2027-02-02T08:00:00+09:00", "2027-02-03T09:00:00+09:00", id="x", attendees=[]),
    ]}}
    rows, _ = snapshots.sanitize_calendar(wrapped, now=NOW)
    assert rows == [{"summary": "나이트", "start": {"dateTime": "2027-02-02T08:00:00+09:00"},
                     "end": {"dateTime": "2027-02-03T09:00:00+09:00"}}]
    with pytest.raises(SnapshotError):
        snapshots.sanitize_calendar({"nope": 1}, now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.sanitize_calendar([_event("x", "not-a-date", "2027-02-01T09:00:00+09:00")], now=NOW)


def test_sanitize_cards_whitelist_and_alias_rules():
    raw = {
        "as_of": "2027-02-01T07:00:00+09:00",
        "cards": [{"name": "예시카드A", "spend": "182,000", "target": 300000, "rate": 0.1, "cap": 30000,
                   "cashback_so_far": 5000, "card_number": "0000-****-****-0000", "holder": "예시명의자",
                   "account": "000-000-000000", "merchant": "예시 거래처", "approval_no": "12345678",
                   "memo": "메모", "meta": {"nested": {"secret": "x"}}}],
        "fixed_costs": [{"name": "예시 고정비", "amount": 12000, "due": "2027-02-03", "autopay": False,
                         "account": "000-000-000000"}],
        "leak": "top-level extra",
    }
    data, dropped = snapshots.sanitize_cards(raw)
    text = json.dumps(data, ensure_ascii=False)
    for secret in ("0000-****", "예시명의자", "000-000-000000", "예시 거래처", "12345678", "메모", "nested", "leak"):
        assert secret not in text
    assert data["cards"][0]["name"] == "예시카드A" and data["cards"][0]["spend"] == "182000"
    assert set(data["cards"][0]) <= set(snapshots.CARD_KEYS)
    assert set(data["fixed_costs"][0]) <= set(snapshots.FIXED_KEYS)
    assert any("card_number" in f for f in dropped) and any("meta" in f for f in dropped)
    snapshots.validate_cards(data, now=NOW)                       # 정제 결과는 검증기 통과

    for bad_name in ("카드 1234", "0000-****", "me@example.com", "  ", "https://meet.example/abc"):
        with pytest.raises(SnapshotError):
            snapshots.sanitize_cards({"cards": [{"name": bad_name, "spend": 1}]})
    # 문자열이 아닌 이름(명의자가 든 객체 등)은 str() 로 바꿔 통과시키지 않고 거부한다
    for bad_value in ({"holder": "예시명의자"}, ["예시명의자"], 1234, None):
        with pytest.raises(SnapshotError):
            snapshots.sanitize_cards({"cards": [{"name": bad_value, "spend": 1}]})
        with pytest.raises(SnapshotError):
            snapshots.sanitize_cards({"fixed_costs": [{"name": bad_value, "amount": 1, "due": "2027-02-03"}]})


def test_sanitize_budget_fills_limits_and_drops_extras():
    raw = {"day": "2027-02-01", "tokens": 1200, "usd": "0", "paused": False, "warned": False}
    data, dropped = snapshots.sanitize_budget(raw, limit_tokens=100000, limit_usd="1")
    assert data == {"day": "2027-02-01", "tokens": 1200, "limit_tokens": 100000, "usd": "0",
                    "limit_usd": "1", "paused": False}
    assert dropped == ["budget.warned"]
    snapshots.validate_budget(data, now=NOW)
    with pytest.raises(daily_digest.DigestInputError):
        snapshots.validate_budget(snapshots.sanitize_budget({"day": "2027-02-01", "tokens": 0, "usd": "0"})[0],
                                  now=NOW)                        # 한도 없음 → 거부


def test_validate_rejects_whitelist_outside_fields_and_bad_values():
    with pytest.raises(SnapshotError):
        snapshots.validate_calendar([_event("데이", "2027-02-01T08:00:00+09:00", "2027-02-01T09:00:00+09:00",
                                            attendees=[{"email": "x@example.invalid"}])], now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_cards({"cards": [{"name": "C", "spend": 1, "card_number": "0000"}]}, now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_cards({"cards": [{"name": "카드 0000", "spend": 1}]}, now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_budget({"day": "2027-02-01", "tokens": 0, "limit_tokens": 1, "usd": "0",
                                   "limit_usd": "1", "note": "x"}, now=NOW)
    # 근무 외 일정 제목은 익명화된 것만, start/end 는 필수 필드·형식·순서를 엄격히 검사한다
    with pytest.raises(SnapshotError):
        snapshots.validate_calendar([_event("치과", "2027-02-01T10:00:00+09:00", "2027-02-01T11:00:00+09:00")], now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_calendar([{"summary": "데이", "start": {}, "end": {}}], now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_calendar([{"summary": "데이", "start": {"dateTime": "2027-02-01T08:00:00+09:00"},
                                      "end": {"dateTime": "2027-02-01T07:00:00+09:00"}}], now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_calendar([{"summary": "데이", "start": {"dateTime": "2027-02-01T08:00:00+09:00"},
                                      "end": {"dateTime": "not-a-time"}}], now=NOW)
    with pytest.raises(SnapshotError):
        snapshots.validate_calendar([{"summary": "데이", "start": {"dateTime": 123},
                                      "end": {"dateTime": "2027-02-01T09:00:00+09:00"}}], now=NOW)


def test_validate_snapshots_reports_bad_calendar_shapes_as_errors_not_keyerror(tmp_path):
    d = tmp_path / "bad-cal"
    d.mkdir()
    for rows in ([{"summary": "데이", "start": {}, "end": {}}],
                 [{"summary": "데이", "start": {"dateTime": "2027-02-01T08:00:00+09:00"}, "end": {}}],
                 [{"summary": "데이", "start": "x", "end": {"dateTime": "2027-02-01T09:00:00+09:00"}}]):
        (d / "calendar.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")
        report = snapshots.validate_snapshots(d, now=NOW)
        assert report["ok"] is False and report["checked"] == []
        assert any(e.startswith("calendar.json:") for e in report["errors"])
        assert "Traceback" not in json.dumps(report)


def test_build_snapshots_from_examples_is_end_to_end(tmp_path):
    out = tmp_path / "state" / "snapshots"
    report = snapshots.build_snapshots(RAW_EXAMPLES, out, now=NOW, limit_tokens=100000, limit_usd="1")
    assert report["ok"] is True and report["built"] == ["calendar.json", "cards.json", "budget.json"]
    assert report["validation"]["ok"] is True
    assert "attendees" in " ".join(report["dropped_fields"]["calendar"])
    assert any("card_number" in f for f in report["dropped_fields"]["cards"])
    for name in ("calendar.json", "cards.json", "budget.json"):
        path = out / name
        assert path.is_file()
        if sys.platform != "win32":
            assert (path.stat().st_mode & 0o777) == 0o600
    combined = "".join((out / n).read_text(encoding="utf8") for n in ("calendar.json", "cards.json", "budget.json"))
    for secret in ("attendee1@example.invalid", "meet.example.invalid", "예시 회의실", "0000-****", "예시명의자",
                   "예시 거래처", "예시 메모", "warned", "예시 회의"):
        assert secret not in combined
    cal = json.loads((out / "calendar.json").read_text(encoding="utf8"))
    assert [r["summary"] for r in cal] == ["데이", snapshots.ANON_TITLE]        # 근무 외 일정은 익명화
    assert any("summary(익명화)" in f for f in report["dropped_fields"]["calendar"])
    # 예제의 고정비(2/3 수동 납부)는 7일 창 안이라 남는다
    cards = json.loads((out / "cards.json").read_text(encoding="utf8"))
    assert cards["fixed_costs"][0]["name"] == "예시 고정비"

    # 다시 검증만 따로 돌려도 통과
    again = snapshots.validate_snapshots(out, now=NOW)
    assert again["ok"] is True and again["checked"] == ["calendar.json", "cards.json", "budget.json"]
    assert again["warnings"] == []


def test_build_snapshots_reports_errors_without_writing_broken_file(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "raw-cards.json").write_text('{"cards": [{"name": "C", "spend": "many"}]}', encoding="utf8")
    out = tmp_path / "out"
    report = snapshots.build_snapshots(src, out, now=NOW)
    assert report["ok"] is False and report["built"] == []
    assert any("raw-cards.json" in e and "spend" in e for e in report["errors"])
    assert not (out / "cards.json").exists()                      # 깨진 스냅샷을 남기지 않는다
    empty_src = tmp_path / "empty-src"
    empty_src.mkdir()
    empty = snapshots.build_snapshots(empty_src, out, now=NOW)
    assert empty["ok"] is False and "원본 파일이 없습니다" in empty["errors"][0]


def test_validate_snapshots_reports_missing_and_stale(tmp_path):
    d = tmp_path / "snap"
    d.mkdir()
    report = snapshots.validate_snapshots(d, now=NOW)
    assert report["ok"] is False and "검증할 스냅샷 파일이 없습니다" in report["errors"][0]
    # 오래된 예산 날짜는 경고로 남는다(값 자체는 통과)
    (d / "budget.json").write_text(json.dumps({"day": "2027-01-20", "tokens": 0, "limit_tokens": 1000,
                                               "usd": "0", "limit_usd": "1", "paused": False}), encoding="utf8")
    report = snapshots.validate_snapshots(d, now=NOW)
    assert report["ok"] is True and report["missing"] == ["calendar.json", "cards.json"]
    assert any("오늘이 아닙니다" in w for w in report["warnings"])


def test_build_snapshots_refuses_unisgnored_git_path(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    src = tmp_path / "src"
    src.mkdir()
    (src / "raw-cards.json").write_text(RAW_EXAMPLES.joinpath("raw-cards.json").read_text(encoding="utf8"),
                                         encoding="utf8")
    report = snapshots.build_snapshots(src, repo / "snapshots", now=NOW)
    assert report["ok"] is False and report["built"] == []
    assert any(".gitignore" in e for e in report["errors"])


def test_example_template_files_validate():
    assert snapshots.validate_cards(json.loads((EXAMPLES / "cards.example.json").read_text(encoding="utf8")),
                                    now=NOW)["cards"] == 2
    assert snapshots.validate_calendar(json.loads((EXAMPLES / "calendar.example.json").read_text(encoding="utf8")),
                                       now=NOW)["due"] is True
    assert snapshots.validate_budget(json.loads((EXAMPLES / "budget.example.json").read_text(encoding="utf8")),
                                     now=NOW)["warnings"] == []
    # 예제 카드 템플릿에는 더미 별칭만
    assert "예시" in (EXAMPLES / "cards.example.json").read_text(encoding="utf8")


def test_cli_build_validate_and_digest_preview(tmp_path):
    out = tmp_path / "state" / "snapshots"
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--build-snapshots", str(RAW_EXAMPLES), "--snapshots-out", str(out),
         "--snapshots-now", "2027-02-01T07:00:00+09:00", "--budget-limit-tokens", "100000", "--budget-limit-usd", "1"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "스냅샷 빌드 결과: 통과" in proc.stdout and "calendar.json" in proc.stdout and "외부 호출 0회" in proc.stdout

    val = subprocess.run([sys.executable, "-m", "debate.jarvis", "--validate-snapshots", str(out),
                          "--snapshots-now", "2027-02-01T07:00:00+09:00"],
                         cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert val.returncode == 0 and "검증: 통과" in val.stdout

    digest = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--digest", "--dry-run",
         "--digest-now", "2027-02-01T07:00:00+09:00",
         "--digest-calendar", str(out / "calendar.json"), "--digest-cards", str(out / "cards.json"),
         "--digest-budget", str(out / "budget.json")],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
    )
    assert digest.returncode == 0, digest.stderr[-500:]
    assert "데이 출근 60분 전 통합 브리핑 · 02/01 08:00 KST" in digest.stdout
    assert "예시카드A · 182,000원 / 300,000원 (60.7%)" in digest.stdout
    assert "⚠ 예시 고정비 12,000원 2/3 마감 · 자동납부 아님" in digest.stdout
    assert "0000-****" not in digest.stdout and "예시명의자" not in digest.stdout
    assert "예시 회의" not in digest.stdout                              # 익명화된 제목은 CLI 브리핑에도 없다

    dummy_card_number = "-".join(["0000"] * 4)          # 16자리 카드번호 모양(더미) — 소스에 리터럴로 두지 않는다
    (out / "cards.json").write_text('{"cards": [{"name": "C", "spend": 1, "card_number": "' + dummy_card_number + '"}]}',
                                    encoding="utf8")
    bad = subprocess.run([sys.executable, "-m", "debate.jarvis", "--validate-snapshots", str(out),
                          "--snapshots-now", "2027-02-01T07:00:00+09:00"],
                         cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert bad.returncode == 2 and "화이트리스트 밖 필드" in (bad.stdout + bad.stderr)

    bad_now = subprocess.run([sys.executable, "-m", "debate.jarvis", "--validate-snapshots", str(out),
                              "--snapshots-now", "nope"],
                             cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert bad_now.returncode != 0


# ── v12 리뷰 지적 회귀 테스트 ─────────────────────────────────────────────────
def test_build_validates_all_first_and_preserves_existing_on_any_error(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    old_calendar = json.dumps([{"summary": "나이트", "start": {"dateTime": "2027-02-01T08:00:00+09:00"},
                                "end": {"dateTime": "2027-02-01T09:00:00+09:00"}}], ensure_ascii=False)
    (out / "calendar.json").write_text(old_calendar, encoding="utf8")
    src = tmp_path / "src"
    src.mkdir()
    (src / "raw-calendar.json").write_text(json.dumps(
        [_event("데이", "2027-02-01T08:00:00+09:00", "2027-02-01T09:00:00+09:00")], ensure_ascii=False), encoding="utf8")
    (src / "raw-cards.json").write_text('{"cards": [{"name": "C", "spend": "many"}]}', encoding="utf8")
    report = snapshots.build_snapshots(src, out, now=NOW)
    assert report["ok"] is False and report["built"] == []
    assert any("raw-cards.json" in e for e in report["errors"])
    # 오류가 하나라도 있으면 정상이던 캘린더도 새로 쓰지 않는다(기존 스냅샷 보존)
    assert (out / "calendar.json").read_text(encoding="utf8") == old_calendar
    assert not (out / "cards.json").exists()


def test_atomic_write_does_not_follow_preexisting_tmp_symlink(tmp_path):
    from debate import archive

    out = tmp_path / "out"
    out.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("SAFE", encoding="utf8")
    (out / "cards.json.tmp").symlink_to(victim)             # 공격자가 고정 .tmp 경로에 심볼릭 링크
    src = tmp_path / "src"
    src.mkdir()
    (src / "raw-cards.json").write_text(RAW_EXAMPLES.joinpath("raw-cards.json").read_text(encoding="utf8"),
                                         encoding="utf8")
    report = snapshots.build_snapshots(src, out, now=NOW, limit_tokens=100000, limit_usd="1")
    assert report["ok"] is True
    assert victim.read_text(encoding="utf8") == "SAFE"       # 대상 밖 파일이 덮어써지지 않았다
    assert json.loads((out / "cards.json").read_text(encoding="utf8"))["cards"]
    # archive._atomic_text 직접 호출도 같은 공격에 안전하다
    target = out / "target.txt"
    (out / "target.txt.tmp").symlink_to(victim)
    archive._atomic_text(target, "NEW")
    assert victim.read_text(encoding="utf8") == "SAFE" and target.read_text(encoding="utf8") == "NEW"


def test_start_here_launcher_matches_real_commands():
    root = Path(__file__).resolve().parents[1]
    text = (root / "START-HERE.md").read_text(encoding="utf8")
    assert "JARVIS_ROLE=pc" in text and "--set-owner-mode" in text          # 운영 주체 설정 없이는 --once 가 멈춘다
    assert r"data\snapshots-raw" in text and "inbox" not in text           # data/ 는 .gitignore 됨
    assert "-Remove" not in text                                            # register.ps1 에 없는 인자
    assert "Disable-ScheduledTask" in text and "Unregister-ScheduledTask" in text
    assert "Stop-ScheduledTask" in text                                      # 실행 중인 데몬도 멈추는 법
    assert "여러 건" in text                                                # --once 가 한 건만 보낸다는 보장 없음
    assert r".\deploy\setup-windows.ps1" in text and "--replay-v11" in text
    guide = (root / "GUIDE.md").read_text(encoding="utf8")
    assert "-Mode Task -Remove" not in guide


def test_build_checks_existing_snapshots_before_writing(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    old_calendar = json.dumps([{"summary": "나이트", "start": {"dateTime": "2027-02-01T08:00:00+09:00"},
                                "end": {"dateTime": "2027-02-01T09:00:00+09:00"}}], ensure_ascii=False)
    (out / "calendar.json").write_text(old_calendar, encoding="utf8")
    (out / "cards.json").write_text('{"cards": [{"name": "C", "spend": "broken"}]}', encoding="utf8")  # 기존 파일 손상
    src = tmp_path / "src"
    src.mkdir()
    (src / "raw-calendar.json").write_text(json.dumps(
        [_event("데이", "2027-02-01T08:00:00+09:00", "2027-02-01T09:00:00+09:00")], ensure_ascii=False), encoding="utf8")
    report = snapshots.build_snapshots(src, out, now=NOW)
    assert report["ok"] is False and report["built"] == [] and report["partial_write"] is False
    assert any("cards.json(기존 파일)" in e for e in report["errors"])
    # 바뀌지 않을 기존 cards.json 이 깨져 있으면 새 캘린더도 쓰지 않는다 — 기존 파일 그대로
    assert (out / "calendar.json").read_text(encoding="utf8") == old_calendar
    assert "broken" in (out / "cards.json").read_text(encoding="utf8")


def test_partial_write_on_disk_failure_is_reported(tmp_path, monkeypatch):
    out = tmp_path / "out"
    real_write = snapshots._write

    def flaky(path, data):
        if path.name == "cards.json":
            raise OSError("disk full")
        return real_write(path, data)

    monkeypatch.setattr(snapshots, "_write", flaky)
    report = snapshots.build_snapshots(RAW_EXAMPLES, out, now=NOW, limit_tokens=100000, limit_usd="1")
    assert report["ok"] is False and report["partial_write"] is True
    assert report["built"] == ["calendar.json"]
    assert any("disk full" in e and "파일 단위 원자성만 보장" in e and "calendar.json" in e for e in report["errors"])
    assert "부분 저장" in snapshots.render_report(report)
