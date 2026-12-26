"""v28 — 자연어 한국어 라우터 · 확인 게이트 제안 · 세션 문맥 테스트 (로컬 · 외부 호출 0)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from debate import assistant_router as router
from debate import bot_commands as bot
from debate import signals

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 26, 17, 0, tzinfo=KST)          # 토요일 17:00
REPO = Path(__file__).resolve().parents[1]


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"summary": summary, "start": {"dateTime": _iso(start)},
            "end": {"dateTime": _iso(start + timedelta(hours=hours))}}


def _calendar(now=NOW):
    day = (now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)   # 일요일 데이 로깅
    night = (now + timedelta(days=2)).replace(hour=8, minute=0, second=0, microsecond=0)  # 월요일 나이트 08:00 로깅
    return [_row("데이", day, 12), _row("나이트", night, 24),
            _row("일정", (now + timedelta(days=1)).replace(hour=15), 1)]


def _cards(now=NOW):
    return {"as_of": _iso(now),
            "cards": [{"name": "신한 B.Big", "spend": 247990, "target": 270000, "rate": 0.05, "cap": 30000,
                       "deadline": (now + timedelta(days=2)).date().isoformat()}],
            "fixed_costs": []}


def _signal_snapshot(now=NOW):
    observed = now - timedelta(hours=1)
    raw = [{"type": "fx", "pair": "USD/KRW", "value": 1462.5, "observed_at": _iso(observed),
            "source": "예시 출처", "url": "https://example.com/fx/usd"},
           {"type": "news", "title": "반도체 수출통제 새 규정", "url": "https://example.com/news/1",
            "published_at": _iso(observed), "observed_at": _iso(observed), "source": "예시 피드"}]
    return signals.build_snapshot([("fixture", raw)], now=now, env={})


def make_root(tmp_path):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "calendar.json").write_text(json.dumps(_calendar()), encoding="utf8")
    (snap / "cards.json").write_text(json.dumps(_cards()), encoding="utf8")
    (snap / "signals.json").write_text(json.dumps(_signal_snapshot()), encoding="utf8")
    return root


def _files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def test_natural_language_intents_shifts_cards_signals_status(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}

    r = router.chat("이번 주 출근 언제야?", root=root, env=env, now=NOW)
    assert r["matched"] and r["intent"] == "shifts" and "이번 주 근무" in r["reply"] and "나이트" in r["reply"]
    r = router.chat("다음 나이트 언제?", root=root, env=env, now=NOW)
    assert r["intent"] == "shifts" and "다음 나이트" in r["reply"] and "20:00" in r["reply"]
    r = router.chat("내일 뭐 있어?", root=root, env=env, now=NOW)
    assert r["intent"] == "shifts" and "내일(" in r["reply"] and "데이" in r["reply"] and "15:00" in r["reply"]
    r = router.chat("신한카드 얼마나 더 써야 해?", root=root, env=env, now=NOW)
    assert r["intent"] == "cards" and "신한 B.Big" in r["reply"] and "남은 실적" in r["reply"]
    r = router.chat("캐시백 현황", root=root, env=env, now=NOW)
    assert r["intent"] == "cards" and "신한 B.Big" in r["reply"]
    r = router.chat("반도체 뉴스 있어?", root=root, env=env, now=NOW)
    assert r["intent"] == "signals" and "반도체 수출통제" in r["reply"]
    r = router.chat("환율 어때?", root=root, env=env, now=NOW)
    assert r["intent"] == "signals" and ("USD" in r["reply"] or "환율" in r["reply"])
    r = router.chat("엔화 지금 얼마야?", root=root, env=env, now=NOW)
    assert r["intent"] == "signals" and "엔화" not in r["reply"] or "요청하신 항목" in r["reply"]
    r = router.chat("지금 상태 어때?", root=root, env=env, now=NOW)
    assert r["intent"] == "status" and "자비스 상태" in r["reply"]
    r = router.chat("오늘 요약", root=root, env=env, now=NOW)
    assert r["intent"] == "briefing" and r["reply"]
    r = router.chat("도와줘", root=root, env=env, now=NOW)
    assert r["intent"] == "help" and "이렇게 물어보세요" in r["reply"]
    r = router.chat("qwerty 아무 말", root=root, env=env, now=NOW)
    assert r["matched"] is False and "잘 알아듣지 못했어요" in r["reply"]
    # 읽기 전용 질문은 파일을 쓰지 않는다
    assert _files(root) == {"state/snapshots/calendar.json", "state/snapshots/cards.json",
                            "state/snapshots/signals.json"}


def test_memory_remember_and_recall_through_chat(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    r = router.chat("기억해둬: 나이트는 실제 20시 출근", root=root, env=env, now=NOW)
    assert r["intent"] == "remember" and r["ok"] and "기억해 둘게요" in r["reply"]
    assert "[근무 리듬]" in r["reply"]
    r = router.chat("기억해둬: 일요일 저녁에는 장을 미리 본다", root=root, env=env, now=NOW)
    assert "[사실]" in r["reply"] or "[선호]" in r["reply"]
    r = router.chat("내가 뭐 기억하라고 했지?", root=root, env=env, now=NOW)
    assert r["intent"] == "memory_recall" and "나이트는 실제 20시 출근" in r["reply"]
    assert "일요일 저녁에는 장을 미리 본다" in r["reply"]
    # PII 는 저장 거부 + 값 미노출
    card = " ".join(["4111"] * 4)
    r = router.chat("기억해둬: 카드 " + card, root=root, env=env, now=NOW)
    assert r["intent"] == "remember" and r["ok"] is False and "4111" not in r["reply"]
    # 기억 파일 0600 (POSIX 실측 · Windows skipped)
    mem = root / "state" / "memory.jsonl"
    if os.name != "nt":
        assert stat.S_IMODE(mem.stat().st_mode) == 0o600
    assert card.split()[0] not in mem.read_text(encoding="utf8")


def test_action_proposals_are_confirmation_gated_and_never_executed(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    r = router.chat("내일 브리핑 미리 보내", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert r["intent"] == "proposal" and p["action"] == "briefing_preview"
    assert p["requires_approval"] is True and p["executed"] is False and p["status"] == "pending_approval"
    assert p["proposal_id"].startswith("prop-") and "--digest --dry-run --digest-now" in p["command"]
    assert "2026-12-27T07:00:00+09:00" in p["command"]
    assert "바로 실행하지 않았어요" in r["reply"] and "실행 안 함" in r["reply"]

    r = router.chat("신한카드 실적 갱신해", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["action"] == "card_update" and p["executed"] is False and p["requires_approval"] is True
    assert '--card-alias "신한 B.Big" --spent 247990 --target 270000' in p["command"]
    assert p["missing_inputs"] in (None, [])

    r = router.chat("알림 잠시 꺼줘", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["action"] == "snooze_alerts" and p["executed"] is False and p["minutes"] == 60
    assert "--remember \"알림 일시중지 60분\" --tag shift --ttl-hours 1.0" in p["command"]
    r = router.chat("알림 2시간 꺼줘", root=root, env=env, now=NOW)
    assert r["proposal"]["minutes"] == 120

    # 제안은 state/proposals.jsonl 에만 0600 으로 남고, 스냅샷·기억 파일은 그대로(실행 0)
    for path, data in before.items():
        assert path.read_bytes() == data, path
    props = json.loads((root / "state" / "proposals.jsonl").read_text(encoding="utf8"))
    assert len(props) == 4 and all(x["executed"] is False and x["requires_approval"] is True for x in props)
    assert not (root / "state" / "memory.jsonl").exists()               # snooze 도 실행되지 않음
    assert not (root / "reports").exists()
    if os.name != "nt":
        assert stat.S_IMODE((root / "state" / "proposals.jsonl").stat().st_mode) == 0o600

    # 외부로 나가는 요청은 자동 실행 대신 차단 안내
    r = router.chat("슬랙에 공지 올려줘", root=root, env=env, now=NOW)
    assert r["intent"] == "blocked" and r["proposal"] is None and "외부로 나가는 일" in r["reply"]
    assert len(json.loads((root / "state" / "proposals.jsonl").read_text(encoding="utf8"))) == 4


def test_multi_turn_session_context_and_file_mode(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    # 세션 없이 → 알아듣지 못함
    r = router.chat("그거 자세히 보여줘", root=root, env=env, now=NOW)
    assert r["matched"] is False
    # 1턴: 카드 질문
    r1 = router.chat("신한카드 얼마나 더 써야 해?", root=root, env=env, now=NOW, session_id="me-1")
    assert r1["intent"] == "cards" and r1["session_id"] == "me-1"
    spath = root / "state" / "chat_sessions" / "me-1.json"
    assert spath.is_file()
    sess = json.loads(spath.read_text(encoding="utf8"))
    assert sess["last_intent"] == "cards" and len(sess["turns"]) == 1
    if os.name != "nt":
        assert stat.S_IMODE(spath.stat().st_mode) == 0o600
    # 2턴: 후속 질문 → 직전 화제(카드) 이어서
    r2 = router.chat("그거 자세히 보여줘", root=root, env=env, now=NOW + timedelta(minutes=1), session_id="me-1")
    assert r2["intent"] == "followup:cards" and r2["resolved_intent"] == "cards"
    assert "이어서" in r2["reply"] and "신한 B.Big" in r2["reply"]
    sess = json.loads(spath.read_text(encoding="utf8"))
    assert len(sess["turns"]) == 2 and sess["last_intent"] == "cards"
    # 3턴: 근무로 화제 전환 → 후속 질문은 근무로 이어짐
    router.chat("이번 주 출근 언제야?", root=root, env=env, now=NOW + timedelta(minutes=2), session_id="me-1")
    r4 = router.chat("그러면 자세히 보여줘", root=root, env=env, now=NOW + timedelta(minutes=3), session_id="me-1")
    assert r4["intent"] == "followup:shifts" and "20:00" in r4["reply"]
    # 잘못된 세션 id
    try:
        router.load_session(root, "../escape")
        raise AssertionError("session id 가 거부되어야 함")
    except ValueError:
        pass


def test_bot_commands_fallback_hook_is_read_only(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    ctx = bot.load_context(root, env, now=NOW)
    before = _files(root)
    res = bot.answer("이번 주 출근 언제야?", ctx)
    assert res["ok"] is True and res["command"] is None and res["intent"] == "shifts"
    res2 = bot.answer("반도체 뉴스 있어?", ctx)
    assert res2["ok"] is True and res2["intent"] == "signals"
    # 제안 문구도 bot 경로에서는 파일을 쓰지 않는다(제안 구조만 반환)
    res3 = bot.answer("내일 브리핑 미리 보내", ctx)
    assert res3["proposal"]["requires_approval"] is True and res3["proposal"]["executed"] is False
    assert _files(root) == before
    # 기존 동작 유지: 알 수 없는 문장은 여전히 도움말 실패
    assert bot.answer("그거 뭐야", ctx)["ok"] is False
    assert bot.answer("상태", ctx)["command"] == "상태"               # 정해진 명령은 그대로


def test_chat_cli_end_to_end(tmp_path):
    root = make_root(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("DIGEST_SNAPSHOT_DIR", "JARVIS_MEMORY_PATH")}
    env.update({"PYTHONPATH": str(REPO / "src"), "ALLOW_PAID_API": "0"})

    def run(*args):
        return subprocess.run([sys.executable, "-m", "debate.jarvis", *args], cwd=root,
                              capture_output=True, text=True, timeout=60, env=env)

    p = run("--chat", "지금 상태 어때?", "--chat-now", _iso(NOW), "--chat-json")
    assert p.returncode == 0, p.stderr
    data = json.loads(p.stdout)
    assert data["intent"] == "status" and "자비스 상태" in data["reply"]
    p = run("--chat", "내일 브리핑 미리 보내", "--chat-now", _iso(NOW))
    assert p.returncode == 0 and "확인 필요" in p.stdout and "승인 후 직접 실행할 명령" in p.stdout
    p = run("--chat", "기억해둬: 충전기 챙기기", "--chat-session", "cli1", "--chat-now", _iso(NOW))
    assert p.returncode == 0 and "기억해 둘게요" in p.stdout
    p = run("--chat", "내가 기억한 거 보여줘", "--chat-session", "cli1", "--chat-now", _iso(NOW))
    assert "충전기 챙기기" in p.stdout
    assert run("--chat-session", "x").returncode == 2
    assert run("--chat", "상태", "--chat-now", "bad-date").returncode == 2
    assert run("--chat", "상태", "--rollback-switches").returncode == 2
