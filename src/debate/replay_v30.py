"""v30 — 24h Jarvis Life-Cycle Replay (오프라인 · 외부 HTTP 0 · 유료 0 · Slack 게시 0 · 시트 쓰기 0).

한 번의 **연속된 24시간 이내 시간선**(월요일 21:00 → 화요일 18:30, 21.5시간 · 시각 단조 증가)을 걸어 보며
v27~v29 코어를 검증한다(모두 로컬 · 결정적):
 1) 월 21:00 on_shift — 나이트 근무 중, P0 만 통과·P1/P2 보류 · 마감 D-1 카드는 P0 우회
 2) 화 03:00 night_quiet — 나이트 근무 중 깊은 밤
 3) 화 09:30 post_shift — 퇴근 후 조용히 쉬기 · 내일 준비
 4) 화 10:00 자연어 --chat Q&A + 멀티턴 후속 질문(세션 0600)
 5) 화 11:00 --remember → --recall → --forget 기억 생애주기 + PII 거부
 6) 화 12:00 확인 게이트 제안 — 실행 0(제안 저장소·잠금 외 모든 상태 파일 불변)
 7) 화 18:30 pre_night — 출근 준비 브리핑(출근 시각·날씨 확인 창·마감 D-1·시그널 한 줄)

외부 효과 계측: 실제 HTTP/DNS 0(차단 계측) · httpx 0 · 제공자(유료) chat 호출 시도 0(차단 계측) ·
token_usage.jsonl 0개 · Slack·시트·클라우드 경로는 not_exercised · POSIX 0600 실측(Windows skipped).

실행: python -m debate.jarvis --replay-v30 [--out DIR]
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import (archive, assistant_router, bot_commands, daily_digest, memory_store, onboarding, provider,
               shifts, signals, situational)

KST = ZoneInfo("Asia/Seoul")
MON = datetime(2026, 12, 28, 0, 0, tzinfo=KST)                    # 월요일 00:00 KST
T_ON = MON.replace(hour=21)                                        # 월 21:00 — 나이트 근무 중(20:00 출근)
T_QUIET = MON + timedelta(days=1, hours=3)                         # 화 03:00 — night_quiet
T_POST = MON + timedelta(days=1, hours=9, minutes=30)              # 화 09:30 — 08:00 퇴근 1.5시간 뒤
T_CHAT = MON + timedelta(days=1, hours=10)                         # 화 10:00
T_MEM = MON + timedelta(days=1, hours=11)                          # 화 11:00
T_PROP = MON + timedelta(days=1, hours=12)                         # 화 12:00
T_PRE = MON + timedelta(days=1, hours=18, minutes=30)              # 화 18:30 — 나이트 20:00 출근 1.5시간 전
ENV = {"ALLOW_PAID_API": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}

#: 필수 단언(이름 부분 문자열) — 이 목록이 하나라도 빠지면 결과는 실패다(거짓 PASS 방지).
REQUIRED_ASSERTIONS = (
    "on_shift — 월 21:00", "on_shift P0 우회", "night_quiet — 화 03:00", "post_shift — 화 09:30",
    "--chat 자연어", "멀티턴 세션", "--remember", "--recall", "PII 거부", "확인 게이트 제안",
    "카드 갱신 제안은 확인용", "실행 0:", "pre_night — 화 18:30", "pre_night 일시중지", "시간선",
    "실제 외부 HTTP·DNS 호출 0회", "제공자(유료) 호출 시도 0회", "유료 사용 흔적 0건",
)
MIN_ASSERTIONS = 35


def _iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat()


def _report_check(rp: list[dict], name: str, ok: bool, detail="") -> bool:
    rp.append({"ok": bool(ok), "name": name, "detail": str(detail)[:300]})
    return bool(ok)


def _is_windows() -> bool:
    return os.name == "nt"


def _report_permission(rp: list[dict], base: str, path: Path) -> dict:
    """v26 과 같은 원칙 — POSIX 만 0600 실측, Windows 는 skipped(거짓 PASS 금지)."""
    if _is_windows():
        rp.append({"ok": False, "skipped": True,
                   "name": f"{base} — Windows: POSIX 0600 자동 검사 불가 · NTFS ACL 별도 확인 필요",
                   "detail": "Windows chmod() 는 NTFS ACL 을 POSIX 0600 처럼 설정하지 못합니다"})
        return {"checked": False, "ok": None, "mode": None}
    mode = stat.S_IMODE(path.stat().st_mode)
    ok = mode == 0o600
    rp.append({"ok": ok, "name": f"{base} — POSIX 0600 실측(stat.S_IMODE={oct(mode)})", "detail": f"mode={oct(mode)}"})
    return {"checked": True, "ok": ok, "mode": oct(mode)}


def _row(summary: str, start: datetime, hours: float) -> dict:
    return {"summary": summary, "start": {"dateTime": _iso(start)},
            "end": {"dateTime": _iso(start + timedelta(hours=hours))}}


def _make_world(work: Path) -> Path:
    """리플레이용 로컬 세계 — 월·화 나이트 근무(로깅 08:00 → 실제 20:00) · 카드(수 12/30 마감) · 시그널 · 예산."""
    root = work / "world"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    cal = [_row("나이트", MON.replace(hour=8), 24),                          # 실제 월 20:00 ~ 화 08:00
           _row("나이트", (MON + timedelta(days=1)).replace(hour=8), 24)]      # 실제 화 20:00 ~ 수 08:00
    (snap / "calendar.json").write_text(json.dumps(cal), encoding="utf8")
    cards = {"as_of": _iso(T_ON), "cards": [{"name": "신한 B.Big", "spend": 247990, "target": 270000,
                                             "rate": 0.05, "cap": 30000, "observed_at": _iso(T_ON),
                                             "deadline": (MON.date() + timedelta(days=2)).isoformat()}],
             "fixed_costs": []}
    (snap / "cards.json").write_text(json.dumps(cards), encoding="utf8")
    observed = MON.replace(hour=20, minute=30)                                 # FX 24h 신선도 안(화 18:30 = 22시간)
    raw = [{"type": "fx", "pair": "USD/KRW", "value": 1462.5, "observed_at": _iso(observed),
            "source": "예시 출처", "url": "https://example.com/fx/usd"},
           {"type": "news", "title": "반도체 수출통제 새 규정", "url": "https://example.com/news/1",
            "published_at": _iso(observed), "observed_at": _iso(observed), "source": "예시 피드"}]
    (snap / "signals.json").write_text(json.dumps(signals.build_snapshot([("fixture", raw)], now=T_ON, env=ENV)),
                                       encoding="utf8")
    (root / "state" / "budget.json").write_text(json.dumps({
        "day": (MON.date() + timedelta(days=1)).isoformat(), "tokens": 1200, "limit_tokens": 100000,
        "usd": "0", "limit_usd": "1", "paused": False}), encoding="utf8")
    return root


def _brief_at(root: Path, t: datetime) -> dict:
    ctx = bot_commands.load_context(root, ENV, now=t)
    return situational.brief_from_ctx(ctx, root=root)


def _tree_digest(root: Path, *, exclude: set[str]) -> dict[str, str]:
    """root 아래 모든 파일의 상대경로 → sha256 (제안 저장소·잠금 파일만 제외)."""
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()           # Windows \ → / 통일(제외 목록과 같은 형식)
        if rel in exclude or rel + ".lock" in exclude:
            continue
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _replay_on_shift(rp: list[dict], root: Path) -> dict:
    res = _brief_at(root, T_ON)
    _report_check(rp, "on_shift — 월 21:00 나이트 근무 중(20:00 출근 보정) · P0 만 통과 · 보류 본문 숨김",
                  res["mode"] == "on_shift" and res["passed"] == [] and res["deferred"] == []
                  and res["deferred_count"] >= 2 and res["bodies_hidden"] is True
                  and "퇴근 후" in res["next_window"])
    # P0 우회 — 마감 D-1 카드는 근무 중에도 통과, 시그널 P2·근무 P2 는 보류(실제 시그널 포함)
    ctx = bot_commands.load_context(root, ENV, now=T_ON)
    plan = shifts.plan(ctx.get("calendar_rows"), T_ON)
    cards_d1 = {"provided": True, "as_of": T_ON, "cards": [{
        "name": "신한 B.Big", "spend": 247990, "target": 270000, "rate": 0.05, "cap": 30000,
        "deadline": (T_ON.date() + timedelta(days=1)).isoformat(), "remaining_to_target": 22010,
        "observed_stale": False}], "fixed_costs": [], "overdue_fixed_costs": [], "warnings": [], "totals": {}}
    p0 = situational.build(T_ON, plan=plan, cards_summary=cards_d1, signal_line="USD/KRW 1462.5")
    passed_p0 = p0["passed"]
    _report_check(rp, "on_shift P0 우회 — 마감 D-1 카드 1건만 통과(P0 · 남은 실적 22,010원) · 시그널·근무 P2 2건 보류",
                  p0["mode"] == "on_shift" and len(passed_p0) == 1
                  and passed_p0[0]["priority"] == "P0" and "마감 D-1" in passed_p0[0]["title"]
                  and "22,010" in passed_p0[0]["title"] and p0["deferred_count"] == 2 and p0["deferred"] == []
                  and "USD/KRW" not in json.dumps(p0, ensure_ascii=False))
    return {"mode": res["mode"], "at": _iso(T_ON)}


def _replay_night_quiet(rp: list[dict], root: Path) -> dict:
    res = _brief_at(root, T_QUIET)
    _report_check(rp, "night_quiet — 화 03:00 나이트 근무 중 깊은 밤 · P0 만 통과(마감 D-1 카드) · 나머지 보류",
                  res["mode"] == "night_quiet" and len(res["passed"]) == 1
                  and res["passed"][0]["priority"] == "P0" and "마감 D-1" in res["passed"][0]["title"]
                  and res["deferred_count"] >= 2 and res["deferred"] == []
                  and "조용한 나이트" in res["headline"])
    return {"mode": res["mode"], "at": _iso(T_QUIET)}


def _replay_post_shift(rp: list[dict], root: Path) -> dict:
    res = _brief_at(root, T_POST)
    _report_check(rp, "post_shift — 화 09:30(08:00 퇴근 1.5시간 뒤) · 조용히 쉬어 갈 시간 · 다음 근무 안내",
                  res["mode"] == "post_shift" and "조용히 쉬어" in res["text"] and "다음 근무" in res["text"]
                  and res["deferred"] == [] and res["deferred_count"] >= 1 and "퇴근" in res["headline"])
    _report_check(rp, "post_shift — P1/P2 보류 본문 미표시(건수만) · 미리보기 표시",
                  "USD/KRW" not in res["text"] and "미리보기" in res["text"]
                  and res["delivery"] == "preview_only")
    return {"mode": res["mode"], "at": _iso(T_POST)}


def _replay_chat(rp: list[dict], root: Path) -> dict:
    r1 = assistant_router.chat("이번 주 출근 언제야?", root=root, env=ENV, now=T_CHAT)
    _report_check(rp, "--chat 자연어: '이번 주 출근 언제야?' → shifts · 이번 주 근무 · 나이트(08:00→20:00 보정)",
                  r1["intent"] == "shifts" and "이번 주 근무" in r1["reply"] and "나이트" in r1["reply"]
                  and "20:00" in r1["reply"])
    r2 = assistant_router.chat("신한카드 얼마나 더 써야 해?", root=root, env=ENV, now=T_CHAT, session_id="demo-day")
    _report_check(rp, "--chat 자연어: '신한카드 얼마나 더 써야 해?' → cards · 신한 B.Big · 남은 실적",
                  r2["intent"] == "cards" and "신한 B.Big" in r2["reply"] and "남은 실적" in r2["reply"])
    r3 = assistant_router.chat("반도체 뉴스 있어?", root=root, env=ENV, now=T_CHAT)
    _report_check(rp, "--chat 자연어: '반도체 뉴스 있어?' → signals · 반도체 수출통제",
                  r3["intent"] == "signals" and "반도체 수출통제" in r3["reply"])
    r4 = assistant_router.chat("그거 자세히 보여줘", root=root, env=ENV, now=T_CHAT + timedelta(minutes=1),
                               session_id="demo-day")
    _report_check(rp, "멀티턴 세션: '그거 자세히 보여줘' → 직전 화제(카드)로 후속 답변",
                  r4["intent"] == "followup:cards" and "(이어서)" in r4["reply"] and "신한 B.Big" in r4["reply"])
    spath = root / "state" / "chat_sessions" / "demo-day.json"
    saved = json.loads(spath.read_text(encoding="utf8"))
    _report_check(rp, "세션 파일 turns 2개 · last_intent 실제값=cards",
                  len(saved["turns"]) == 2 and saved["last_intent"] == "cards")
    _report_permission(rp, "세션 JSON(memory_store 정책과 동일 0600)", spath)
    return {"session": str(spath), "at": _iso(T_CHAT)}


def _replay_memory(rp: list[dict], root: Path) -> dict:
    t = T_MEM
    store = memory_store.MemoryStore(root, ENV)
    r1 = store.remember("나이트는 실제 20시 출근", "shift", source="replay", now=t)
    _report_check(rp, "--remember: 근무 리듬 태그로 저장 · provenance(source=replay·created_at)",
                  r1["ok"] and r1["record"]["source"] == "replay" and r1["record"]["created_at"].startswith("2026-12-29T11:00"))
    r2 = store.remember("나이트는 실제 20시 출근", "shift", now=t)          # 중복
    _report_check(rp, "--remember 중복: 공백·대소문자 정규화로 합침(count=2)",
                  r2["ok"] and r2["deduped"] and r2["record"]["count"] == 2)
    store.remember("일요일 저녁에는 장을 미리 본다", "pref", now=t)
    store.remember("연금은 노년까지 묶지 않는다", "decision", now=t)
    hits = store.recall("출근", now=t)
    _report_check(rp, "--recall '출근' → 나이트 메모 1건", len(hits) == 1 and "20시 출근" in hits[0]["note"])
    store.remember("알림 일시중지 60분", "shift", now=t, ttl_hours=1)
    _report_check(rp, "TTL 1시간 메모: 30분 뒤 보임 · 61분 뒤 사라짐",
                  any(x["note"] == "알림 일시중지 60분" for x in store.active(now=t + timedelta(minutes=30)))
                  and not any(x["note"] == "알림 일시중지 60분" for x in store.active(now=t + timedelta(minutes=61))))
    card = " ".join(["4111"] * 4)
    bad = store.remember("카드 " + card, "fact", now=t)
    blob = json.dumps(bad, ensure_ascii=False)
    _report_check(rp, "PII 거부: 카드번호 저장 거부 · 거부 응답에 값 미노출(종류만)",
                  bad["ok"] is False and "카드번호" in (bad.get("kinds") or []) and "4111" not in blob)
    _report_permission(rp, "기억 저장소 state/memory.jsonl", store.path)
    summary = store.summary(now=t)
    _report_check(rp, "--context-summary 요약에 태그별 기억이 들어감", "기억 요약" in summary and "근무 리듬" in summary)
    mem_id = r1["record"]["id"]
    gone = store.forget(mem_id, now=t)
    _report_check(rp, "--forget: 나이트 메모 삭제 · 원문 미출력 · 남은 기억에 그 메모 없음",
                  gone["ok"] and "note" not in gone["removed"]
                  and not any("20시 출근" in x["note"] for x in store.active(now=t)))
    return {"memory_id": mem_id, "at": _iso(T_MEM)}


def _replay_proposal(rp: list[dict], root: Path) -> dict:
    t = T_PROP
    # 제안 저장소와 그 잠금 파일을 제외한 **모든 상태 파일**을 바이트 대조 — 제안은 아무것도 실행하지 않는다
    exclude = {"state/proposals.jsonl", "state/proposals.jsonl.lock"}
    before = _tree_digest(root, exclude=exclude)
    r1 = assistant_router.chat("오늘 브리핑 미리 보내", root=root, env=ENV, now=t)
    p1 = r1["proposal"]
    _report_check(rp, "확인 게이트 제안(브리핑 미리보기): executed=false · requires_approval=true · pending_approval",
                  p1["executed"] is False and p1["requires_approval"] is True and p1["status"] == "pending_approval"
                  and p1["action"] == "briefing_preview")
    _report_check(rp, "제안 argv: --digest --dry-run --digest-now + 실제 스냅샷 인자(calendar/cards/budget)",
                  "--digest --dry-run --digest-now" in p1["command"] and "--digest-calendar" in p1["argv"]
                  and "--digest-cards" in p1["argv"] and "--digest-budget" in p1["argv"])
    r2 = assistant_router.chat("신한카드 실적 갱신해 260000원", root=root, env=ENV, now=t)
    p2 = r2["proposal"]
    _report_check(rp, "카드 갱신 제안은 확인용(preview)만 — argv/command 없음 · preview 값 기록",
                  p2["action"] == "card_update" and p2["argv"] is None and p2["command"] is None
                  and p2["preview"]["card_alias"] == "신한 B.Big" and p2["preview"]["spent"] == 260000
                  and p2["preview"]["target"] == 270000 and p2["executed"] is False)
    r3 = assistant_router.chat("알림 잠시 꺼줘", root=root, env=ENV, now=t)
    p3 = r3["proposal"]
    _report_check(rp, "알림 일시중지 제안: 실행 안 함(executed=false) · 알림 발송을 직접 끄지 않음을 정직 명시",
                  p3["action"] == "snooze_alerts" and p3["executed"] is False and "끄지 않" in p3["impact"])
    after = _tree_digest(root, exclude=exclude)
    _report_check(rp, "실행 0: 제안 저장소·잠금 외 모든 상태 파일(스냅샷·예산·기억·세션) 생성·삭제·변경 0",
                  after == before, f"before={len(before)} after={len(after)}")
    props_path = assistant_router.proposals_path(root)
    props = json.loads(props_path.read_text(encoding="utf8"))
    _report_check(rp, "제안 저장소 state/proposals.jsonl — 3건 모두 pending_approval · executed=false",
                  len(props) == 3 and all(x["status"] == "pending_approval" and x["executed"] is False for x in props))
    _report_permission(rp, "제안 저장소 state/proposals.jsonl", props_path)
    return {"proposals": len(props), "at": _iso(T_PROP)}


def _replay_pre_night(rp: list[dict], root: Path) -> dict:
    res = _brief_at(root, T_PRE)
    text = res["text"]
    _report_check(rp, "pre_night — 화 18:30 나이트 20:00 출근 1.5시간 전 · 출근 시각·출근까지·날씨 확인 창",
                  res["mode"] == "pre_night" and "나이트" in text and "20:00" in text
                  and "1시간 30분" in text and "날씨 확인 창" in text and "지어내지 않아요" in text)
    _report_check(rp, "pre_night — 마감 D-1 카드 P0 · 출근 임박 P1 통과 · 시그널 P2 보류 · 프롬프트 힌트",
                  any(i["priority"] == "P0" and "마감 D-1" in i["title"] for i in res["passed"])
                  and any(i["priority"] == "P1" and i["kind"] == "shift" for i in res["passed"])
                  and any(i["priority"] == "P2" and i["kind"] == "signals" for i in res["deferred"])
                  and "--chat" in text and "외부 호출 0회" in text and res["external_calls"] == 0)
    # 독립 확인 — 출근 전(pre_night)에 일시중지 기억이 살아 있으면 P0 만 통과
    ctx = bot_commands.load_context(root, ENV, now=T_PRE)
    plan = shifts.plan(ctx.get("calendar_rows"), T_PRE)
    cards_summary = daily_digest.card_summary(ctx["cards"], T_PRE)
    snooze = {"id": "mem-aaaaaaaa", "tag": "shift", "note": "알림 일시중지 60분",
              "expires_at": _iso(T_PRE + timedelta(minutes=30))}
    snz = situational.build(T_PRE, plan=plan, cards_summary=cards_summary, signal_line="USD/KRW 1462.5",
                            memory_items=[snooze])
    _report_check(rp, "pre_night 일시중지 활성 — 출근 전이라도 P0 만 통과 · P1 출근·P2 시그널 보류 · 헤드라인 일시중지",
                  snz["snooze"] is not None and len(snz["passed"]) == 1
                  and snz["passed"][0]["priority"] == "P0"
                  and snz["deferred_count"] >= 2 and snz["deferred"] == []
                  and "일시중지" in snz["headline"])
    return {"mode": res["mode"], "at": _iso(T_PRE)}


def _replay_offline(rp: list[dict], work: Path, net: dict) -> dict:
    _report_check(rp, "실제 외부 HTTP·DNS 호출 0회(차단 계수 0)", net["blocked"] == 0, f"blocked={net['blocked']}")
    _report_check(rp, "httpx 외부 호출 경로 차단·계측 — 호출 0회", net["httpx_blocked"] == 0,
                  f"httpx_blocked={net['httpx_blocked']}")
    _report_check(rp, "제공자(유료) 호출 시도 0회 — OpenAICompatProvider.chat 차단·계측",
                  net["provider_attempts"] == 0, f"attempts={net['provider_attempts']}")
    usage_files = len(list(work.rglob("token_usage.jsonl")))
    _report_check(rp, "실측 — ALLOW_PAID_API=0 · token_usage.jsonl 0개 · 유료 사용 흔적 0건", usage_files == 0,
                  f"files={usage_files}")
    template = onboarding.env_template_text()
    pairs = dict(line.split("=", 1) for line in template.splitlines() if "=" in line and not line.startswith("#"))
    _report_check(rp, "템플릿 안전 기본값: ALLOW_PAID_API=0 · 새 스위치 전부 OFF",
                  pairs.get("ALLOW_PAID_API") == "0" and pairs.get("BOT_COMMANDS_ENABLED") == "0")
    return {"usage_files": usage_files, "provider_attempts": net["provider_attempts"]}


def _new_run_dir(out: Path) -> Path:
    for _ in range(50):
        candidate = out / f"run-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        if not candidate.exists() and not candidate.is_symlink():
            candidate.mkdir(parents=True)
            return candidate
    raise RuntimeError("실행 폴더 이름을 만들지 못했습니다")


def run_replay_v30(out_dir: Path | str | None = None) -> dict:
    """v30 연속 시간선 리플레이 한 번 — 외부 HTTP·제공자 호출 0을 스스로 차단·계측하며 검증한다."""
    net = {"blocked": 0, "httpx_blocked": 0, "provider_attempts": 0}
    original_get = signals._default_http_get
    original_resolver = signals._default_resolver
    original_p_chat = provider.OpenAICompatProvider.chat
    original_p_models = provider.OpenAICompatProvider.list_models

    def blocked_get(*_args, **_kwargs):
        net["blocked"] += 1
        raise RuntimeError("external HTTP blocked in replay-v30")

    def blocked_resolver(host):
        net["blocked"] += 1
        raise RuntimeError(f"external DNS blocked in replay-v30: {host}")

    async def blocked_p_chat(self, *_args, **_kwargs):
        net["provider_attempts"] += 1
        raise provider.FatalError("provider call blocked in replay-v30")

    async def blocked_p_models(self, *_args, **_kwargs):
        net["provider_attempts"] += 1
        raise provider.FatalError("provider call blocked in replay-v30")

    signals._default_http_get = blocked_get
    signals._default_resolver = blocked_resolver
    provider.OpenAICompatProvider.chat = blocked_p_chat
    provider.OpenAICompatProvider.list_models = blocked_p_models
    transport_patches = []
    try:
        import httpx
    except Exception:  # noqa: BLE001
        httpx = None
    if httpx is not None:
        async def _blocked_async_send(self, request, *args, **kwargs):
            net["httpx_blocked"] += 1
            raise RuntimeError(f"external httpx call blocked in replay-v30: {request.method} {request.url}")

        def _blocked_sync_send(self, request, *args, **kwargs):
            net["httpx_blocked"] += 1
            raise RuntimeError(f"external httpx call blocked in replay-v30: {request.method} {request.url}")

        transport_patches = [(httpx.AsyncClient, "send", httpx.AsyncClient.send, _blocked_async_send),
                             (httpx.Client, "send", httpx.Client.send, _blocked_sync_send)]
        for cls, name, _old, new in transport_patches:
            setattr(cls, name, new)
    try:
        out = Path(out_dir) if out_dir is not None else Path("reports") / "replay-v30-2026-12-29"
        if out.is_symlink():
            raise ValueError("출력 경로가 심볼릭 링크입니다")
        out = archive.ensure_safe_out(out)
        out = _new_run_dir(out)
        work = out / "work"
        work.mkdir(parents=True, exist_ok=True)
        root = _make_world(work)
        rp: list[dict] = []
        # 각 단계가 실제로 실행한 기준 시각을 기록 — 미리 적은 목록이 아니라 실행 순서대로 모은 시각으로 단조 증가를 확인한다
        step_outputs: list[dict] = []
        on_info = _replay_on_shift(rp, root)
        step_outputs.append(on_info)
        quiet_info = _replay_night_quiet(rp, root)
        step_outputs.append(quiet_info)
        post_info = _replay_post_shift(rp, root)
        step_outputs.append(post_info)
        chat_info = _replay_chat(rp, root)
        step_outputs.append(chat_info)
        memory_info = _replay_memory(rp, root)          # 내부 TTL 경계 검사(메모 기준 +30/61분)는 독립 검증 — 시간선에는 단계 시각만 넣는다
        step_outputs.append(memory_info)
        proposal_info = _replay_proposal(rp, root)
        step_outputs.append(proposal_info)
        pre_info = _replay_pre_night(rp, root)
        step_outputs.append(pre_info)
        offline = _replay_offline(rp, work, net)
        actual_times = [datetime.fromisoformat(s["at"]) for s in step_outputs]
        monotonic = all(a < b for a, b in zip(actual_times, actual_times[1:]))
        span_h = (actual_times[-1] - actual_times[0]).total_seconds() / 3600
        _report_check(rp, "시간선 — 실제 실행 단계 시각이 단조 증가 · 연속 24시간 이내(월 21:00 → 화 18:30)",
                      monotonic and span_h <= 24.0,
                      f"span_h={span_h:.1f} steps={[s['at'][11:16] for s in step_outputs]}")
        passed = sum(1 for a in rp if a["ok"] and not a.get("skipped"))
        skipped = sum(1 for a in rp if a.get("skipped"))
        failed = len(rp) - passed - skipped
        names = "\n".join(a["name"] for a in rp)
        missing_required = [needle for needle in REQUIRED_ASSERTIONS if needle not in names]
        ok = (failed == 0 and not missing_required and len(rp) >= MIN_ASSERTIONS
              and net["blocked"] == 0 and net["httpx_blocked"] == 0 and net["provider_attempts"] == 0)
        windows = _is_windows()
        report = {
            "version": "30", "generated_at": T_ON.isoformat(), "replay_at": datetime.now().isoformat(),
            "result": {"ok": ok, "passed": passed, "failed": failed, "skipped": skipped, "total": len(rp),
                       "min_assertions": MIN_ASSERTIONS, "missing_required": missing_required},
            "timeline": {"start": step_outputs[0]["at"], "end": step_outputs[-1]["at"],
                         "steps": [s["at"] for s in step_outputs],
                         "span_hours": round(span_h, 2), "monotonic": monotonic},
            "permissions": {"posix_0600_checked": not windows, "skipped": skipped,
                            "note": ("Windows — NTFS ACL 별도 확인 필요(자동 PASS 아님)" if windows
                                     else "POSIX — stat.S_IMODE 로 0600 실측")},
            "network": {"real_external_calls_blocked": net["blocked"], "httpx_calls_blocked": net["httpx_blocked"],
                        "provider_attempts_blocked": net["provider_attempts"]},
            "external": {"paid_api_calls": offline["provider_attempts"], "paid_usage_files": offline["usage_files"],
                         "slack_posts": 0, "slack_read_calls": 0, "sheet_writes": 0, "cloud_deploys": 0,
                         "not_exercised": ["paid_provider_calls", "slack_posts", "slack_read_calls",
                                           "sheet_writes", "cloud_deploys"]},
            "scenarios": {"on_shift": on_info, "night_quiet": quiet_info, "post_shift": post_info,
                          "chat": chat_info, "memory": memory_info, "proposal": proposal_info,
                          "pre_night": pre_info},
            "assertions": rp,
            "files": {"json": str(out / "replay-v30-report.json"), "markdown": str(out / "replay-v30-report.md")},
        }
        archive._atomic_text(out / "replay-v30-report.json", json.dumps(report, ensure_ascii=False, indent=2))
        archive._atomic_text(out / "replay-v30-report.md", render_markdown(report))
        return report
    finally:
        signals._default_http_get = original_get
        signals._default_resolver = original_resolver
        provider.OpenAICompatProvider.chat = original_p_chat
        provider.OpenAICompatProvider.list_models = original_p_models
        for cls, name, old, _new in transport_patches:
            setattr(cls, name, old)


def render_markdown(report: dict) -> str:
    res = report["result"]
    skipped = int(res.get("skipped") or 0)
    mark = "✓ 통과" if res["ok"] else "✗ 실패"
    if res["ok"] and skipped:
        mark = f"✓ 통과(확인 필요 {skipped}건)"
    tl = report.get("timeline") or {}
    lines = [
        "# jarvis-daemon v30 리플레이 보고서 — 24시간 자비스 생애주기",
        "",
        f"- 결과: **{mark}** — {res['passed']}/{res['total']} 단언"
        + (f" · 확인 필요 {skipped}건(Windows ACL 별도 확인 필요 — 자동 PASS 아님)" if skipped else ""),
        f"- 시간선: {tl.get('start')} → {tl.get('end')} ({tl.get('span_hours')}시간, 단조 증가={tl.get('monotonic')})",
        f"- 권한 검사: {'POSIX 0600 실측' if report['permissions']['posix_0600_checked'] else report['permissions']['note']}",
        f"- 기준 시각: {report['generated_at']}",
        f"- 외부 호출: 실제 HTTP·DNS {report['network']['real_external_calls_blocked']}회(차단) · "
        f"httpx 차단 {report['network']['httpx_calls_blocked']}회 · 제공자 시도 {report['network']['provider_attempts_blocked']}회(차단) · "
        f"유료 사용 흔적 {report['external']['paid_api_calls']}건(token_usage.jsonl {report['external']['paid_usage_files']}개)",
        f"- 외부 효과: Slack 게시·시트 쓰기·클라우드 배포 0 — 경로 미실행({', '.join(report['external']['not_exercised'])})",
        "- 시나리오: 월 21:00 on_shift → 화 03:00 night_quiet → 09:30 post_shift → 10:00 --chat+멀티턴 → "
        "11:00 기억 생애주기 → 12:00 확인 게이트 제안(실행 0) → 18:30 pre_night",
        "",
        "## 단언",
    ]
    for item in report["assertions"]:
        if item.get("skipped"):
            lines.append(f"- [⚠ 확인 필요] {item['name']}" + (f" — {item['detail']}" if item.get("detail") else ""))
        else:
            lines.append(f"- [{'✓' if item['ok'] else '✗'}] {item['name']}"
                         + (f" — {item['detail']}" if item.get("detail") and not item["ok"] else ""))
    if res.get("missing_required"):
        lines.append("- 누락된 필수 단언: " + ", ".join(res["missing_required"]))
    lines += ["", f"_리포트 저장: {report['files']['markdown']} · {report['files']['json']}_", ""]
    return "\n".join(lines)
