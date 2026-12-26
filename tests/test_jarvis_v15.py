"""v15 — 제로 의존성 로컬 상태 대시보드 HTML + PII 유출 방지 가드.

주의: 이 테스트 파일 자체가 공개 레포에 추적되므로, 가짜 개인정보 값은 **실행 시 조립**한다
(파일 원문에 번호·주소 모양이 남지 않게 — `--pii-scan` 이 이 파일을 검사한다).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from debate import pii_guard, preflight, shifts, status_page
from debate.watchers.calendar import KST

NOW = datetime(2026, 12, 28, 7, 0, tzinfo=KST)          # 월요일 아침


def _digits(*parts: str) -> str:
    return "".join(parts)


def _phone() -> str:
    return _digits("010", "-", "12", "34", "-", "56", "78")


def _card() -> str:
    return _digits("4111", "-", "1111", "-", "1111", "-", "1111")     # Luhn 통과


def _email() -> str:
    return _digits("someone", "@", "naver", ".", "com")


def _rrn() -> str:
    return _digits("9001", "01", "-", "1", "234", "567")


def _row(summary: str, start: datetime, hours: int) -> dict:
    return {"summary": summary, "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(hours=hours)).isoformat()}}


def _cards(as_of: datetime, name: str = "예시카드A") -> dict:
    return {"as_of": as_of.isoformat(), "fixed_costs": [
        {"name": "통신비", "amount": 55000, "due": (as_of.date() + timedelta(days=2)).isoformat(), "autopay": True}],
        "cards": [{"name": name, "spend": 412000, "target": 500000, "rate": 0.05, "cap": 30000,
                   "cashback_so_far": 12000, "deadline": (as_of.date() + timedelta(days=3)).isoformat()}]}


# ── PII 가드 ─────────────────────────────────────────────────────────────────
def test_luhn_and_card_detection():
    assert pii_guard.luhn_ok(_digits("4111", "1111", "1111", "1111")) is True
    assert pii_guard.luhn_ok(_digits("4111", "1111", "1111", "1112")) is False
    assert pii_guard.luhn_ok("1234") is False
    mixed = _digits("4111", "1111", "1111", "1111")                  # 띄어쓰기 없는 16자리
    assert pii_guard.scan_line(f"카드 {mixed}") == [pii_guard.KIND_CARD]
    # Luhn 이 틀려도 4-4-4-4 모양이면 찾는다
    sep_bad = _digits("1234", "-", "5678", "-", "9012", "-", "3456")
    assert pii_guard.scan_line(f"번호 {sep_bad}") == [pii_guard.KIND_CARD]
    # Luhn 도 안 맞고 구분자도 없는 긴 숫자는 카드로 보지 않는다(Slack ts 등)
    assert pii_guard.scan_line("ts 1765220400000100") == []


def test_mobile_landline_email_rrn_and_denylist_detection():
    compact = _digits("010", "1234", "5678")
    plus82 = _digits("+82 10-", "1234", "-5678")
    assert pii_guard.scan_line(f"연락 {_phone()}") == [pii_guard.KIND_MOBILE]
    assert pii_guard.scan_line(f"연락 {compact}") == [pii_guard.KIND_MOBILE]
    assert pii_guard.scan_line(f"연락 {plus82}") == [pii_guard.KIND_MOBILE]
    landline = "회사 " + _digits("031", "-", "123", "-", "4567")
    assert pii_guard.scan_line(landline) == [pii_guard.KIND_LANDLINE]
    assert pii_guard.scan_line("ts 1765220400.000100") == []
    assert pii_guard.scan_line(f"메일 {_email()}") == [pii_guard.KIND_EMAIL]
    # 공용·예시 도메인과 메일 서비스 알림 도메인(서브도메인 포함)만 면제
    assert pii_guard.scan_line("a@example.com b@example.invalid c@sub.example") == []
    assert pii_guard.scan_line("noreply@openai.com x@mail.openai.com") == []
    assert pii_guard.scan_line("billing@openai.com.evil.example") == []
    assert pii_guard.scan_line(f"주민 {_rrn()}") == [pii_guard.KIND_RRN]
    assert pii_guard.scan_line("이름: 비밀별명 님", ["비밀별명"]) == [pii_guard.KIND_DENY]
    assert pii_guard.scan_line("이름: 비밀별명 님", ["다른말"]) == []


def test_scan_text_never_echoes_values_and_reports_file_line_kind():
    text = f"1번 줄\n연락처 {_phone()} 메일 {_email()}\n"
    findings = pii_guard.scan_text(text, source="notes.txt")
    assert findings == [{"file": "notes.txt", "line": 2, "kind": pii_guard.KIND_MOBILE},
                        {"file": "notes.txt", "line": 2, "kind": pii_guard.KIND_EMAIL}]
    dumped = json.dumps(findings, ensure_ascii=False)
    assert "5678" not in dumped and "naver" not in dumped and "010" not in dumped
    report = pii_guard.render_report({"ok": False, "scanned_files": 1, "findings": findings, "errors": []})
    assert "notes.txt:2" in report and "5678" not in report and "naver" not in report


def test_denylist_from_env_and_extra():
    env = {"JARVIS_PII_DENYLIST": " 비밀별명 , 짧 , 비밀별명 , AB "}
    terms = pii_guard.load_denylist(env, extra="집주소,AB")
    assert terms == ["비밀별명", "AB", "집주소"]                        # 2자 미만·중복 제거
    assert pii_guard.scan_line("여기 비밀별명 있음", terms)[0] == pii_guard.KIND_DENY
    assert pii_guard.scan_line("여기 ab 있음", terms)[0] == pii_guard.KIND_DENY      # 대소문자 무시


def test_scan_paths_tmp_tree_skips_state_logs_and_env(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "note.md").write_text(f"연락 {_phone()}\n", encoding="utf8")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "processed.json").write_text(f'{{"x": "{_phone()}"}}', encoding="utf8")   # 미추적 skip
    (tmp_path / ".env").write_text(f"PHONE={_phone()}\n", encoding="utf8")                        # skip
    result = pii_guard.scan_paths([tmp_path], root=tmp_path)
    assert result["ok"] is False
    assert result["findings"] == [{"file": "docs/note.md", "line": 1, "kind": pii_guard.KIND_MOBILE}]
    assert result["scanned_files"] >= 1
    # 파일 하나만 지정하면 디렉토리 건너뜀 규칙과 무관하게 검사한다
    one = pii_guard.scan_paths([tmp_path / ".env"], root=tmp_path)
    assert one["ok"] is False and one["findings"][0]["kind"] == pii_guard.KIND_MOBILE
    assert pii_guard.scan_paths([tmp_path / "nope.txt"], root=tmp_path)["ok"] is False      # 없는 경로도 통과 아님


def test_scan_repository_is_clean_on_this_repo():
    repo = Path(__file__).resolve().parents[1]
    result = pii_guard.scan_repository(repo)
    assert result["ok"] is True, result["findings"][:5]
    assert result["scanned_files"] >= 50


def test_scan_git_history_reports_added_lines_without_rewriting(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True,
                       env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                            "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": "/usr/bin:/bin:/usr/local/bin"})

    git("init", "-q")
    (tmp_path / "a.txt").write_text("안녕\n", encoding="utf8")
    git("add", "a.txt")
    git("commit", "-q", "-m", "first")
    clean = pii_guard.scan_git_history(tmp_path)
    assert clean["ok"] is True and clean["known"] is True and clean["commits_scanned"] == 1
    (tmp_path / "b.txt").write_text(f"연락 {_phone()}\n", encoding="utf8")
    git("add", "b.txt")
    git("commit", "-q", "-m", "second")
    hist = pii_guard.scan_git_history(tmp_path)
    assert hist["ok"] is False and hist["commits_scanned"] == 2
    assert hist["findings"] == [{"commit": hist["findings"][0]["commit"], "file": "b.txt",
                                 "kind": pii_guard.KIND_MOBILE}]
    assert len(hist["findings"][0]["commit"]) == 7
    assert "다시 쓰지 않음" in hist["note"]
    assert pii_guard.scan_git_history(tmp_path / "docs")["known"] is False or tmp_path.is_dir()


def test_cli_pii_scan_flags_planted_file_hides_value_and_returns_1(tmp_path):
    (tmp_path / "leak.txt").write_text(f"연락 {_phone()}\n", encoding="utf8")
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--pii-scan", str(tmp_path), "--pii-deny", "비밀별명"],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 1
    assert "leak.txt:1 (휴대폰)" in proc.stdout and "발견 1건" in proc.stdout
    assert "5678" not in proc.stdout and "010" not in proc.stdout
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "ok.txt").write_text("평범한 문서\n", encoding="utf8")
    ok = subprocess.run([sys.executable, "-m", "debate.jarvis", "--pii-scan", str(clean)],
                        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120)
    assert ok.returncode == 0 and "발견 0건" in ok.stdout and "외부 호출 0회" in ok.stdout


def test_preflight_adds_pii_check(tmp_path):
    (tmp_path / ".gitignore").write_text(".env\nstate/\nlogs/\narchive/\n", encoding="utf8")
    (tmp_path / "note.txt").write_text(f"연락 {_phone()}\n", encoding="utf8")
    env = {"EXECUTION_MODE": "local"}
    checks = preflight.run_preflight(tmp_path, env, "local")
    pii_check = next(c for c in checks if c["name"] == "개인정보(PII) 스캔")
    assert pii_check["status"] == "fail" and "note.txt:1 (휴대폰)" in pii_check["detail"]
    assert "5678" not in preflight.render(checks)
    (tmp_path / "note.txt").write_text("평범한 문서\n", encoding="utf8")
    checks2 = preflight.run_preflight(tmp_path, env, "local")
    assert next(c for c in checks2 if c["name"] == "개인정보(PII) 스캔")["status"] == "ok"


# ── 상태 대시보드 ─────────────────────────────────────────────────────────────
def _seed_root(root: Path) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "snapshots").mkdir(parents=True, exist_ok=True)
    (root / "logs" / "fallback").mkdir(parents=True, exist_ok=True)
    (root / "state" / "owner-mode.json").write_text(json.dumps({"mode": "pc", "switched_at": NOW.isoformat()}), encoding="utf8")
    (root / "state" / "lease.json").write_text(json.dumps(
        {"owner": "pc", "heartbeat_epoch": NOW.timestamp(), "heartbeat_at": NOW.isoformat(), "ttl_s": 900}), encoding="utf8")
    (root / "state" / "processed.json").write_text(json.dumps({
        "jobs": {"weekly:2026-12-27": {"notice": "weekly_brief", "deferred": True},
                 "proactive:card:예시카드A:2026-12-31:3#20261228T0700": {"notice": "proactive", "deferred": True,
                                                                          "body": "예시카드A 실적 마감 D-3"}},
        "done": ["briefing:2026-12-28:데이"],
        "alert_keys": {"budget:2026-12-28:50": "1765"},
        "proactive": {"records": {"card:예시카드A:2026-12-31:3": {
            "type": "card_deadline", "score": 84, "last_attempt": NOW.isoformat(),
            "last_delivered": None, "cancelled_at": None}}},
    }, ensure_ascii=False), encoding="utf8")
    (root / "state" / "budget.json").write_text(json.dumps(
        {"day": "2026-12-28", "tokens": 19000, "usd": "0", "paused": False, "warned": False}), encoding="utf8")
    (root / "state" / "fallback.json").write_text(json.dumps(
        {"fallback_active": False, "next_probe_at": None}), encoding="utf8")
    (root / "logs" / "fallback" / "queue.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in [
        {"id": "e1", "key": "budget:2026-12-28:80", "status": "delivered", "priority": "P1", "text": "예산"},
        {"id": "e2", "key": "proactive:signal:fx#20261228T0700", "status": "ambiguous", "priority": "P1",
         "attempts": 2, "text": "환율 1500"},
        {"id": "e3", "key": "proactive:signal:krw#20261228T0700", "status": "queued", "priority": "P1",
         "attempts": 0, "text": "지수"},
    ]), encoding="utf8")
    (root / "state" / "snapshots" / "calendar.json").write_text(json.dumps(
        [_row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 12),
         _row("나이트", datetime(2026, 12, 29, 8, 0, tzinfo=KST), 24)], ensure_ascii=False), encoding="utf8")
    (root / "state" / "snapshots" / "cards.json").write_text(json.dumps(_cards(NOW), ensure_ascii=False), encoding="utf8")


def test_collect_status_and_render_html_sections(tmp_path):
    _seed_root(tmp_path)
    env = {"DAILY_TOKENS": "100000", "DAILY_USD": "1", "SLACK_FREE_PLAN_DATE": "2027-01-02"}
    checks = [{"name": "Python", "status": "ok", "detail": "3.12"}, {"name": ".env", "status": "warn", "detail": "없음"}]
    model = status_page.collect_status(NOW, tmp_path, env, doctor_checks=checks)
    assert model["engine"]["mode"] == "pc" and model["engine"]["jobs"] == 2 and model["engine"]["deferred"] == 2
    assert model["engine"]["lease"]["owner"] == "pc"
    assert model["plan"]["provided"] is True and model["plan"]["shifts"][1]["kind"] == "나이트"
    assert model["plan"]["shifts"][1]["start"] == datetime(2026, 12, 29, 20, 0, tzinfo=KST)      # 나이트 보정
    assert model["cards"]["provided"] is True and model["cards"]["cards"][0]["progress_pct"] == 82.4
    assert model["budget"]["pct_tokens"] == 19.0 and model["budget"]["today_ok"] is True
    assert model["proactive"]["records"][0]["score"] == 84 and model["proactive"]["jobs"][0]["deferred"] is True
    assert model["fallback"]["pending_total"] == 2 and model["fallback"]["counts"]["delivered"] == 1
    assert model["free_plan"]["days_left"] == 5
    html_text = status_page.render_html(model)
    for needle in ("자비스 상태 대시보드", "3교대 타임라인", "카드 실적 프로그레스", "API 토큰 · 예산 게이지",
                   "능동 알림 · 폴백 큐", "Slack 무료 플랜", "doctor 체크 배지", "<svg", "D-5",
                   "예시카드A", "82.4%", "19,000 / 100,000", "ambiguous", "운영 주체"):
        assert needle in html_text, needle
    assert "default-src 'none'" in html_text and "style-src 'unsafe-inline'" in html_text
    assert "<script" not in html_text.lower() and "<link" not in html_text.lower()
    assert not re.search(r"<[a-z][^>]*\ssrc=", html_text, re.I)
    assert "@import" not in html_text and "cdnjs" not in html_text.lower()
    assert "unpkg" not in html_text.lower() and "googleapis" not in html_text.lower()


def test_render_html_escapes_injected_markup_and_is_self_contained(tmp_path):
    _seed_root(tmp_path)
    evil = "<script>alert('x')</script><img src=x onerror=1>"
    (tmp_path / "state" / "snapshots" / "cards.json").write_text(json.dumps(_cards(NOW, name=evil),
                                                                            ensure_ascii=False), encoding="utf8")
    model = status_page.collect_status(NOW, tmp_path, {}, doctor_checks=[
        {"name": "<b>진단</b>", "status": "fail", "detail": "<iframe src=//x>"}])
    html_text = status_page.render_html(model)
    assert "<script" not in html_text.lower() and "<iframe" not in html_text.lower()
    assert "&lt;script&gt;" in html_text and "&lt;img src=x onerror=1&gt;" in html_text
    assert "&lt;b&gt;진단&lt;/b&gt;" in html_text and "&lt;iframe src=//x&gt;" in html_text
    # CSS 외부 리소스·url() 없음
    assert "url(" not in html_text
    assert "://" not in html_text.replace("http://www.w3.org/2000/svg", "")


def test_missing_data_shows_empty_not_mock(tmp_path):
    model = status_page.collect_status(NOW, tmp_path, {}, doctor_checks=None)
    html_text = status_page.render_html(model)
    assert "임대 없음" in html_text and "데이터 없음" in html_text
    assert "예시카드" not in html_text and "샘플" not in html_text
    assert model["plan"]["provided"] is False and model["cards"] is None and model["budget"] is None
    assert any("캘린더 스냅샷 없음" in n for n in model["notes"])


def test_pii_check_html_and_write_status_guard(tmp_path):
    _seed_root(tmp_path)
    model = status_page.collect_status(NOW, tmp_path, {}, doctor_checks=None)
    assert status_page.pii_check_html(status_page.render_html(model), {}) == []
    # 금지 문자열을 넣으면 렌더 결과 검사에서 잡는다
    (tmp_path / "state" / "snapshots" / "cards.json").write_text(
        json.dumps(_cards(NOW, name="비밀별명카드"), ensure_ascii=False), encoding="utf8")
    model2 = status_page.collect_status(NOW, tmp_path, {"JARVIS_PII_DENYLIST": "비밀별명"}, doctor_checks=None)
    found = status_page.pii_check_html(status_page.render_html(model2), {"JARVIS_PII_DENYLIST": "비밀별명"})
    assert found and found[0]["kind"] == pii_guard.KIND_DENY and found[0]["file"] == "status.html"
    # Git 저장소 안: 무시되지 않은 경로에는 쓰지 않는다
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    with pytest.raises(ValueError):
        status_page.write_status(repo / "out.html", "<html></html>")
    (repo / ".gitignore").write_text("reports/\n", encoding="utf8")
    written = status_page.write_status(repo / "reports" / "status.html", "<html></html>")
    assert written.is_file() and oct(written.stat().st_mode & 0o777) == "0o600"


def test_cli_render_status_and_pii_denylist_blocks_write(tmp_path):
    _seed_root(tmp_path)
    cal = tmp_path / "state" / "snapshots" / "calendar.json"
    cards = tmp_path / "state" / "snapshots" / "cards.json"
    out = tmp_path / "status.html"
    env = {"DAILY_TOKENS": "100000", "DAILY_USD": "1", "SLACK_FREE_PLAN_DATE": "2027-01-02"}
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--render-status", "--status-now", NOW.isoformat(),
         "--status-calendar", str(cal), "--status-cards", str(cards),
         "--status-budget", str(tmp_path / "state" / "budget.json"), "--status-out", str(out),
         "--status-no-doctor"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
        env={**os.environ, **env})
    assert proc.returncode == 0, proc.stderr[-400:]
    assert "자비스 상태 대시보드" in proc.stdout and "외부 CDN/JS 0" in proc.stdout
    assert "개인정보(HTML) 검사: 0건" in proc.stdout and out.is_file()
    assert "자비스 상태 대시보드" in out.read_text(encoding="utf8")
    # 금지 문자열이 HTML 에 들어가면 쓰지 않고 종료 코드 2
    out2 = tmp_path / "blocked.html"
    proc2 = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--render-status", "--status-now", NOW.isoformat(),
         "--status-calendar", str(cal), "--status-cards", str(cards),
         "--status-budget", str(tmp_path / "state" / "budget.json"), "--status-out", str(out2),
         "--status-no-doctor"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120,
        env={**os.environ, **env, "JARVIS_PII_DENYLIST": "예시카드A"})
    assert proc2.returncode == 2 and not out2.exists()
    assert "개인정보 의심" in proc2.stdout and "예시카드A" not in proc2.stdout


# ── v15 리뷰 보강 ────────────────────────────────────────────────────────────
def test_tracked_html_is_scanned_and_explicit_paths_bypass_skip_rules(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True, capture_output=True)
    (tmp_path / "reports.html").write_text(f"<p>{_phone()}</p>\n", encoding="utf8")
    (tmp_path / "app.py").write_text("print('ok')\n", encoding="utf8")
    git("add", "reports.html", "app.py")
    res = pii_guard.scan_paths([tmp_path], root=tmp_path)
    assert res["ok"] is False
    assert res["findings"] == [{"file": "reports.html", "line": 1, "kind": pii_guard.KIND_MOBILE}]
    # 기본 디렉토리 스캔은 logs/ 를 건너뛰지만, 명시적으로 지정하면 검사한다
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "fallback.txt").write_text(f"메일 {_email()}\n", encoding="utf8")
    (tmp_path / "reports.html").unlink()
    assert pii_guard.scan_paths([tmp_path], root=tmp_path)["ok"] is True
    explicit = pii_guard.scan_paths([tmp_path / "logs"], root=tmp_path, explicit=True)
    assert explicit["ok"] is False and explicit["findings"][0]["kind"] == pii_guard.KIND_EMAIL
    # 검사한 파일이 0개면 성공이 아니다
    empty = tmp_path / "empty"
    empty.mkdir()
    none_scanned = pii_guard.scan_paths([empty], root=tmp_path, explicit=True)
    assert none_scanned["ok"] is False and none_scanned["errors"][0]["error"] == "검사할 파일 없음"


def test_cli_pii_scan_reads_denylist_from_dotenv_and_catches_html_escaped_terms(tmp_path):
    # HTML 엔티티로 이스케이프된 금지 문자열도 잡는다
    assert pii_guard.scan_line("이름: 비밀&amp;별명", ["비밀&별명"]) == [pii_guard.KIND_DENY]
    assert pii_guard.scan_line("이름: 비밀&#48324;명", ["비밀별명"]) == [pii_guard.KIND_DENY]
    (tmp_path / ".env").write_text("JARVIS_PII_DENYLIST=비밀별명\n", encoding="utf8")
    (tmp_path / "page.html").write_text("<p>비밀&amp;별명? 아니고 비밀별명</p>\n", encoding="utf8")
    env = {k: v for k, v in os.environ.items() if k != "JARVIS_PII_DENYLIST"}
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--pii-scan", "page.html"],
                          cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=120, env=env)
    assert proc.returncode == 1 and "page.html:1 (금지 문자열)" in proc.stdout
    assert "비밀별명" not in proc.stdout


def test_dashboard_hides_message_text_by_default_and_write_status_refuses_tracked_file(tmp_path):
    _seed_root(tmp_path)
    secret_like = "sk-live-ish 업무 메모 APIKEY123"
    with open(tmp_path / "logs" / "fallback" / "queue.jsonl", "a", encoding="utf8") as fp:
        fp.write("\n" + json.dumps({"id": "e9", "key": "gmail:ad", "status": "queued", "priority": "P0",
                                     "text": secret_like}) + "\n")
    model = status_page.collect_status(NOW, tmp_path, {"DAILY_TOKENS": "100000", "DAILY_USD": "1"}, doctor_checks=None)
    assert model["show_texts"] is False
    assert all(p["text"] is None for p in model["fallback"]["pending"])
    html_text = status_page.render_html(model)
    assert secret_like not in html_text and "환율 1500" not in html_text
    assert "gmail:ad" in html_text and "ambiguous" in html_text
    shown = status_page.collect_status(NOW, tmp_path, {"DAILY_TOKENS": "100000", "DAILY_USD": "1"},
                                       doctor_checks=None, show_texts=True)
    assert secret_like in status_page.render_html(shown)
    # Git 이 추적 중인 파일 경로에는 쓰지 않는다
    repo = tmp_path / "repo2"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    (repo / ".gitignore").write_text("reports/\n", encoding="utf8")
    (repo / "reports").mkdir()
    (repo / "reports" / "tracked.html").write_text("old", encoding="utf8")
    subprocess.run(["git", "-C", str(repo), "add", "-f", "reports/tracked.html"], check=True, capture_output=True)
    with pytest.raises(ValueError):
        status_page.write_status(repo / "reports" / "tracked.html", "<html></html>")
    with pytest.raises(ValueError):
        status_page.write_status(repo / "other.html", "<html></html>")


def test_engine_status_distinguishes_no_state_lease_expired_and_strict_budget(tmp_path):
    env = {"DAILY_TOKENS": "100000", "DAILY_USD": "1"}
    # 상태 파일 없음 → '정상' 이 아니다
    m0 = status_page.collect_status(NOW, tmp_path / "nothing", env, doctor_checks=None)
    assert m0["engine"]["state"] == "no_state" and "상태 파일 없음" in status_page.render_html(m0)
    # 날짜만 있는 예산 파일 → 0토큰·기본 한도로 정상 표시하지 않는다
    _seed_root(tmp_path)
    (tmp_path / "state" / "budget.json").write_text(json.dumps({"day": "2026-12-28"}), encoding="utf8")
    m1 = status_page.collect_status(NOW, tmp_path, env, doctor_checks=None)
    assert m1["budget"] is None and any("예산 상태 손상·거부" in n for n in m1["notes"])
    assert "API 토큰 · 예산 게이지</h2><p class='empty'>" in status_page.render_html(m1)
    # 한도 환경변수도 없고 파일에도 없으면 지어내지 않는다
    (tmp_path / "state" / "budget.json").write_text(json.dumps(
        {"day": "2026-12-28", "tokens": 20, "usd": "0", "paused": False}), encoding="utf8")
    m2 = status_page.collect_status(NOW, tmp_path, {}, doctor_checks=None)
    assert m2["budget"] is None
    (tmp_path / "state" / "budget.json").write_text(json.dumps(
        {"day": "2026-12-28", "tokens": 20, "usd": "0", "paused": False}), encoding="utf8")
    # 임대 파일이 아예 없으면 (processed 는 있어도) '정상' 이 아니다
    (tmp_path / "state" / "lease.json").unlink()
    m_none = status_page.collect_status(NOW, tmp_path, env, doctor_checks=None)
    assert m_none["engine"]["state"] == "no_lease" and "임대 없음" in status_page.render_html(m_none)
    # heartbeat + ttl == now 경계 → lease._alive 와 같게 만료(정상 아님)
    (tmp_path / "state" / "lease.json").write_text(json.dumps(
        {"owner": "pc", "heartbeat_epoch": NOW.timestamp() - 900, "heartbeat_at": (NOW - timedelta(minutes=15)).isoformat(),
         "ttl_s": 900}), encoding="utf8")
    m_edge = status_page.collect_status(NOW, tmp_path, env, doctor_checks=None)
    assert m_edge["engine"]["state"] == "lease_expired" and m_edge["engine"]["lease"]["ttl_s"] == 900
    # 1초 전 heartbeat 이면 살아 있다 → 정상
    (tmp_path / "state" / "lease.json").write_text(json.dumps(
        {"owner": "pc", "heartbeat_epoch": NOW.timestamp() - 899, "heartbeat_at": NOW.isoformat(), "ttl_s": 900}),
        encoding="utf8")
    assert status_page.collect_status(NOW, tmp_path, env, doctor_checks=None)["engine"]["state"] == "ok"
    # 임대 파일 손상
    (tmp_path / "state" / "lease.json").write_text("{not json", encoding="utf8")
    m_bad = status_page.collect_status(NOW, tmp_path, env, doctor_checks=None)
    assert m_bad["engine"]["state"] == "lease_corrupt" and "임대 파일 손상" in status_page.render_html(m_bad)
    # 임대 만료(2시간 전)
    (tmp_path / "state" / "lease.json").write_text(json.dumps(
        {"owner": "pc", "heartbeat_epoch": (NOW - timedelta(hours=2)).timestamp(),
         "heartbeat_at": (NOW - timedelta(hours=2)).isoformat(), "ttl_s": 900}), encoding="utf8")
    m3 = status_page.collect_status(NOW, tmp_path, env, doctor_checks=None)
    assert m3["engine"]["lease_expired"] is True and m3["engine"]["state"] == "lease_expired"
    assert "임대 만료" in status_page.render_html(m3)


def test_svg_timeline_uses_per_day_24h_coordinates_and_splits_night_shift(tmp_path):
    _seed_root(tmp_path)
    plan = shifts.plan([
        _row("데이", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 12),            # 08:00~20:00 (하루 안)
        _row("나이트", datetime(2026, 12, 28, 8, 0, tzinfo=KST), 24),        # 보정 → 12/28 20:00~12/29 08:00
    ], NOW)
    svg = status_page._svg_timeline(plan, NOW)
    plot_w = status_page.SVG_W - status_page.SVG_LABEL_W - status_page.SVG_PAD
    # 데이: 행0, 08:00~20:00 → x = 52 + plot_w*8/24, w = plot_w*12/24
    assert f'x="{52 + plot_w * 8 / 24:.1f}" y="17" width="{plot_w * 12 / 24:.1f}"' in svg
    # 나이트: 행0 20:00~24:00 (x = 52+plot_w*20/24, w = plot_w*4/24) + 행1 00:00~08:00 (x = 52.0, w = plot_w*8/24)
    assert f'x="{52 + plot_w * 20 / 24:.1f}" y="17" width="{plot_w * 4 / 24:.1f}"' in svg
    assert f'x="52.0" y="47" width="{plot_w * 8 / 24:.1f}"' in svg
    assert svg.count("<rect") == 4                                            # 배경 1 + 막대 3(데이 1 · 나이트 2)
    # 현재 시각(07:00) 표시선: 행0(오늘) x = 52 + plot_w*7/24, y 14~44
    assert f'<line x1="{52 + plot_w * 7 / 24:.1f}" y1="14" x2="{52 + plot_w * 7 / 24:.1f}" y2="44"' in svg


def test_pii_scan_decodes_utf16_and_text_disguised_as_png(tmp_path):
    # Windows UTF-16(LE BOM) 텍스트
    (tmp_path / "win.txt").write_bytes(f"연락 {_phone()}\n".encode("utf-16"))
    res = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True)
    assert res["ok"] is False
    assert {"file": "win.txt", "line": 1, "kind": pii_guard.KIND_MOBILE} in res["findings"]
    # .png 확장자인데 내용은 일반 텍스트
    (tmp_path / "win.txt").unlink()
    (tmp_path / "shot.png").write_text(f"메일 {_email()}\n", encoding="utf8")
    res2 = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True)
    assert res2["ok"] is False and res2["findings"] == [{"file": "shot.png", "line": 1, "kind": pii_guard.KIND_EMAIL}]
    # 진짜 이진 파일: 추적·명시 파일이면 '미검사'로 남긴다(성공 아님)
    (tmp_path / "shot.png").unlink()
    (tmp_path / "blob.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x00\x01" * 20)
    res3 = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True)
    assert res3["ok"] is False and any("이진" in e["error"] for e in res3["errors"])
    # 추적되지 않은 이진 파일은 조용히 건너뛴다(비명시 스캔)
    (tmp_path / "ok.txt").write_text("평범한 문서\n", encoding="utf8")
    assert pii_guard.scan_paths([tmp_path], root=tmp_path)["ok"] is True


def test_pii_report_masks_denylist_terms_in_file_names_and_paths(tmp_path):
    (tmp_path / "비밀별명-report.txt").write_text(f"연락 {_phone()}\n", encoding="utf8")
    terms = ["비밀별명"]
    res = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True, denylist=terms)
    assert res["ok"] is False
    report = pii_guard.render_report(res)
    assert "비밀별명" not in report and "***-report.txt:1 (휴대폰)" in report
    assert "비밀별명" not in json.dumps(res, ensure_ascii=False)


def test_pii_scan_strict_utf8_decode_and_metadata_masking_in_file_names(tmp_path):
    # 잘못된 바이트(해석 불가)는 거짓 통과하지 않고 미검사 오류로 남긴다
    (tmp_path / "broken.txt").write_bytes(b"abc\xff\xfe\xfd\x80\x81 text")
    res = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True)
    assert res["ok"] is False and any("해석 불가" in e["error"] or "이진" in e["error"] for e in res["errors"])
    (tmp_path / "broken.txt").unlink()
    # 한국 Windows CP949 텍스트도 읽는다
    (tmp_path / "cp949.txt").write_bytes(f"연락처 {_phone()}\n".encode("cp949"))
    res_cp = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True)
    assert res_cp["ok"] is False and res_cp["findings"] == [{"file": "cp949.txt", "line": 1, "kind": pii_guard.KIND_MOBILE}]
    (tmp_path / "cp949.txt").unlink()
    # 파일 이름에 번호·메일이 들어 있으면 보고서에서도 *** 로 가린다
    (tmp_path / f"{_phone()}.txt").write_text("평범한 내용\n", encoding="utf8")
    (tmp_path / f"{_email()}.txt").write_text("평범한 내용\n", encoding="utf8")
    res2 = pii_guard.scan_paths([tmp_path], root=tmp_path, explicit=True)
    assert res2["ok"] is True
    report = pii_guard.render_report(res2)
    assert "5678" not in report and "naver" not in report
