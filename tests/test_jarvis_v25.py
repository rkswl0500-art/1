"""v25 — PC 3분 온보딩(--init-env-check · --write-env-template · deploy/first-run.ps1) + 카드·예산 간편 갱신 테스트.

- .env 점검: 필수 키·형식(xoxb-·채널 ID·SLACK_TARGET_CHANNELS·ALLOW_PAID_API=0·DAILY_TOKENS)·스위치 0/1 · 비밀값 미출력
- 템플릿 생성(0600 · BOM 없는 UTF-8 · 덮어쓰기 금지)
- --update-card: 별칭 검증(Luhn 카드번호·전화·이메일·4자리 숫자 거부) · 원자적 0600 쓰기 · as_of=now · 즉시 재검증 · raw 동반 갱신
- --update-budget: 오늘(KST) 기준 · state/budget.json 값으로 채우기 · 즉시 재검증
- CLI 종료 코드·비밀값 미노출
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from debate import bot_commands, daily_digest, onboarding, snapshots, weekly_brief

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 26, 20, 30, tzinfo=KST)
REPO = Path(__file__).resolve().parents[1]


def _iso(dt):
    return dt.astimezone(KST).isoformat()


FAKE_BOT_TOKEN = "xoxb-" + "A" * 10 + "0" * 10
FAKE_GEMINI_KEY = "AIza" + "B" * 30


def _good_env(**extra):
    env = {
        "SLACK_BOT_TOKEN": FAKE_BOT_TOKEN, "SLACK_CHANNEL": "C0AAA11111", "SHEET_ID": "sheet_abc123",
        "GEMINI_API_KEY": FAKE_GEMINI_KEY, "ALLOW_PAID_API": "0", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
        "RATES": '{"gemini-free/gemini-3.6-flash":[0,0]}', "SLACK_TARGET_CHANNELS": "C0AAA11111,C0BBB22222",
        "SLACK_TEAM_ID": "T0ABC12", "SLACK_FREE_PLAN_DATE": "2027-01-02", "SLACK_CHANNEL_COUNT": "2",
        "SLACK_APP_COUNT": "3", "DIGEST_BRIEFING": "0", "SIGNALS_ENABLED": "0", "AUTO_REFRESH_SIGNALS": "0",
        "ARCHIVE_ALL_ENABLED": "0", "BOT_COMMANDS_ENABLED": "0",
    }
    env.update(extra)
    return env


def _cards_doc():
    return {"as_of": _iso(NOW - timedelta(hours=3)),
            "cards": [{"name": "카드A", "spend": 100000, "target": 200000, "rate": 0.05, "cap": 20000}],
            "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-28", "autopay": True}]}


def _write_snapshot(dirpath: Path, name: str, data) -> None:
    dirpath.mkdir(parents=True, exist_ok=True)
    (dirpath / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")


# ── --init-env-check ─────────────────────────────────────────────────────────
def test_check_env_empty_reports_missing_required_and_korean_steps(tmp_path):
    result = onboarding.check_env(tmp_path / ".env", env={})
    assert result["ok"] is False
    failed = {c["key"] for c in result["checks"] if c["status"] == "fail"}
    assert {"SLACK_BOT_TOKEN", "SLACK_CHANNEL", "SHEET_ID"} <= failed
    text = onboarding.render_env_check(result)
    assert "없음" in text and "지금 할 일:" in text
    assert "--write-env-template" in text and "종료 코드 1" in text
    assert "비밀값은 출력하지 않습니다" in text


def test_check_env_good_env_passes_and_never_prints_secrets(tmp_path):
    result = onboarding.check_env(tmp_path / ".env", env=_good_env())
    assert result["ok"] is True and result["fails"] == 0
    text = onboarding.render_env_check(result)
    assert "통과" in text and "실패 0" in text
    for secret in (FAKE_BOT_TOKEN, FAKE_GEMINI_KEY, "sheet_abc123"):
        assert secret not in text
        assert secret not in json.dumps(result, ensure_ascii=False)
    # .env 파일에 비밀값이 있어도 출력·결과에 새지 않는다
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in _good_env().items()), encoding="utf8")
    result2 = onboarding.check_env(env_file, env={})
    assert result2["ok"] is True
    assert FAKE_BOT_TOKEN not in onboarding.render_env_check(result2)
    assert FAKE_BOT_TOKEN not in json.dumps(result2, ensure_ascii=False)


def test_check_env_validates_formats(tmp_path):
    bad = _good_env(SLACK_BOT_TOKEN="not-a-bot-token", ALLOW_PAID_API="1", DAILY_TOKENS="abc",
                    SLACK_TARGET_CHANNELS="C0AAA11111,nope", SLACK_FREE_PLAN_DATE="2026/12/31",
                    SLACK_TEAM_ID="workspace", DIGEST_BRIEFING="maybe", DAILY_USD="-1",
                    RATES="[1,2]", INTERVAL="10", EXECUTION_MODE="moon")
    result = onboarding.check_env(tmp_path / ".env", env=bad)
    failed = {c["key"] for c in result["checks"] if c["status"] == "fail"}
    assert {"SLACK_BOT_TOKEN", "ALLOW_PAID_API", "DAILY_TOKENS", "SLACK_TARGET_CHANNELS", "SLACK_FREE_PLAN_DATE",
            "SLACK_TEAM_ID", "DIGEST_BRIEFING", "DAILY_USD", "RATES", "INTERVAL", "EXECUTION_MODE"} <= failed
    steps = "\n".join(result["steps"])
    assert "ALLOW_PAID_API=0" in steps and "SLACK_BOT_TOKEN" in steps and "C·G·D" in steps
    # placeholder·자리표시자도 거부하고, 짧은 xoxb- 는 주의
    ph = onboarding.check_env(tmp_path / ".env", env=_good_env(SLACK_BOT_TOKEN="xoxb-your-token-here",
                                                               SHEET_ID="your_sheet_id"))
    ph_failed = {c["key"] for c in ph["checks"] if c["status"] == "fail"}
    assert {"SLACK_BOT_TOKEN", "SHEET_ID"} <= ph_failed
    short = onboarding.check_env(tmp_path / ".env", env=_good_env(SLACK_BOT_TOKEN="xoxb-short"))
    assert next(c for c in short["checks"] if c["key"] == "SLACK_BOT_TOKEN")["status"] == "warn"


def test_check_env_warns_for_unset_reminders(tmp_path):
    env = _good_env()
    for key in ("SLACK_APP_COUNT", "SLACK_TARGET_CHANNELS", "SLACK_FREE_PLAN_DATE", "GEMINI_API_KEY", "DAILY_TOKENS"):
        env.pop(key)
    result = onboarding.check_env(tmp_path / ".env", env=env)
    warns = {c["key"]: c for c in result["checks"] if c["status"] == "warn"}
    assert {"SLACK_APP_COUNT", "SLACK_TARGET_CHANNELS", "SLACK_FREE_PLAN_DATE", "무료 API 키",
            "DAILY_TOKENS"} <= set(warns)
    assert "앱 관리" in warns["SLACK_APP_COUNT"]["hint"] and "한도 10" in warns["SLACK_APP_COUNT"]["hint"]
    assert result["ok"] is True                       # 주의는 실패가 아니다


def test_check_env_file_hygiene_warnings_and_tracked_fail(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"\xef\xbb\xbf" + b"SLACK_BOT_TOKEN=abc\n")
    os.chmod(env_file, 0o644)
    result = onboarding.check_env(env_file, env=_good_env())
    item = next(c for c in result["checks"] if c["key"] == ".env 파일")
    assert item["status"] == "warn" and "BOM" in item["detail"] and "권한" in item["detail"]


# ── --write-env-template ─────────────────────────────────────────────────────
def test_write_env_template_creates_0600_no_bom_and_refuses_overwrite(tmp_path):
    path = tmp_path / ".env"
    created = onboarding.write_env_template(path)
    assert created == path and path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf8")
    for key in ("SLACK_BOT_TOKEN=\n", "SLACK_CHANNEL=\n", "SHEET_ID=\n", "ALLOW_PAID_API=0", "DAILY_TOKENS=100000",
                "AUTO_REFRESH_SIGNALS=0", "ARCHIVE_ALL_ENABLED=0"):
        assert key in text
    before = raw
    with pytest.raises(onboarding.QuickUpdateError, match="이미 있습니다"):
        onboarding.write_env_template(path)
    with pytest.raises(onboarding.QuickUpdateError, match="덮어쓰기"):
        onboarding.write_env_template(path, force=True)
    assert path.read_bytes() == before
    # 템플릿만으로는 필수 항목이 비어 있어 점검이 실패한다
    result = onboarding.check_env(path, env={})
    assert result["ok"] is False


def test_first_run_ps1_exists_with_bom_and_crlf():
    path = REPO / "deploy" / "first-run.ps1"
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
    text = raw.decode("utf-8-sig")
    assert "--write-env-template" in text and "--init-env-check" in text and "notepad" in text
    assert "Start-Process notepad.exe $envPath -Wait" in text


# ── --update-card ────────────────────────────────────────────────────────────
def test_update_card_updates_existing_and_preserves_other_fields(tmp_path):
    out = tmp_path / "snaps"
    _write_snapshot(out, "cards.json", _cards_doc())
    result = onboarding.update_card(out, alias="카드A", spent="247990", target="270000", rate="0.05", cap="30000",
                                    deadline="2026-12-31", now=NOW)
    assert result["ok"] is True and result["created"] is False and result["alias"] == "카드A"
    assert result["spent"] == 247990 and result["target"] == 270000 and result["progress_pct"] == 91.8
    assert result["remaining_to_target"] == 22010 and result["observed_at"] == NOW.isoformat()
    path = out / "cards.json"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json.loads(path.read_text(encoding="utf8"))
    assert saved["as_of"] == NOW.isoformat()                 # 정확한 관측 시각
    assert saved["fixed_costs"] == _cards_doc()["fixed_costs"]
    assert saved["cards"][0]["spend"] == 247990 and saved["cards"][0]["deadline"] == "2026-12-31"
    assert saved["cards"][0]["cap"] == 30000
    assert result["verification"]["ok"] is True and "cards.json" in result["verification"]["checked"]
    # 갱신된 스냅샷이 통합 브리핑·주간 브리핑에 바로 반영된다(fresh as_of)
    digest = daily_digest.build_digest(NOW, cards_snapshot=saved)
    cards_sec = next(s for s in digest["sections"] if s["id"] == "cards")
    assert any("247,990원" in line for line in cards_sec["lines"])
    weekly = weekly_brief.build_weekly(NOW, cards_snapshot=saved)
    assert any("247,990원" in line for s in weekly["sections"] if s["id"] == "cards" for line in s["lines"])
    # 봇 카드 명령도 신선한 새 스냅샷을 보여준다
    router = bot_commands.BotRouter(tmp_path, {"DIGEST_SNAPSHOT_DIR": str(out)}, now_fn=lambda: NOW)
    reply = router.ask("카드", now=NOW)["reply"]
    assert "247,990원" in reply and "12/26 20:30" in reply


def test_update_card_adds_new_card_and_creates_snapshot(tmp_path):
    out = tmp_path / "snaps"
    result = onboarding.update_card(out, alias="신한  B.Big", spent="50,000", now=NOW)
    assert result["ok"] is True and result["created"] is True and result["alias"] == "신한 B.Big"
    saved = json.loads((out / "cards.json").read_text(encoding="utf8"))
    assert saved["cards"] == [{"name": "신한 B.Big", "spend": 50000}] and saved["fixed_costs"] == []
    assert saved["as_of"] == NOW.isoformat()
    assert result["target"] is None and result["progress_pct"] is None


def test_update_card_rejects_raw_card_numbers_and_pii_aliases(tmp_path):
    out = tmp_path / "snaps"
    luhn = "4242" + "4242" + "4242" + "4242"           # Luhn 통과 16자리(합성)
    spaced = " ".join(["4242"] * 4)
    phone = "010-" + "1234-" + "5678"
    for alias in (luhn, spaced, phone, "me@example.com", "카드 1234", "https://x.test", "****-1234", "  "):
        with pytest.raises(onboarding.QuickUpdateError):
            onboarding.update_card(out, alias=alias, spent=1000, now=NOW)
    assert not (out / "cards.json").exists()             # 거부된 입력은 아무것도 쓰지 않는다
    # 숫자·비율·날짜 입력 검증
    with pytest.raises(onboarding.QuickUpdateError, match="--spent"):
        onboarding.update_card(out, alias="카드A", spent="-5", now=NOW)
    with pytest.raises(onboarding.QuickUpdateError, match="--spent"):
        onboarding.update_card(out, alias="카드A", spent="많음", now=NOW)
    with pytest.raises(onboarding.QuickUpdateError, match="--rate"):
        onboarding.update_card(out, alias="카드A", spent=1000, rate="1.5", now=NOW)
    with pytest.raises(onboarding.QuickUpdateError, match="--deadline"):
        onboarding.update_card(out, alias="카드A", spent=1000, deadline="12/31", now=NOW)
    with pytest.raises(onboarding.QuickUpdateError, match="--target"):
        onboarding.update_card(out, alias="카드A", spent=1000, target="0", now=NOW)
    assert not (out / "cards.json").exists()


def test_update_card_corrupt_existing_is_not_touched(tmp_path):
    out = tmp_path / "snaps"
    bad = {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 100, "bogus": 1}], "fixed_costs": []}
    _write_snapshot(out, "cards.json", bad)
    before = (out / "cards.json").read_bytes()
    with pytest.raises(onboarding.QuickUpdateError, match="검증을 통과하지 못해"):
        onboarding.update_card(out, alias="카드A", spent=500, now=NOW)
    assert (out / "cards.json").read_bytes() == before


def test_update_card_updates_raw_cards_when_raw_dir_given(tmp_path):
    out = tmp_path / "snaps"
    raw_dir = tmp_path / "raw"
    _write_snapshot(raw_dir, "raw-cards.json", _cards_doc())
    result = onboarding.update_card(out, alias="카드A", spent=247990, target=270000, now=NOW, raw_dir=raw_dir)
    assert result["ok"] is True and result["raw_updated"] == str(raw_dir / "raw-cards.json")
    raw = json.loads((raw_dir / "raw-cards.json").read_text(encoding="utf8"))
    assert raw["cards"][0]["spend"] == 247990 and raw["as_of"] == NOW.isoformat()
    assert raw["fixed_costs"] == _cards_doc()["fixed_costs"]
    built = snapshots.validate_snapshots(out, now=NOW)
    assert built["ok"] is True


# ── --update-budget ──────────────────────────────────────────────────────────
def test_update_budget_rolls_to_today_from_state_and_validates(tmp_path):
    out = tmp_path / "snaps"
    _write_snapshot(out, "budget.json", {"day": "2026-12-28", "tokens": 16000, "limit_tokens": 19167,
                                         "usd": "0", "limit_usd": "1", "paused": False})
    state = tmp_path / "state" / "budget.json"
    _write_snapshot(state.parent, "budget.json", {"day": "2026-12-26", "tokens": 1200, "limit_tokens": 100000,
                                                  "usd": "0.10", "limit_usd": "1", "paused": False, "extra": 1})
    result = onboarding.update_budget(out, now=NOW, state_path=state, limit_tokens="50000")
    assert result["ok"] is True and result["day"] == "2026-12-26"
    saved = json.loads((out / "budget.json").read_text(encoding="utf8"))
    assert saved == {"day": "2026-12-26", "tokens": 1200, "limit_tokens": 50000, "usd": "0.10", "limit_usd": "1",
                     "paused": False}
    if os.name != "nt":
        assert stat.S_IMODE((out / "budget.json").stat().st_mode) == 0o600
    api = daily_digest.api_section(saved, None, today=NOW.date())
    assert not any("오늘이 아닙니다" in w for w in api["warnings"])
    assert any("1,200 / 50,000" in line for line in api["lines"])
    assert result["verification"]["ok"] is True
    # 명시 인자가 state 보다 우선하고, paused=1 도 받는다
    onboarding.update_budget(out, now=NOW, tokens="999", usd="0.5", paused=True, state_path=state)
    saved2 = json.loads((out / "budget.json").read_text(encoding="utf8"))
    assert saved2["tokens"] == 999 and saved2["usd"] == "0.5" and saved2["paused"] is True


def test_update_budget_rejects_bad_values_and_corrupt_existing(tmp_path):
    out = tmp_path / "snaps"
    with pytest.raises(onboarding.QuickUpdateError, match="--tokens"):
        onboarding.update_budget(out, now=NOW, tokens="-1", limit_tokens="1000", limit_usd="1")
    with pytest.raises(onboarding.QuickUpdateError, match="--day"):
        onboarding.update_budget(out, now=NOW, day="26/12/2026", limit_tokens="1000", limit_usd="1")
    # limit 이 없어 검증을 못 넘으면 쓰지 않는다
    with pytest.raises(onboarding.QuickUpdateError):
        onboarding.update_budget(out, now=NOW, tokens="10")
    assert not (out / "budget.json").exists()
    _write_snapshot(out, "budget.json", {"day": "2026-12-26", "tokens": 1, "limit_tokens": 10, "usd": "0",
                                         "limit_usd": "1", "bogus": True})
    before = (out / "budget.json").read_bytes()
    with pytest.raises(onboarding.QuickUpdateError, match="검증을 통과하지 못해"):
        onboarding.update_budget(out, now=NOW, tokens="5", limit_tokens="10", limit_usd="1")
    assert (out / "budget.json").read_bytes() == before


# ── CLI ──────────────────────────────────────────────────────────────────────
def _cli(args, cwd, extra_env=None):
    env = {k: v for k, v in os.environ.items() if k not in ("DIGEST_SNAPSHOT_DIR", "SLACK_BOT_TOKEN")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})
    env.update(extra_env or {})
    return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=cwd, capture_output=True, text=True,
                          timeout=60, env=env)


def test_cli_init_env_check_and_template_flow(tmp_path):
    proc = _cli(["--init-env-check", "--env-file", str(tmp_path / ".env")], tmp_path)
    assert proc.returncode == 1 and "지금 할 일:" in proc.stdout and "SLACK_BOT_TOKEN" in proc.stdout
    assert "--write-env-template" in proc.stdout
    proc2 = _cli(["--write-env-template", "--env-file", str(tmp_path / ".env")], tmp_path)
    assert proc2.returncode == 0 and "템플릿 생성" in proc2.stdout
    assert (tmp_path / ".env").is_file()
    proc3 = _cli(["--write-env-template", "--env-file", str(tmp_path / ".env")], tmp_path)
    assert proc3.returncode == 2 and "이미 있습니다" in (proc3.stderr + proc3.stdout)
    # 값을 채운 .env → 통과(비밀값은 출력에 없다)
    lines = (tmp_path / ".env").read_text(encoding="utf8").splitlines()
    filled = []
    for line in lines:
        if line.startswith("SLACK_BOT_TOKEN="):
            filled.append(f"SLACK_BOT_TOKEN={FAKE_BOT_TOKEN}")
        elif line.startswith("SLACK_CHANNEL="):
            filled.append("SLACK_CHANNEL=C0AAA11111")
        elif line.startswith("SHEET_ID="):
            filled.append("SHEET_ID=sheet_abc123")
        else:
            filled.append(line)
    (tmp_path / ".env").write_text("\n".join(filled) + "\n", encoding="utf8")
    proc4 = _cli(["--init-env-check", "--env-file", str(tmp_path / ".env")], tmp_path)
    assert proc4.returncode == 0, proc4.stdout
    assert FAKE_BOT_TOKEN not in proc4.stdout and FAKE_BOT_TOKEN not in proc4.stderr


def test_cli_update_card_and_budget_then_validate_snapshots(tmp_path):
    out = tmp_path / "snaps"
    now = _iso(NOW)
    proc = _cli(["--update-card", "--card-alias", "신한 B.Big", "--spent", "247990", "--target", "270000",
                 "--quick-out", str(out), "--quick-now", now], tmp_path)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "신한 B.Big" in proc.stdout and "남은 실적 22,010원" in proc.stdout and "바로 검증: 통과" in proc.stdout
    saved = json.loads((out / "cards.json").read_text(encoding="utf8"))
    assert saved["as_of"] == now and saved["cards"][0]["spend"] == 247990
    proc_b = _cli(["--update-budget", "--tokens", "1200", "--limit-tokens", "100000", "--limit-usd", "1",
                   "--quick-out", str(out), "--quick-now", now], tmp_path)
    assert proc_b.returncode == 0, proc_b.stderr + proc_b.stdout
    proc_v = _cli(["--validate-snapshots", str(out), "--snapshots-now", now], tmp_path)
    assert proc_v.returncode == 0 and "통과" in proc_v.stdout
    assert "cards.json" in proc_v.stdout and "budget.json" in proc_v.stdout
    # 카드번호(원본)는 거부하고 파일을 만들지 않는다
    bad = "4242" + "4242" + "4242" + "4242"
    proc_bad = _cli(["--update-card", "--card-alias", bad, "--spent", "1000", "--quick-out", str(tmp_path / "x")],
                    tmp_path)
    assert proc_bad.returncode == 2 and "카드번호" in proc_bad.stderr
    assert not (tmp_path / "x" / "cards.json").exists()
    proc_missing = _cli(["--update-card", "--spent", "1000"], tmp_path)
    assert proc_missing.returncode == 2 and "--card-alias" in proc_missing.stderr
