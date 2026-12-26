"""v18 — 읽기 전용 드라이런 파이프라인.

    (선택) gog --readonly 캘린더 export → raw-*.json
      → build-snapshots (snapshots.build_snapshots)
      → 입력 커넥터 점검(오래된 스냅샷은 fail-closed 로 제외)
      → 주간 브리핑(weekly_brief) → 통합 출근 브리핑(daily_digest)
      → 능동 트리거(proactive) → 상태 대시보드(status_page)
      → pipeline-report.json / .md

한 번에 이어 돌리되 **외부 게시 0 · 시트 쓰기 0 · 유료 API 호출 0 · 클라우드 배포 0** 이다.
- 단계별 오류 격리: 한 단계가 실패해도 나머지 단계는 계속 돌고 보고서에 남긴다(전체 ok=False).
- 오래된 스냅샷 fail-closed: 유효기간이 지난 입력(카드 as_of 48h 초과 · 예산 day≠오늘 · 캘린더 파일 7일 초과)은
  어느 단계에도 넘기지 않고 사유를 남긴다.
- 결과는 로컬 전용 — 공개 저장소 안이면 .gitignore 된 경로에만 쓴다(archive.ensure_safe_out).
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

from . import archive, connectors, daily_digest, proactive, snapshots, status_page, weekly_brief
from .watchers import calendar
from .watchers.calendar import KST, coverage_range, query_range

PIPELINE_SCHEMA = 1
VERSION = "v18"
STAGE_ORDER = ("export", "snapshots", "inputs", "weekly", "digest", "proactive", "status")
EXPORT_META = "export-meta.json"
GOG_EXPORT_ARGS = ["gog", "--readonly", "--json", "--no-input", "calendar", "events", "primary"]


def _kst(value) -> datetime:
    if value is None:
        return datetime.now(KST)
    if isinstance(value, datetime):
        return value.astimezone(KST)
    dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _err(exc) -> str:
    return f"{type(exc).__name__}: {str(exc)[:240]}"


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    archive._atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2, default=str))


def export_calendar(src_dir: Path | str, *, now, window_hours: int, runner=None) -> dict:
    """`gog --readonly` 로 지금 창(`query_range`)을 받아 `raw-calendar.json` · `export-meta.json` 으로 저장.

    읽기 전용(events list)만 한다. runner 는 테스트용 주입(기본 subprocess.run).
    """
    src = Path(src_dir)
    src.mkdir(parents=True, exist_ok=True)
    start, end = query_range(now, window_hours)
    argv = [*GOG_EXPORT_ARGS, "--from", start.isoformat(), "--to", end.isoformat(), "--all"]
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, encoding="utf8", check=True, timeout=120))
    result = run(argv)
    payload = json.loads(result.stdout)
    if isinstance(payload, dict):
        if payload.get("ok") is False:
            raise ValueError("gog read failed")
        payload = payload.get("data", payload)
        if isinstance(payload, dict):
            if payload.get("nextPageToken"):
                raise ValueError("incomplete gog response")
            payload = payload.get("result", payload)
    if payload is None:
        payload = []
    if not isinstance(payload, list):
        raise ValueError("unexpected gog response")
    _write_json(src / "raw-calendar.json", payload)
    meta = {"from": start.isoformat(), "to": end.isoformat(), "fetched_at": now.isoformat(),
            "readonly": True, "events": len(payload),
            "command": "gog --readonly --json --no-input calendar events primary --from <start> --to <end> --all"}
    _write_json(src / EXPORT_META, meta)
    return {"from": meta["from"], "to": meta["to"], "events": meta["events"]}


def _load_coverage(value) -> tuple[datetime, datetime] | None:
    """coverage 인자 정규화 — (시작, 끝) 튜플 · {"start","end"} · [시작, 끝] 문자열."""
    if value is None:
        return None
    if isinstance(value, dict):
        start, end = value.get("start"), value.get("end")
    else:
        start, end = value
    start, end = _kst(start), _kst(end)
    if end <= start:
        raise ValueError("coverage: 끝이 시작보다 빠릅니다")
    return (start, end)


def _snapshot_sources(snap_dir: Path, now: datetime, env: dict) -> dict:
    """스냅샷 폴더의 커넥터 상태(info) — 오래됨 판정에 쓴다."""
    return connectors.ConnectorSet.from_dir(snap_dir, now=now, env=env, allow_mock=False)


def _inputs_from_snapshots(snap_dir: Path, now: datetime, env: dict):
    """스냅샷 3종을 검증·유효기간 확인 후 꺼낸다. 오래됐거나 깨진 입력은 None(사유는 notes 로)."""
    cs = _snapshot_sources(snap_dir, now, env)
    notes: list[str] = []
    out = {"calendar_rows": None, "cards": None, "budget": None,
           "status": [item.as_dict() for item in (cs.info[name] for name in connectors.ORDER if name in cs.info)]}
    plan = (
        ("calendar_rows", connectors.CALENDAR, "calendar.json", "캘린더", snapshots.validate_calendar),
        ("cards", connectors.CARDS, "cards.json", "카드", snapshots.validate_cards),
        ("budget", connectors.BUDGET, "budget.json", "예산", snapshots.validate_budget),
    )
    for key, cname, filename, label, validate in plan:
        info = cs.info.get(cname)
        if info is None or info.source == "none":
            notes.append(f"{label} 스냅샷 없음 — 건너뜀")
            continue
        if not info.ok:
            notes.append(f"{label} 스냅샷 거부: {info.error or info.detail}")
            continue
        if info.stale:
            age = f" · age {info.age_hours}h" if info.age_hours is not None else ""
            why = info.detail or "유효기간 지남"
            notes.append(f"{label} 스냅샷 오래됨({why}{age}) — 쓰지 않음")
            continue
        path = snap_dir / filename
        try:
            data = json.loads(path.read_text(encoding="utf8"))
            validate(data, now=now)
        except Exception as exc:  # noqa: BLE001 - 깨진 스냅샷은 그 입력만 빼고 계속
            notes.append(f"{label} 스냅샷 검증 실패: {type(exc).__name__}: {str(exc)[:120]}")
            data = None
        out[key] = data
    return out, notes


def run_pipeline(*, src_dir: Path | str, out_dir: Path | str, now=None, env=None, window_hours: int | None = None,
                 coverage=None, show_titles: bool = False, signals_path=None, export: bool = False,
                 paid_allowed: bool | None = None, usage_rows=None, write: bool = True, runner=None) -> dict:
    """드라이런 파이프라인 한 번 실행. 결과 보고서(dict)를 돌려주고 out_dir 에 산출물·보고서를 쓴다."""
    now = _kst(now)
    env = dict(os.environ) if env is None else dict(env)
    src, out = Path(src_dir), Path(out_dir)
    window = int(window_hours) if window_hours is not None else calendar.window_from_env(env)
    if not (calendar.MIN_WINDOW_HOURS <= window <= calendar.MAX_WINDOW_HOURS):
        raise ValueError("CALENDAR_WINDOW_HOURS")
    if paid_allowed is None:
        paid_allowed = (str(env.get("ALLOW_PAID_API", "0")) or "0").strip().lower() in {"1", "true", "yes"}
    paid_allowed = bool(paid_allowed)
    if write:
        archive.ensure_safe_out(out)
        out.mkdir(parents=True, exist_ok=True, mode=0o700)

    stages: dict[str, dict] = {name: {"ok": True, "skipped": True} for name in STAGE_ORDER}
    notes: list[str] = []
    outputs: dict[str, str] = {}
    cov = None
    signals = None

    # ① export (선택 — 실제 gog 읽기 전용 export)
    export_meta = None
    if export:
        try:
            export_meta = export_calendar(src, now=now, window_hours=window, runner=runner)
            stages["export"] = {"ok": True, "skipped": False, "detail": export_meta}
        except Exception as exc:  # noqa: BLE001 - 단계 격리
            stages["export"] = {"ok": False, "skipped": False, "error": _err(exc)}
    elif (src / EXPORT_META).is_file():
        try:
            export_meta = json.loads((src / EXPORT_META).read_text(encoding="utf8"))
        except Exception:  # noqa: BLE001
            export_meta = None

    # ② snapshots
    snap_dir = out / "snapshots"
    try:
        built = snapshots.build_snapshots(src, snap_dir, now=now)
        if not built.get("ok"):
            stage_err = "; ".join(str(e) for e in (built.get("errors") or ["검증 실패"]))[:400]
            stages["snapshots"] = {"ok": False, "skipped": False, "error": stage_err}
            notes.append("스냅샷 단계 실패 — 다음 단계는 스냅샷 없이 진행")
        else:
            stages["snapshots"] = {"ok": True, "skipped": False,
                                   "detail": {"built": built.get("built"), "dropped": built.get("dropped_fields")}}
            outputs["snapshots"] = str(snap_dir)
    except Exception as exc:  # noqa: BLE001
        stages["snapshots"] = {"ok": False, "skipped": False, "error": _err(exc)}
        notes.append("스냅샷 단계 실패 — 다음 단계는 스냅샷 없이 진행")

    # ③ 입력 (오래된 스냅샷 fail-closed)
    inp = {"calendar_rows": None, "cards": None, "budget": None, "status": []}
    if stages["snapshots"]["ok"]:
        try:
            inp, input_notes = _inputs_from_snapshots(snap_dir, now, env)
            notes += input_notes
            stages["inputs"] = {"ok": True, "skipped": False,
                                "detail": {"calendar": inp["calendar_rows"] is not None,
                                           "cards": inp["cards"] is not None,
                                           "budget": inp["budget"] is not None}}
        except Exception as exc:  # noqa: BLE001
            stages["inputs"] = {"ok": False, "skipped": False, "error": _err(exc)}
    else:
        stages["inputs"] = {"ok": True, "skipped": True, "detail": "스냅샷 단계 실패로 건너뜀"}

    # 검증 범위(coverage): 명시값 우선, 없으면 이번 실행/기록된 export 범위가 덮을 때만
    try:
        cov = _load_coverage(coverage)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"coverage 무시: {_err(exc)}")
        cov = None
    if cov is None and export_meta is not None:
        try:
            exp_from = _kst(export_meta["from"])
            exp_to = _kst(export_meta["to"])
            cov_default = coverage_range(now, window)
            if exp_from <= cov_default[0] and cov_default[1] <= exp_to:
                cov = cov_default
        except Exception:  # noqa: BLE001 - 메타가 이상하면 coverage 없이(부분 표시) 진행
            cov = None
    if cov is not None and export_meta is not None:
        try:
            if cov[0] < _kst(export_meta["from"]) or cov[1] > _kst(export_meta["to"]):
                notes.append("coverage 가 export 범위 밖 — 쓰지 않음(부분 표시)")
                cov = None
        except Exception:  # noqa: BLE001
            cov = None

    if signals_path is not None:
        try:
            signals = proactive.normalize_signals(json.loads(Path(signals_path).read_text(encoding="utf8")))
        except Exception as exc:  # noqa: BLE001
            notes.append(f"신호 파일 무시: {_err(exc)}")
            signals = None

    cal_rows, cards, budget = inp["calendar_rows"], inp["cards"], inp["budget"]
    if usage_rows is None:
        usage_rows = None            # 토큰 사용 로그가 없으면 0회로 지어내지 않고 None('로그 파일 없음')

    # ④ 주간 브리핑
    try:
        weekly = weekly_brief.build_weekly(
            now, calendar_rows=cal_rows, cards_snapshot=cards, budget=budget, usage_rows=usage_rows,
            coverage=cov, paid_allowed=paid_allowed, show_titles=show_titles,
        )
        if write:
            paths = weekly_brief.write_outputs(weekly, out / "weekly")
            outputs.update({f"weekly_{k}": str(v) for k, v in paths.items()})
        stages["weekly"] = {"ok": True, "skipped": False,
                            "detail": {"sections": [s["id"] for s in weekly["sections"]],
                                       "coverage": bool(cov)}}
    except Exception as exc:  # noqa: BLE001
        stages["weekly"] = {"ok": False, "skipped": False, "error": _err(exc)}

    # ⑤ 통합 출근 브리핑
    try:
        digest = daily_digest.build_digest(
            now, calendar_rows=cal_rows, cards_snapshot=cards, budget=budget,
            fallback_status=None, paid_allowed=paid_allowed, window_hours=window,
        )
        if write:
            paths = daily_digest.write_outputs(digest, out / "digest")
            outputs.update({f"digest_{k}": str(v) for k, v in paths.items()})
        stages["digest"] = {"ok": True, "skipped": False,
                            "detail": {"sections": [s["id"] for s in digest["sections"]]}}
    except Exception as exc:  # noqa: BLE001
        stages["digest"] = {"ok": False, "skipped": False, "error": _err(exc)}

    # ⑥ 능동 트리거(평가만 — 큐·게시 없음)
    try:
        triggers = proactive.evaluate(
            now, calendar_rows=cal_rows, cards_snapshot=cards, budget=budget, signals=signals,
            coverage=cov, paid_allowed=paid_allowed,
        )
        if write:
            _write_json(out / "proactive" / "proactive.json", triggers)
            archive._atomic_text(out / "proactive" / "proactive.txt", proactive.render_list(triggers, now) + "\n")
            outputs["proactive_json"] = str(out / "proactive" / "proactive.json")
            outputs["proactive_txt"] = str(out / "proactive" / "proactive.txt")
        stages["proactive"] = {"ok": True, "skipped": False,
                               "detail": {"triggers": len(triggers), "ids": [t.get("id") for t in triggers][:20]}}
    except Exception as exc:  # noqa: BLE001
        stages["proactive"] = {"ok": False, "skipped": False, "error": _err(exc)}

    # ⑦ 상태 대시보드 (같은 스냅샷·같은 coverage 로만 그린다)
    try:
        model = status_page.collect_status(
            now, root=out, env=env, calendar_rows=cal_rows, cards_snapshot=cards, budget_snapshot=budget,
            doctor_checks=[], do_doctor=False, calendar_coverage=cov,
        )
        html_text = status_page.render_html(model)
        findings = status_page.pii_check_html(html_text, env)
        if findings:
            raise ValueError(f"대시보드 개인정보 검사 걸림 {len(findings)}건")
        if write:
            path = status_page.write_status(out / "status.html", html_text)
            outputs["status_html"] = str(path)
        stages["status"] = {"ok": True, "skipped": False, "detail": {"bytes": len(html_text)}}
    except Exception as exc:  # noqa: BLE001
        stages["status"] = {"ok": False, "skipped": False, "error": _err(exc)}

    report = {
        "schema": PIPELINE_SCHEMA, "version": VERSION, "dry_run": True,
        "generated_at": now.isoformat(), "window_hours": window,
        "coverage": [cov[0].isoformat(), cov[1].isoformat()] if cov else None,
        "paid_allowed": paid_allowed, "external": {"paid_api_calls": 0, "slack_posts": 0,
                                                   "sheet_writes": 0, "cloud_deploys": 0},
        "sources": inp["status"], "stages": stages, "notes": notes, "outputs": outputs,
    }
    report["ok"] = all(s["ok"] for s in stages.values())
    if write:
        _write_json(out / "pipeline-report.json", report)
        archive._atomic_text(out / "pipeline-report.md", render_report(report))
        report["outputs"]["report_json"] = str(out / "pipeline-report.json")
        report["outputs"]["report_md"] = str(out / "pipeline-report.md")
    return report


def render_report(report: dict) -> str:
    """파이프라인 보고서 Markdown(사람이 읽는 요약)."""
    lines = [
        "# 자비스 드라이런 파이프라인 보고서 (v18)",
        "",
        f"- 기준 시각: {report['generated_at']}",
        f"- 조회 창: {report['window_hours']}시간 · 검증 범위: {report['coverage'] or '없음(부분 표시)'}",
        f"- 외부 호출: 유료 API {report['external']['paid_api_calls']}회 · Slack 게시 {report['external']['slack_posts']}건 · "
        f"시트 쓰기 {report['external']['sheet_writes']}건 · 클라우드 배포 {report['external']['cloud_deploys']}건",
        f"- 전체 결과: {'✓ 통과' if report['ok'] else '✗ 실패한 단계 있음'}",
        "",
        "## 단계",
    ]
    for name in STAGE_ORDER:
        s = report["stages"].get(name) or {}
        mark = "–" if s.get("skipped") else ("✓" if s.get("ok") else "✗")
        tail = ""
        if s.get("skipped"):
            tail = " (건너뜀)"
        elif not s.get("ok"):
            tail = f" — {s.get('error')}"
        lines.append(f"- [{mark}] {name}{tail}")
    if report.get("notes"):
        lines += ["", "## 비고"]
        lines += [f"- {note}" for note in report["notes"]]
    if report.get("sources"):
        lines += ["", "## 입력 커넥터"]
        for item in report["sources"]:
            state = "오래됨" if item.get("stale") else ("정상" if item.get("ok") else "오류")
            age = f" · age {item.get('age_hours')}h" if item.get("age_hours") is not None else ""
            lines.append(f"- {item.get('name')}: {state} (source {item.get('source')}{age})")
    lines += ["", "## 산출물"]
    for key in ("weekly_markdown", "digest_markdown", "proactive_txt", "status_html", "report_json"):
        if report.get("outputs", {}).get(key):
            lines.append(f"- {key}: {report['outputs'][key]}")
    lines.append("")
    lines.append("_이 보고서는 로컬 드라이런 결과입니다 — 공개 저장소에 커밋하지 않습니다._")
    return "\n".join(lines) + "\n"
