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

import pytest

from debate import assistant_router as router
from debate import bot_commands as bot
from debate import signals

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 26, 17, 0, tzinfo=KST)          # 토요일 17:00
REPO = Path(__file__).resolve().parents[1]
CARD = " ".join(["4111"] * 4)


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


def _cards(now=NOW, *, as_of=None):
    return {"as_of": _iso(as_of or now),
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


def make_root(tmp_path, *, cards=None, budget=True):
    root = tmp_path / "root"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "calendar.json").write_text(json.dumps(_calendar()), encoding="utf8")
    (snap / "cards.json").write_text(json.dumps(cards if cards is not None else _cards()), encoding="utf8")
    (snap / "signals.json").write_text(json.dumps(_signal_snapshot()), encoding="utf8")
    if budget:
        (root / "state" / "budget.json").write_text(json.dumps({
            "day": NOW.date().isoformat(), "tokens": 1200, "limit_tokens": 100000,
            "usd": "0", "limit_usd": "1", "paused": False}), encoding="utf8")
    return root


def _files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def props_count(root: Path) -> list:
    path = root / "state" / "proposals.jsonl"
    return json.loads(path.read_text(encoding="utf8")) if path.is_file() else []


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
    assert r["intent"] == "signals" and ("요청하신 항목" in r["reply"] or "엔화" in r["reply"])
    r = router.chat("지금 상태 어때?", root=root, env=env, now=NOW)
    assert r["intent"] == "status" and "자비스 상태" in r["reply"]
    r = router.chat("오늘 요약", root=root, env=env, now=NOW)
    assert r["intent"] == "briefing" and r["reply"]
    r = router.chat("도와줘", root=root, env=env, now=NOW)
    assert r["intent"] == "help" and "이렇게 물어보세요" in r["reply"]
    r = router.chat("qwerty 아무 말", root=root, env=env, now=NOW)
    assert r["matched"] is False and "잘 알아듣지 못했어요" in r["reply"]
    assert _files(root) == {"state/snapshots/calendar.json", "state/snapshots/cards.json",
                            "state/snapshots/signals.json", "state/budget.json"}


def test_memory_remember_and_recall_through_chat(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    r = router.chat("기억해둬: 나이트는 실제 20시 출근", root=root, env=env, now=NOW)
    assert r["intent"] == "remember" and r["ok"] and "기억해 둘게요" in r["reply"]
    assert "[근무 리듬]" in r["reply"]
    router.chat("기억해둬: 일요일 저녁에는 장을 미리 본다", root=root, env=env, now=NOW)
    r = router.chat("내가 뭐 기억하라고 했지?", root=root, env=env, now=NOW)
    assert r["intent"] == "memory_recall" and "나이트는 실제 20시 출근" in r["reply"]
    assert "일요일 저녁에는 장을 미리 본다" in r["reply"]
    # 검색 실패 시 검색어 원문을 되풀이하지 않는다
    r = router.chat("기억해둔 것 중에 zzqqxx 있는 거 보여줘", root=root, env=env, now=NOW)
    assert "zzqqxx" not in r["reply"]
    # PII 는 저장 거부 + 값 미노출
    r = router.chat("기억해둬: 카드 " + CARD, root=root, env=env, now=NOW)
    assert r["intent"] == "remember" and r["ok"] is False and "4111" not in r["reply"]
    mem = root / "state" / "memory.jsonl"
    if os.name != "nt":
        assert stat.S_IMODE(mem.stat().st_mode) == 0o600
    assert "4111" not in mem.read_text(encoding="utf8")


def test_readonly_and_dry_run_paths_never_write(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    before = _files(root)
    # persist=False (봇 읽기 전용 경로) — 기억 저장·제안 저장·세션 모두 쓰지 않는다
    r = router.chat("기억해둬: 충전기 챙기기", root=root, env=env, now=NOW, persist=False)
    assert r["intent"] == "remember" and "읽기 전용" in r["reply"] and r["wrote"] is False
    r = router.chat("내일 브리핑 미리 보내", root=root, env=env, now=NOW, persist=False)
    assert r["proposal"]["executed"] is False and r["wrote"] is False
    assert _files(root) == before
    # dry_run=True — --chat --dry-run 과 같은 경로: 기억·세션·제안 파일 생성 0
    r = router.chat("기억해둬: 충전기 챙기기", root=root, env=env, now=NOW, session_id="d1", dry_run=True)
    assert "미리보기" in r["reply"] and r["wrote"] is False
    r = router.chat("내일 브리핑 미리 보내", root=root, env=env, now=NOW, session_id="d1", dry_run=True)
    assert r["proposal"]["executed"] is False
    assert _files(root) == before


def test_action_proposals_are_confirmation_gated_and_never_executed(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    # ① 브리핑 미리보기 — 실제 스냅샷 경로를 인자로 넣는다(샘플 아님)
    r = router.chat("내일 브리핑 미리 보내", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert r["intent"] == "proposal" and p["action"] == "briefing_preview"
    assert p["requires_approval"] is True and p["executed"] is False and p["status"] == "pending_approval"
    assert p["proposal_id"].startswith("prop-") and isinstance(p["argv"], list)
    assert "--digest --dry-run --digest-now" in p["command"]
    assert "2026-12-27T07:00:00+09:00" in p["command"]
    assert "--digest-calendar" in p["argv"] and "--digest-cards" in p["argv"] and "--digest-budget" in p["argv"]
    assert p.get("missing_inputs") in (None, [])
    assert len(props_count(root)) == 1
    assert "바로 실행하지 않았어요" in r["reply"] and "실행 안 함" in r["reply"]

    # ② 카드 갱신 — 실제 사용액은 사용자가 말한 숫자만 쓴다(스냅샷 spend 를 지어내지 않음)
    r = router.chat("신한카드 실적 갱신해", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["action"] == "card_update" and p["executed"] is False and "spent" in p["missing_inputs"]
    assert p["argv"] is None and p["command"] is None and "247990" not in (p["command"] or "")
    assert p["preview"]["spent"] is None and p["preview"]["target"] == 270000
    assert "사용액이 빠졌어요" in p["impact"]
    r = router.chat("신한카드 실적 갱신해 260000원", root=root, env=env, now=NOW)
    p = r["proposal"]
    # v28 은 확인용 제안까지만 — 실행 명령(argv/command)은 만들지 않는다
    assert p.get("missing_inputs") == [] and p["argv"] is None and p["command"] is None
    assert p["preview"] == {"card_alias": "신한 B.Big", "spent": 260000, "target": 270000, "fresh": True}
    assert "확인용 제안" in p["impact"] and "실행 명령은 만들지 않아요" in p["impact"]
    # 요청한 카드(롯데)가 없으면 다른 카드로 대신 제안하지 않는다
    r = router.chat("롯데카드 실적 갱신해 260000", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and p["missing_inputs"] == ["card_alias"] and "신한" not in (p["command"] or "")

    # ③ 알림 일시중지 — 알림 발송을 직접 끄지 않는다고 정직하게 쓴다
    r = router.chat("알림 잠시 꺼줘", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["action"] == "snooze_alerts" and p["executed"] is False and p["minutes"] == 60
    assert "--remember" in p["argv"] and "알림 일시중지 60분" in p["argv"] and "--ttl-hours" in p["argv"]
    assert "끄지 않" in p["impact"] and "상황 인지" in p["impact"]
    r = router.chat("알림 2시간 꺼줘", root=root, env=env, now=NOW)
    assert r["proposal"]["minutes"] == 120

    # 제안은 state/proposals.jsonl 에만 남고, 스냅샷·기억 파일은 그대로(실행 0)
    for path, data in before.items():
        assert path.read_bytes() == data, path
    props = json.loads((root / "state" / "proposals.jsonl").read_text(encoding="utf8"))
    assert len(props) == 6 and all(x["executed"] is False and x["requires_approval"] is True for x in props)
    assert not (root / "state" / "memory.jsonl").exists()               # snooze 도 실행되지 않음
    assert not (root / "reports").exists()
    if os.name != "nt":
        assert stat.S_IMODE((root / "state" / "proposals.jsonl").stat().st_mode) == 0o600

    # 외부로 나가는 요청은 자동 실행 대신 차단 안내
    r = router.chat("슬랙에 공지 올려줘", root=root, env=env, now=NOW)
    assert r["intent"] == "blocked" and r["proposal"] is None and "외부로 나가는 일" in r["reply"]
    assert len(json.loads((root / "state" / "proposals.jsonl").read_text(encoding="utf8"))) == 6


def test_card_proposal_with_stale_snapshot_does_not_fill_amounts(tmp_path):
    root = make_root(tmp_path, cards=_cards(as_of=NOW - timedelta(hours=49)))   # 48시간 초과
    r = router.chat("신한카드 실적 갱신해 260000원", root=root, env={"ALLOW_PAID_API": "0"}, now=NOW)
    p = r["proposal"]
    assert p["action"] == "card_update" and p["argv"] is None and p["command"] is None
    assert "fresh_observation" in p["missing_inputs"] and "target" in p["missing_inputs"]
    assert "오래됐거나" in p["impact"]
    assert "spent" not in p["missing_inputs"]                       # 사용액 260000 은 읽혔다
    assert "--rate" not in (p["command"] or "") and "--deadline" not in (p["command"] or "")


def test_multi_turn_session_context_and_file_mode(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    r = router.chat("그거 자세히 보여줘", root=root, env=env, now=NOW)
    assert r["matched"] is False
    r1 = router.chat("신한카드 얼마나 더 써야 해?", root=root, env=env, now=NOW, session_id="me-1")
    assert r1["intent"] == "cards" and r1["session_id"] == "me-1"
    spath = root / "state" / "chat_sessions" / "me-1.json"
    assert spath.is_file()
    sess = json.loads(spath.read_text(encoding="utf8"))
    assert sess["last_intent"] == "cards" and len(sess["turns"]) == 1
    if os.name != "nt":
        assert stat.S_IMODE(spath.stat().st_mode) == 0o600
    r2 = router.chat("그거 자세히 보여줘", root=root, env=env, now=NOW + timedelta(minutes=1), session_id="me-1")
    assert r2["intent"] == "followup:cards" and r2["resolved_intent"] == "cards"
    assert "이어서" in r2["reply"] and "신한 B.Big" in r2["reply"]
    sess = json.loads(spath.read_text(encoding="utf8"))
    assert len(sess["turns"]) == 2 and sess["last_intent"] == "cards"
    router.chat("이번 주 출근 언제야?", root=root, env=env, now=NOW + timedelta(minutes=2), session_id="me-1")
    r4 = router.chat("그러면 자세히 보여줘", root=root, env=env, now=NOW + timedelta(minutes=3), session_id="me-1")
    assert r4["intent"] == "followup:shifts" and "20:00" in r4["reply"]
    # 잘못된 세션 id
    with pytest.raises(ValueError):
        router.load_session(root, "../escape")


def test_session_never_stores_rejected_or_sensitive_input(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    r = router.chat("기억해둬: 카드 " + CARD, root=root, env=env, now=NOW, session_id="p1")
    assert r["ok"] is False
    r2 = router.chat("연락처 010" + "-1234-5678 알려줘 어때", root=root, env=env, now=NOW + timedelta(minutes=1),
                     session_id="p1")
    assert r2["ok"] is False or r2["matched"]
    spath = root / "state" / "chat_sessions" / "p1.json"
    text = spath.read_text(encoding="utf8")
    assert "4111" not in text and ("010" + "-1234-5678") not in text
    sess = json.loads(text)
    assert sess["turns"] and all(t.get("redacted") is True and t.get("text") is None for t in sess["turns"])


def test_corrupt_state_files_block_writes_and_preserve_original(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    # 제안 저장소 손상 → 덮어쓰지 않고 원본 보존
    props = root / "state" / "proposals.jsonl"
    props.write_text("[{broken\n", encoding="utf8")
    r = router.chat("내일 브리핑 미리 보내", root=root, env=env, now=NOW)
    assert r["ok"] is False and "손상" in r["reply"] or "오류" in r["reply"]
    assert props.read_text(encoding="utf8") == "[{broken\n"
    with pytest.raises(router.RouterStateError):
        router.load_proposals(root)
    # 제안 스키마 위반(실행됨으로 표시된 제안 등)
    bad = json.dumps([{"proposal_id": "prop-12345678", "action": "x", "title": "t", "impact": "i",
                       "requires_approval": True, "executed": True, "status": "done",
                       "created_at": _iso(NOW)}]) + "\n"
    props.write_text(bad, encoding="utf8")
    with pytest.raises(router.RouterStateError):
        router.load_proposals(root)
    assert props.read_text(encoding="utf8") == bad
    # 심볼릭 링크 제안 저장소 거부
    target = tmp_path / "target.jsonl"
    target.write_text("[]\n", encoding="utf8")
    props.unlink()
    props.symlink_to(target)
    with pytest.raises(router.RouterStateError):
        router.make_proposal(root, action="x", title="t", impact="i", argv=None, now=NOW, env=env)
    assert target.read_text(encoding="utf8") == "[]\n"
    props.unlink()
    # 세션 손상 → 저장 중단·원본 보존
    sdir = root / "state" / "chat_sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    spath = sdir / "c1.json"
    spath.write_text("{not json", encoding="utf8")
    r = router.chat("지금 상태 어때?", root=root, env=env, now=NOW, session_id="c1")
    assert r["ok"] is False and "원본을 보존" in r["reply"]
    assert spath.read_text(encoding="utf8") == "{not json"
    # 세션 스키마 위반(낯선 키)
    bad_sess = json.dumps({"id": "c1", "turns": [], "last_intent": None, "updated_at": None, "x": 1}) + "\n"
    spath.write_text(bad_sess, encoding="utf8")
    with pytest.raises(router.RouterStateError):
        router.load_session(root, "c1")
    assert spath.read_text(encoding="utf8") == bad_sess


def test_bot_commands_fallback_hook_is_read_only(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    ctx = bot.load_context(root, env, now=NOW)
    before = _files(root)
    res = bot.answer("이번 주 출근 언제야?", ctx)
    assert res["ok"] is True and res["command"] is None and res["intent"] == "shifts"
    res2 = bot.answer("반도체 뉴스 있어?", ctx)
    assert res2["ok"] is True and res2["intent"] == "signals"
    # 봇 경로의 기억 요청 — 저장하지 않는다(읽기 전용)
    res_mem = bot.answer("기억해둬: 충전기 챙기기", ctx)
    assert res_mem["ok"] is True and "읽기 전용" in res_mem["reply"]
    # 제안도 파일을 쓰지 않는다(제안 구조만 반환)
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
    # --chat --dry-run: 파일 하나도 만들지 않는다
    snapshot_before = _files(root)
    p = run("--chat", "기억해둬: 충전기 챙기기", "--chat-session", "dry1", "--chat-now", _iso(NOW), "--dry-run")
    assert p.returncode == 0 and "미리보기" in p.stdout
    assert _files(root) == snapshot_before
    p = run("--chat", "기억해둬: 충전기 챙기기", "--chat-session", "cli1", "--chat-now", _iso(NOW))
    assert p.returncode == 0 and "기억해 둘게요" in p.stdout
    p = run("--chat", "내가 기억한 거 보여줘", "--chat-session", "cli1", "--chat-now", _iso(NOW))
    assert "충전기 챙기기" in p.stdout
    assert run("--chat-session", "x").returncode == 2
    assert run("--chat", "상태", "--chat-now", "bad-date").returncode == 2
    assert run("--chat", "상태", "--rollback-switches").returncode == 2


def test_briefing_proposal_marks_missing_budget_sample(tmp_path):
    root = make_root(tmp_path, budget=False)
    r = router.chat("내일 브리핑 미리 보내", root=root, env={"ALLOW_PAID_API": "0"}, now=NOW)
    p = r["proposal"]
    assert "budget_snapshot" in p["missing_inputs"] and "--digest-budget" not in p["argv"]
    assert "샘플 데이터로 대신" in p["impact"] and "실제 스냅샷 값이 아니에요" in p["impact"]
    # 깨진 스냅샷 파일은 인자로 넣지 않고 missing 으로 표시
    (root / "state" / "snapshots" / "calendar.json").write_text("{broken", encoding="utf8")
    r = router.chat("내일 브리핑 미리 보내", root=root, env={"ALLOW_PAID_API": "0"}, now=NOW)
    p = r["proposal"]
    assert "calendar_snapshot" in p["missing_inputs"] and "--digest-calendar" not in p["argv"]


def test_card_selection_is_exact_and_amounts_use_labels(tmp_path):
    cards = {"as_of": _iso(NOW), "cards": [
        {"name": "신한카드 A", "spend": 100000, "target": 300000, "rate": 0.05, "cap": 10000,
         "observed_at": _iso(NOW - timedelta(hours=1))},
        {"name": "신한카드 B", "spend": 200000, "target": 400000, "rate": 0.05, "cap": 10000,
         "observed_at": _iso(NOW - timedelta(hours=1))}], "fixed_costs": []}
    root = make_root(tmp_path, cards=cards)
    env = {"ALLOW_PAID_API": "0"}
    # 신한카드 B 를 요청 → A 가 아니라 B
    r = router.chat("신한카드 B 실적 갱신해 목표 300000원 사용 260000원", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and p["command"] is None
    assert p["preview"]["card_alias"] == "신한카드 B"
    assert p["preview"]["spent"] == 260000 and p["preview"]["target"] == 300000
    assert p.get("missing_inputs") == []
    assert "순서대로" not in p["impact"]                         # 라벨을 읽었으니 위치 해석 아님
    # 브랜드만 말해 모호하면 argv=None
    r = router.chat("신한카드 실적 갱신해 260000", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and p["missing_inputs"] == ["card_alias"]
    assert "신한카드 A" in p["impact"] and "신한카드 B" in p["impact"]
    # 라벨 없는 숫자 2개는 순서대로 해석했다고 명시
    r = router.chat("신한카드 B 실적 갱신해 260000 300000", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["preview"]["spent"] == 260000 and p["preview"]["target"] == 300000
    assert "순서대로" in p["impact"] and p["argv"] is None


def test_card_observed_at_freshness_is_per_item(tmp_path):
    # 파일 as_of 는 최신이지만 B 카드의 observed_at 이 49시간 전 → B 는 오래됨
    cards = {"as_of": _iso(NOW), "cards": [
        {"name": "신한카드 A", "spend": 100000, "target": 300000, "rate": 0.05,
         "observed_at": _iso(NOW - timedelta(hours=1))},
        {"name": "신한카드 B", "spend": 200000, "target": 400000, "rate": 0.05,
         "observed_at": _iso(NOW - timedelta(hours=49))}], "fixed_costs": []}
    root = make_root(tmp_path, cards=cards)
    env = {"ALLOW_PAID_API": "0"}
    r = router.chat("신한카드 B 실적 갱신해 260000", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and "fresh_observation" in p["missing_inputs"]
    assert "오래됐거나" in p["impact"] and p["preview"]["fresh"] is False
    assert p["preview"]["spent"] == 260000 and p["preview"]["target"] is None
    r = router.chat("신한카드 A 실적 갱신해 260000", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and p.get("missing_inputs") == [] and p["preview"]["fresh"] is True
    assert p["preview"]["spent"] == 260000 and p["preview"]["target"] == 300000   # A 는 신선 → 목표 자동


def test_sensitive_search_query_is_refused_without_listing_memories(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    router.chat("기억해둬: 일요일 저녁에는 장을 미리 본다", root=root, env=env, now=NOW)
    r = router.chat("기억해둔 것 중에 카드 " + CARD + " 보여줘", root=root, env=env, now=NOW)
    assert r["intent"] == "memory_recall" and "민감한 값이 있어 기억을 검색하지 않았어요" in r["reply"]
    assert "일요일 저녁에는" not in r["reply"] and "4111" not in r["reply"]


def test_session_id_and_proposal_object_reject_sensitive_values(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0", "JARVIS_PII_DENYLIST": "비밀별명"}
    with pytest.raises(ValueError):
        router.load_session(root, "010" + "12345678a")            # 전화 모양 + 영문 섞어도 거부
    with pytest.raises(ValueError):
        router.load_session(root, "../escape")
    # 제안 객체 어딘가에서 민감 값이 보이면 저장하지 않는다(제목도 포함)
    with pytest.raises(router.ProposalSensitiveError):
        router.make_proposal(root, action="x", title="연락처 010" + "-1234-5678", impact="i", argv=None,
                             now=NOW, env=env)
    assert not (root / "state" / "proposals.jsonl").exists()
    # 카드 별칭에 DENYLIST 단어가 있으면 제안 자체가 만들어지지 않는다
    cards = {"as_of": _iso(NOW), "cards": [{"name": "신한 비밀별명", "spend": 0, "target": 300000,
                                             "observed_at": _iso(NOW)}], "fixed_costs": []}
    root2 = make_root(tmp_path / "r2", cards=cards)
    r = router.chat("신한카드 실적 갱신해 260000", root=root2, env=env, now=NOW)
    assert r["ok"] is False and "비밀별명" not in r["reply"] and "제안을 만들지 않았어요" in r["reply"]
    assert not (root2 / "state" / "proposals.jsonl").exists()


def test_concurrent_session_updates_are_not_lost(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}

    def ask(q):
        return router.chat(q, root=root, env=env, now=NOW, session_id="conc1")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(ask, ["지금 상태 어때?", "이번 주 출근 언제야?"]))
    assert all(r["ok"] for r in results)
    sess = json.loads((root / "state" / "chat_sessions" / "conc1.json").read_text(encoding="utf8"))
    assert len(sess["turns"]) == 2
    assert {t["intent"] for t in sess["turns"]} == {"status", "shifts"}


def test_card_mismatch_negative_delta_duplicate_amounts_fail_closed(tmp_path):
    cards = {"as_of": _iso(NOW), "cards": [
        {"name": "신한카드 A", "spend": 100000, "target": 300000, "rate": 0.05,
         "observed_at": _iso(NOW - timedelta(hours=1))}], "fixed_costs": []}
    root = make_root(tmp_path, cards=cards)
    env = {"ALLOW_PAID_API": "0"}
    # B 를 요청했는데 A 만 있으면 A 로 대신하지 않는다
    r = router.chat("신한카드 B 실적 갱신해 260000", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["action"] == "card_update" and p["argv"] is None and p["missing_inputs"] == ["card_alias"]
    assert "찾지 못함" in p["title"]
    # 음수 금액
    r = router.chat("신한카드 A 실적 갱신해 사용 -260000원", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and "음수" in p["impact"] and "해석 보류" in p["title"]
    # 증분('추가') 금액
    r = router.chat("신한카드 A 실적 갱신해 2000원 추가 반영", root=root, env=env, now=NOW)
    p = r["proposal"]
    assert p["argv"] is None and "증분" in p["impact"]
    # 같은 숫자 두 번 · 숫자 3개 이상 · 사용액=목표액
    for text in ("신한카드 A 실적 갱신해 260000 260000", "신한카드 A 실적 갱신해 100000 200000 300000",
                 "신한카드 A 실적 갱신해 260000 260000원"):
        r = router.chat(text, root=root, env=env, now=NOW)
        assert r["proposal"]["argv"] is None, text
    r = router.chat("신한카드 A 실적 갱신해 목표 300000원 사용 300000원", root=root, env=env, now=NOW)
    assert r["proposal"]["argv"] is None and "같아" in r["proposal"]["impact"]
    # 사용=-260000원 (등호 뒤 음수) · 만원 단위 · 라벨 옆에 남는 숫자
    r = router.chat("신한카드 A 실적 갱신해 사용=-260000원", root=root, env=env, now=NOW)
    assert r["proposal"]["argv"] is None and "음수" in r["proposal"]["impact"]
    r = router.chat("신한카드 A 실적 갱신해 사용 260000만원", root=root, env=env, now=NOW)
    assert r["proposal"]["argv"] is None and "단위" in r["proposal"]["impact"]
    r = router.chat("신한카드 A 실적 갱신해 목표 300000원 사용 260000원 100000", root=root, env=env, now=NOW)
    assert r["proposal"]["argv"] is None and r["proposal"]["command"] is None
    # 카드 별칭 부분 일치 금지 — ABC 는 A 가 아니다
    r = router.chat("신한카드 ABC 실적 갱신해 260000", root=root, env=env, now=NOW)
    assert r["proposal"]["argv"] is None and r["proposal"]["missing_inputs"] == ["card_alias"]
    assert "찾지 못함" in r["proposal"]["title"]


def test_sensitive_full_input_is_blocked_before_memory_search_and_proposal(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    before = _files(root)
    # 기억 저장 차단 (전체 입력 기준)
    r = router.chat("기억해둬: 카드 " + CARD, root=root, env=env, now=NOW)
    assert r["intent"] == "remember" and r["ok"] is False and "민감한 값" in r["reply"]
    assert not (root / "state" / "memory.jsonl").exists()
    # 검색 차단
    r = router.chat("기억해둔 것 중에 카드 " + CARD + " 보여줘", root=root, env=env, now=NOW)
    assert r["intent"] == "memory_recall" and r["ok"] is False and "검색하지 않았어요" in r["reply"]
    # 제안 처리 전 차단 — 제안 파일 생성 0
    r = router.chat("신한카드 실적 갱신해 " + CARD, root=root, env=env, now=NOW)
    assert r["ok"] is False and r["proposal"] is None and "4111" not in r["reply"]
    assert _files(root) == before


def test_session_check_happens_before_lock_creation(tmp_path):
    root = make_root(tmp_path)
    env = {"ALLOW_PAID_API": "0"}
    sdir = root / "state" / "chat_sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "lock-target"
    target.write_text("x", encoding="utf8")
    (sdir / "sym1.json.lock").symlink_to(target)              # 잠금 파일이 심볼릭 링크
    r = router.chat("지금 상태 어때?", root=root, env=env, now=NOW, session_id="sym1")
    assert r["ok"] is False and "링크" in r["reply"]
    assert target.read_text(encoding="utf8") == "x" and not (sdir / "sym1.json").exists()
    # 세션 ID 에 DENYLIST 단어 — env 정책 적용
    with pytest.raises(ValueError):
        router.load_session(root, "badword", env={"JARVIS_PII_DENYLIST": "badword"})
