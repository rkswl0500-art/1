import json
import subprocess
import sys
from pathlib import Path

from debate import replay

ROOT = Path(__file__).resolve().parents[1]


async def test_replay_day_passes_all_assertions(tmp_path):
    report = await replay.run_replay(tmp_path / "report")
    res = report["result"]
    assert res["ok"] is True and res["passed"] == res["total"] == replay.EXPECTED_ASSERTIONS == 24
    assert report["external_requests_blocked"] == 0 and report["paid_model_calls"] == 0
    assert report["total_usd"] == "0"
    assert report["counts"]["unexpected_tick_errors"] == 0
    assert report["budget"]["tokens"] == 16282 and report["budget"]["limit_tokens"] == 19167
    assert report["budget"]["paused"] is True
    assert report["next_day_budget"]["day"] == "2026-12-28" and report["next_day_budget"]["paused"] is False
    assert report["archive"]["complete"] is True
    assert report["archive"]["expected_ts"] == report["archive"]["archived_ts"] == 22
    assert report["breaker_scenario"]["groq_calls"] == 2
    assert report["breaker_scenario"]["specs_after"] == ["gemini-free", "gemini-free"]

    md = Path(report["files"]["markdown"])
    js = Path(report["files"]["json"])
    assert md.is_file() and js.is_file()
    text = md.read_text(encoding="utf8")
    assert "통과 24 / 24" in text and "## 하루 타임라인" in text and "차단된 외부 HTTP 0회" in text
    data = json.loads(js.read_text(encoding="utf8"))
    assert data["result"]["ok"] is True and len(data["assertions"]) == 24
    assert [s["at"] for s in data["steps"]][:3] == ["00:05", "01:30", "06:00"]
    assert "익일 00:00" in [s["at"] for s in data["steps"]]
    names = " ".join(a["name"] for a in data["assertions"])
    for needle in ("조용한 시간", "보류 알림", "[실행]", "Kill-switch", "회로 차단", "출근 브리핑",
                   "긴급 일정 규칙 알림", "데몬 재시작", "자정", "수면창", "Slack 아카이브",
                   "예상 밖", "외부 요청 0", "회로 시나리오"):
        assert needle in names, needle
    assert (tmp_path / "report" / "archive" / "slack" / "T-REPLAY" / "CDEMO-REPLAY").is_dir()


async def test_replay_archive_covers_bot_and_user_messages(tmp_path):
    report = await replay.run_replay(tmp_path / "report")
    arc_dir = Path(report["archive"]["dir"])
    payload = json.loads((arc_dir / "messages.json").read_text(encoding="utf8"))
    ts = {str(m["ts"]) for m in payload["messages"]}
    for replies in payload["threads"].values():
        ts.update(str(r["ts"]) for r in replies)
    texts = " ".join(str(m.get("text", "")) for m in payload["messages"])
    reply_texts = " ".join(str(r.get("text", "")) for rs in payload["threads"].values() for r in rs)
    # 봇 최상위 글(브리핑·보류 요약)과 스레드 답글(토큰·비용 리포트)이 모두 보관된다
    assert "*출근 브리핑*" in texts and "*조용한 시간 보류 알림*" in texts
    assert "*토큰·비용 리포트*" in reply_texts and "[DOPI-REQ]" in reply_texts
    assert len(ts) == report["archive"]["expected_ts"] == 22


def test_replay_cli_writes_report_and_exits_zero(tmp_path):
    out = tmp_path / "rep"
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--replay", "--out", str(out)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=180,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert "결과: **통과 24 / 24**" in proc.stdout
    assert "리포트 저장:" in proc.stdout
    assert (out / "replay-report.md").is_file() and (out / "replay-report.json").is_file()
    assert "Traceback" not in proc.stderr


def test_replay_without_out_uses_default_reports_dir(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--replay"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    default = tmp_path / "reports" / "replay-2026-12-27"
    assert (default / "replay-report.md").is_file()


def test_setup_windows_script_is_ready_and_preserves_env():
    path = ROOT / "deploy" / "setup-windows.ps1"
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")                 # Windows PowerShell 5.1 한글 안전
    text = raw.decode("utf-8-sig")
    assert text.lstrip().startswith("#Requires -Version 5.1")
    for needle in (
        "py $PythonArg -m venv $venv",
        '$venvVersion -ne "3.12"',                          # 기존 .venv 의 Python 버전 검증
        "pip install --upgrade pip",
        "[실패] pip 업그레이드 실패",
        'pip install -e ".[dev,api]"',
        "if (-not (Test-Path $envPath))",                   # 기존 .env 는 건드리지 않는다
        'Copy-Item (Join-Path $root ".env.example") $envPath',
        "-m pytest -q",
        "-m debate.jarvis --dry-run",
        "-m debate.jarvis --dry-run --cloud",
        "-m debate.jarvis --doctor --online",
        "exit 2",                                           # 진단 실패는 설치 실패(1)와 구분
        "register.ps1 -Mode Task",
        "Slack 게시, 시트 쓰기를 합니다",
        "switch]$Cloud",
        "switch]$Online",
        "switch]$SkipTests",
    ):
        assert needle in text, needle
    assert "--once" in text


def test_easy_guide_present_in_jarvis_doc():
    text = (ROOT / "JARVIS.md").read_text(encoding="utf8")
    assert "## v7 24시간 리플레이·Windows 원클릭 준비" in text
    assert "## 처음 쓰는 사람을 위한 5줄 안내" in text
    assert "setup-windows.ps1" in text and "--replay" in text
    assert "이 명령은 실제로 Slack에 게시하고 시트에 쓴다" in text
    assert "24개 항목" in text
