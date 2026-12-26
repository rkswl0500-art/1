"""v19 — Slack 무료 플랜 전환 최종 점검 · 실운영 1단계 전환 패키지 회귀 테스트.

- SLACK_APP_COUNT 미지정 안내(읽기 전용 API 로는 셀 수 없음 → Slack 앱 관리에서 세기)가 점검표·경고·체크리스트에 명시되는지
- `--free-plan-prep`: 무결성 재검증 → 채널별 최신 백업 점검(시각·완전성·조회 범위) → 점검표 갱신 → 종료 코드
    (0 모두 확인 · 2 무결성/백업 실패 — 이때는 점검표를 쓰지 않는다 · 3 미지정/실패 항목 있음)
- 스크립트·deploy 정합성: PowerShell 이 부르는 jarvis 플래그가 전부 실제 CLI 플래그인지, 인코딩(BOM·CRLF)·괄호 균형
- GO-LIVE.md 세 단계 스위치·`--once` 실행 범위·quiet hours 기본 OFF·UTF-8 원자적 롤백 순서, .env.example 기본값 OFF
"""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from debate import archive

KST = ZoneInfo("Asia/Seoul")
REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=KST)          # 테스트 시계 고정
NOW_ISO = NOW.isoformat()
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
    set_report = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["C1"],
                                           app_count=3)
    assert {c["name"]: c for c in set_report["checks"]}["연동 앱 수"]["detail"].startswith("연동 앱 3 / 10")


async def _make_archive(root: Path, *, now: datetime = NOW) -> Path:
    manifest = await archive.export(archive.DemoWeb(), "CDEMO", out_root=root, team="T", now=now)
    return Path(manifest["dir"])


def _prep_env(arc: Path, **extra):
    env = dict(os.environ, ARCHIVE_DIR=str(arc), SLACK_CHANNEL_COUNT="1", SLACK_APP_COUNT="3",
               SLACK_FREE_PLAN_DATE=TRANSITION, SLACK_FREE_PLAN="0",
               SLACK_TEAM_ID="T", SLACK_TARGET_CHANNELS="CDEMO")
    env.update(extra)
    for key in ("SLACK_CHANNEL_COUNT", "SLACK_APP_COUNT", "SLACK_FREE_PLAN_DATE", "SLACK_TEAM_ID",
                "SLACK_TARGET_CHANNELS"):
        if extra.get(key) == "":
            env.pop(key, None)
    return env


def _run_prep(cwd: Path, env: dict, *extra_args: str):
    return subprocess.run([sys.executable, "-m", "debate.jarvis", "--free-plan-prep", *extra_args],
                          cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf8", timeout=120)


async def test_free_plan_prep_requires_confirmed_items_and_writes_only_when_safe(tmp_path):
    arc = tmp_path / "arc"
    await _make_archive(arc)
    # ① 모두 확인 → 0 · 점검표 저장(0600)
    ok = _run_prep(tmp_path, _prep_env(arc), "--free-plan-now", NOW_ISO)
    assert "대상 채널 목록" in ok.stdout and "워크스페이스 ID" in ok.stdout
    assert ok.returncode == 0, ok.stdout[-1200:] + ok.stderr[-400:]
    assert "아카이브 재검증: 통과" in ok.stdout and "채널별 최신 백업 점검" in ok.stdout
    assert "점검표 저장:" in ok.stdout and "연동 앱 3 / 10" in ok.stdout
    assert "무료 플랜 전환 준비: 정상" in ok.stdout
    checklist = arc / "free-plan-checklist.md"
    assert checklist.is_file() and "연동 앱 3 / 10" in checklist.read_text(encoding="utf8")
    assert checklist.stat().st_mode & 0o777 == 0o600
    checklist.unlink()
    # ② 미지정(전환일·채널 수·앱 수 없음)은 정상(0)이 아니다 → 3
    bare = _prep_env(arc, SLACK_CHANNEL_COUNT="", SLACK_APP_COUNT="", SLACK_FREE_PLAN_DATE="")
    unk = _run_prep(tmp_path, bare, "--free-plan-now", NOW_ISO)
    assert unk.returncode == 3, unk.stdout[-800:]
    assert "확인되지 않은 항목" in unk.stdout and "연동 앱 수=미지정" in unk.stdout
    # ③ ✗ 항목(앱 한도 초과) → 3
    over = _run_prep(tmp_path, _prep_env(arc, SLACK_APP_COUNT="11"), "--free-plan-now", NOW_ISO)
    assert over.returncode == 3 and "연동 앱 수=실패" in over.stdout
    # ③-b 대상 채널 목록·워크스페이스 ID 미지정은 확인되지 않은 항목 → 3
    no_targets = _run_prep(tmp_path, _prep_env(arc, SLACK_TARGET_CHANNELS="", SLACK_TEAM_ID=""), "--free-plan-now", NOW_ISO)
    assert no_targets.returncode == 3 and "대상 채널 목록=미지정" in no_targets.stdout
    assert "워크스페이스 ID=미지정" in no_targets.stdout
    # ③-c 잘못된 대상 채널 목록·다른 워크스페이스 → 대조 실패 → 2
    wrong_ch = _run_prep(tmp_path, _prep_env(arc, SLACK_TARGET_CHANNELS="CDEMO,OTHER"), "--free-plan-now", NOW_ISO)
    assert wrong_ch.returncode == 2 and "OTHER: 이 채널의 백업이 없습니다" in wrong_ch.stdout
    wrong_team = _run_prep(tmp_path, _prep_env(arc, SLACK_TEAM_ID="T_WRONG"), "--free-plan-now", NOW_ISO)
    assert wrong_team.returncode == 2 and "워크스페이스 불일치" in wrong_team.stdout


async def test_free_plan_prep_fails_closed_without_writing_on_integrity_or_backup_failure(tmp_path):
    arc = tmp_path / "arc"
    folder = await _make_archive(arc)
    # ④ 변조 → 무결성 실패 → 2 · 점검표를 쓰지 않는다
    (folder / "summary.md").write_text("변조", encoding="utf8")
    bad = _run_prep(tmp_path, _prep_env(arc), "--free-plan-now", NOW_ISO)
    assert bad.returncode == 2 and "아카이브 재검증: 실패" in bad.stdout
    assert not (arc / "free-plan-checklist.md").exists()
    assert "점검표 저장:" not in bad.stdout
    # ⑤ 오래된 최신 백업(48시간 전) → 2 · 점검표 없음. 과거에 완전한 백업이 있어도 최신이 오래됐으면 실패다
    stale_arc = tmp_path / "stale"
    await _make_archive(stale_arc, now=NOW - timedelta(days=2))
    stale = _run_prep(tmp_path, _prep_env(stale_arc), "--free-plan-now", NOW_ISO)
    assert stale.returncode == 2 and "48.0시간 전" in stale.stdout and "최신 백업" in stale.stdout
    assert not (stale_arc / "free-plan-checklist.md").exists()
    # 같은 폴더에 새 스냅샷(증분 run)을 더하면 최신 기준으로 통과한다(과거 run 은 집계하지 않음)
    await _make_archive(stale_arc, now=NOW)
    fresh = _run_prep(tmp_path, _prep_env(stale_arc), "--free-plan-now", NOW_ISO)
    assert fresh.returncode == 0, fresh.stdout[-800:]
    # ⑥ 최신이 불완전(무료 플랜 경계 앞 구간 누락 -> complete=false)하면 2
    inc_arc = tmp_path / "inc"
    await _make_archive(inc_arc, now=NOW)
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=inc_arc, team="T", now=NOW + timedelta(hours=1),
                         oldest="1733000000.0", free_plan=True)
    inc = _run_prep(tmp_path, _prep_env(inc_arc), "--free-plan-now", NOW_ISO)
    assert inc.returncode == 2 and "수집 미완료" in inc.stdout
    assert not (inc_arc / "free-plan-checklist.md").exists()
    # ⑦ 아카이브 폴더가 없으면 안내하고 종료
    missing = _run_prep(tmp_path, _prep_env(tmp_path / "nope"), "--free-plan-now", NOW_ISO)
    assert missing.returncode != 0 and "아카이브 폴더가 없습니다" in (missing.stdout + missing.stderr)
    # ⑧ index.json 의 created_at 을 지금으로 고쳐도 manifest 시각(3일 전)으로 판정 → 2
    tamper_arc = tmp_path / "idx_tamper"
    await _make_archive(tamper_arc, now=NOW - timedelta(days=3))
    idx_path = tamper_arc / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf8"))
    for run in idx["runs"]:
        run["created_at"] = NOW.isoformat()
    idx_path.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf8")
    idx_t = _run_prep(tmp_path, _prep_env(tamper_arc), "--free-plan-now", NOW_ISO)
    assert idx_t.returncode == 2 and "72.0시간 전" in idx_t.stdout
    assert not (tamper_arc / "free-plan-checklist.md").exists()
    # ⑨ 제한 조회(oldest)로 시작했고 그 이전을 덮는 백업이 없으면 경계 하루 전이어도 실패 → 2
    lim_arc = tmp_path / "limited"
    boundary_ts = datetime(2026, 10, 4, tzinfo=KST).timestamp()
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=lim_arc, team="T", now=NOW,
                         oldest=str(boundary_ts - 86400))
    lim = _run_prep(tmp_path, _prep_env(lim_arc), "--free-plan-now", NOW_ISO)
    assert lim.returncode == 2 and "연속 백업" in lim.stdout and "과거 대화가 빠질 수 있음" in lim.stdout
    #    같은 채널에 전체 조회 백업이 먼저 있고, 그 수집 범위에서 시작한 제한 조회 백업이 이어지면 사슬로 승인 → 0
    #    (Demo 메시지 시각 1733700000.0001~4 → oldest_applied 1733700000 이 그 범위 안)
    chain_arc = tmp_path / "chain"
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=chain_arc, team="T", now=NOW - timedelta(hours=3))
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=chain_arc, team="T", now=NOW, oldest="1733700000.0")
    chain = _run_prep(tmp_path, _prep_env(chain_arc), "--free-plan-now", NOW_ISO)
    # v24 리뷰 — 사슬 자체는 유효하지만 제한·증분 백업은 전체 스레드 재검증이 아니므로 무료 전환 준비 완료로 세지 않는다
    assert chain.returncode == 2, chain.stdout[-800:]
    assert "전체 조회까지 연속 사슬 확인" in chain.stdout
    assert "제한·증분 백업" in chain.stdout and "과거 대화가 빠질 수 있음" not in chain.stdout
    st_chain = archive.backup_status(chain_arc, now=NOW, targets=["CDEMO"], team="T", require_full=False)
    assert st_chain["ok"] is True and "연속 사슬" in st_chain["channels"]["CDEMO"]["range"]
    assert archive.backup_status(chain_arc, now=NOW, targets=["CDEMO"], team="T")["ok"] is False
    #    사슬 사이에 구멍이 있으면(이전 백업 newest 가 지금 백업의 시작보다 옛날) 승인하지 않는다 → 2
    gap_arc = tmp_path / "gap"
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=gap_arc, team="T", now=NOW - timedelta(hours=3),
                         oldest="1733600000.0")                        # 이전 백업도 제한 조회(더 오래 시작)지만 전체가 아님
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=gap_arc, team="T", now=NOW, oldest="1733700000.0")
    gap = _run_prep(tmp_path, _prep_env(gap_arc), "--free-plan-now", NOW_ISO)
    assert gap.returncode == 2 and "연속 백업" in gap.stdout


async def test_free_plan_prep_dry_run_does_not_write_and_checklist_path_is_guarded(tmp_path):
    arc = tmp_path / "arc"
    await _make_archive(arc)
    dry = _run_prep(tmp_path, _prep_env(arc), "--free-plan-now", NOW_ISO, "--dry-run")
    assert dry.returncode == 0 and "점검표 저장:" not in dry.stdout
    assert not (arc / "free-plan-checklist.md").exists()
    # 점검표 저장 경로 검증 — 심볼릭 링크면 거부
    report = archive.free_plan_report(NOW, transition=TRANSITION, channel_count=1, archived_channels=["CDEMO"],
                                       app_count=3)
    link = arc / archive.CHECKLIST_NAME
    link.symlink_to(tmp_path / "elsewhere.md")
    try:
        raised = False
        try:
            archive.write_checklist(arc, report)
        except ValueError:
            raised = True
        assert raised and not (tmp_path / "elsewhere.md").exists()
    finally:
        link.unlink(missing_ok=True)
    # Git 저장소 루트(무시 안 된 경로)에는 쓰지 않는다
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    try:
        archive.write_checklist(repo, report)
        raise AssertionError("ensure_safe_out 가 거부해야 한다")
    except ValueError:
        pass


def test_backup_status_reports_latest_per_channel_and_range(tmp_path):
    import asyncio

    arc = tmp_path / "arc"
    asyncio.run(_make_archive(arc, now=NOW - timedelta(days=3)))
    asyncio.run(_make_archive(arc, now=NOW - timedelta(hours=2)))
    status = archive.backup_status(arc, now=NOW)
    assert status["ok"] is True and set(status["channels"]) == {"CDEMO"}
    info = status["channels"]["CDEMO"]
    assert info["ok"] and info["age_hours"] == 2.0 and info["complete"] and info["verified"]
    assert info["created_at"] == (NOW - timedelta(hours=2)).isoformat()
    # 24시간 넘은 최신 백업은 실패
    old = archive.backup_status(arc, now=NOW + timedelta(hours=30))
    assert old["ok"] is False and any("시간 전" in p and "초과" in p for p in old["problems"])
    # 무료 플랜 경계(90일) 이후에서 시작한 제한 조회는 조회 범위 실패로 남는다
    boundary_ts = (datetime(2026, 10, 4, tzinfo=KST)).timestamp()
    status2 = archive.backup_status(arc, now=NOW, boundary_ts=boundary_ts)
    assert status2["ok"] is True          # 전체 조회(oldest 없음)라 경계를 덮는다
    empty = tmp_path / "empty"
    empty.mkdir()
    assert archive.backup_status(empty, now=NOW)["ok"] is False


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
            "--check-deploy", "--pipeline-dry-run", "--free-plan-now"} <= flags
    pm2_flags = {"--name", "--cwd", "--interpreter", "--restart-delay"}      # register.ps1 의 pm2.cmd 플래그
    files = sorted(REPO.glob("deploy/*.ps1")) + sorted(REPO.glob("scripts/*.ps1")) + sorted(REPO.glob("deploy/*.sh"))
    assert len(files) >= 5
    for path in files:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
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
    for rel in (".env.example", "deploy/check-env.py", "deploy/jarvis-cloud.yml", "deploy/preflight.ps1",
                "deploy/setup-windows.ps1", "scripts/register.ps1", "scripts/free-plan-prep.ps1",
                "Dockerfile", "docker-compose.yml", "src/debate/cli.py", "GO-LIVE.md"):
        assert (REPO / rel).is_file(), rel
    prep = (REPO / "scripts/free-plan-prep.ps1").read_text(encoding="utf-8-sig")
    assert "--archive" in prep and "--free-plan-prep" in prep and "SkipArchive" in prep
    assert "#Requires -Version 5.1" in prep
    assert 'add_parser("serve"' in (REPO / "src/debate/cli.py").read_text(encoding="utf8")
    setup = (REPO / "deploy/setup-windows.ps1").read_text(encoding="utf-8-sig")
    assert ".env.example" in setup and "pytest" in setup and "register.ps1" in setup


def test_go_live_checklist_has_three_stages_execution_scope_and_safe_rollback():
    text = (REPO / "GO-LIVE.md").read_text(encoding="utf8")
    for needle in ("1단계", "2단계", "3단계", "DIGEST_BRIEFING=1", "PROACTIVE=1", "WEEKLY_BRIEF=1",
                   "롤백", "ALLOW_PAID_API=0", "--check-deploy", "--pipeline-dry-run", "--free-plan-prep",
                   "SLACK_FREE_PLAN=1", "읽기 전용이 아닙니다", "QUIET_START", "QUIET_AUTO",
                   "--rollback-switches", "dotenv 파싱"):
        assert needle in text, needle
    # --once 의 실제 실행 범위(게시·원장 쓰기)와 운영자 승인 조건이 적혀 있다
    assert "원장" in text and "승인" in text
    assert "## 1단계" in text and "## 2단계" in text and "## 3단계" in text
    assert text.index("## 1단계") < text.index("## 2단계") < text.index("## 3단계") < text.index("## 롤백")
    # 롤백 한 줄: 데몬 중지 → jarvis --rollback-switches(dotenv 파싱으로 세 스위치=0 확인) → 자동 재시작 없음(운영자가 환경변수 확인 후 직접)
    rb = text[text.index("## 롤백"):]
    rb_line = next(line for line in rb.splitlines() if line.startswith("Stop-ScheduledTask -TaskName jarvis-daemon;"))
    assert rb_line.index("Stop-ScheduledTask") < rb_line.index("--rollback-switches")
    assert "& .\\.venv\\Scripts\\python.exe -m debate.jarvis --rollback-switches" in rb_line   # 경로 정확히 & .\.venv\Scripts\python.exe
    assert "Start-ScheduledTask" not in rb_line                                  # 자동 재시작을 하지 않는다
    assert "if ($LASTEXITCODE" not in rb_line and "exit 1" not in rb_line      # 자동 재시작·실패 분기 없음
    assert "자동으로 다시 켜지 않습니다" in rb and "load_dotenv" in rb and "환경변수" in rb
    assert "GetEnvironmentVariable" in rb_line                                  # 운영자가 시스템 환경변수를 확인
    assert "Set-Content .env" not in rb and "Get-Content .env" not in rb      # 인코딩 깨질 수 있는 방식 금지
    assert "Where-Object" not in rb and "-replace" not in rb      # 문자열 검색/치환으로 판정하지 않는다
    assert "dotenv 파싱" in rb
    assert "SLACK_TARGET_CHANNELS" in text and "SLACK_TEAM_ID" in text
    env = (REPO / ".env.example").read_text(encoding="utf8")
    for line in ("DIGEST_BRIEFING=0", "PROACTIVE=0", "WEEKLY_BRIEF=0", "ALLOW_PAID_API=0",
                 "QUIET_AUTO=0", "QUIET_START=", "QUIET_END="):
        assert line in env, line


async def test_free_plan_prep_channel_count_uses_passing_targets_only(tmp_path):
    # 전체 아카이브에는 다른 채널(OTHER)도 완전하게 있지만, 대상 채널은 CDEMO 하나 → SLACK_CHANNEL_COUNT=1 이면 통과
    arc = tmp_path / "mixed"
    await archive.export(archive.DemoWeb(), "CDEMO", out_root=arc, team="T", now=NOW)
    await archive.export(archive.DemoWeb(), "OTHER", out_root=arc, team="T", now=NOW)
    ok = _run_prep(tmp_path, _prep_env(arc, SLACK_TARGET_CHANNELS="CDEMO", SLACK_CHANNEL_COUNT="1"), "--free-plan-now", NOW_ISO)
    assert ok.returncode == 0, ok.stdout[-900:]
    # 대상 채널 수(1)와 SLACK_CHANNEL_COUNT(2)가 다르면 전체 아카이브 개수(2)로 메우지 못한다 → 3
    over = _run_prep(tmp_path, _prep_env(arc, SLACK_TARGET_CHANNELS="CDEMO", SLACK_CHANNEL_COUNT="2"), "--free-plan-now", NOW_ISO)
    assert over.returncode == 3 and "채널 수=실패" in over.stdout
    assert "채널 2개 중 검증된 아카이브 채널 1개" in over.stdout


def test_backup_chain_rejects_empty_or_other_workspace_links():
    from debate.archive import KST as _KST  # noqa: F401 - 같은 모듈 상수

    def _run(created, *, team="T", applied=None, newest=None, old_ts=None, verify_ok=True, complete=True):
        collected = {}
        if newest is not None:
            collected["newest_ts"] = newest
        if old_ts is not None:
            collected["oldest_ts"] = old_ts
        manifest = {"channel": "CDEMO", "team": team, "complete": complete, "missing_ranges": [],
                    "created_at": created.isoformat(), "requested_range": {"oldest_applied": applied},
                    "collected_range": collected}
        return {"manifest": manifest, "verify": {"ok": verify_ok, "complete": complete},
                "created": created, "channel": "CDEMO"}

    t0 = datetime(2026, 12, 26, 9, 0, tzinfo=KST)
    latest = _run(NOW, applied="1733700000.0", newest="1733700000.0004", old_ts="1733700000.0")
    # 전체 조회 백업이 없으면 실패
    assert archive._range_chain_ok([latest], latest, "T")[0] is False
    # 전체 조회 백업이 있고 그 수집 범위가 이어지면 통과
    full = _run(t0, applied=None, newest="1733700000.0004", old_ts="1733600000.0")
    ok, why = archive._range_chain_ok([latest, full], latest, "T")
    assert ok is True and "연속 사슬" in why
    # 이전 백업이 빈 목록(newest_ts 없음)이면 이어져 있다고 보지 않는다 → 거짓 통과 차단
    empty = _run(t0, applied=None, newest=None)
    assert archive._range_chain_ok([latest, empty], latest, "T")[0] is False
    # 다른 워크스페이스의 백업은 사슬 고리로 쓰지 않는다
    other_team = _run(t0, team="OTHER", applied=None, newest="1733700000.0004", old_ts="1733600000.0")
    assert archive._range_chain_ok([latest, other_team], latest, "T")[0] is False
    # 이전 백업의 newest 가 지금 백업의 조회 시작보다 오래됐으면(중간 미조회 구간) 거부
    gap = _run(t0, applied=None, newest="1733600000.0", old_ts="1733500000.0")
    assert archive._range_chain_ok([latest, gap], latest, "T")[0] is False
    # 0.5초 공백도 인정하지 않는다 — 정확한 범위 중첩(newest_ts >= applied_ts)만 사슬
    half = _run(t0, applied=None, newest="1733699999.5", old_ts="1733600000.0")
    assert archive._range_chain_ok([latest, half], latest, "T")[0] is False
    exact = _run(t0, applied=None, newest="1733700000.0", old_ts="1733600000.0")
    assert archive._range_chain_ok([latest, exact], latest, "T")[0] is True
    # 무결성·완전성 없는 이전 백업도 거부
    bad = _run(t0, applied=None, newest="1733700000.0004", complete=False)
    assert archive._range_chain_ok([latest, bad], latest, "T")[0] is False


def test_archive_team_id_requires_actual_auth_test_and_matches_configured():
    from debate.jarvis import _resolve_archive_team

    assert _resolve_archive_team("", "T0ABC") == "T0ABC"
    assert _resolve_archive_team("T0ABC", "T0ABC") == "T0ABC"
    for configured, actual in (("T0ABC", ""), ("", ""), ("T0ABC", "T0OTHER")):
        try:
            _resolve_archive_team(configured, actual)
            raise AssertionError(f"({configured!r}, {actual!r}) 인데 통과했다")
        except ValueError:
            pass
    try:
        _resolve_archive_team("T0ABC", "T0OTHER")
    except ValueError as exc:
        assert "T0OTHER" in str(exc)


def test_rollback_switches_uses_dotenv_parsing_for_duplicates_and_quotes(tmp_path):
    from debate import switches

    # 문자열 검색이면 놓치는 모양: PROACTIVE=0 뒤에 PROACTIVE = "true" 가 또 있는 .env
    tricky = 'GEMINI_API_KEY=k\nDIGEST_BRIEFING=1\nPROACTIVE=0\nPROACTIVE = "true"\nWEEKLY_BRIEF = yes # 켜짐\nQUIET_START=23:00\n'
    assert "PROACTIVE" in switches.active_switches(tricky) and "WEEKLY_BRIEF" in switches.active_switches(tricky)
    assert "DIGEST_BRIEFING" in switches.active_switches(tricky)
    assert switches.all_zero(tricky) is False
    rolled = switches.rollback_env_text(tricky)
    assert switches.active_switches(rolled) == [] and switches.all_zero(rolled) is True
    assert rolled.count("PROACTIVE=") == 1 and '"true"' not in rolled and "yes" not in rolled
    assert "GEMINI_API_KEY=k" in rolled and "QUIET_START=23:00" in rolled     # 다른 줄은 그대로
    # 스위치가 아예 없던 .env 도 세 줄을 0 으로 추가한다
    assert switches.all_zero(switches.rollback_env_text("FOO=bar\n")) is True
    # idempotent
    assert switches.rollback_env_text(rolled) == rolled
    # 파일 롤백: UTF-8 무BOM 원자적 저장 · 결과 확인
    env_file = tmp_path / ".env"
    env_file.write_text(tricky, encoding="utf8")
    result = switches.rollback_file(env_file)
    assert result["active"] == [] and result["all_zero"] is True
    saved = env_file.read_bytes()
    assert not saved.startswith(b"\xef\xbb\xbf") and b"PROACTIVE = " not in saved
    assert env_file.stat().st_mode & 0o777 == 0o600
    # 심볼릭 링크 거부
    link = tmp_path / "link.env"
    link.symlink_to(env_file)
    try:
        switches.rollback_file(link)
        raise AssertionError("심볼릭 링크인데 통과했다")
    except ValueError:
        pass


def test_rollback_switches_cli_exit_codes(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text('DIGEST_BRIEFING=1\nPROACTIVE = "true"\nWEEKLY_BRIEF=on\n', encoding="utf8")
    proc = subprocess.run([sys.executable, "-m", "debate.jarvis", "--rollback-switches"], cwd=str(tmp_path),
                          capture_output=True, text=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "롤백 완료" in proc.stdout
    from debate import switches
    assert switches.all_zero(env_file.read_text(encoding="utf8")) is True
    # 파일이 없으면 1 (스크립트가 데몬을 재시작하지 않도록)
    empty_dir = tmp_path / "nope"
    empty_dir.mkdir()
    missing = subprocess.run([sys.executable, "-m", "debate.jarvis", "--rollback-switches"],
                             cwd=str(empty_dir), capture_output=True, text=True, encoding="utf8", timeout=120)
    assert missing.returncode == 1 and "롤백 실패" in (missing.stdout + missing.stderr)
    # --rollback-env 로 다른 경로 지정
    other = tmp_path / "other.env"
    other.write_text("PROACTIVE=1\n", encoding="utf8")
    proc2 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--rollback-switches", "--rollback-env",
                            str(other)], cwd=str(tmp_path), capture_output=True, text=True, encoding="utf8",
                           timeout=120)
    assert proc2.returncode == 0 and switches.all_zero(other.read_text(encoding="utf8")) is True
    # 시스템 환경변수에 PROACTIVE=true 가 있으면(.env 는 0 이어도) 경고를 출력한다 — load_dotenv 가 덮어쓰지 않음
    third = tmp_path / "third.env"
    third.write_text("PROACTIVE=1\n", encoding="utf8")
    env = dict(os.environ, PROACTIVE="true")
    proc3 = subprocess.run([sys.executable, "-m", "debate.jarvis", "--rollback-switches", "--rollback-env",
                            str(third)], cwd=str(tmp_path), env=env, capture_output=True, text=True, encoding="utf8",
                           timeout=120)
    assert proc3.returncode == 0 and "환경변수에 PROACTIVE" in proc3.stdout and "덮어쓰지 않으므로" in proc3.stdout
    assert switches.all_zero(third.read_text(encoding="utf8")) is True
