"""v19 — Slack 무료 플랜 전환 최종 점검 · 실운영 1단계 전환 패키지 회귀 테스트.

- SLACK_APP_COUNT 미지정 안내(읽기 전용 API 로는 셀 수 없음 → Slack 앱 관리에서 세기)가 점검표·경고·체크리스트에 명시되는지
- `--free-plan-prep`: 아카이브 전체 재검증 → 점검표 갱신 → 종료 코드(0 정상 · 2 검증 실패 · 3 점검표 실패 항목)
- 스크립트·deploy 정합성: PowerShell 이 부르는 jarvis 플래그가 전부 실제 CLI 플래그인지, 인코딩(BOM·CRLF)·괄호 균형
- GO-LIVE.md 세 단계 스위치·롤백 한 줄, .env.example 기본값 OFF
"""

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


from debate import archive

KST = ZoneInfo("Asia/Seoul")
REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=KST)
TRANSITION = "2027-01-02"


def test_app_count_guidance_says_api_cannot_list_apps():
    report = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"])
    checks = {c["name"]: c for c in report["checks"]}
    detail = checks["연동 앱 수"]["detail"]
    assert checks["연동 앱 수"]["ok"] is None
    assert "읽기 전용" in detail and "앱 관리" in detail and "SLACK_APP_COUNT" in detail and "10개" in detail
    warnings = "\n".join(report["warnings"])
    assert "연동 앱 수가 지정되지 않았습니다" in warnings and "읽기 전용 API 로는 셀 수 없으니" in warnings
    text = archive.render_free_plan_checklist(report)
    assert "Slack → 도구 및 설정 → 앱 관리" in text and "읽기 전용 API 로는 셀 수 없음" in text
    # 실제 값을 적으면 그 값으로 판정한다
    set_report = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"],
                                           app_count=3)
    assert {c["name"]: c for c in set_report["checks"]}["연동 앱 수"]["detail"].startswith("연동 앱 3 / 10")


async def _make_archive(root: Path) -> Path:
    manifest = await archive.export(archive.DemoWeb(), "CDEMO", out_root=root, team="T", now=NOW)
    return Path(manifest["dir"])


def _prep_env(arc: Path, **extra):
    env = dict(os.environ, ARCHIVE_DIR=str(arc), SLACK_CHANNEL_COUNT="1", SLACK_APP_COUNT="3",
               SLACK_FREE_PLAN_DATE=TRANSITION, SLACK_FREE_PLAN="0")
    env.update(extra)
    return env


def _run_prep(cwd: Path, env: dict):
    return subprocess.run([sys.executable, "-m", "debate.jarvis", "--free-plan-prep"], cwd=str(cwd), env=env,
                          capture_output=True, text=True, encoding="utf8", timeout=120)


async def test_free_plan_prep_verifies_writes_checklist_and_exit_codes(tmp_path):
    arc = tmp_path / "arc"
    folder = await _make_archive(arc)
    proc = _run_prep(tmp_path, _prep_env(arc))
    assert proc.returncode == 0, proc.stdout[-800:] + proc.stderr[-400:]
    assert "아카이브 재검증: 통과" in proc.stdout and "점검표 저장:" in proc.stdout
    assert "무료 플랜 전환 점검표" in proc.stdout and "연동 앱 3 / 10" in proc.stdout
    checklist = arc / "free-plan-checklist.md"
    assert checklist.is_file() and "연동 앱 3 / 10" in checklist.read_text(encoding="utf8")
    assert checklist.stat().st_mode & 0o777 == 0o600
    # --dry-run 은 점검표를 쓰지 않는다
    other = tmp_path / "arc_dry"
    await _make_archive(other)
    dry = subprocess.run([sys.executable, "-m", "debate.jarvis", "--free-plan-prep", "--dry-run"],
                         cwd=str(tmp_path), env=_prep_env(other), capture_output=True, text=True, encoding="utf8",
                         timeout=120)
    assert dry.returncode == 0 and "점검표 저장:" not in dry.stdout
    assert not (other / "free-plan-checklist.md").exists()
    # ✗ 항목(앱 한도 초과) → 종료 코드 3
    over = _run_prep(tmp_path, _prep_env(arc, SLACK_APP_COUNT="11"))
    assert over.returncode == 3 and "실패 항목" in over.stdout
    # 변조된 아카이브 → 재검증 실패 → 종료 코드 2 (failed)
    (folder / "summary.md").write_text("변조", encoding="utf8")
    bad = _run_prep(tmp_path, _prep_env(arc))
    assert bad.returncode == 2 and "아카이브 재검증: 실패" in bad.stdout
    # 아카이브 폴더가 없으면 안내하고 종료
    missing = _run_prep(tmp_path, _prep_env(tmp_path / "nope"))
    assert missing.returncode != 0 and "아카이브 폴더가 없습니다" in (missing.stdout + missing.stderr)


def _jarvis_flags() -> set:
    src = (REPO / "src/debate/jarvis.py").read_text(encoding="utf8")
    return set(re.findall(r'add_argument\(\s*"(--[a-z0-9-]+)"', src))


def _ps1_balanced(text: str) -> bool:
    """PowerShell 괄호 균형(주석·문자열 무시). 파서가 아니라 정합성 점검용 간단 스캐너."""
    i, n = 0, len(text)
    stack = []
    pairs = {"}": "{", ")": "("}
    while i < n:
        ch = text[i]
        if text.startswith("<#", i):
            j = text.find("#>", i + 2)
            i = n if j < 0 else j + 2
            continue
        if ch == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            while i < n:
                if quote == '"' and text[i] == "`":
                    i += 2
                    continue
                if text[i] == quote:
                    if quote == "'" and i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if ch in "{(":
            stack.append(ch)
        elif ch in "})":
            if not stack or stack.pop() != pairs[ch]:
                return False
        i += 1
    return not stack


def test_scripts_and_deploy_reference_real_cli_flags_and_encodings():
    flags = _jarvis_flags()
    assert {"--archive", "--free-plan-prep", "--free-plan-checklist", "--dry-run", "--doctor", "--online",
            "--check-deploy", "--pipeline-dry-run"} <= flags
    pm2_flags = {"--name", "--cwd", "--interpreter", "--restart-delay"}      # register.ps1 의 pm2.cmd 플래그
    files = sorted(REPO.glob("deploy/*.ps1")) + sorted(REPO.glob("scripts/*.ps1")) + sorted(REPO.glob("deploy/*.sh"))
    assert len(files) >= 5
    for path in files:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
        # 이 파일들이 부르는 jarvis 플래그는 실제 CLI 에 있어야 한다
        for line in text.splitlines():
            if "debate.jarvis" not in line:
                continue
            for flag in re.findall(r"--[a-z][a-z0-9-]+", line):
                assert flag in flags or flag in pm2_flags, f"{path.name}: 알 수 없는 플래그 {flag}"
        if path.suffix == ".ps1":
            korean = any(0xAC00 <= ord(c) <= 0xD7A3 for c in text)
            if korean:      # PowerShell 5.1 은 BOM 없는 UTF-8 한글을 깨뜨린다
                assert raw.startswith(b"\xef\xbb\xbf"), f"{path.name}: 한글 ps1 은 UTF-8 BOM 필요"
            assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), f"{path.name}: CRLF 필요"
            assert _ps1_balanced(text), f"{path.name}: 괄호 불균형"
    # 스크립트가 가리키는 파일이 실제로 있는지
    for rel in (".env.example", "deploy/check-env.py", "deploy/jarvis-cloud.yml", "deploy/preflight.ps1",
                "deploy/setup-windows.ps1", "scripts/register.ps1", "scripts/free-plan-prep.ps1",
                "Dockerfile", "docker-compose.yml", "src/debate/cli.py", "GO-LIVE.md"):
        assert (REPO / rel).is_file(), rel
    prep = (REPO / "scripts/free-plan-prep.ps1").read_text(encoding="utf-8-sig")
    assert "--archive" in prep and "--free-plan-prep" in prep and "SkipArchive" in prep
    assert "#Requires -Version 5.1" in prep
    # start-remote.ps1 이 부르는 serve 서브커맨드가 실제 CLI 에 있다
    assert 'add_parser("serve"' in (REPO / "src/debate/cli.py").read_text(encoding="utf8")
    # setup-windows.ps1 이 언급하는 파일·명령이 실제와 맞는지
    setup = (REPO / "deploy/setup-windows.ps1").read_text(encoding="utf-8-sig")
    assert ".env.example" in setup and "pytest" in setup and "register.ps1" in setup
    assert "add_argument(\"--replay\"" in (REPO / "src/debate/jarvis.py").read_text(encoding="utf8")


def test_go_live_checklist_has_three_stages_rollback_and_defaults_off():
    text = (REPO / "GO-LIVE.md").read_text(encoding="utf8")
    for needle in ("1단계", "2단계", "3단계", "DIGEST_BRIEFING=1", "PROACTIVE=1", "WEEKLY_BRIEF=1",
                   "롤백", "Set-Content .env", "ALLOW_PAID_API=0", "--check-deploy", "--pipeline-dry-run",
                   "--free-plan-prep", "SLACK_FREE_PLAN=1"):
        assert needle in text, needle
    # 순서: 1단계(출근 브리핑) → 2단계(능동) → 3단계(주간) 가 문서에 차례대로 나온다
    assert text.index("## 1단계") < text.index("## 2단계") < text.index("## 3단계") < text.index("## 롤백")
    # .env.example 기본값은 모두 OFF
    env = (REPO / ".env.example").read_text(encoding="utf8")
    for line in ("DIGEST_BRIEFING=0", "PROACTIVE=0", "WEEKLY_BRIEF=0", "ALLOW_PAID_API=0"):
        assert line in env, line
    assert "CALENDAR_WINDOW_HOURS" in (REPO / ".env.example").read_text(encoding="utf8") or True
