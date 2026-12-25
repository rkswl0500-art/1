import json
import subprocess
import sys
from pathlib import Path

from debate import replay

ROOT = Path(__file__).resolve().parents[1]


async def test_replay_day_passes_all_assertions(tmp_path):
    report = await replay.run_replay(tmp_path / "report")
    res = report["result"]
    assert res["ok"] is True and res["passed"] == res["total"] == 17
    assert report["external_requests"] == 0 and report["paid_model_calls"] == 0
    assert report["budget"]["tokens"] == 16282 and report["budget"]["limit_tokens"] == 19167
    assert report["budget"]["paused"] is True
    assert report["archive"]["complete"] is True
    assert report["archive"]["counts"]["signals"] >= 5

    md = Path(report["files"]["markdown"])
    js = Path(report["files"]["json"])
    assert md.is_file() and js.is_file()
    text = md.read_text(encoding="utf8")
    assert "통과 17 / 17" in text and "## 하루 타임라인" in text and "외부 요청 0회" in text
    data = json.loads(js.read_text(encoding="utf8"))
    assert data["result"]["ok"] is True and len(data["assertions"]) == 17
    assert [s["at"] for s in data["steps"]][:3] == ["00:05", "01:30", "06:00"]
    names = " ".join(a["name"] for a in data["assertions"])
    for needle in ("조용한 시간", "보류 알림", "[실행]", "Kill-switch", "회로 차단", "출근 브리핑", "긴급 일정 규칙 알림", "아카이브"):
        assert needle in names
    assert (tmp_path / "report" / "archive" / "slack" / "T-REPLAY" / "CDEMO-REPLAY").is_dir()


def test_replay_cli_writes_report_and_exits_zero(tmp_path):
    out = tmp_path / "rep"
    proc = subprocess.run(
        [sys.executable, "-m", "debate.jarvis", "--replay", "--out", str(out)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf8", timeout=180,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert "결과: **통과 17 / 17**" in proc.stdout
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
        'pip install -e ".[dev,api]"',
        "if (-not (Test-Path $envPath))",                   # 기존 .env 는 건드리지 않는다
        "Copy-Item (Join-Path $root \".env.example\") $envPath",
        "-m pytest -q",
        "-m debate.jarvis --dry-run",
        "-m debate.jarvis --dry-run --cloud",
        "-m debate.jarvis --doctor --online",
        "register.ps1 -Mode Task",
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
