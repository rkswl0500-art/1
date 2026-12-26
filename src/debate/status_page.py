"""v15 — 제로 의존성 로컬 상태 대시보드(한 장짜리 HTML) — 외부 CDN/JS 라이브러리 0 · 인라인 CSS + 인라인 SVG.

  python -m debate.jarvis --render-status [--status-out PATH] [--status-now ISO]
      [--status-calendar FILE] [--status-cards FILE] [--status-budget FILE] [--status-no-doctor]

한 장에: 엔진 상태·임대 주체 · 오늘/이번 주 3교대 타임라인(SVG) · 카드 실적 프로그레스 바 ·
API 토큰/USD 게이지 · 능동 알림·폴백 큐 · Slack 무료 플랜 D-day · doctor 체크 배지.

원칙
  - 외부 요청 0: `<link>`·`<script src>`·`@import`·외부 이미지 없음. CSP meta
    `default-src 'none'; style-src 'unsafe-inline'; img-src data:` 를 넣는다.
  - 데이터에서 온 모든 문자열은 html.escape 로 이스케이프한다.
  - 데이터가 없으면 "데이터 없음"으로 표시한다 — Mock·임의 값으로 채우지 않는다.
  - 출력물은 로컬 전용(실데이터 포함 가능). Git 저장소 안이면 무시된(ignored) 경로에만 쓴다
    (archive.ensure_safe_out). 렌더 결과는 pii_guard.scan_text 로 한 번 더 확인한다.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from . import archive, daily_digest, doctor, lease, pii_guard, shifts, signals as signals_mod, snapshots
from .connectors import StateBudgetSource
from .watchers.calendar import KST

CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
AUTO = object()
DEFAULT_FREE_PLAN_DATE = "2027-01-02"          # dobi 워크스페이스 Slack 무료 플랜 전환일 (env SLACK_FREE_PLAN_DATE 로 바꿈)
DEFAULT_DAILY_TOKENS = 100000
DEFAULT_DAILY_USD = "1"
SHIFT_COLORS = {"오피스": "#3b82f6", "데이": "#16a34a", "나이트": "#7c3aed"}
TIMELINE_DAYS = 7
SVG_W = 980
SVG_LABEL_W = 52
SVG_DAY_H = 30
SVG_PAD = 14


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _kst(now: datetime | None) -> datetime:
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return default


def _read_jsonl(path: Path) -> list[dict]:
    out = []
    try:
        text = path.read_text(encoding="utf8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def load_budget_snapshot(path: Path | str, env=None, now: datetime | None = None) -> dict | None:
    """예산 스냅샷 엄격 검증(v13 StateBudgetSource · v12 validate_budget 재사용).

    빠진 필드를 0·False·기본 한도로 지어내지 않는다 — 없거나 손상되면 SnapshotError, 파일이 없으면 None.
    """
    return StateBudgetSource(path, env or {}, now=now).snapshot()


def _clip(text, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ── 데이터 모으기 ─────────────────────────────────────────────────────────────
def collect_status(now: datetime | None = None, root: Path | str | None = None, env: dict | None = None, *,
                   calendar_rows=AUTO, cards_snapshot=AUTO, budget_snapshot=AUTO,
                   doctor_checks=AUTO, free_plan_date: str | None = None, do_doctor: bool = True,
                   show_texts: bool = False, calendar_coverage=None,
                   signals=AUTO, bot_checks=AUTO) -> dict:
    """대시보드에 그릴 값 묶음. 입력이 없으면 "없음"으로 둔다(지어내지 않는다).

    show_texts=False(기본)면 폴백 큐·능동 알림의 **본문은 표시하지 않는다**(상태·건수·키만) —
    PII 정규식에 걸리지 않는 업무 내용·키가 화면 파일에 남지 않게.
    """
    now = _kst(now)
    root = Path(root) if root is not None else Path.cwd()
    env = dict(os.environ) if env is None else env
    snapshot_dir = Path((env.get("DIGEST_SNAPSHOT_DIR") or "state/snapshots").strip())
    if not snapshot_dir.is_absolute():
        snapshot_dir = root / snapshot_dir
    notes: list[str] = []

    # 엔진 상태·임대 주체
    mode = lease.read_mode(root)
    lease_raw = _read_json(root / "state" / "lease.json", None)
    processed = _read_json(root / "state" / "processed.json", None)
    if not isinstance(processed, dict):
        processed = {}
    jobs = processed.get("jobs") if isinstance(processed.get("jobs"), dict) else {}
    done = processed.get("done") if isinstance(processed.get("done"), list) else []
    # 임대 판정 — lease._alive(heartbeat_epoch · ttl_s) 경계와 맞춘다: now_epoch - heartbeat < ttl
    lease_present = (root / "state" / "lease.json").is_file()
    lease_info = None
    lease_state = "no_lease"
    if lease_present:
        if not isinstance(lease_raw, dict):
            lease_state = "lease_corrupt"              # JSON 깨짐·형식 오류 — '정상' 이 아니다
        else:
            lease_info = {"owner": lease_raw.get("owner"), "heartbeat_at": lease_raw.get("heartbeat_at"),
                          "ttl_s": lease_raw.get("ttl_s")}
            try:
                float(lease_raw.get("heartbeat_epoch"))
                float(lease_raw.get("ttl_s"))
            except (TypeError, ValueError):
                lease_state = "lease_corrupt"
            else:
                lease_state = "lease_ok" if lease._alive(lease_raw, now.timestamp()) else "lease_expired"
    lease_expired = lease_state == "lease_expired"
    processed_present = bool(processed)
    if processed.get("hold"):
        engine_state = "hold"
    elif not processed_present:
        engine_state = "no_state"               # state/processed.json 없음 — '정상'이라고 하지 않는다
    elif lease_state != "lease_ok":
        engine_state = lease_state              # 임대 없음 · 손상 · 만료 — 모두 '정상' 이 아니다
    else:
        engine_state = "ok"
    engine = {
        "mode": mode or "미설정 (pc 기본)",
        "lease": lease_info,
        "lease_state": lease_state,
        "lease_expired": lease_expired,
        "state": engine_state,
        "hold": bool(processed.get("hold")),
        "jobs": len(jobs),
        "deferred": sum(1 for j in jobs.values() if isinstance(j, dict) and j.get("deferred")),
        "done": len(done),
        "processed_present": processed_present,
    }

    # 3교대 (캘린더 스냅샷)
    rows = calendar_rows
    if rows is AUTO:
        cal = _read_json(snapshot_dir / "calendar.json", None)
        rows = cal if isinstance(cal, list) else None
        if rows is None:
            notes.append(f"캘린더 스냅샷 없음 ({snapshot_dir.name}/calendar.json)")
    plan = None
    # v17 — 조회 범위(coverage)는 **이 행들이 실제로 조회된 범위**와 함께만 넘긴다(예: v18 파이프라인이
    # 같은 조회 결과로 스냅샷과 같이 넘김). 데몬 state 의 실시간 coverage 를 별도 calendar.json 에 적용하지 않는다 —
    # 오래된 스냅샷이 검증된 데이터인 척하는 것을 막기 위해서다.
    coverage = None
    if calendar_coverage is not None:
        try:
            cov_start, cov_end = calendar_coverage
            cov_start, cov_end = _kst(cov_start), _kst(cov_end)
            if cov_start < cov_end:
                coverage = (cov_start, cov_end)
        except (TypeError, ValueError):
            coverage = None
    try:
        plan = shifts.plan(rows if rows is not None else None, now, coverage=coverage)
    except (ValueError, KeyError, TypeError) as exc:
        notes.append(f"캘린더 스냅샷을 읽지 못함: {type(exc).__name__}")

    # 카드·고정비 (스냅샷)
    cards_raw = cards_snapshot
    if cards_raw is AUTO:
        snap = _read_json(snapshot_dir / "cards.json", None)
        cards_raw = snap if isinstance(snap, dict) else None
        if cards_raw is None:
            notes.append(f"카드 스냅샷 없음 ({snapshot_dir.name}/cards.json)")
    cards = None
    try:
        cards = daily_digest.card_summary(cards_raw, now) if cards_raw is not None else None
    except (daily_digest.DigestInputError, KeyError, ValueError, TypeError) as exc:
        notes.append(f"카드 스냅샷을 읽지 못함: {type(exc).__name__}")
    cards_age_hours = None
    if cards and cards.get("provided") and cards.get("as_of") is not None:
        cards_age_hours = round((now - _kst(cards["as_of"])).total_seconds() / 3600, 1)

    # 예산 (살아 있는 state/budget.json) — v13 StateBudgetSource 로 엄격 검증한다
    budget_note = None
    budget_snap = None
    if budget_snapshot is AUTO:
        live_path = root / "state" / "budget.json"
        if not live_path.is_file():
            budget_note = "예산 상태 없음 (state/budget.json)"
        else:
            try:
                budget_snap = load_budget_snapshot(live_path, env, now)
            except snapshots.SnapshotError as exc:
                budget_note = f"예산 상태 손상·거부: {exc}"
    elif isinstance(budget_snapshot, dict):
        try:
            snapshots.validate_budget(budget_snapshot, now=now)       # 화이트리스트·필수 필드·형식
            budget_snap = {k: budget_snapshot.get(k) for k in
                           ("day", "tokens", "limit_tokens", "usd", "limit_usd", "paused")}
        except (snapshots.SnapshotError, KeyError, ValueError, TypeError) as exc:
            budget_note = f"예산 스냅샷 거부: {exc}"
    elif budget_snapshot is not None:
        budget_note = "예산 스냅샷 형식 오류"
    budget = None
    if isinstance(budget_snap, dict):
        try:
            tokens = float(budget_snap["tokens"])
            usd = float(str(budget_snap["usd"]))
            limit_tokens = float(budget_snap["limit_tokens"])
            limit_usd = float(str(budget_snap["limit_usd"]))
            budget = {
                "day": budget_snap.get("day"), "today_ok": budget_snap.get("day") == now.date().isoformat(),
                "tokens": int(tokens), "limit_tokens": int(limit_tokens),
                "usd": str(budget_snap["usd"]), "limit_usd": str(budget_snap["limit_usd"]),
                "pct_tokens": round(tokens / limit_tokens * 100, 1) if limit_tokens > 0 else None,
                "pct_usd": round(usd / limit_usd * 100, 1) if limit_usd > 0 else None,
                "paused": bool(budget_snap.get("paused")), "warned": bool(budget_snap.get("warned")),
            }
        except (TypeError, ValueError, ZeroDivisionError):
            budget = None
            budget_note = "예산 상태를 읽지 못함"
    if budget_note:
        notes.append(budget_note)

    # 능동 알림·폴백 큐
    proactive_records = []
    pro = processed.get("proactive") if isinstance(processed.get("proactive"), dict) else {}
    recs = pro.get("records") if isinstance(pro.get("records"), dict) else {}
    for tid, rec in recs.items():
        if not isinstance(rec, dict):
            continue
        proactive_records.append({
            "id": tid, "type": rec.get("type"), "score": rec.get("score"),
            "last_attempt": rec.get("last_attempt"), "last_delivered": rec.get("last_delivered"),
            "cancelled_at": rec.get("cancelled_at"),
        })
    proactive_records.sort(key=lambda r: str(r.get("last_attempt") or ""), reverse=True)
    proactive_jobs = []
    for key, job in jobs.items():
        if isinstance(job, dict) and job.get("notice") == "proactive":
            proactive_jobs.append({"key": key, "type": job.get("proactive_type"),
                                   "deferred": bool(job.get("deferred")),
                                   "body": _clip(job.get("body"), 120) if show_texts else None})
    fb_state = _read_json(root / "state" / "fallback.json", None)
    fb_entries = _read_jsonl(root / "logs" / "fallback" / "queue.jsonl")
    fb_counts: dict[str, int] = {}
    for e in fb_entries:
        st = str(e.get("status") or "?")
        fb_counts[st] = fb_counts.get(st, 0) + 1
    fb_pending = [{"id": e.get("id"), "key": e.get("key"), "status": e.get("status"),
                   "priority": e.get("priority"), "attempts": e.get("attempts"),
                   "text": _clip(e.get("text"), 120) if show_texts else None}
                  for e in fb_entries if e.get("status") in {"queued", "ambiguous"}]
    fallback = {
        "active": bool(isinstance(fb_state, dict) and fb_state.get("fallback_active")),
        "next_probe_at": fb_state.get("next_probe_at") if isinstance(fb_state, dict) else None,
        "counts": fb_counts, "pending": fb_pending[-8:], "pending_total": len(fb_pending),
        "entries_total": len(fb_entries),
    }

    # Slack 무료 플랜 D-day
    transition = free_plan_date or (env.get("SLACK_FREE_PLAN_DATE") or "").strip() or DEFAULT_FREE_PLAN_DATE
    free_plan = None
    try:
        report = archive.free_plan_report(now, transition=transition)
        free_plan = {"transition": report.get("transition"), "boundary": report.get("boundary"),
                     "days_left": report.get("days_left"), "transitioned": report.get("transitioned"),
                     "warnings": report.get("warnings") or []}
    except ValueError:
        notes.append("무료 플랜 전환일 형식 오류")

    # doctor 체크 배지 (오프라인 — 외부 호출 없음)
    checks = doctor_checks
    doctor_note = None
    if checks is AUTO:
        if do_doctor:
            try:
                checks = asyncio.run(doctor.diagnose(root, env, online=False, web=None))
            except Exception as exc:  # noqa: BLE001 - 진단 실패가 대시보드를 막지 않게
                checks = None
                doctor_note = f"doctor 실행 실패: {type(exc).__name__}"
        else:
            checks = None
            doctor_note = "doctor 생략(--status-no-doctor)"

    # v22 — 환율·반도체·정책 시그널 (스냅샷 있으면 검증·신선도만 보여 준다)
    sig_data = signals
    if sig_data is AUTO:
        sig_data = _read_json(snapshot_dir / "signals.json", None)
    signal_model: dict = {"provided": False, "fresh": [], "stale": 0, "future": 0, "quarantined": 0,
                          "error": None, "note": None}
    if sig_data is not None:
        signal_model["provided"] = True
        try:
            summary = signals_mod.validate_signals(sig_data, now=now, env=env)
            usable = signals_mod.usable_signals(sig_data, now=now, env=env)
            signal_model["fresh"] = [{"line": signals_mod.safe_signal_line(rec, env=env), "severity": rec.get("severity"),
                                      "category": rec.get("category")} for rec in usable[:8]]
            signal_model["stale"] = summary["stale"]
            signal_model["future"] = summary["future"]
            signal_model["quarantined"] = summary["quarantined"]
        except signals_mod.SignalError as exc:
            signal_model["error"] = str(exc)[:120]
            notes.append(f"시그널 스냅샷 거부: {signal_model['error']}")
    else:
        signal_model["note"] = "시그널 스냅샷 없음 — 아직 수집하지 않았어요(미수집)"

    # v22 — 봇 명령 준비 상태 (읽기 전용 · 기본 OFF · 허용 목록 설정 여부만)
    if bot_checks is AUTO:
        from . import bot_commands                       # 지연 임포트 — 순환 임포트 방지
        enabled = str(env.get("BOT_COMMANDS_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
        bot_checks = {
            "enabled": enabled,
            "allowed_users": bool((env.get("BOT_ALLOWED_USERS") or "").strip()),
            "allowed_channels": bool((env.get("BOT_ALLOWED_CHANNELS") or "").strip()),
            "commands": list(bot_commands.COMMANDS),
        }

    # v29 — 상황 인지 모드 · 기억 하이라이트 · 자연어 프롬프트 힌트 (외부 호출 0)
    sit = None
    try:
        from . import situational as situational_mod
        memory_items: list[dict] = []
        mem_summary = "기억 — 저장된 기억 없음"
        try:
            mem_store = situational_mod.memory_store.MemoryStore(root, env)
            active_mem = mem_store.active(now)
            if show_texts:
                memory_items = active_mem
                mem_summary = mem_store.summary(now=now, max_chars=240)
            else:
                # 기본(show_texts=False): 기억 **원문은 HTML에 넣지 않는다** — 건수·분류만.
                # 일시중지 판정에 쓰려고 정확한 제어 문구('알림 일시중지 N분') 항목만 넘긴다(개인 메모 아님).
                memory_items = [dict(r) for r in active_mem if situational_mod.is_snooze(r, now)]
                mem_summary = situational_mod.memory_counts_summary(active_mem)
        except situational_mod.memory_store.MemoryStoreError:
            mem_summary = "기억 저장소를 읽지 못했어요 — 원본 보존 중"
        sig_line = None
        fresh_sig = signal_model.get("fresh") or []
        if fresh_sig and not signal_model.get("error"):
            sig_line = fresh_sig[0].get("line")
        sit = situational_mod.build(now, plan=plan, cards_summary=cards, free_plan=free_plan,
                                    signal_line=sig_line,
                                    signal_warning=(signal_model["error"][:80] if signal_model.get("error") else None),
                                    memory_items=memory_items, memory_summary=mem_summary)
    except Exception as exc:  # noqa: BLE001 - 상황 인지 실패가 대시보드를 막지 않게
        notes.append(f"상황 인지 계산 실패: {type(exc).__name__}")

    return {
        "generated_at": now.isoformat(), "now": now, "root_name": root.name,
        "engine": engine, "plan": plan, "cards": cards, "cards_age_hours": cards_age_hours,
        "show_texts": bool(show_texts),
        "budget": budget, "proactive": {"records": proactive_records[:8], "jobs": proactive_jobs},
        "fallback": fallback, "free_plan": free_plan,
        "signals": signal_model, "bot": bot_checks, "situational": sit,
        "doctor": checks, "doctor_note": doctor_note, "notes": notes,
    }


# ── HTML 조각 ────────────────────────────────────────────────────────────────
def _svg_timeline(plan: dict | None, now: datetime) -> str:
    """이번 주 7일 × 하루 24시간 타임라인(인라인 SVG).

    가로축은 **하루 24시간**이다 — 근무 막대는 날짜 행마다 그날 [00:00, 24:00) 과 겹치는 부분만 그려
    자정을 넘는 나이트 근무(20:00~익일 08:00)는 두 날짜 행에 나눠 그린다. 현재 시각 표시선도 그날 행 안의 좌표다.
    """
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    plot_w = SVG_W - SVG_LABEL_W - SVG_PAD
    height = SVG_PAD + TIMELINE_DAYS * SVG_DAY_H + 24
    out = [f'<svg viewBox="0 0 {SVG_W} {height}" width="100%" role="img" aria-label="이번 주 3교대 타임라인" '
           f'xmlns="http://www.w3.org/2000/svg">']
    out.append(f'<rect x="0" y="0" width="{SVG_W}" height="{height}" rx="10" fill="#0f172a"/>')
    for d in range(TIMELINE_DAYS + 1):
        x = SVG_LABEL_W + plot_w * d / TIMELINE_DAYS
        out.append(f'<line x1="{x:.1f}" y1="{SVG_PAD}" x2="{x:.1f}" y2="{SVG_PAD + TIMELINE_DAYS * SVG_DAY_H}" '
                   f'stroke="#1e293b" stroke-width="1"/>')
        if d < TIMELINE_DAYS:
            day = day0 + timedelta(days=d)
            label = f"{day.month}/{day.day}"
            out.append(f'<text x="4" y="{SVG_PAD + d * SVG_DAY_H + 20}" fill="#cbd5e1" font-size="12">{_esc(label)}</text>')
    for h in (0, 6, 12, 18, 24):
        x = SVG_LABEL_W + plot_w * h / 24
        out.append(f'<text x="{x:.1f}" y="{height - 8}" fill="#94a3b8" font-size="11" text-anchor="middle">{h}시</text>')
    if plan and plan.get("provided"):
        for s in plan.get("shifts") or []:
            color = SHIFT_COLORS.get(s["kind"], "#64748b")
            label = _esc(s["kind"])
            for d in range(TIMELINE_DAYS):
                day_a = day0 + timedelta(days=d)
                day_b = day_a + timedelta(days=1)
                a, b = max(s["start"], day_a), min(s["end"], day_b)
                if b <= a:
                    continue
                x = SVG_LABEL_W + plot_w * (a - day_a).total_seconds() / 86400
                w = plot_w * (b - a).total_seconds() / 86400
                y = SVG_PAD + d * SVG_DAY_H + 3
                out.append(f'<rect x="{x:.1f}" y="{y}" width="{max(w, 2):.1f}" height="{SVG_DAY_H - 6}" '
                           f'rx="4" fill="{color}"><title>{label}</title></rect>')
    # 현재 시각 표시선 — 오늘이 속한 날짜 행 안에서 하루 24시간 기준 좌표
    d_now = (now - day0).days
    if 0 <= d_now < TIMELINE_DAYS:
        day_a = day0 + timedelta(days=d_now)
        mx = SVG_LABEL_W + plot_w * (now - day_a).total_seconds() / 86400
        out.append(f'<line x1="{mx:.1f}" y1="{SVG_PAD + d_now * SVG_DAY_H}" x2="{mx:.1f}" '
                   f'y2="{SVG_PAD + (d_now + 1) * SVG_DAY_H}" stroke="#f59e0b" stroke-width="2"/>')
        out.append(f'<circle cx="{mx:.1f}" cy="{SVG_PAD + d_now * SVG_DAY_H}" r="4" fill="#f59e0b"/>')
    out.append("</svg>")
    return "".join(out)


def _bar(label: str, pct: float | None, detail: str, warn: bool = False) -> str:
    width = 0.0 if pct is None else max(0.0, min(100.0, float(pct)))
    cls = "bar warn" if warn or width >= 80 else "bar"
    return (f'<div class="gauge"><div class="gauge-head"><span>{_esc(label)}</span><span>{_esc(detail)}</span></div>'
            f'<div class="track"><div class="{cls}" style="width:{width:.1f}%"></div></div></div>')


def _badge(status: str) -> tuple[str, str]:
    if status == "ok":
        return "✓", "ok"
    if status == "warn":
        return "!", "warn"
    return "✗", "fail"


def render_html(model: dict) -> str:
    """모델 → 한 장짜리 HTML(문자열). 모든 값은 html.escape 로 이스케이프한다."""
    now = model["now"]
    eng = model["engine"]
    plan = model.get("plan")
    cards = model.get("cards")
    budget = model.get("budget")
    fb = model["fallback"]
    fp = model.get("free_plan")
    checks = model.get("doctor")

    parts: list[str] = []
    parts.append(f"<header><h1>자비스 상태 대시보드</h1>"
                 f"<p class='sub'>기준 {_esc(now.strftime('%Y-%m-%d %H:%M KST'))} · "
                 f"운영 주체 <b>{_esc(eng['mode'])}</b> · 외부 요청 0 · 외부 스크립트 0</p></header>")

    # 엔진·임대
    lease_line = "임대 없음"
    if eng.get("lease_state") == "lease_corrupt":
        lease_line = "임대 파일 손상"
    elif isinstance(eng.get("lease"), dict):
        l = eng["lease"]
        lease_line = f"owner {l.get('owner') or '-'} · heartbeat {l.get('heartbeat_at') or '-'} · ttl {l.get('ttl_s') or '-'}s"
    engine_badge = {
        "hold": "HOLD — .bak 복구, 대조 대기",
        "no_state": "상태 파일 없음 — 실행 기록 없음",
        "no_lease": "임대 없음 — 지금 실행 중인 데몬 없음",
        "lease_corrupt": "임대 파일 손상 — 확인 필요",
        "lease_expired": "임대 만료 — 지금 실행 중인 데몬 없음",
        "ok": "정상",
    }.get(eng.get("state"), "확인 필요")
    parts.append(
        "<section><h2>엔진 상태</h2><div class='grid'>"
        f"<div class='card'><div class='k'>운영 주체 모드</div><div class='v'>{_esc(eng['mode'])}</div></div>"
        f"<div class='card'><div class='k'>임대</div><div class='v small'>{_esc(lease_line)}</div></div>"
        f"<div class='card'><div class='k'>처리 상태</div><div class='v'>{_esc(engine_badge)}</div>"
        f"<div class='d'>대기 작업 {eng['jobs']} · 보류 {eng['deferred']} · 완료 이력 {eng['done']}</div></div>"
        "</div></section>"
    )

    # v29 — 자비스 모드 배지 + 기억 하이라이트 + 자연어 힌트 (모든 값 _esc 로 이스케이프)
    sit = model.get("situational")
    if sit:
        sit_items = "".join(
            f"<li><b>{_esc(it.get('priority'))}</b> · {_esc(it.get('title'))}</li>"
            for it in (sit.get("passed") or [])[:6])
        mem = sit.get("memory_summary") or ""
        mem_html = (f"<p class='note'>기억: {_esc(mem.replace(chr(10), ' · '))}</p>"
                    if mem and "저장된 기억 없음" not in mem else "")
        parts.append(
            "<section><h2>자비스 모드</h2><div class='grid'>"
            f"<div class='card'><div class='k'>지금 모드</div><div class='v'>{_esc(sit.get('mode_label'))}</div>"
            f"<div class='d'>{_esc(sit.get('headline'))}</div></div>"
            f"<div class='card'><div class='k'>보류 알림</div><div class='v'>{int(sit.get('deferred_count') or 0)}건</div>"
            f"<div class='d'>모아 드릴 창: {_esc(sit.get('next_window'))}</div></div>"
            "</div>"
            + (f"<ul class='list'>{sit_items}</ul>" if sit_items else "<p class='empty'>지금 급한 항목 없음</p>")
            + mem_html
            + ("<p class='note warn-t'>캘린더 조회 범위 미확인 — 임박 근무·휴무를 단정하지 않았어요</p>"
               if sit.get("coverage_unknown") else "")
            + "<p class='note'>미리보기 — 알림 예약·발송을 제어하지 않아요(외부 호출 0)</p>"
            + f"<p class='note'>{_esc(sit.get('prompt_hint'))}</p></section>"
        )

    # 3교대
    if plan and plan.get("provided"):
        cur = plan.get("current")
        nxt = plan.get("next")
        cur_txt = (f"{cur['kind']} {cur['start']:%m/%d %H:%M}~{cur['end']:%m/%d %H:%M}" if cur else "지금 근무 중 아님")
        nxt_txt = (f"{nxt['kind']} {nxt['start']:%m/%d %H:%M} 출근 · {shifts._when(plan['starts_in_min'])} 뒤"
                   if nxt and plan.get("starts_in_min") is not None else "다음 근무 없음(조회 범위 안)")
        week = plan.get("week") or []
        week_lines = "".join(
            f"<li><span class='dot' style='background:{SHIFT_COLORS.get(s['kind'], '#64748b')}'></span>"
            f"{_esc(s['kind'])} {_esc(s['start'].strftime('%m/%d %H:%M'))}~{_esc(s['end'].strftime('%m/%d %H:%M'))} "
            f"({s['hours']:.1f}h)" + (" · 나이트 보정" if s.get("corrected") else "")
            + (" · 12시간 보정" if s.get("capped") else "") + "</li>"
            for s in week) or "<li>이번 주 예정된 근무 없음</li>"
        sleep = plan.get("sleep") or {}
        fat = plan.get("fatigue") or {}
        fat_txt = (f"최근 7일 {fat['weekly_hours']:.1f}시간" if fat.get("weekly_ready") and fat.get("weekly_hours") is not None
                   else "최근 7일 근무시간: 계산 불가 — " + str(fat.get("weekly_note") or "조회 범위 부족"))
        parts.append(
            "<section><h2>3교대 타임라인 (오늘부터 7일)</h2>"
            + _svg_timeline(plan, now) +
            "<div class='legend'><span><i style='background:#3b82f6'></i>오피스</span>"
            "<span><i style='background:#16a34a'></i>데이</span><span><i style='background:#7c3aed'></i>나이트</span>"
            "<span><i style='background:#f59e0b'></i>지금</span></div>"
            f"<p class='note'><b>지금</b> {_esc(cur_txt)} · <b>다음</b> {_esc(nxt_txt)}</p>"
            f"<p class='note'><b>권장 수면 시간대</b> {_esc(sleep.get('label') or '-')} "
            f"<span class='muted'>({_esc(sleep.get('disclaimer') or '권장 시간대이며 실제 수면 기록이 아님')})</span> · {_esc(fat_txt)}</p>"
            f"<ul class='list'>{week_lines}</ul></section>"
        )
    else:
        parts.append("<section><h2>3교대 타임라인</h2><p class='empty'>캘린더 스냅샷 없음 — 데이터 없음</p>"
                     + _svg_timeline(None, now) + "</section>")

    # 카드 실적
    if cards and cards.get("provided"):
        rows = []
        for c in cards.get("cards") or []:
            pct = c.get("progress_pct")
            detail = f"{int(c['spend']):,}원"
            if c.get("target") is not None:
                detail += f" / {int(c['target']):,}원 ({pct}%) · 남은 실적 {c['remaining_to_target']:,}원"
            if c.get("deadline"):
                detail += f" · 마감 {c['deadline']}" + (f" (D-{c['days_to_deadline']})" if c.get("days_to_deadline") is not None else "")
            stale_card = bool(c.get("observed_stale"))
            if stale_card:
                detail = f"⚠ 관측 오래됨({c.get('stale_reason') or '확인 불가'}) · " + detail
            rows.append(_bar(str(c["name"]), pct, detail,
                             warn=stale_card or bool(c.get("days_to_deadline") is not None and 0 <= c["days_to_deadline"] <= 3
                                                     and c.get("remaining_to_target"))))
        fixed = cards.get("fixed_costs") or []
        if fixed:
            rows.append("<ul class='list'>" + "".join(
                f"<li>{_esc(f['name'])} {f['amount']:,}원 · {f['due'].month}/{f['due'].day} · "
                f"{'자동납부' if f['autopay'] else '수동 납부'}"
                f"{' · ⚠ 관측 오래됨(확인 불가)' if f.get('observed_stale') else ''}</li>" for f in fixed[:6]) + "</ul>")
        age = model.get("cards_age_hours")
        stale_n = int((cards.get("totals") or {}).get("stale_excluded") or 0)
        stale_f = int((cards.get("totals") or {}).get("stale_fixed_excluded") or 0)
        age_txt = f" · 스냅샷 as_of {_esc(str(cards.get('as_of'))[:16])}" + (f" ({age}h 전)" if age is not None else "")
        if stale_n or stale_f:
            age_txt += f" · ⚠ 관측 오래된 항목(카드 {stale_n} · 고정비 {stale_f})은 '확인 불가'로 표시"
        parts.append("<section><h2>카드 실적 프로그레스</h2>" + "".join(rows)
                     + f"<p class='muted'>{age_txt}</p></section>")
    else:
        parts.append("<section><h2>카드 실적 프로그레스</h2><p class='empty'>카드 스냅샷 없음 — 데이터 없음</p></section>")

    # 예산 게이지
    if budget:
        stale = "" if budget["today_ok"] else f" <span class='warn-t'>⚠ 날짜 {_esc(str(budget['day']))} — 오늘 스냅샷 아님</span>"
        paused = " <span class='warn-t'>⚠ 호출 중지 상태</span>" if budget["paused"] else ""
        parts.append(
            "<section><h2>API 토큰 · 예산 게이지</h2>"
            + _bar("토큰", budget.get("pct_tokens"), f"{budget['tokens']:,} / {budget['limit_tokens']:,} ({budget.get('pct_tokens')}%)",
                   warn=budget["paused"] or (budget.get("pct_tokens") or 0) >= 80)
            + _bar("USD", budget.get("pct_usd"), f"{_esc(budget['usd'])} / {_esc(budget['limit_usd'])} ({budget.get('pct_usd')}%)",
                   warn=budget["paused"] or (budget.get("pct_usd") or 0) >= 80)
            + f"<p class='muted'>기준일 {_esc(str(budget['day']))}{stale}{paused}</p></section>"
        )
    else:
        parts.append("<section><h2>API 토큰 · 예산 게이지</h2><p class='empty'>예산 상태 없음 — 데이터 없음</p></section>")

    # 능동 알림 · 폴백 큐
    pro = model["proactive"]
    pro_rows = "".join(
        f"<li><b>{_esc(r['id'])}</b> <span class='muted'>{_esc(r.get('type'))} · 점수 {_esc(r.get('score'))} · "
        f"시도 {_esc(str(r.get('last_attempt'))[:16])}"
        + (f" · 전달 {_esc(str(r.get('last_delivered'))[:16])}" if r.get("last_delivered") else "")
        + (f" · 취소 {_esc(str(r.get('cancelled_at'))[:16])}" if r.get("cancelled_at") else "") + "</span></li>"
        for r in pro["records"]) or "<li class='empty'>능동 알림 기록 없음</li>"
    job_rows = "".join(
        f"<li>[{'보류' if j['deferred'] else '대기'}] {_esc(j.get('type') or j['key'])}"
        + (f" — {_esc(j['body'])}" if j.get("body") else " <span class='muted'>(본문은 기본 숨김)</span>") + "</li>"
        for j in pro["jobs"]) or ""
    fb_rows = "".join(
        f"<li>[{_esc(p['status'])}] {_esc(p.get('priority') or '-')} · {_esc(_clip(p.get('key'), 48))}"
        + (f" — {_esc(p.get('text'))}" if p.get("text") else "")
        + f" <span class='muted'>(시도 {_esc(p.get('attempts') or 0)})</span></li>"
        for p in fb["pending"]) or "<li class='empty'>대기·불명 항목 없음</li>"
    fb_counts_txt = " · ".join(f"{k} {v}" for k, v in sorted(fb["counts"].items())) or "항목 0"
    parts.append(
        "<section><h2>능동 알림 · 폴백 큐</h2>"
        f"<p class='note'>폴백 상태 <b>{'작동 중' if fb['active'] else '정상'}</b> · 다음 확인 "
        f"{_esc(str(fb.get('next_probe_at'))[:16] if fb.get('next_probe_at') else '-')} · 큐 {fb['entries_total']}건 ({_esc(fb_counts_txt)})</p>"
        f"<h3>보낼 대기·불명 ({fb['pending_total']}건)</h3><ul class='list'>{fb_rows}</ul>"
        + (f"<h3>보류·대기 중인 능동 알림</h3><ul class='list'>{job_rows}</ul>" if job_rows else "")
        + f"<h3>최근 능동 트리거 기록</h3><ul class='list'>{pro_rows}</ul></section>"
    )

    # Slack 무료 플랜
    if fp:
        if fp.get("transitioned"):
            fp_main = f"전환됨 ({_esc(str(fp.get('transition'))[:10])})"
            fp_sub = f"90일 경계 {_esc(str(fp.get('boundary'))[:10])} 이전 메시지는 Slack 앱에서 열람 제한"
        elif fp.get("days_left") is not None:
            fp_main = f"D-{fp['days_left']}"
            fp_sub = (f"전환 {_esc(str(fp.get('transition'))[:10])} 00:00 KST · "
                      f"90일 경계 {_esc(str(fp.get('boundary'))[:10])} — 그 전 메시지·파일은 로컬 아카이브에만 남음")
        else:
            fp_main, fp_sub = "미지정", "SLACK_FREE_PLAN_DATE 를 적어 주세요"
        warns = "".join(f"<li>{_esc(w)}</li>" for w in (fp.get("warnings") or [])[:4])
        parts.append(f"<section><h2>Slack 무료 플랜</h2><div class='big'>{fp_main}</div><p class='note'>{fp_sub}</p>"
                     + (f"<ul class='list warn-l'>{warns}</ul>" if warns else "") + "</section>")
    else:
        parts.append("<section><h2>Slack 무료 플랜</h2><p class='empty'>계산하지 못함</p></section>")

    # doctor 배지
    if isinstance(checks, list):
        ok_n = sum(1 for c in checks if c.get("status") == "ok")
        warn_n = sum(1 for c in checks if c.get("status") == "warn")
        fail_n = sum(1 for c in checks if c.get("status") == "fail")
        chips = []
        for c in checks:
            mark, cls = _badge(c.get("status"))
            chips.append(f"<div class='chip {cls}' title='{_esc(c.get('detail'))}'>"
                         f"<span class='m'>{mark}</span><span class='n'>{_esc(c.get('name'))}</span>"
                         f"<div class='cd'>{_esc(c.get('detail'))}</div></div>")
        parts.append(f"<section><h2>doctor 체크 배지 <span class='muted'>(오프라인 · 통과 {ok_n} · 주의 {warn_n} · 실패 {fail_n})</span></h2>"
                     f"<div class='chips'>{''.join(chips)}</div></section>")
    else:
        parts.append(f"<section><h2>doctor 체크 배지</h2><p class='empty'>{_esc(model.get('doctor_note') or '없음')}</p></section>")

    # v22 — 시그널 패널 (XSS-safe: 모든 문자열 _esc)
    sigm = model.get("signals") or {"provided": False}
    if sigm.get("error"):
        parts.append(f"<section><h2>환율·반도체·정책 시그널</h2><p class='empty warn-t'>검증 통과 못함 — 쓰지 않았어요: "
                     f"{_esc(sigm['error'])}</p></section>")
    elif sigm.get("provided"):
        rows = sigm.get("fresh") or []
        if rows:
            items = "".join(f"<li class='sig-{_esc(r.get('severity') or 'info')}'>{_esc(r.get('line'))}</li>"
                            for r in rows)
            body = f"<ul class='list'>{items}</ul>"
        else:
            body = "<p class='empty'>지금 쓸 수 있는(신선하고 검증된) 시그널이 없어요.</p>"
        extra = [f"오래됨 {_esc(sigm.get('stale', 0))}건 제외 · 미래 {_esc(sigm.get('future', 0))}건 제외 · "
                 f"격리 {_esc(sigm.get('quarantined', 0))}건"]
        parts.append("<section><h2>환율·반도체·정책 시그널 <span class='muted'>(신선·검증만 · 출처 링크 포함)</span></h2>"
                     + body + f"<p class='note'>{''.join(extra)} · 형식·신선도 검증만 통과 — 출처 내용의 사실 검증은 아님</p></section>")
    else:
        parts.append(f"<section><h2>환율·반도체·정책 시그널</h2><p class='empty'>{_esc(sigm.get('note') or '없음')}</p></section>")

    # v22 — 봇 명령 준비 상태 패널
    botm = model.get("bot")
    if isinstance(botm, dict):
        state_txt = "켜짐 (BOT_COMMANDS_ENABLED=1)" if botm.get("enabled") else "꺼짐 — 기본값 (BOT_COMMANDS_ENABLED=0)"
        allow_txt = (f"사용자 허용 목록 {'설정됨' if botm.get('allowed_users') else '미설정(제한 없음)'} · "
                     f"채널 허용 목록 {'설정됨' if botm.get('allowed_channels') else '미설정(제한 없음)'}")
        cmds = " · ".join(_esc(c) for c in (botm.get("commands") or []))
        parts.append(f"<section><h2>봇 명령 준비 상태 <span class='muted'>(읽기 전용 · 외부 호출 0)</span></h2>"
                     f"<p class='note'>Slack 응답: {_esc(state_txt)} · {_esc(allow_txt)}</p>"
                     f"<p class='note'>명령: {cmds} · 로컬 테스트: <code>--ask \"상태\"</code></p></section>")

    if model.get("notes"):
        parts.append("<section><h2>참고</h2><ul class='list'>" + "".join(
            f"<li>{_esc(n)}</li>" for n in model["notes"]) + "</ul></section>")

    parts.append("<footer><p class='muted'>로컬 전용 파일 — 실데이터 포함 가능. 공개 저장소에 커밋하지 않습니다. "
                 "외부 CDN·JS 라이브러리 0 (인라인 CSS + 인라인 SVG).</p></footer>")

    style = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;padding:18px;background:#020617;color:#e2e8f0;font-family:system-ui,-apple-system,'Segoe UI','Malgun Gothic',sans-serif;line-height:1.45}
main{max-width:1040px;margin:0 auto}
h1{font-size:1.5rem;margin:0 0 4px}
h2{font-size:1.05rem;margin:0 0 10px;color:#f8fafc}
h3{font-size:.92rem;margin:12px 0 6px;color:#cbd5e1}
.sub{margin:0 0 14px;color:#94a3b8;font-size:.86rem}
section{background:#0b1220;border:1px solid #1e293b;border-radius:12px;padding:14px;margin:0 0 14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px}
.card{background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:10px}
.k{font-size:.75rem;color:#94a3b8}
.v{font-size:1.1rem;font-weight:650;word-break:break-word}
.v.small{font-size:.82rem;font-weight:500}
.d{font-size:.78rem;color:#94a3b8;margin-top:4px}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:.78rem;color:#cbd5e1;margin:8px 0 4px}
.legend i,.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px}
.note{font-size:.85rem;color:#cbd5e1;margin:6px 0}
.muted{color:#94a3b8;font-size:.78rem}
.list{margin:4px 0;padding-left:18px;font-size:.85rem}
.list li{margin:2px 0}
.empty{color:#94a3b8;font-style:italic}
.gauge{margin:8px 0}
.gauge-head{display:flex;justify-content:space-between;font-size:.82rem;color:#cbd5e1;gap:8px;flex-wrap:wrap}
.track{background:#1e293b;border-radius:999px;height:12px;overflow:hidden;margin-top:4px}
.bar{height:100%;background:linear-gradient(90deg,#2563eb,#38bdf8);border-radius:999px}
.bar.warn{background:linear-gradient(90deg,#b45309,#f59e0b)}
.big{font-size:2rem;font-weight:750;color:#f8fafc}
.warn-t{color:#fbbf24}
.warn-l li{color:#fbbf24}
.chips{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px}
.chip{border:1px solid #1e293b;border-radius:9px;padding:8px;background:#0f172a;font-size:.8rem}
.chip .m{display:inline-block;width:20px;text-align:center;font-weight:700;margin-right:4px}
.chip .n{font-weight:600}
.chip .cd{color:#94a3b8;font-size:.74rem;margin-top:3px;word-break:break-word}
.chip.ok .m{color:#4ade80}.chip.warn .m{color:#fbbf24}.chip.fail .m{color:#f87171}
.chip.fail{border-color:#7f1d1d}
footer{color:#64748b;font-size:.75rem}
@media (max-width:600px){body{padding:10px}section{padding:10px}.big{font-size:1.6rem}}
"""
    return ("<!doctype html>\n<html lang='ko'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<meta http-equiv='Content-Security-Policy' content=\"{CSP}\">"
            f"<meta name='referrer' content='no-referrer'>"
            "<title>자비스 상태 대시보드</title>"
            f"<style>{style}</style></head><body><main>"
            + "".join(parts) +
            "</main></body></html>\n")


def _git_root(path: Path) -> Path | None:
    for p in (path, *path.parents):
        if (p / ".git").exists():
            return p
    return None


def write_status(path: Path | str, html_text: str) -> Path:
    """로컬 전용 대시보드 HTML 저장 — Git 저장소 안이면 무시된 경로에만, 0600 원자적 쓰기.

    - 폴더뿐 아니라 **최종 파일 경로 자체**가 Git 추적 대상이 아닌지, 무시되는지 확인한다.
    - 심볼릭 링크·폴더 경로는 거부한다.
    """
    path = Path(path)
    if path.is_symlink() or path.is_dir():
        raise ValueError("대시보드 경로가 심볼릭 링크이거나 폴더입니다")
    path.parent.mkdir(parents=True, exist_ok=True)
    archive.ensure_safe_out(path.parent)
    repo = _git_root(path)
    if repo is not None:
        try:
            tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", str(path)],
                                     capture_output=True, timeout=30)
            ignored = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--", str(path)],
                                     capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"대시보드 경로의 Git 상태를 확인하지 못했습니다: {type(exc).__name__}") from exc
        if tracked.returncode == 0:
            raise ValueError(f"Git 이 추적 중인 파일 경로에는 대시보드를 쓰지 않습니다: {path}")
        if ignored.returncode != 0:
            raise ValueError(f"대시보드 파일 {path} 가 Git 저장소({repo}) 안에서 무시되지 않습니다 — reports/ 등 .gitignore 된 경로나 저장소 밖을 쓰세요")
    archive._atomic_text(path, html_text)
    return path


def pii_check_html(html_text: str, env=None) -> list[dict]:
    """렌더된 화면 산출물도 개인정보를 한 번 더 확인한다(값 없이 파일:줄:종류).

    원본 HTML 과 HTML 엔티티를 풀어 쓴 텍스트(html.unescape) **둘 다** 검사한다 —
    `&amp;` 등으로 이스케이프된 금지 문자열도 잡는다.
    """
    terms = pii_guard.load_denylist(env)
    out: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for text in (html_text, html.unescape(html_text)):
        for f in pii_guard.scan_text(text, denylist=terms, source="status.html"):
            key = (f["line"], f["kind"])
            if key not in seen:
                seen.add(key)
                out.append(f)
    return out
