"""v30 — 24h Jarvis Life-Cycle Replay (오프라인 · 외부 HTTP 0 · 유료 0 · Slack 게시 0 · 시트 쓰기 0).

하루를 한 번에 걸어 보며 v27~v29 코어를 검증한다(모두 로컬 · 결정적):
 1) 06:00 pre_day 브리핑 — 출근 시각·날씨 확인 창·마감 D-2·시그널 한 줄
 2) 09:00 자연어 --chat 질문 + 멀티턴 후속 질문(세션 0600)
 3) 10:00 --remember → --recall → --forget 기억 생애주기 + PII 거부
 4) 11:00 확인 게이트 제안 — 실행 0(스냅샷 바이트 불변 · pending_approval 만 저장)
 5) 14:00 on_shift(근무 중) P0 만 통과·나머지 보류 → 01:00 night_quiet P0 만 → 21:30 post_shift 퇴근 후 조용히
 6) ALLOW_PAID_API=0 · 실제 HTTP/DNS 0 · httpx 0 · 유료 흔적 0 · Slack 게시 0(경로 미실행) ·
    시트 쓰기 0(경로 미실행) · POSIX 0600 실측(Windows 는 skipped — 거짓 PASS 금지)

실행: python -m debate.jarvis --replay-v30 [--out DIR]
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import archive, assistant_router, bot_commands, memory_store, onboarding, shifts, signals, situational

KST = ZoneInfo("Asia/Seoul")
DAY = datetime(2026, 12, 28, 6, 0, tzinfo=KST)              # 월요일 06:00 — 데이 08:00 출근 2시간 전
ENV = {"ALLOW_PAID_API": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}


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
    """리플레이용 로컬 세계 — 캘린더(월~화 데이) · 카드(마감 D-2) · 시그널 · 예산."""
    root = work / "world"
    snap = root / "state" / "snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    mon = DAY.replace(hour=8)
    tue = mon + timedelta(days=1)
    cal = [_row("데이", mon, 12), _row("데이", tue, 12)]
    (snap / "calendar.json").write_text(json.dumps(cal), encoding="utf8")
    cards = {"as_of": _iso(DAY), "cards": [{"name": "신한 B.Big", "spend": 247990, "target": 270000,
                                             "rate": 0.05, "cap": 30000, "observed_at": _iso(DAY),
                                             "deadline": (DAY.date() + timedelta(days=2)).isoformat()}],
             "fixed_costs": []}
    (snap / "cards.json").write_text(json.dumps(cards), encoding="utf8")
    observed = DAY - timedelta(hours=1)
    raw = [{"type": "fx", "pair": "USD/KRW", "value": 1462.5, "observed_at": _iso(observed),
            "source": "예시 출처", "url": "https://example.com/fx/usd"},
           {"type": "news", "title": "반도체 수출통제 새 규정", "url": "https://example.com/news/1",
            "published_at": _iso(observed), "observed_at": _iso(observed), "source": "예시 피드"}]
    (snap / "signals.json").write_text(json.dumps(signals.build_snapshot([("fixture", raw)], now=DAY, env=ENV)),
                                       encoding="utf8")
    (root / "state" / "budget.json").write_text(json.dumps({
        "day": DAY.date().isoformat(), "tokens": 1200, "limit_tokens": 100000,
        "usd": "0", "limit_usd": "1", "paused": False}), encoding="utf8")
    return root


def _brief_at(root: Path, t: datetime) -> dict:
    ctx = bot_commands.load_context(root, ENV, now=t)
    return situational.brief_from_ctx(ctx, root=root)


def _replay_morning(rp: list[dict], root: Path) -> dict:
    res = _brief_at(root, DAY)
    text = res["text"]
    _report_check(rp, "06:00 pre_day 브리핑 — 모드 판정(데이 08:00 출근 2시간 전)",
                  res["mode"] == "pre_day" and res["calendar_provided"] is True)
    _report_check(rp, "06:00 브리핑 — 출근 시각·출근까지·날씨 확인 창(값은 지어내지 않음)",
                  "데이" in text and "08:00" in text and "날씨 확인 창" in text and "지어내지 않아요" in text)
    _report_check(rp, "06:00 브리핑 — 카드 마감 D-2 P1 통과 · 남은 실적 22,010원 · 시그널 한 줄",
                  any(i["kind"] == "card" and i["priority"] == "P1" for i in res["passed"])
                  and "22,010" in text and "USD/KRW 1462.5" in text)
    _report_check(rp, "06:00 브리핑 — 자연어 프롬프트 힌트 · 외부 호출 0 표기",
                  "--chat" in text and "외부 호출 0회" in text and res["external_calls"] == 0)
    return {"mode": res["mode"], "passed": len(res["passed"]), "deferred": res["deferred_count"]}


def _replay_chat(rp: list[dict], root: Path) -> dict:
    t = DAY.replace(hour=9)
    r1 = assistant_router.chat("이번 주 출근 언제야?", root=root, env=ENV, now=t)
    _report_check(rp, "--chat 자연어: '이번 주 출근 언제야?' → shifts · 이번 주 근무 · 데이",
                  r1["intent"] == "shifts" and "이번 주 근무" in r1["reply"] and "데이" in r1["reply"])
    r2 = assistant_router.chat("신한카드 얼마나 더 써야 해?", root=root, env=ENV, now=t, session_id="demo-day")
    _report_check(rp, "--chat 자연어: '신한카드 얼마나 더 써야 해?' → cards · 신한 B.Big · 남은 실적",
                  r2["intent"] == "cards" and "신한 B.Big" in r2["reply"] and "남은 실적" in r2["reply"])
    r3 = assistant_router.chat("반도체 뉴스 있어?", root=root, env=ENV, now=t)
    _report_check(rp, "--chat 자연어: '반도체 뉴스 있어?' → signals · 반도체 수출통제",
                  r3["intent"] == "signals" and "반도체 수출통제" in r3["reply"])
    r4 = assistant_router.chat("그거 자세히 보여줘", root=root, env=ENV, now=t + timedelta(minutes=1),
                               session_id="demo-day")
    _report_check(rp, "멀티턴 세션: '그거 자세히 보여줘' → 직전 화제(카드)로 후속 답변",
                  r4["intent"] == "followup:cards" and "(이어서)" in r4["reply"] and "신한 B.Big" in r4["reply"])
    spath = root / "state" / "chat_sessions" / "demo-day.json"
    _report_check(rp, "세션 파일 turns 2개 · last_intent=cards", len(json.loads(spath.read_text(encoding="utf8"))["turns"]) == 2)
    _report_permission(rp, "세션 JSON(memory_store 정책과 동일 0600)", spath)
    return {"session": str(spath)}


def _replay_memory(rp: list[dict], root: Path) -> dict:
    t = DAY.replace(hour=10)
    store = memory_store.MemoryStore(root, ENV)
    r1 = store.remember("나이트는 실제 20시 출근", "shift", source="replay", now=t)
    _report_check(rp, "--remember: 근무 리듬 태그로 저장 · provenance(source=replay·created_at)",
                  r1["ok"] and r1["record"]["source"] == "replay" and r1["record"]["created_at"].startswith("2026-12-28T10:00"))
    r2 = store.remember("나이트는 실제 20시 출근", "shift", now=t)          # 중복
    _report_check(rp, "--remember 중복: 공백·대소문자 정규화로 합침(count=2)", r2["ok"] and r2["deduped"] and r2["record"]["count"] == 2)
    store.remember("일요일 저녁에는 장을 미리 본다", "pref", now=t)
    store.remember("연금은 노년까지 묶지 않는다", "decision", now=t)
    hits = store.recall("출근", now=t)
    _report_check(rp, "--recall '출근' → 나이트 메모 1건", len(hits) == 1 and "20시 출근" in hits[0]["note"])
    # TTL — 과거 now 기준 1시간 뒤 만료
    store.remember("알림 일시중지 60분", "shift", now=t, ttl_hours=1)
    _report_check(rp, "TTL 1시간 메모: 30분 뒤 보임 · 61분 뒤 사라짐",
                  any(x["note"] == "알림 일시중지 60분" for x in store.active(now=t + timedelta(minutes=30)))
                  and not any(x["note"] == "알림 일시중지 60분" for x in store.active(now=t + timedelta(minutes=61))))
    # PII 거부 — 값 미노출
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
    return {"memory_id": mem_id}


def _replay_proposal(rp: list[dict], root: Path) -> dict:
    t = DAY.replace(hour=11)
    before = {str(p): p.read_bytes() for p in (root / "state" / "snapshots").glob("*.json")}
    r1 = assistant_router.chat("내일 브리핑 미리 보내", root=root, env=ENV, now=t)
    p1 = r1["proposal"]
    _report_check(rp, "확인 게이트 제안(브리핑 미리보기): executed=false · requires_approval=true · pending_approval",
                  p1["executed"] is False and p1["requires_approval"] is True and p1["status"] == "pending_approval"
                  and p1["action"] == "briefing_preview")
    _report_check(rp, "제안 command: --digest --dry-run --digest-now + 실제 스냅샷 인자(calendar/cards/budget)",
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
    _report_check(rp, "알림 일시중지 제안: published 안 함(executed=false) · 알림 발송을 직접 끄지 않음을 정직 명시",
                  p3["action"] == "snooze_alerts" and p3["executed"] is False and "끄지 않" in p3["impact"])
    _report_check(rp, "제안 실행 0: 스냅샷 파일 바이트 불변 · 기억 파일에 일시중지 미기록",
                  all((root / "state" / "snapshots" / Path(k).name).read_bytes() == v for k, v in before.items())
                  and not any("알림 일시중지 60분" in x["note"] for x in memory_store.MemoryStore(root, ENV).active(now=t)))
    props_path = assistant_router.proposals_path(root)
    props = json.loads(props_path.read_text(encoding="utf8"))
    _report_check(rp, "제안 저장소 state/proposals.jsonl — 3건 모두 pending_approval · executed=false",
                  len(props) == 3 and all(x["status"] == "pending_approval" and x["executed"] is False for x in props))
    _report_permission(rp, "제안 저장소 state/proposals.jsonl", props_path)
    return {"proposals": len(props)}


def _replay_modes(rp: list[dict], root: Path) -> dict:
    # 14:00 on_shift — P0 만 통과, P1/P2 보류
    t14 = DAY.replace(hour=14)
    on = _brief_at(root, t14)
    _report_check(rp, "14:00 on_shift — 근무 중 모드 · P0 만 통과(급한 P0 없으니 통과 0) · P1/P2 보류",
                  on["mode"] == "on_shift" and all(i["priority"] == "P0" for i in on["passed"])
                  and on["deferred_count"] >= 1 and "퇴근 후" in on["next_window"])
    # P0 우회 — 마감 D-1 카드는 근무 중에도 통과
    cards_d1 = {"provided": True, "as_of": t14, "cards": [{
        "name": "신한 B.Big", "spend": 247990, "target": 270000, "rate": 0.05, "cap": 30000,
        "deadline": (t14.date() + timedelta(days=1)).isoformat(), "remaining_to_target": 22010,
        "observed_stale": False}], "fixed_costs": [], "overdue_fixed_costs": [], "warnings": [], "totals": {}}
    ctx14 = bot_commands.load_context(root, ENV, now=t14)
    plan14 = shifts.plan(ctx14.get("calendar_rows"), t14)
    p0 = situational.build(t14, plan=plan14, cards_summary=cards_d1)
    _report_check(rp, "on_shift P0 우회 — 마감 D-1 카드는 근무 중에도 통과(P0) · P2 시그널은 보류",
                  p0["mode"] == "on_shift" and any(i["priority"] == "P0" and i["kind"] == "card" for i in p0["passed"])
                  and all(i["priority"] != "P0" for i in p0["deferred"]))
    # 01:00 night_quiet — 나이트 근무 중 깊은 밤
    cal_path = root / "state" / "snapshots" / "calendar.json"
    cal_backup = cal_path.read_text(encoding="utf8")
    tue_night_log = _row("나이트", (DAY + timedelta(days=1)).replace(hour=8), 24)   # 로깅 08:00 → 실제 20:00
    cal_path.write_text(json.dumps(json.loads(cal_backup) + [tue_night_log]), encoding="utf8")
    # 나이트 로깅이 화요일 08:00(실제 화요일 20:00 출근) → 수요일 03:00 은 나이트 근무 중 깊은 밤
    t03 = DAY.replace(hour=0) + timedelta(days=2, hours=3)
    night = _brief_at(root, t03)
    _report_check(rp, "수요일 03:00 night_quiet — 나이트 근무 중 깊은 밤 · P0 만 통과 · P1/P2 보류",
                  night["mode"] == "night_quiet" and all(i["priority"] == "P0" for i in night["passed"])
                  and night["deferred_count"] >= 1)
    cal_path.write_text(cal_backup, encoding="utf8")                         # 원래 캘린더 복원
    # 21:30 post_shift — 데이 20:00 퇴근 뒤 조용히 쉬기
    t21 = DAY.replace(hour=21, minute=30)
    post = _brief_at(root, t21)
    _report_check(rp, "21:30 post_shift — 퇴근 후 휴식 · P0 만 통과 · 내일 준비(다음 근무) · 조용히 쉬어 갈 시간",
                  post["mode"] == "post_shift" and all(i["priority"] == "P0" for i in post["passed"])
                  and post["deferred_count"] >= 1 and "조용히 쉬어" in post["text"] and "다음 근무" in post["text"])
    _report_check(rp, "post_shift 헤드라인은 차분한 어조(퇴근)", "퇴근" in post["headline"])
    # 알림 일시중지 기억이 살아 있으면 pre_day 에서도 P0 만
    memory_store.MemoryStore(root, ENV).remember("알림 일시중지 60분", "shift", now=DAY, ttl_hours=1.0)
    snz = _brief_at(root, DAY.replace(hour=6, minute=30))
    _report_check(rp, "기억의 '알림 일시중지' TTL 메모가 살아 있으면 pre_day 에서도 P0 만 통과",
                  snz["snooze"] is not None and all(i["priority"] == "P0" for i in snz["passed"])
                  and snz["deferred_count"] >= 1 and "일시중지" in snz["headline"])
    # 정리 — 리플레이가 만든 일시중지 메모 제거
    for rec in [r for r in memory_store.MemoryStore(root, ENV).active(now=DAY)
                if r["note"].startswith("알림 일시중지")]:
        memory_store.MemoryStore(root, ENV).forget(rec["id"], now=DAY)
    return {"modes": [on["mode"], night["mode"], post["mode"]]}


def _replay_offline(rp: list[dict], work: Path, net: dict) -> dict:
    _report_check(rp, "실제 외부 HTTP·DNS 호출 0회(차단 계수 0)", net["blocked"] == 0, f"blocked={net['blocked']}")
    _report_check(rp, "httpx 외부 호출 경로 차단·계측 — 호출 0회", net["httpx_blocked"] == 0,
                  f"httpx_blocked={net['httpx_blocked']}")
    usage_files = len(list(work.rglob("token_usage.jsonl")))
    _report_check(rp, "실측 — ALLOW_PAID_API=0 · token_usage.jsonl 0개 · 유료 사용 흔적 0건", usage_files == 0,
                  f"files={usage_files}")
    template = onboarding.env_template_text()
    pairs = dict(line.split("=", 1) for line in template.splitlines() if "=" in line and not line.startswith("#"))
    _report_check(rp, "템플릿 안전 기본값: ALLOW_PAID_API=0 · 새 스위치 전부 OFF",
                  pairs.get("ALLOW_PAID_API") == "0" and pairs.get("BOT_COMMANDS_ENABLED") == "0")
    return {"usage_files": usage_files}


def _new_run_dir(out: Path) -> Path:
    for _ in range(50):
        candidate = out / f"run-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        if not candidate.exists() and not candidate.is_symlink():
            candidate.mkdir(parents=True)
            return candidate
    raise RuntimeError("실행 폴더 이름을 만들지 못했습니다")


def run_replay_v30(out_dir: Path | str | None = None) -> dict:
    """v30 24시간 자비스 생애주기 리플레이 한 번 — 외부 HTTP·유료 호출 0을 스스로 차단·계측한다."""
    net = {"blocked": 0, "httpx_blocked": 0}
    original_get = signals._default_http_get
    original_resolver = signals._default_resolver

    def blocked_get(*_args, **_kwargs):
        net["blocked"] += 1
        raise RuntimeError("external HTTP blocked in replay-v30")

    def blocked_resolver(host):
        net["blocked"] += 1
        raise RuntimeError(f"external DNS blocked in replay-v30: {host}")

    signals._default_http_get = blocked_get
    signals._default_resolver = blocked_resolver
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
        out = Path(out_dir) if out_dir is not None else Path("reports") / "replay-v30-2026-12-28"
        if out.is_symlink():
            raise ValueError("출력 경로가 심볼릭 링크입니다")
        out = archive.ensure_safe_out(out)
        out = _new_run_dir(out)
        work = out / "work"
        work.mkdir(parents=True, exist_ok=True)
        root = _make_world(work)
        rp: list[dict] = []
        morning = _replay_morning(rp, root)
        chat_info = _replay_chat(rp, root)
        memory_info = _replay_memory(rp, root)
        proposal_info = _replay_proposal(rp, root)
        modes = _replay_modes(rp, root)
        offline = _replay_offline(rp, work, net)
        passed = sum(1 for a in rp if a["ok"] and not a.get("skipped"))
        skipped = sum(1 for a in rp if a.get("skipped"))
        failed = len(rp) - passed - skipped
        windows = _is_windows()
        report = {
            "version": "30", "generated_at": DAY.isoformat(), "replay_at": datetime.now().isoformat(),
            "result": {"ok": failed == 0 and passed > 0, "passed": passed, "failed": failed, "skipped": skipped,
                       "total": len(rp)},
            "permissions": {"posix_0600_checked": not windows, "skipped": skipped,
                            "note": ("Windows — NTFS ACL 별도 확인 필요(자동 PASS 아님)" if windows
                                     else "POSIX — stat.S_IMODE 로 0600 실측")},
            "network": {"real_external_calls_blocked": net["blocked"], "httpx_calls_blocked": net["httpx_blocked"]},
            "external": {"paid_api_calls": 0, "paid_usage_files": offline["usage_files"], "slack_posts": 0,
                         "slack_read_calls": 0, "sheet_writes": 0, "cloud_deploys": 0,
                         "not_exercised": ["slack_posts", "slack_read_calls", "sheet_writes", "cloud_deploys"]},
            "scenarios": {"morning": morning, "chat": chat_info, "memory": memory_info,
                          "proposal": proposal_info, "modes": modes},
            "assertions": rp,
            "files": {"json": str(out / "replay-v30-report.json"), "markdown": str(out / "replay-v30-report.md")},
        }
        archive._atomic_text(out / "replay-v30-report.json", json.dumps(report, ensure_ascii=False, indent=2))
        archive._atomic_text(out / "replay-v30-report.md", render_markdown(report))
        return report
    finally:
        signals._default_http_get = original_get
        signals._default_resolver = original_resolver
        for cls, name, old, _new in transport_patches:
            setattr(cls, name, old)


def render_markdown(report: dict) -> str:
    res = report["result"]
    skipped = int(res.get("skipped") or 0)
    mark = "✓ 통과" if res["ok"] else "✗ 실패"
    if res["ok"] and skipped:
        mark = f"✓ 통과(확인 필요 {skipped}건)"
    lines = [
        "# jarvis-daemon v30 리플레이 보고서 — 24시간 자비스 생애주기",
        "",
        f"- 결과: **{mark}** — {res['passed']}/{res['total']} 단언"
        + (f" · 확인 필요 {skipped}건(Windows ACL 별도 확인 필요 — 자동 PASS 아님)" if skipped else ""),
        f"- 권한 검사: {'POSIX 0600 실측' if report['permissions']['posix_0600_checked'] else report['permissions']['note']}",
        f"- 기준 시각: {report['generated_at']}",
        f"- 외부 호출: 실제 HTTP·DNS {report['network']['real_external_calls_blocked']}회(차단) · "
        f"httpx 차단 {report['network']['httpx_calls_blocked']}회 · 유료 흔적 {report['external']['paid_api_calls']}건"
        f"(token_usage.jsonl {report['external']['paid_usage_files']}개)",
        f"- 외부 효과: Slack 게시 0 · 시트 쓰기 0 · 클라우드 배포 0 — 이 리플레이에서 경로 미실행"
        f"({', '.join(report['external']['not_exercised'])})",
        "- 시나리오: 06:00 pre_day 브리핑 → 09:00 --chat Q&A+멀티턴 세션 → 10:00 기억 생애주기+PII 거부 → "
        "11:00 확인 게이트 제안(실행 0) → 14:00 on_shift P0 만·P0 우회 → 03:00 night_quiet → 21:30 post_shift 퇴근 후",
        "",
        "## 단언",
    ]
    for item in report["assertions"]:
        if item.get("skipped"):
            lines.append(f"- [⚠ 확인 필요] {item['name']}" + (f" — {item['detail']}" if item.get("detail") else ""))
        else:
            lines.append(f"- [{'✓' if item['ok'] else '✗'}] {item['name']}"
                         + (f" — {item['detail']}" if item.get("detail") and not item["ok"] else ""))
    lines += ["", f"_리포트 저장: {report['files']['markdown']} · {report['files']['json']}_", ""]
    return "\n".join(lines)
