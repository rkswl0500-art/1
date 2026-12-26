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

from debate import archive, bot_commands, daily_digest, onboarding, snapshots, weekly_brief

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
        "ARCHIVE_ALL_ENABLED": "0", "BOT_COMMANDS_ENABLED": "0", "JARVIS_ROLE": "pc",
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
    # 다른 항목(고정비)은 옛 관측 시각(= 옛 as_of)을 그대로 유지 — 한 장 갱신이 다른 항목을 최신으로 만들지 않는다
    assert saved["fixed_costs"] == [{**_cards_doc()["fixed_costs"][0],
                                     "observed_at": _cards_doc()["as_of"]}]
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
    assert saved["cards"] == [{"name": "신한 B.Big", "spend": 50000, "observed_at": NOW.isoformat()}]
    assert saved["fixed_costs"] == []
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
    assert raw["fixed_costs"] == [{**_cards_doc()["fixed_costs"][0], "observed_at": _cards_doc()["as_of"]}]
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
    proc_b = _cli(["--update-budget", "--tokens", "1200", "--usd", "0", "--limit-tokens", "100000",
                   "--limit-usd", "1", "--paused", "0", "--quick-out", str(out), "--quick-now", now], tmp_path)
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


# ── v25 리뷰 1 보강 (아스트라 5건) ────────────────────────────────────────────────
def test_card_update_keeps_other_cards_and_fixed_costs_observed_time_frozen(tmp_path):
    out = tmp_path / "snaps"
    old_as_of = _iso(NOW - timedelta(days=5))
    doc = {"as_of": old_as_of,
           "cards": [{"name": "카드A", "spend": 100000, "target": 200000},
                     {"name": "카드B", "spend": 300000, "target": 400000}],
           "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-28", "autopay": True}]}
    _write_snapshot(out, "cards.json", doc)
    result = onboarding.update_card(out, alias="카드A", spent=150000, now=NOW)
    saved = json.loads((out / "cards.json").read_text(encoding="utf8"))
    assert saved["as_of"] == NOW.isoformat()                                   # 파일 쓰기 시각
    by_name = {c["name"]: c for c in saved["cards"]}
    assert by_name["카드A"]["observed_at"] == NOW.isoformat()                   # 갱신한 카드만 지금
    assert by_name["카드B"]["observed_at"] == old_as_of                        # 5일 전 관측 그대로
    assert saved["fixed_costs"][0]["observed_at"] == old_as_of
    assert result["observed_at"] == NOW.isoformat() and result["snapshot_as_of"] == NOW.isoformat()
    # 요약·브리핑: B 와 고정비는 관측 오래됨으로 경고, A 는 신선
    summary = daily_digest.card_summary(saved, NOW)
    cards = {c["name"]: c for c in summary["cards"]}
    assert cards["카드A"]["observed_stale"] is False and cards["카드B"]["observed_stale"] is True
    assert summary["fixed_costs"][0]["observed_stale"] is True
    assert any("카드B 관측 시각" in w for w in summary["warnings"])
    assert any("고정비 통신요금 관측 시각" in w for w in summary["warnings"])
    lines = daily_digest._card_lines(summary)
    assert any(line.startswith("⚠ [관측 오래됨") and "카드B" in line for line in lines)
    assert any("카드A" in line and "관측 오래됨" not in line for line in lines)
    digest = daily_digest.build_digest(NOW, cards_snapshot=saved)
    assert any("카드B 관측 시각" in w for w in digest["warnings"])
    # 능동 알림용 카드 스냅샷은 관측 오래된 카드B·고정비를 빼고 카드A 만 남긴다
    from debate.jarvis import Daemon, Demo

    class _Clock:
        def __call__(self):
            return NOW

    root = tmp_path / "d"
    (root / "state" / "snapshots").mkdir(parents=True)
    (root / "state" / "snapshots" / "cards.json").write_text(json.dumps(saved, ensure_ascii=False), encoding="utf8")

    class _W:
        async def post(self, *a, **k):
            return {"ok": True}

    app = Daemon(root, _W(), Demo(), {"ALLOW_PAID_API": "0", "DIGEST_SNAPSHOT_DIR": str(root / "state" / "snapshots")},
                 True, clock=_Clock())
    fresh_cards = app._proactive_cards(NOW)
    assert [c["name"] for c in fresh_cards["cards"]] == ["카드A"] and fresh_cards["fixed_costs"] == []
    assert "관측 오래된 항목 제외" in (app.proactive_last_error or "")


def test_budget_update_requires_same_day_usage_and_all_fields(tmp_path):
    out = tmp_path / "snaps"
    state = tmp_path / "state" / "budget.json"
    # 어제 사용량이 든 state → 오늘 날짜로 옮기지 않는다
    _write_snapshot(state.parent, "budget.json", {"day": "2026-12-25", "tokens": 5000, "usd": "0.50",
                                                  "limit_tokens": 100000, "limit_usd": "1", "paused": False})
    with pytest.raises(onboarding.QuickUpdateError, match="없습니다"):
        onboarding.update_budget(out, now=NOW, state_path=state, limit_tokens="100000", limit_usd="1")
    assert not (out / "budget.json").exists()
    # 한도만 주고 사용량·중지 없이 저장하지 않는다
    with pytest.raises(onboarding.QuickUpdateError, match="--tokens"):
        onboarding.update_budget(out, now=NOW, limit_tokens="100000", limit_usd="1", paused=False)
    with pytest.raises(onboarding.QuickUpdateError, match="--paused"):
        onboarding.update_budget(out, now=NOW, tokens="100", usd="0", limit_tokens="100000", limit_usd="1")
    with pytest.raises(onboarding.QuickUpdateError, match="--paused"):
        onboarding.update_budget(out, now=NOW, tokens="100", usd="0", limit_tokens="100000", limit_usd="1",
                                 paused="0")                                    # bool 가 아니면 거부
    # 어제 state 를 쓰면서 명시값을 다 주면: state 는 무시하고 명시값으로 저장(사용량을 옮기지 않음)
    res = onboarding.update_budget(out, now=NOW, state_path=state, tokens="0", usd="0", limit_tokens="100000",
                                   limit_usd="1", paused=False)
    assert res["budget"]["day"] == "2026-12-26" and res["budget"]["tokens"] == 0
    assert "날짜" in (res["state_note"] or "") and "옮기지 않았습니다" in res["state_note"]
    # 같은 날 state 는 그대로 채워 쓴다
    _write_snapshot(state.parent, "budget.json", {"day": "2026-12-26", "tokens": 700, "usd": "0.05",
                                                  "limit_tokens": 100000, "limit_usd": "1", "paused": True})
    res2 = onboarding.update_budget(out, now=NOW, state_path=state, limit_tokens="50000")
    assert res2["budget"]["tokens"] == 700 and res2["budget"]["paused"] is True
    assert res2["budget"]["limit_tokens"] == 50000 and res2["state_note"] is None


def test_target_channel_error_does_not_echo_value_and_denylist_applies_to_alias(tmp_path):
    leaked = "xoxb-" + "S" * 10 + "E" * 10
    with pytest.raises(ValueError) as excinfo:
        archive.parse_target_channels("C0AAA11111," + leaked)
    assert leaked[:12] not in str(excinfo.value) and "xoxb" not in str(excinfo.value)
    res = onboarding.check_env(tmp_path / ".env", env=_good_env(SLACK_TARGET_CHANNELS=leaked))
    assert leaked[:12] not in onboarding.render_env_check(res) and leaked[:12] not in json.dumps(res, ensure_ascii=False)
    # 카드 별칭에도 JARVIS_PII_DENYLIST 적용
    with pytest.raises(onboarding.QuickUpdateError, match="금지어"):
        onboarding.update_card(tmp_path / "s", alias="비밀카드", spent=1000, now=NOW,
                               env={"JARVIS_PII_DENYLIST": "비밀카드"})
    assert not (tmp_path / "s" / "cards.json").exists()


def test_update_card_validates_all_targets_before_writing_and_dry_run_writes_nothing(tmp_path):
    out = tmp_path / "snaps"
    raw_dir = tmp_path / "raw"
    _write_snapshot(out, "cards.json", {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 100}],
                                        "fixed_costs": []})
    before = (out / "cards.json").read_bytes()
    # raw-cards.json 이 깨져 있으면 cards.json 도 교체하지 않는다(부분 저장 금지)
    raw_dir.mkdir(parents=True)
    (raw_dir / "raw-cards.json").write_text("{broken json", encoding="utf8")
    with pytest.raises(onboarding.QuickUpdateError, match="raw-cards.json"):
        onboarding.update_card(out, alias="카드A", spent=500, now=NOW, raw_dir=raw_dir)
    assert (out / "cards.json").read_bytes() == before
    # dry_run → 어떤 파일도 쓰지 않는다
    res = onboarding.update_card(out, alias="카드A", spent=900, now=NOW, dry_run=True)
    assert res["dry_run"] is True and res["written"] == [] and res["spent"] == 900
    assert (out / "cards.json").read_bytes() == before
    out2 = tmp_path / "fresh"
    res2 = onboarding.update_card(out2, alias="카드A", spent=900, now=NOW, dry_run=True)
    assert not (out2 / "cards.json").exists() and res2["spent"] == 900
    # CLI --dry-run 도 저장하지 않는다
    proc = _cli(["--update-card", "--card-alias", "카드A", "--spent", "1234", "--quick-out", str(tmp_path / "cli"),
                 "--quick-now", _iso(NOW), "--dry-run"], tmp_path)
    assert proc.returncode == 0 and "드라이런" in proc.stdout
    assert not (tmp_path / "cli" / "cards.json").exists()


def test_check_env_rejects_non_numeric_rates_and_missing_role(tmp_path):
    bad = _good_env(RATES='{"model-x":["a","b"]}', JARVIS_ROLE="")
    res = onboarding.check_env(tmp_path / ".env", env=bad)
    failed = {c["key"] for c in res["checks"] if c["status"] == "fail"}
    assert {"RATES", "JARVIS_ROLE"} <= failed
    assert "JARVIS_ROLE=pc" in "\n".join(res["steps"])
    ok = onboarding.check_env(tmp_path / ".env", env=_good_env(JARVIS_ROLE="pc"))
    assert ok["ok"] is True
    bad_role = onboarding.check_env(tmp_path / ".env", env=_good_env(JARVIS_ROLE="robot"))
    assert next(c for c in bad_role["checks"] if c["key"] == "JARVIS_ROLE")["status"] == "fail"
    # 템플릿에는 JARVIS_ROLE=pc 와 숫자 RATES 가 들어 있고, 빈 환경이면 여전히 필수 키 때문에 실패한다
    tpl = onboarding.env_template_text()
    assert "JARVIS_ROLE=pc" in tpl and 'RATES=\'{"gemini-free/gemini-3.6-flash":[0,0]}\'' in tpl


def test_first_run_ps1_has_no_v26_refs_and_separates_registration():
    raw = (REPO / "deploy" / "first-run.ps1").read_bytes()
    text = raw.decode("utf-8-sig")
    # v26 부터는 --replay-v26·TONIGHT-START.md 가 실제로 존재한다(v25 리뷰 권장에 따른 교체)
    assert "--replay-v26" in text and "TONIGHT-START.md" in text
    assert "--replay-v22" not in text
    assert "운영자 승인" in text and "register.ps1" in text
    assert not any(line.strip().startswith("Write-Host \"  ") and line.strip().endswith("(작업 등록)\"")
                   for line in text.splitlines())


# ── v25 리뷰 2 보강 (아스트라 4건) ────────────────────────────────────────────────
def test_sanitize_cards_preserves_observed_at(tmp_path):
    old = _iso(NOW - timedelta(days=5))
    raw = {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 100, "observed_at": _iso(NOW)},
                                          {"name": "카드B", "spend": 200, "observed_at": old}],
           "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-28", "autopay": True,
                            "observed_at": old}]}
    out, dropped = snapshots.sanitize_cards(raw)
    assert out["cards"][0]["observed_at"] == _iso(NOW) and out["cards"][1]["observed_at"] == old
    assert out["fixed_costs"][0]["observed_at"] == old and dropped == []
    # 재빌드(raw → 스냅샷) 후에도 카드B·고정비는 여전히 오래됨
    summary = daily_digest.card_summary(out, NOW)
    cards = {c["name"]: c for c in summary["cards"]}
    assert cards["카드A"]["observed_stale"] is False and cards["카드B"]["observed_stale"] is True
    assert summary["fixed_costs"][0]["observed_stale"] is True
    # observed_at 형식이 틀리면 스냅샷 검증이 거부
    bad = {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 1, "observed_at": "어제"}], "fixed_costs": []}
    with pytest.raises(snapshots.SnapshotError, match="observed_at"):
        snapshots.validate_cards(bad, now=NOW)


def test_common_freshness_rejects_missing_or_future_and_excludes_from_totals_and_proactive():
    from debate import proactive

    # as_of 도 observed_at 도 없음 → 관측 시각 없음 → 신선하지 않음(최신으로 처리하지 않는다)
    no_ts = {"cards": [{"name": "카드A", "spend": 100000, "target": 200000}], "fixed_costs": []}
    s1 = daily_digest.card_summary(no_ts, NOW)
    assert s1["cards"][0]["observed_stale"] is True and s1["cards"][0]["stale_reason"] == "관측 시각 없음"
    assert s1["totals"]["spend"] == 0 and s1["totals"]["stale_excluded"] == 1
    assert any("관측 시각 없음" in w for w in s1["warnings"])
    # 미래 관측 시각 → 신선하지 않음
    future = {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 100000, "observed_at": _iso(NOW + timedelta(hours=2))}],
              "fixed_costs": []}
    s2 = daily_digest.card_summary(future, NOW)
    assert s2["cards"][0]["observed_stale"] is True and s2["cards"][0]["stale_reason"] == "미래 관측 시각"
    assert s2["totals"]["spend"] == 0
    # 신선+오래된 혼합: 합계에는 신선한 금액만
    mix = {"as_of": _iso(NOW), "cards": [
        {"name": "카드A", "spend": 150000, "target": 500000, "deadline": "2026-12-28", "observed_at": _iso(NOW)},
        {"name": "카드B", "spend": 300000, "target": 400000, "deadline": "2026-12-28",
         "observed_at": _iso(NOW - timedelta(days=5))}],
        "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-29", "autopay": True,
                         "observed_at": _iso(NOW - timedelta(days=5))}]}
    s3 = daily_digest.card_summary(mix, NOW)
    assert s3["totals"]["spend"] == 150000 and s3["totals"]["stale_excluded"] == 1
    assert s3["totals"]["fixed_cost_total"] == 0
    # proactive.evaluate 직접 호출: 오래된 카드B·고정비 트리거는 나오지 않고 카드A 만 나온다
    triggers = proactive.evaluate(NOW, cards_snapshot=mix)
    trig_ids = " ".join(t["id"] + " " + t.get("text", "") for t in triggers)
    assert "카드A" in trig_ids and "카드B" not in trig_ids and "통신요금" not in trig_ids
    # 전부 오래됐으면 카드·고정비 트리거 0
    none_fresh = proactive.evaluate(NOW, cards_snapshot=no_ts)
    assert none_fresh == []
    # fresh_cards_snapshot 은 신선한 항목만 남긴다
    pruned = daily_digest.fresh_cards_snapshot(mix, NOW)
    assert [c["name"] for c in pruned["cards"]] == ["카드A"] and pruned["fixed_costs"] == []
    assert daily_digest.fresh_cards_snapshot(no_ts, NOW) is None


def test_update_card_refuses_before_writing_when_other_snapshot_is_corrupt(tmp_path):
    out = tmp_path / "snaps"
    _write_snapshot(out, "cards.json", {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 100}],
                                        "fixed_costs": []})
    _write_snapshot(out, "budget.json", {"day": "2026-12-26", "tokens": -5, "limit_tokens": 10, "usd": "0",
                                         "limit_usd": "1", "paused": False, "bogus": 1})   # 깨진 기존 스냅샷
    before = (out / "cards.json").read_bytes()
    with pytest.raises(onboarding.QuickUpdateError, match="기존 스냅샷 검증 실패"):
        onboarding.update_card(out, alias="카드A", spent=500, now=NOW)
    assert (out / "cards.json").read_bytes() == before
    # 직접 dry_run 도 같은 사전 검증에서 멈춘다
    with pytest.raises(onboarding.QuickUpdateError, match="기존 스냅샷 검증 실패"):
        onboarding.update_card(out, alias="카드A", spent=500, now=NOW, dry_run=True)
    assert (out / "cards.json").read_bytes() == before


def test_check_env_rates_rejects_infinity_and_allows_empty_object(tmp_path):
    inf = onboarding.check_env(tmp_path / ".env", env=_good_env(RATES='{"m":[Infinity, 0]}'))
    assert next(c for c in inf["checks"] if c["key"] == "RATES")["status"] == "fail"
    nan = onboarding.check_env(tmp_path / ".env", env=_good_env(RATES='{"m":[NaN, 0]}'))
    assert next(c for c in nan["checks"] if c["key"] == "RATES")["status"] == "fail"
    empty = onboarding.check_env(tmp_path / ".env", env=_good_env(RATES="{}"))
    assert empty["ok"] is True and next(c for c in empty["checks"] if c["key"] == "RATES")["status"] == "ok"


# ── v25 리뷰 3 보강 (아스트라 2건) ────────────────────────────────────────────────
def test_update_card_refuses_when_existing_items_have_no_observation_time(tmp_path):
    # as_of 도 observed_at 도 없는 기존 스냅샷 — 갱신하면 다른 카드·고정비가 '지금' 관측으로 둔갑한다 → 거부
    out = tmp_path / "snaps"
    _write_snapshot(out, "cards.json", {"cards": [
        {"name": "카드A", "spend": 100000, "target": 200000},
        {"name": "카드B", "spend": 300000, "target": 400000}],
        "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-28", "autopay": True}]})
    before = (out / "cards.json").read_bytes()
    with pytest.raises(onboarding.QuickUpdateError, match="최신성을 확인할 수 없는 기존 항목"):
        onboarding.update_card(out, alias="카드A", spent=150000, now=NOW)
    assert (out / "cards.json").read_bytes() == before
    # 카드A 만 있고 다른 항목이 없으면(관측 시각 없이도) 갱신 가능 — 다른 항목을 최신으로 바꾸지 않으므로
    only = tmp_path / "only"
    _write_snapshot(only, "cards.json", {"cards": [{"name": "카드A", "spend": 100000}], "fixed_costs": []})
    res = onboarding.update_card(only, alias="카드A", spent=150000, now=NOW)
    saved = json.loads((only / "cards.json").read_text(encoding="utf8"))
    assert saved["cards"][0]["observed_at"] == NOW.isoformat() and res["spent"] == 150000
    # as_of 가 있는 옛 스냅샷은 그 as_of 로 고정해 갱신할 수 있다
    old = tmp_path / "old"
    _write_snapshot(old, "cards.json", {"as_of": _iso(NOW - timedelta(days=5)),
                                        "cards": [{"name": "카드A", "spend": 1}, {"name": "카드B", "spend": 2}],
                                        "fixed_costs": []})
    onboarding.update_card(old, alias="카드A", spent=10, now=NOW)
    saved_old = json.loads((old / "cards.json").read_text(encoding="utf8"))
    by_name = {c["name"]: c for c in saved_old["cards"]}
    assert by_name["카드B"]["observed_at"] == _iso(NOW - timedelta(days=5))


def test_briefing_and_dashboard_distinguish_stale_totals_and_items(tmp_path):
    from debate import status_page

    old = _iso(NOW - timedelta(days=5))
    mix = {"as_of": _iso(NOW), "cards": [
        {"name": "카드A", "spend": 150000, "target": 500000, "observed_at": _iso(NOW)},
        {"name": "카드B", "spend": 300000, "target": 400000, "observed_at": old}],
        "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-27", "autopay": False,
                         "observed_at": old}]}
    lines = daily_digest._card_lines(daily_digest.card_summary(mix, NOW))
    totals_line = [ln for ln in lines if "합계" in ln][0]
    assert totals_line.startswith("부분 합계(신선한 항목만)") and "150,000원" in totals_line
    assert "관측 오래된 항목 제외(카드 1개 · 고정비 1개, 확인 불가)" in totals_line
    assert any("⚠ [관측 오래됨" in ln and "카드B" in ln for ln in lines)
    assert any("통신요금" in ln and "관측 오래됨" in ln for ln in lines)
    # 전부 오래됨 → '합계 0원'이 아니라 확인 불가로 표시
    all_old = {"as_of": old, "cards": [{"name": "카드A", "spend": 150000}], "fixed_costs": []}
    lines2 = daily_digest._card_lines(daily_digest.card_summary(all_old, NOW))
    total2 = [ln for ln in lines2 if "합계" in ln][0]
    assert "확인 불가" in total2 and "0원" not in total2
    # 대시보드도 오래된 항목을 일반 실적처럼 보여 주지 않는다
    model = status_page.collect_status(NOW, tmp_path, {"ALLOW_PAID_API": "0"}, cards_snapshot=mix)
    html_text = status_page.render_html(model)
    assert "⚠ 관측 오래됨" in html_text and "카드B" in html_text
    assert "⚠ 관측 오래됨(확인 불가)" in html_text and "관측 오래된 항목(카드 1 · 고정비 1)은 '확인 불가'로 표시" in html_text


# ── v25 리뷰 4 보강 (아스트라 2건 · 경계) ─────────────────────────────────────────
def test_fixed_cost_with_same_alias_as_card_is_not_treated_as_updated(tmp_path):
    out = tmp_path / "snaps"
    old = _iso(NOW - timedelta(days=5))
    _write_snapshot(out, "cards.json", {"as_of": old, "cards": [{"name": "신한 B.Big", "spend": 100, "target": 900}],
                                        "fixed_costs": [{"name": "신한 B.Big", "amount": 55000, "due": "2026-12-28",
                                                         "autopay": True}]})
    onboarding.update_card(out, alias="신한 B.Big", spent=500, now=NOW)
    saved = json.loads((out / "cards.json").read_text(encoding="utf8"))
    assert saved["cards"][0]["observed_at"] == NOW.isoformat()
    assert saved["fixed_costs"][0]["observed_at"] == old              # 같은 이름이어도 고정비는 갱신 대상이 아니다
    summary = daily_digest.card_summary(saved, NOW)
    assert summary["cards"][0]["observed_stale"] is False
    assert summary["fixed_costs"][0]["observed_stale"] is True and summary["totals"]["fixed_cost_total"] == 0
    assert any("고정비 신한 B.Big 관측 시각" in w for w in summary["warnings"])


def test_duplicate_card_aliases_refused_and_raw_never_borrows_other_as_of(tmp_path):
    out = tmp_path / "snaps"
    old = _iso(NOW - timedelta(days=5))
    _write_snapshot(out, "cards.json", {"as_of": old, "cards": [
        {"name": "카드A", "spend": 100}, {"name": "카드A", "spend": 200}], "fixed_costs": []})
    before = (out / "cards.json").read_bytes()
    with pytest.raises(onboarding.QuickUpdateError, match="같은 이름의 카드가 여러 개"):
        onboarding.update_card(out, alias="카드A", spent=500, now=NOW)
    assert (out / "cards.json").read_bytes() == before
    # raw-cards.json 에 as_of 가 없으면 cards.json 의 옛 as_of 를 빌려 쓰지 않고, 다른 항목이 있으면 거부한다
    out2 = tmp_path / "snaps2"
    raw = tmp_path / "raw"
    _write_snapshot(out2, "cards.json", {"as_of": old, "cards": [{"name": "카드A", "spend": 1}, {"name": "카드B", "spend": 2}],
                                         "fixed_costs": []})
    _write_snapshot(raw, "raw-cards.json", {"cards": [{"name": "카드A", "spend": 1},
                                                      {"name": "카드B", "spend": 2}]})   # as_of·observed_at 없음
    before2 = (out2 / "cards.json").read_bytes()
    with pytest.raises(onboarding.QuickUpdateError, match="raw-cards.json"):
        onboarding.update_card(out2, alias="카드A", spent=500, now=NOW, raw_dir=raw)
    assert (out2 / "cards.json").read_bytes() == before2
    # raw 에 자기 as_of 가 있으면 그 관측 시각으로 고정해 갱신된다
    raw3 = tmp_path / "raw3"
    _write_snapshot(out2, "cards.json", {"as_of": old, "cards": [{"name": "카드A", "spend": 1}, {"name": "카드B", "spend": 2}],
                                         "fixed_costs": []})
    _write_snapshot(raw3, "raw-cards.json", {"as_of": old, "cards": [{"name": "카드A", "spend": 1},
                                                                     {"name": "카드B", "spend": 2}]})
    res = onboarding.update_card(out2, alias="카드A", spent=500, now=NOW, raw_dir=raw3)
    raw_saved = json.loads((raw3 / "raw-cards.json").read_text(encoding="utf8"))
    raw_cards = {c["name"]: c for c in raw_saved["cards"]}
    assert raw_cards["카드A"]["observed_at"] == NOW.isoformat() and raw_cards["카드B"]["observed_at"] == old
    assert res["raw_updated"] == str(raw3 / "raw-cards.json")


def test_stale_fixed_only_totals_are_marked_partial_or_unconfirmed(tmp_path):
    old = _iso(NOW - timedelta(days=5))
    snap = {"as_of": _iso(NOW), "cards": [{"name": "카드A", "spend": 100000, "observed_at": _iso(NOW)}],
            "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-28", "autopay": True,
                             "observed_at": old}]}
    s = daily_digest.card_summary(snap, NOW)
    assert s["totals"]["stale_excluded"] == 0 and s["totals"]["stale_fixed_excluded"] == 1
    assert s["totals"]["fixed_cost_total"] == 0 and s["totals"]["spend"] == 100000
    line = [ln for ln in daily_digest._card_lines(s) if "합계" in ln][0]
    assert line.startswith("부분 합계(신선한 항목만)") and "관측 오래된 항목 제외(카드 0개 · 고정비 1개, 확인 불가)" in line
    # 카드도 없고 고정비만 오래됐으면 '합계 0원'이 아니라 확인 불가
    only_fixed = {"as_of": _iso(NOW), "cards": [],
                  "fixed_costs": [{"name": "통신요금", "amount": 55000, "due": "2026-12-28", "autopay": True,
                                   "observed_at": old}]}
    s2 = daily_digest.card_summary(only_fixed, NOW)
    assert s2["totals"]["stale_fixed_excluded"] == 1 and s2["totals"]["fixed_cost_total"] == 0
    line2 = [ln for ln in daily_digest._card_lines(s2) if "합계" in ln][0]
    assert "확인 불가" in line2 and "0원" not in line2 and "고정비 1개" in line2
