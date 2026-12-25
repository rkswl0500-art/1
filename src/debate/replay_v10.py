"""v10 통합 E2E 리플레이 — 기존 24시간 리플레이에 v8~v10 기능 검증을 얹어 한 리포트로 묶는다.

  ① Slack 무료 전환/아카이브: 리플레이 아카이브 무결성 검증·변조 탐지·무료 플랜 점검표(전환 전/후)
  ② 장애 시 폴백 알림: Slack 503 지속 → 폴백 모드·로컬 요약·이메일 초안(발송 안 함) → 복구 후 전달,
     시간 초과(게시 여부 불명)는 이력 대조로 재게시 없이 delivered
  ③ 시크릿/배포 preflight: 정상 구성은 실패 0, 결함 구성(SHEET_ID 누락·하드코딩 토큰)은 실패 검출
  ④ 3교대+카드+API경고 통합 브리핑: `daily_digest` 로 19:00 나이트 출근 60분 전 브리핑 생성
     (Markdown·JSON·Slack Block 호환)과 계산값 검증

외부 요청 0회 · 유료 호출 0회. 결과는 replay-v10-report.json / .md 로 저장한다.
"""

from __future__ import annotations

import inspect
import json
import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import archive, daily_digest, preflight, replay
from .fallback import FallbackNotifier
from .replay import KST, _at

DAY = replay.DAY


class _OutageWeb:
    """Slack 이 503 으로 실패하는 상황을 흉내내는 인메모리 web."""

    def __init__(self):
        self.fail = True
        self.posts: list[dict] = []
        self.attempts = 0

    async def post(self, channel, text, *, thread_ts=None):
        self.attempts += 1
        if self.fail:
            raise RuntimeError("Slack 503 service unavailable")
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ts": f"9000.{len(self.posts)}"}


class _TimeoutAfterPostWeb(_OutageWeb):
    """게시는 기록됐지만 응답이 유실된 상황 — timeout=True 동안 post 가 시간 초과를 낸다."""

    def __init__(self):
        super().__init__()
        self.timeout = True

    async def post(self, channel, text, *, thread_ts=None, client_msg_id=None, metadata=None):
        self.attempts += 1
        ts = f"9500.{self.attempts}"
        self.posts.append({"channel": channel, "text": text, "ts": ts, "metadata": metadata,
                           "client_msg_id": client_msg_id})
        if self.timeout:
            raise TimeoutError("read timed out")
        return {"ts": ts}

    async def history(self, channel, *, limit=50, oldest=None):
        return [{"ts": p["ts"], "text": p["text"], "metadata": p["metadata"]}
                for p in self.posts if p["channel"] == channel][-limit:]


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _fresh(path: Path) -> Path:
    """다시 돌려도 같은 결과가 나오도록 시나리오 폴더를 비우고 시작한다."""
    if path.exists():
        shutil.rmtree(path)
    return path


def _usage_rows(path: Path) -> list[dict]:
    """사용 로그(token_usage.jsonl)의 행들. 없거나 읽을 수 없으면 빈 목록(그 자체가 FAIL 사유)."""
    try:
        lines = path.read_text(encoding="utf8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _copy_deploy_files(src_root: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("Dockerfile", "docker-compose.yml"):
        src = src_root / name
        if src.is_file():
            shutil.copy2(src, dst / name)
    deploy = src_root / "deploy"
    if deploy.is_dir():
        shutil.copytree(deploy, dst / "deploy", dirs_exist_ok=True)


def _preflight_scenario(report_dir: Path) -> tuple[list[dict], dict]:
    """정상 배포 구성은 실패 0, 결함 구성은 실패 검출. 실제 저장소도 시크릿 스캔만 확인한다."""
    good_root = _fresh(report_dir / "preflight" / "good")
    _copy_deploy_files(_repo_root(), good_root)
    (good_root / ".gitignore").write_text(".env\nstate\nlogs\narchive\n", encoding="utf8")
    (good_root / ".env").write_text("SHEET_ID=demo-sheet\n", encoding="utf8")
    try:
        (good_root / ".env").chmod(0o600)
    except OSError:
        pass
    good_env = {
        "EXECUTION_MODE": "cloud", "SLACK_BOT_TOKEN": "xoxb-" + "0" * 24, "SLACK_CHANNEL": "C0CPX0X7BAL",
        "GEMINI_API_KEY": "AIza" + "0" * 35, "SHEET_ID": "demo-sheet", "DAILY_TOKENS": "100000",
        "DAILY_USD": "1", "MODELS": "gemini-free/gemini-3.6-flash", "SLACK_FREE_PLAN_DATE": "2027-01-02",
    }
    good = preflight.run_preflight(good_root, good_env, "cloud")
    good_fails = [c for c in good if c["status"] == "fail"]
    repo_scan = preflight.scan_secrets(_repo_root())
    good_ok = (not good_fails and repo_scan["ok"] is True
               and any(c["name"] == "하드코딩 시크릿 스캔" and c["status"] == "ok" for c in good))

    bad_root = _fresh(report_dir / "preflight" / "bad")
    _copy_deploy_files(_repo_root(), bad_root)
    (bad_root / ".gitignore").write_text(".env\nstate\nlogs\narchive\n", encoding="utf8")
    (bad_root / "leak.txt").write_text("SLACK_BOT_TOKEN=xoxb-" + "9" * 28 + "\n", encoding="utf8")
    bad_env = dict(good_env)
    bad_env.pop("SHEET_ID")
    bad = preflight.run_preflight(bad_root, bad_env, "cloud")
    bad_fails = {c["name"] for c in bad if c["status"] == "fail"}
    bad_ok = "SHEET_ID (필수)" in bad_fails and "하드코딩 시크릿 스캔" in bad_fails

    detail = {"good_checks": len(good), "good_fails": len(good_fails), "bad_fails": sorted(bad_fails),
              "repo_scan_ok": repo_scan["ok"], "repo_scan_files": repo_scan["scanned_files"]}
    assertions = [
        {"name": "preflight — 정상 배포 구성은 실패 0 · 시크릿 스캔 통과", "ok": good_ok,
         "detail": f"점검 {len(good)}항목 · 실패 {len(good_fails)} · 저장소 시크릿 스캔 {repo_scan['scanned_files']}파일 ok={repo_scan['ok']}"},
        {"name": "preflight — 결함 구성(SHEET_ID 누락·하드코딩 토큰)을 실패로 검출", "ok": bad_ok,
         "detail": f"검출된 실패 항목: {', '.join(sorted(bad_fails))}"},
    ]
    return assertions, detail


async def _fallback_async(report_dir: Path) -> tuple[list[dict], dict]:
    fb_root = _fresh(report_dir / "fallback-scenario")
    clock = replay.Clock()
    clock.now = _at(19, 0)
    web = _OutageWeb()
    notifier = FallbackNotifier(web, fb_root, {"FALLBACK_AFTER": "2", "FALLBACK_COOLDOWN_S": "300"}, clock=clock)
    await notifier.post("CDEMO-REPLAY", "⚠ 무료 API 한도 경고 (테스트)", key="replay-alert-1")
    await notifier.post("CDEMO-REPLAY", "⚠ 일일 토큰 경고 (테스트)", key="replay-alert-2")
    st1 = notifier.status()
    fb_dir = fb_root / "logs" / "fallback"
    summary = (fb_dir / f"fallback-{clock.now:%Y-%m-%d}.md").read_text(encoding="utf8")
    emls = sorted(fb_dir.glob("email-*.eml"))
    payloads = sorted(fb_dir.glob("email-*.json"))
    draft_header = any("X-Jarvis-Fallback: draft-not-sent" in p.read_text(encoding="utf8") for p in emls)
    fallback_ok = (
        st1["fallback_active"] and st1["queued"] == 2 and st1["consecutive_failures"] == 2
        and "대기 중인 알림 (2건)" in summary and len(emls) == 2 and len(payloads) == 2 and draft_header
        and len(web.posts) == 0
    )
    fallback_detail = (f"폴백 모드 {st1['fallback_active']} · 큐 {st1['queued']} · 이메일 초안 {len(emls)}건(발송 안 함) · "
                       f"요약 파일 {summary.count(chr(10))}줄 · Slack 게시 시도 {web.attempts}회")

    clock.now = _at(19, 6)
    web.fail = False
    res = await notifier.flush_pending("CDEMO-REPLAY", clock.now)
    st2 = notifier.status()
    recover_ok = (
        res is not None and res["delivered"] == 2 and res["failed"] is False
        and st2["queued"] == 0 and not st2["fallback_active"] and len(web.posts) == 3
        and "Slack 연결 복구" in web.posts[-1]["text"] and "2건을 전달했습니다" in web.posts[-1]["text"]
    )
    recover_detail = (f"전달 {res['delivered'] if res else 0}건 · 큐 {st2['queued']} · 폴백 모드 {st2['fallback_active']} · "
                      f"게시 {len(web.posts)}건(알림 2 + 복구 안내 1)")

    # 게시 여부 불명(시간 초과) — 이력에서 같은 ID 를 확인해 재게시 없이 delivered
    amb_root = _fresh(report_dir / "ambiguous-scenario")
    clock3 = replay.Clock()
    clock3.now = _at(19, 10)
    tweb = _TimeoutAfterPostWeb()
    n2 = FallbackNotifier(tweb, amb_root, {"FALLBACK_AFTER": "5"}, clock=clock3)
    r = await n2.post("CDEMO-REPLAY", "불명 알림 (테스트)", key="replay-amb-1")
    amb_first = r.get("ambiguous") is True and n2.status()["ambiguous"] == 1
    clock3.now = _at(19, 20)
    tweb.timeout = False
    out = await n2.flush_pending("CDEMO-REPLAY", clock3.now)
    alert_posts = [p for p in tweb.posts if "불명 알림 (테스트)" in p["text"]]
    amb_ok = (
        amb_first and out is not None and out["delivered"] == 1 and n2.status()["ambiguous"] == 0
        and n2.status()["delivered"] == 1 and len(alert_posts) == 1 and tweb.posts[0].get("metadata")
    )
    amb_detail = (f"불명 등록 {amb_first} · 이력 대조 후 delivered {out['delivered'] if out else 0} · "
                  f"본문 게시 {len(alert_posts)}회(중복 0) · metadata id {tweb.posts[0]['metadata']['event_payload']['id'] if tweb.posts[0].get('metadata') else None}")

    assertions = [
        {"name": "폴백 — Slack 503 연속 2회 → 폴백 모드 · 로컬 요약 · 이메일 초안(발송 안 함) 2건",
         "ok": fallback_ok, "detail": fallback_detail},
        {"name": "폴백 복구 — 쿨다운 후 대기 2건 전달 · 큐 0 · 복구 안내 게시 · 폴백 해제",
         "ok": recover_ok, "detail": recover_detail},
        {"name": "불명 게시 — 시간 초과 후 이력 대조로 재게시 없이 delivered (중복 0)",
         "ok": amb_ok, "detail": amb_detail},
    ]
    detail = {"fallback_first": st1, "fallback_after": st2, "email_drafts": len(emls)}
    return assertions, detail


def _archive_scenario(report_dir: Path, base: dict) -> tuple[list[dict], dict]:
    arc_root = Path(base["files"]["markdown"]).parent / "archive" / "slack"
    verify = archive.verify_archive(arc_root)
    verify_ok = verify["ok"] and verify["complete"] is True and verify["archives"] >= 1
    verify_detail = (f"아카이브 {verify['archives']}개 · 검사 파일 {verify['files_checked']}개 · ok={verify['ok']} · "
                     f"complete={verify['complete']} · 문제 {len(verify['problems'])} · 경고 {len(verify['warnings'])}")

    # 변조 탐지 — 사본의 messages.json 을 살짝 바꾸면 해시 검증이 실패해야 한다
    tamper_root = report_dir / "tamper-archive"
    if tamper_root.exists():
        shutil.rmtree(tamper_root)
    shutil.copytree(arc_root, tamper_root)
    runs = [p for p in tamper_root.rglob("messages.json")]
    tampered = False
    if runs:
        target = runs[0]
        original = target.read_text(encoding="utf8")
        target.write_text(original.replace('"text"', '"text" ', 1), encoding="utf8")
        tampered = target.read_text(encoding="utf8") != original
    tamper_report = archive.verify_archive(tamper_root)
    tamper_ok = tampered and tamper_report["ok"] is False and bool(tamper_report["problems"])

    manifest = json.loads((arc_root / "manifest.json").read_text(encoding="utf8")) if (arc_root / "manifest.json").is_file() else None
    if manifest is None:
        # 루트에 index.json 만 있는 경우: 첫 아카이브의 manifest 를 찾는다
        found = sorted(arc_root.rglob("manifest.json"))
        manifest = json.loads(found[0].read_text(encoding="utf8")) if found else None
    channels = archive.verified_channels(arc_root)
    before = archive.free_plan_report(
        _at(19, 0), transition="2027-01-02", channel_count=1, archived_channels=channels,
        app_count=10, manifest=manifest,
    )
    before_checks = {c["name"]: c for c in before["checks"]}
    before_ok = (
        before["transitioned"] is False and before["days_left"] == 6
        and (before["boundary"] or "").startswith("2026-10-04")
        and before_checks.get("90일 경계", {}).get("ok") is True
        and before_checks.get("연동 앱 수", {}).get("ok") is True
        and "추가 설치 불가" in before_checks.get("연동 앱 수", {}).get("detail", "")
        and before_checks.get("아카이브 수집", {}).get("ok") is True
        and before_checks.get("채널 수", {}).get("ok") is True
    )
    after = archive.free_plan_report(_at(0, 0, day_offset=7), transition="2027-01-02", archived_channels=channels,
                                     manifest=manifest)
    after_ok = after["transitioned"] is True and any("이미 무료 플랜" in w for w in after["warnings"])

    detail = {"verify": {"archives": verify["archives"], "files_checked": verify["files_checked"]},
              "free_plan_before": {"days_left": before["days_left"], "boundary": before["boundary"]},
              "tamper_problems": tamper_report["problems"][:2]}
    assertions = [
        {"name": "아카이브 무결성 검증 — 리플레이 아카이브 해시·구조·건수 일치", "ok": verify_ok, "detail": verify_detail},
        {"name": "아카이브 변조 탐지 — messages.json 사본 변조 시 검증 실패", "ok": tamper_ok,
         "detail": f"변조 감지 {tamper_report['ok'] is False} · 문제 {len(tamper_report['problems'])}건"},
        {"name": "무료 플랜 전환 전 점검표 — D-6 · 90일 경계 2026-10-04 · 앱 10개 한도 내(추가 설치 불가)",
         "ok": before_ok,
         "detail": f"D-{before['days_left']} · 경계 {before['boundary'][:10] if before['boundary'] else None} · "
                   f"채널 {channels} · 앱 {before_checks.get('연동 앱 수', {}).get('detail')}"},
        {"name": "무료 플랜 전환 후 — 전환됨 경고 표시", "ok": after_ok,
         "detail": f"transitioned={after['transitioned']} · 경고 {len(after['warnings'])}건"},
    ]
    return assertions, detail


def _digest_scenario(report_dir: Path, base: dict) -> tuple[list[dict], dict]:
    now = _at(19, 0)
    # 나이트 로깅 표기는 08:00 시작 + 24시간 종료로 적는 습관을 그대로 흉내낸다
    cal_rows = [
        {"summary": "나이트", "start": {"dateTime": _at(8, 0).isoformat()},
         "end": {"dateTime": (_at(8, 0) + timedelta(hours=24)).isoformat()}},
        {"summary": "주간 회의", "start": {"dateTime": _at(21, 0).isoformat()},
         "end": {"dateTime": _at(22, 0).isoformat()}},
    ]
    cards = dict(daily_digest.SAMPLE_CARDS, as_of=_at(7, 0).isoformat())
    budget = {"day": "2026-12-27", "tokens": 16000, "limit_tokens": replay.DAILY_TOKENS,
              "usd": "0", "limit_usd": "1", "paused": False}
    deferred = [
        {"kind": "API 경고", "summary": "openrouter-free 사용량 경고 메일 1건 (조용한 시간 보류)"},
        {"kind": "예산", "summary": "일일 토큰 50% 도달"},
    ]
    digest = daily_digest.build_digest(
        now, calendar_rows=cal_rows, cards_snapshot=cards, budget=budget, deferred=deferred,
        cost_line=f"오늘 호출 기록 USD {base['total_usd']} (로그 합계)", fallback_status="폴백 없음",
    )
    lines = {sec["id"]: "\n".join(sec["lines"]) for sec in digest["sections"]}
    shift = digest["shift"]
    shift_ok = (
        shift["next"] is not None and shift["next"]["kind"] == "나이트"
        and shift["next"]["start"] == _at(20, 0).isoformat()
        and shift["next"]["logged_start"] == _at(8, 0).isoformat()
        and shift["next"]["corrected"] is True and shift["due"] is True and shift["starts_in_min"] == 60
        and "출근까지 1시간 0분" in lines["shift"] and "실제 20:00 보정" in lines["shift"]
        and "나이트 출근 60분 전 통합 브리핑" in digest["title"]
    )
    card_ok = (
        "샘플카드A · 412,000원 / 500,000원 (82.4%) · 남은 실적 88,000원 · 예상 캐시백 20,600원 (한도 30,000)" in lines["cards"]
        and "샘플카드B · 610,000원 / 600,000원 (101.7%)" in lines["cards"]
        and "통신요금(샘플) 55,000원 · 12/28 · 자동납부" in lines["cards"]
        and "⚠ 전기요금(샘플) 43,000원 · 12/30 · 수동 납부" in lines["cards"]
        and "정기구독" not in lines["cards"]                     # 7일 밖 고정비는 제외
        and digest["cards"]["totals"]["expected_cashback"] == 38900
        and digest["cards"]["totals"]["fixed_cost_total"] == 98000
    )
    api_ok = (
        any("무료 토큰 상한 80% 돌파" in w for w in digest["api"]["warnings"])
        and any("무료 토큰 상한 50% 돌파" in w for w in digest["api"]["warnings"])
        and digest["api"]["deferred_count"] == 2 and "보류 알림 2건" in lines["api"]
        and "알림 경로 · 폴백 없음" in lines["api"]
    )
    blocks = daily_digest.render_slack_blocks(digest)
    blocks_ok = (
        blocks["blocks"][0]["type"] == "header"
        and len(blocks["blocks"]) >= 5
        and all(b["type"] == "section" and len(b["text"]["text"]) <= daily_digest.SLACK_SECTION_LIMIT
                for b in blocks["blocks"][1:])
        and len(blocks["text"]) <= daily_digest.SLACK_SECTION_LIMIT
        and bool(json.dumps(blocks, ensure_ascii=False))
    )
    md = daily_digest.render_markdown(digest)
    md_ok = all(h in md for h in ("## 근무 (3교대)", "## 카드·고정비", "## API 한도·비용·결제", "**한눈에 경고**"))
    out = daily_digest.write_outputs(digest, _fresh(report_dir / "digest"))
    files_ok = all(Path(p).is_file() for p in out.values())

    detail = {"title": digest["title"], "digest_shift": shift, "warnings": digest["warnings"],
              "digest_files": out}
    assertions = [
        {"name": "통합 브리핑 — 나이트 로깅 08:00 → 실제 20:00 보정 · 출근 60분 전(19:00) 판정",
         "ok": shift_ok, "detail": f"{digest['title']} · starts_in_min={shift['starts_in_min']} · due={shift['due']}"},
        {"name": "통합 브리핑 — 카드 캐시백·고정비 계산(82.4% · 예상 캐시백 20,600원 · 7일 내 고정비 98,000원)",
         "ok": card_ok, "detail": json.dumps(digest["cards"]["totals"], ensure_ascii=False)},
        {"name": "통합 브리핑 — API 한도 경고(80% 돌파) · 보류 알림 2건 · 폴백 상태 한 줄",
         "ok": api_ok, "detail": " / ".join(digest["api"]["warnings"][:3])},
        {"name": "통합 브리핑 — Slack Block Kit 호환(header+section, 길이 제한) · Markdown·JSON 저장",
         "ok": blocks_ok and md_ok and files_ok,
         "detail": f"blocks {len(blocks['blocks'])}개 · 파일 {len(out)}개"},
    ]
    return assertions, detail


async def run_replay_v10(out_dir: Path | str | None = None) -> dict:
    """v10 통합 E2E — 기존 리플레이 + v8~v10 검증. 리포트를 out_dir 에 쓰고 dict 를 돌려준다."""
    report_dir = Path(out_dir) if out_dir else Path("reports") / f"replay-v10-{DAY.date().isoformat()}"
    report_dir.mkdir(parents=True, exist_ok=True)

    import httpx

    net = {"blocked": 0}
    original_send = httpx.AsyncClient.send

    async def blocked_send(self, request, *args, **kwargs):
        net["blocked"] += 1
        raise RuntimeError(f"external network call blocked in replay: {request.method} {request.url}")

    httpx.AsyncClient.send = blocked_send
    try:
        # ⓪ 기존 24시간 리플레이(증거 리포트와 상태는 report_dir/base-replay · base-state 에 남긴다)
        base = await replay.run_replay(_fresh(report_dir / "base-replay"), keep_state=_fresh(report_dir / "base-state"))

        details: dict = {}
        base_ok = {"name": "기존 24시간 리플레이 — 전 항목 통과", "ok": base["result"]["ok"],
                   "detail": f"{base['result']['passed']} / {base['result']['total']} · "
                             f"차단된 외부 HTTP {base['external_requests_blocked']}회"}
        arc_asserts, details["archive"] = _archive_scenario(report_dir, base)
        fb_asserts, details["fallback"] = await _fallback_async(report_dir)
        pf_asserts, details["preflight"] = _preflight_scenario(report_dir)
        dg_result = _digest_scenario(report_dir, base)
        if inspect.isawaitable(dg_result):                        # 시험 주입용 비동기 래퍼 허용
            dg_result = await dg_result
        dg_asserts, details["digest"] = dg_result

        # 판정은 **모든 시나리오가 끝난 뒤** — 시나리오 도중 생긴 외부 요청·사용 로그 상태를 반영한다.
        # 유료 호출은 사용 로그에서 실측하고, 로그가 없거나 비면 PASS 가 아니라 FAIL 이다.
        usage_path = report_dir / "base-state" / "logs" / "token_usage.jsonl"
        usage_rows = _usage_rows(usage_path)
        paid_calls = sum(1 for r in usage_rows if Decimal(str(r.get("usd") or "0")) > 0)
        measured_usd = sum((Decimal(str(r.get("usd") or "0")) for r in usage_rows), Decimal(0))
        no_usage = len(usage_rows) == 0
        no_paid_ok = (net["blocked"] == 0 and not no_usage and paid_calls == 0
                      and measured_usd == 0 and Decimal(base["total_usd"]) == 0)
        v10_assertions = [base_ok] + arc_asserts + fb_asserts + pf_asserts + dg_asserts + [
            {"name": "전체 시나리오 종료 후 판정 — 외부 요청 0 · 유료 호출 0(사용 로그 실측)",
             "ok": no_paid_ok,
             "detail": f"차단된 외부 HTTP {net['blocked']}회 · 사용 로그 {len(usage_rows)}행 중 유료(USD>0) {paid_calls}행 · "
                       f"USD 합계 {measured_usd} · 기존 리플레이 총 USD {base['total_usd']}"
                       + (" · ⚠ 사용 로그 없음/비어 있음" if no_usage else "")},
        ]
    finally:
        httpx.AsyncClient.send = original_send

    passed = sum(1 for a in v10_assertions if a["ok"]) + base["result"]["passed"]
    total = len(v10_assertions) + base["result"]["total"]
    report = {
        "schema": 1, "day": DAY.date().isoformat(), "generated_at": datetime.now(KST).isoformat(),
        "result": {"ok": passed == total, "passed": passed, "total": total},
        "base_replay": {"ok": base["result"]["ok"], "passed": base["result"]["passed"],
                        "total": base["result"]["total"], "files": base["files"]},
        "v10_result": {"ok": all(a["ok"] for a in v10_assertions),
                       "passed": sum(1 for a in v10_assertions if a["ok"]), "total": len(v10_assertions)},
        "external_requests_blocked": net["blocked"] + base["external_requests_blocked"],
        "paid_model_calls": paid_calls, "usage_log_rows": len(usage_rows), "total_usd": str(measured_usd),
        "assertions": v10_assertions, "base_assertions": base["assertions"],
        "details": details,
    }
    report["files"] = {"json": str(report_dir / "replay-v10-report.json"),
                       "markdown": str(report_dir / "replay-v10-report.md")}
    Path(report["files"]["json"]).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf8")
    Path(report["files"]["markdown"]).write_text(render_markdown(report), encoding="utf8")
    return report


def render_markdown(report: dict) -> str:
    res = report["result"]
    v10 = report["v10_result"]
    base = report["base_replay"]
    lines = [
        f"# Jarvis v10 통합 E2E 리플레이 리포트 — {report['day']} (KST)",
        "",
        f"- 생성: {report['generated_at']}",
        f"- 결과: **{'통과' if res['ok'] else '실패'} {res['passed']} / {res['total']}** "
        f"(기존 24시간 리플레이 {base['passed']}/{base['total']} + v8~v10 통합 검증 {v10['passed']}/{v10['total']})",
        f"- 차단된 외부 HTTP {report['external_requests_blocked']}회 · 유료 모델 호출 {report.get('paid_model_calls', 0)}회(사용 로그 {report.get('usage_log_rows', 0)}행 실측) · USD {report['total_usd']}",
        f"- 기존 리플레이 리포트: {base['files']['markdown']}",
        "",
        "## v8~v10 통합 검증 항목",
    ]
    for a in report["assertions"]:
        mark = "✓" if a["ok"] else "✗"
        extra = f" — {a['detail']}" if a.get("detail") else ""
        lines.append(f"- [{mark}] {a['name']}{extra}")
    lines += ["", "## 기존 24시간 리플레이 검증 항목", ""]
    for a in report["base_assertions"]:
        mark = "✓" if a["ok"] else "✗"
        extra = f" — {a['detail']}" if a.get("detail") else ""
        lines.append(f"- [{mark}] {a['name']}{extra}")
    det = report.get("details") or {}
    if det.get("digest"):
        lines += ["", "## 통합 브리핑 제목", "", f"- {det['digest'].get('title')}"]
        lines.append(f"- 경고: {' / '.join(det['digest'].get('warnings') or [])}")
        lines.append(f"- 파일: {det['digest'].get('digest_files')}")
    if det.get("archive"):
        lines += ["", "## 무료 플랜·아카이브", "", f"- `{json.dumps(det['archive'], ensure_ascii=False)}`"]
    if det.get("fallback"):
        lines += ["", "## 폴백 알림", "", f"- `{json.dumps(det['fallback'], ensure_ascii=False)}`"]
    if det.get("preflight"):
        lines += ["", "## 배포 preflight", "", f"- `{json.dumps(det['preflight'], ensure_ascii=False)}`"]
    return "\n".join(lines) + "\n"
