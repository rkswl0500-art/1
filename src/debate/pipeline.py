"""v18 — 읽기 전용 드라이런 파이프라인.

    (선택) gog --readonly 캘린더 export → raw-calendar.json + export-meta.json(해시·조회 시각)
      → build-snapshots (snapshots.build_snapshots)
      → 입력 커넥터 점검(ConnectorSet 의 캐시된 데이터 + 오래된 스냅샷 fail-closed)
      → 주간 브리핑(weekly_brief) → 통합 출근 브리핑(daily_digest)
      → 능동 트리거(proactive) → 상태 대시보드(status_page)
      → run-<시각>-<hex>/pipeline-report.json / .md

한 번에 이어 돌리되 **외부 게시 0 · 시트 쓰기 0 · 유료 API 호출 0 · 클라우드 배포 0** 이다.
- 단계별 오류 격리: 한 단계가 실패해도 나머지 단계는 계속 돌고 보고서에 남긴다.
- 결과 구분: `outcome` = "ok" | "partial"(입력 일부 제외) | "failed"(실패한 단계 있음). `ok` 는 outcome=="ok".
- 오래된 스냅샷 fail-closed: 카드 as_of 48h 초과 · 예산 day≠오늘 · 캘린더 원본의 조회 시각 7일 초과 또는
  export-meta 해시 불일치/누락 → 그 입력을 어느 단계에도 넘기지 않고 사유를 남긴다.
- coverage(검증 범위)는 **해시가 맞는 export-meta 의 실제 조회 범위** 안에 들어올 때만 쓴다.
- 실행마다 `out_dir/run-<시각>-<hex>/` 독립 폴더에 쓴다(이전 스냅샷·리포트 혼입 차단).
- write=False 면 임시 폴더에서 돌리고 아무것도 저장하지 않는다.
- 모든 쓰기는 archive.ensure_safe_out(공개 저장소 안이면 무시된 경로만) + 0600 원자적 쓰기.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from . import archive, connectors, daily_digest, proactive, signals as signals_mod, snapshots, status_page, weekly_brief
from .watchers import calendar
from .watchers.calendar import KST, coverage_range, query_range

PIPELINE_SCHEMA = 1
VERSION = "18"
STAGE_ORDER = ("export", "snapshots", "inputs", "signals", "weekly", "digest", "proactive", "status")
EXPORT_META = "export-meta.json"
GOG_EXPORT_ARGS = ["gog", "--readonly", "--json", "--no-input", "calendar", "events", "primary"]
CALENDAR_STALE_HOURS = connectors.CALENDAR_STALE_HOURS
FUTURE_SKEW_SECONDS = 3600
MARGIN = timedelta(hours=snapshots.CALENDAR_QUERY_MARGIN_HOURS)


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
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive._atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2, default=str))


def export_calendar(src_dir: Path | str, *, now, window_hours: int, runner=None, write: bool = True,
                    fetched_at=None) -> dict:
    """`gog --readonly` 로 지금 창(`query_range`)을 받아 `raw-calendar.json` · `export-meta.json` 으로 저장.

    - 쓰기 전에 `archive.ensure_safe_out(src_dir)` 로 경로 안전을 확인한다(공개 저장소 안이면 무시된 경로만).
    - `now` 는 조회 창을 정하는 기준 시각이고, `fetched_at` 은 **실제로 조회한 시각**(기본 지금 = datetime.now(KST))이다.
      리허설에서 now 를 미래로 옮겨도 조회 시각은 실제 시각으로 남는다.
    - export-meta 에는 읽은 범위(from·to) · 조회 시각(fetched_at) · **원본 SHA-256** 을 함께 적는다 —
      파일 mtime 이 아니라 이 메타로 최신성·coverage 를 검증한다.
    - 응답이 null 이거나 목록이 아니면 오류(정상 빈 일정으로 받아들이지 않는다).
    - 원본은 해시를 계산한 바로 그 바이트로(바이트 쓰기, 줄바꿈 변환 없음) 저장한다.
    - write=False 면 파일을 쓰지 않고 메타만 돌려준다.
    """
    src = Path(src_dir)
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
    if not isinstance(payload, list):
        raise ValueError("gog 응답이 일정 목록이 아닙니다(null/형식 오류)")
    fetched = _kst(fetched_at) if fetched_at is not None else datetime.now(KST)
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf8")
    meta = {"from": start.isoformat(), "to": end.isoformat(), "fetched_at": fetched.isoformat(),
            "readonly": True, "events": len(payload),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "command": "gog --readonly --json --no-input calendar events primary --from <start> --to <end> --all"}
    if write:
        archive.ensure_safe_out(src)
        src.mkdir(parents=True, exist_ok=True, mode=0o700)
        archive._atomic_bytes(src / "raw-calendar.json", raw_bytes)      # 해시를 계산한 그 바이트 그대로
        _write_json(src / EXPORT_META, meta)
    return {"from": meta["from"], "to": meta["to"], "events": meta["events"], "sha256": meta["sha256"]}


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


def _strict_dt(value) -> datetime | None:
    """메타의 시각 문자열을 엄격히 해석한다 — None·빈 값·숫자·형식 오류는 None(지금 시각으로 대신하지 않는다)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(KST)


def _export_meta_check(src: Path, now: datetime) -> tuple[dict | None, str | None]:
    """export-meta.json ↔ raw-calendar.json(SHA-256) 연결 검증. 확인되면 메타(파싱된 시각 포함)를 돌려준다."""
    raw_path, meta_path = src / "raw-calendar.json", src / EXPORT_META
    if not raw_path.is_file():
        return None, "raw-calendar.json 없음"
    if not meta_path.is_file():
        return None, "export-meta.json 없음(조회 시각·해시 확인 불가)"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf8"))
        raw_bytes = raw_path.read_bytes()
    except (OSError, ValueError) as exc:
        return None, f"export-meta/원본 읽기 실패({type(exc).__name__})"
    if not isinstance(meta, dict):
        return None, "export-meta 형식 오류"
    if meta.get("sha256") != hashlib.sha256(raw_bytes).hexdigest():
        return None, "export-meta 해시 불일치(원본이 바뀜)"
    from_dt, to_dt, fetched = _strict_dt(meta.get("from")), _strict_dt(meta.get("to")), _strict_dt(meta.get("fetched_at"))
    if from_dt is None or to_dt is None or fetched is None:
        return None, "export-meta 시각 없음/형식 오류"
    if to_dt <= from_dt:
        return None, "export-meta 범위 오류"
    if fetched > now + timedelta(seconds=FUTURE_SKEW_SECONDS):
        return None, "export-meta 조회 시각이 기준 시각보다 미래"
    return {"from": from_dt, "to": to_dt, "fetched_at": fetched}, None


def _inputs_from_snapshots(snap_dir: Path, now: datetime, env: dict, export_meta: dict | None):
    """스냅샷 3종을 **커넥터가 캐시한 데이터**로 꺼낸다(최신성 판정과 같은 데이터).

    - 카드(as_of 48h 초과) · 예산(day≠오늘) · 캘린더(export-meta 조회 시각 168h 초과 또는 메타 불신)는 쓰지 않는다.
    - 쓰지 못한 입력은 notes 에 사유를 남기고 None.
    """
    cs = connectors.ConnectorSet.from_dir(snap_dir, now=now, env=env, allow_mock=False)
    notes: list[str] = []
    degraded: list[str] = []
    out = {"calendar_rows": None, "cards": None, "budget": None, "degraded": degraded,
           "status": [item.as_dict() for item in (cs.info[name] for name in connectors.ORDER if name in cs.info)]}

    def _exclude(key, label, reason):
        degraded.append(key)
        notes.append(f"{label} {reason} — 쓰지 않음")

    # ① 캘린더 — 최신성은 파일 mtime 이 아니라 해시가 맞는 export-meta 의 조회 시각으로 판정한다.
    info = cs.info.get(connectors.CALENDAR)
    if export_meta is None:
        _exclude("calendar", "캘린더 스냅샷", "조회 시각·해시(export-meta) 확인 불가")
    elif info is None or info.source == "none":
        _exclude("calendar", "캘린더 스냅샷", "없음")
    elif not info.ok:
        _exclude("calendar", "캘린더 스냅샷", f"검증 실패: {info.error or info.detail}")
    else:
        age_h = round((now - export_meta["fetched_at"]).total_seconds() / 3600, 1)
        if age_h > CALENDAR_STALE_HOURS:
            _exclude("calendar", "캘린더 스냅샷", f"조회 시각 오래됨(fetched_at {export_meta['fetched_at']:%m/%d %H:%M} · age {age_h}h)")
        else:
            try:
                out["calendar_rows"] = cs.calendar.rows()          # 커넥터 캐시(검증된 첫 읽기)
            except Exception as exc:  # noqa: BLE001
                _exclude("calendar", "캘린더 스냅샷", f"읽기 실패: {type(exc).__name__}")

    # ② 카드
    info = cs.info.get(connectors.CARDS)
    if info is None or info.source == "none":
        _exclude("cards", "카드 스냅샷", "없음")
    elif not info.ok:
        _exclude("cards", "카드 스냅샷", f"검증 실패: {info.error or info.detail}")
    elif info.stale:
        age = f" · age {info.age_hours}h" if info.age_hours is not None else ""
        _exclude("cards", "카드 스냅샷", f"오래됨({info.detail or '유효기간 지남'}{age})")
    else:
        try:
            out["cards"] = cs.cards.snapshot()
        except Exception as exc:  # noqa: BLE001
            _exclude("cards", "카드 스냅샷", f"읽기 실패: {type(exc).__name__}")

    # ③ 예산
    info = cs.info.get(connectors.BUDGET)
    if info is None or info.source == "none":
        _exclude("budget", "예산 스냅샷", "없음")
    elif not info.ok:
        _exclude("budget", "예산 스냅샷", f"검증 실패: {info.error or info.detail}")
    elif info.stale:
        _exclude("budget", "예산 스냅샷", f"오래됨({info.detail or '유효기간 지남'})")
    else:
        try:
            out["budget"] = cs.budget.snapshot()
        except Exception as exc:  # noqa: BLE001
            _exclude("budget", "예산 스냅샷", f"읽기 실패: {type(exc).__name__}")
    return out, notes


def _coverage_for(now: datetime, window: int, coverage, export_meta: dict | None):
    """검증 범위 결정 — 명시값이거나 export-meta 의 실제 조회 범위가 덮을 때만. 아니면 None + 사유."""
    notes: list[str] = []
    try:
        cov = _load_coverage(coverage)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"coverage 무시: {_err(exc)}")
        cov = None
    if export_meta is None:
        if cov is not None:
            notes.append("coverage 무시: 쓸 수 있는(검증된) 캘린더 원본이 없음")
        return None, notes
    if cov is None:
        cov = coverage_range(now, window)
    # ① 스냅샷 보존 범위 안이어야 한다 — sanitize_calendar 는 과거 7일(±여유) ~ 지금+설정 창(+여유) 밖의 원본을 버린다.
    #    coverage 가 그보다 넓으면 스냅샷에 없는 근무를 '전체'라고 표시하게 된다(예: 창 48시간인데 coverage 7일).
    retain_lo = now - timedelta(hours=snapshots.PAST_DAYS * 24)
    retain_hi = now + timedelta(hours=window)
    if cov[0] < retain_lo or cov[1] > retain_hi:
        notes.append(f"coverage 가 스냅샷 보존 범위(과거 7일 ~ 지금+{window}시간) 밖 — 쓰지 않음(부분 표시)")
        return None, notes
    # ② 실제 export 범위가 **양쪽 24시간 보정 여유까지** 덮어야 한다(경계에 걸친 나이트 등).
    if cov[0] - MARGIN < export_meta["from"] or cov[1] + MARGIN > export_meta["to"]:
        notes.append("coverage 가 실제 export 범위(±24시간 여유 포함) 밖 — 쓰지 않음(부분 표시)")
        return None, notes
    return cov, notes


def run_pipeline(*, src_dir: Path | str, out_dir: Path | str, now=None, env=None, window_hours: int | None = None,
                 coverage=None, show_titles: bool = False, signals_path=None, export: bool = False,
                 paid_allowed: bool | None = None, usage_rows=None, write: bool = True, runner=None,
                 clock=None) -> dict:
    """드라이런 파이프라인 한 번 실행. 결과 보고서(dict)를 돌려주고 (write=True 면) run 폴더에 산출물을 쓴다."""
    now = _kst(now)
    env = dict(os.environ) if env is None else dict(env)
    src, out_root = Path(src_dir), Path(out_dir)
    window = int(window_hours) if window_hours is not None else calendar.window_from_env(env)
    if not (calendar.MIN_WINDOW_HOURS <= window <= calendar.MAX_WINDOW_HOURS):
        raise ValueError("CALENDAR_WINDOW_HOURS")
    if paid_allowed is None:
        paid_allowed = (str(env.get("ALLOW_PAID_API", "0")) or "0").strip().lower() in {"1", "true", "yes"}
    paid_allowed = bool(paid_allowed)

    if not write:
        # write=False — 저장소·출력 폴더 어디에도 남기지 않는다: 임시 폴더에서 돌리고 보고서만 돌려준다.
        with tempfile.TemporaryDirectory(prefix="jarvis-pipeline-") as td:
            tmp_src = Path(td) / "src"
            if src.is_dir():
                shutil.copytree(src, tmp_src)
            else:
                tmp_src.mkdir(parents=True)
            report = run_pipeline(
                src_dir=tmp_src, out_dir=Path(td) / "out", now=now, env=env, window_hours=window,
                coverage=coverage, show_titles=show_titles, signals_path=signals_path, export=export,
                paid_allowed=paid_allowed, usage_rows=usage_rows, write=True, runner=runner, clock=clock,
            )
        report = json.loads(json.dumps(report, default=str))
        report["written"] = False
        report["run_dir"] = None
        report["outputs"] = {}
        return report

    archive.ensure_safe_out(out_root)
    out_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    run_dir = out_root / f"run-{now:%Y%m%dT%H%M%S}-{secrets.token_hex(2)}"
    run_dir.mkdir(mode=0o700)
    out = run_dir

    stages: dict[str, dict] = {name: {"ok": True, "skipped": True} for name in STAGE_ORDER}
    notes: list[str] = []
    outputs: dict[str, str] = {"run_dir": str(run_dir)}
    inp = {"calendar_rows": None, "cards": None, "budget": None, "degraded": ["calendar", "cards", "budget"],
           "status": []}
    cov = None
    threshold_signals = None
    signal_feed = None

    # ① export (선택 — 실제 gog 읽기 전용 export). 실패하면 이전 원본을 쓰지 않는다.
    #    fetched_at(실제 조회 시각)은 기준 시각 now 와 별개다 — 기본 지금 시각, 테스트·재현은 clock 으로 주입.
    export_ok = True
    if export:
        try:
            fetched = clock() if callable(clock) else None
            export_calendar(src, now=now, window_hours=window, runner=runner, fetched_at=fetched)
            stages["export"] = {"ok": True, "skipped": False,
                                "detail": {"from": query_range(now, window)[0].isoformat(),
                                           "to": query_range(now, window)[1].isoformat()}}
        except Exception as exc:  # noqa: BLE001 - 단계 격리
            stages["export"] = {"ok": False, "skipped": False, "error": _err(exc)}
            export_ok = False
            notes.append("export 실패 — 이전 원본(raw-calendar.json)을 자동으로 쓰지 않는다")

    # ② snapshots — 원본을 **한 번 읽은 바이트**로 임시 스테이징 폴더에 고정해 두고,
    #    해시 검증(_export_meta_check)과 스냅샷 생성이 같은 바이트를 쓰게 한다(그 사이 파일이 바뀌어도 안전).
    snap_dir = out / "snapshots"
    snapshots_ok = False
    export_meta: dict | None = None
    meta_err: str | None = None
    staging_ctx = tempfile.TemporaryDirectory(prefix="jarvis-src-") if export_ok else None
    if export_ok:
        try:
            staged = Path(staging_ctx.name)
            for name in ("raw-calendar.json", "raw-cards.json", "raw-budget.json", "raw-signals.json",
                         EXPORT_META):
                path = src / name
                if path.is_file():
                    (staged / name).write_bytes(path.read_bytes())
            export_meta, meta_err = _export_meta_check(staged, now)
            if meta_err and (staged / "raw-calendar.json").is_file():
                notes.append(f"캘린더 export-meta 확인 불가: {meta_err}")
            built = snapshots.build_snapshots(staged, snap_dir, now=now, calendar_window_hours=window, env=env)
            if not built.get("ok"):
                stage_err = "; ".join(str(e) for e in (built.get("errors") or ["검증 실패"]))[:400]
                stages["snapshots"] = {"ok": False, "skipped": False, "error": stage_err}
                notes.append("스냅샷 단계 실패 — 다음 단계는 스냅샷 없이 진행")
            else:
                snapshots_ok = True
                stages["snapshots"] = {"ok": True, "skipped": False,
                                       "detail": {"built": built.get("built"), "dropped": built.get("dropped_fields")}}
                outputs["snapshots"] = str(snap_dir)
        except Exception as exc:  # noqa: BLE001
            stages["snapshots"] = {"ok": False, "skipped": False, "error": _err(exc)}
            notes.append("스냅샷 단계 실패 — 다음 단계는 스냅샷 없이 진행")
        finally:
            staging_ctx.cleanup()
    else:
        stages["snapshots"] = {"ok": True, "skipped": True, "detail": "export 실패로 스냅샷을 만들지 않음"}
        export_meta, meta_err = None, "export 실패"

    # ③ 입력 (오래된 스냅샷 fail-closed · 커넥터 캐시 사용)
    if snapshots_ok:
        try:
            inp, input_notes = _inputs_from_snapshots(snap_dir, now, env, export_meta)
            notes += input_notes
            stages["inputs"] = {"ok": True, "skipped": False,
                                "detail": {"calendar": inp["calendar_rows"] is not None,
                                           "cards": inp["cards"] is not None,
                                           "budget": inp["budget"] is not None,
                                           "degraded": inp["degraded"]}}
        except Exception as exc:  # noqa: BLE001
            stages["inputs"] = {"ok": False, "skipped": False, "error": _err(exc)}
    elif export_ok:
        stages["inputs"] = {"ok": True, "skipped": True, "detail": "스냅샷 단계 실패로 건너뜀"}
    else:
        stages["inputs"] = {"ok": True, "skipped": True, "detail": "export 실패 — 이전 원본 사용 안 함"}

    cal_usable = snapshots_ok and "calendar" not in inp["degraded"]
    cov, cov_notes = _coverage_for(now, window, coverage, export_meta if cal_usable else None)
    notes += cov_notes

    # ③-b 시그널 (v22 선택 — src/snapshots 의 signals.json 또는 --pipeline-signals 경로). 기본 오프라인·읽기 전용.
    #    스냅샷 모양이면 그대로 검증, 원본 피드 모양이면 오프라인으로 스냅샷 생성, 그 밖에는 기존 임계치 신호로 본다.
    snap_signal_path = snap_dir / "signals.json" if snapshots_ok else None
    if snap_signal_path is not None and snap_signal_path.is_file():
        try:
            data = signals_mod.read_snapshot(snap_signal_path)
            summary = signals_mod.validate_signals(data, now=now, env=env)
            signal_feed = data
            outputs["signals_json"] = str(snap_signal_path)
            stages["signals"] = {"ok": True, "skipped": False,
                                  "detail": {"source": "snapshots", "fresh": summary["fresh"],
                                             "stale": summary["stale"], "quarantined": summary["quarantined"]}}
        except Exception as exc:  # noqa: BLE001
            stages["signals"] = {"ok": False, "skipped": False, "error": _err(exc)}
            notes.append(f"시그널 스냅샷 검증 실패: {_err(exc)}")
    elif signals_path is not None:
        try:
            raw = json.loads(Path(signals_path).read_text(encoding="utf8"))
            if signals_mod.is_snapshot_shaped(raw):
                # 스냅샷 모양이면 스키마가 틀렸어도 **스냅샷으로만** 검증한다(원본 피드로 재해석해 통과시키지 않는다)
                summary = signals_mod.validate_signals(raw, now=now, env=env)
                signal_feed = raw
                stages["signals"] = {"ok": True, "skipped": False,
                                      "detail": {"source": "snapshot", "fresh": summary["fresh"],
                                                 "stale": summary["stale"], "quarantined": summary["quarantined"]}}
            elif signals_mod.looks_like_signal_feed(raw):
                built = signals_mod.build_snapshot([("pipeline", raw)], now=now, env=env)
                summary = signals_mod.validate_signals(built, now=now, env=env)
                path = signals_mod.write_snapshot(built, out / "signals")
                signal_feed = built
                outputs["signals_json"] = str(path)
                stages["signals"] = {"ok": True, "skipped": False,
                                      "detail": {"source": "feed", "fresh": summary["fresh"],
                                                 "stale": summary["stale"], "quarantined": summary["quarantined"]}}
            else:
                threshold_signals = proactive.normalize_signals(raw)
                stages["signals"] = {"ok": True, "skipped": False,
                                      "detail": {"source": "thresholds", "count": len(threshold_signals)}}
        except Exception as exc:  # noqa: BLE001
            notes.append(f"신호 파일 무시: {_err(exc)}")
            stages["signals"] = {"ok": False, "skipped": False, "error": _err(exc)}
    else:
        stages["signals"] = {"ok": True, "skipped": True, "detail": "제공된 시그널 없음(선택 단계)"}

    cal_rows, cards, budget = inp["calendar_rows"], inp["cards"], inp["budget"]

    # ④ 주간 브리핑
    try:
        transition = (env.get("SLACK_FREE_PLAN_DATE") or "").strip() or status_page.DEFAULT_FREE_PLAN_DATE
        try:
            free_plan = archive.free_plan_report(now, transition=transition)
        except ValueError:
            free_plan = None
            notes.append("무료 플랜 전환일 형식 오류")
        weekly = weekly_brief.build_weekly(
            now, calendar_rows=cal_rows, cards_snapshot=cards, budget=budget, usage_rows=usage_rows,
            coverage=cov, paid_allowed=paid_allowed, show_titles=show_titles,
            signals=signal_feed, free_plan=free_plan, env=env,
        )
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
            fallback_status=None, paid_allowed=paid_allowed, window_hours=window, signals=signal_feed, env=env,
        )
        paths = daily_digest.write_outputs(digest, out / "digest")
        outputs.update({f"digest_{k}": str(v) for k, v in paths.items()})
        stages["digest"] = {"ok": True, "skipped": False,
                            "detail": {"sections": [s["id"] for s in digest["sections"]]}}
    except Exception as exc:  # noqa: BLE001
        stages["digest"] = {"ok": False, "skipped": False, "error": _err(exc)}

    # ⑥ 능동 트리거(평가만 — 큐·게시 없음)
    try:
        triggers = proactive.evaluate(
            now, calendar_rows=cal_rows, cards_snapshot=cards, budget=budget, signals=threshold_signals,
            coverage=cov, paid_allowed=paid_allowed, signal_feed=signal_feed, env=env,
        )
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
            signals=signal_feed if signal_feed is not None else None,
        )
        html_text = status_page.render_html(model)
        findings = status_page.pii_check_html(html_text, env)
        if findings:
            raise ValueError(f"대시보드 개인정보 검사 걸림 {len(findings)}건")
        path = status_page.write_status(out / "status.html", html_text)
        outputs["status_html"] = str(path)
        stages["status"] = {"ok": True, "skipped": False, "detail": {"bytes": len(html_text)}}
    except Exception as exc:  # noqa: BLE001
        stages["status"] = {"ok": False, "skipped": False, "error": _err(exc)}

    degraded = list(inp["degraded"])
    failed_stages = [name for name in STAGE_ORDER if not stages[name].get("ok") and not stages[name].get("skipped")]
    outcome = "failed" if failed_stages else ("partial" if degraded else "ok")
    outputs["report_json"] = str(out / "pipeline-report.json")
    outputs["report_md"] = str(out / "pipeline-report.md")
    report = {
        "schema": PIPELINE_SCHEMA, "version": VERSION, "dry_run": True, "written": True,
        "run_dir": str(run_dir), "generated_at": now.isoformat(), "window_hours": window,
        "coverage": [cov[0].isoformat(), cov[1].isoformat()] if cov else None,
        "outcome": outcome, "ok": outcome == "ok", "failed_stages": failed_stages,
        "degraded_inputs": degraded,
        "paid_allowed": paid_allowed,
        "external": {"paid_api_calls": 0, "slack_posts": 0, "sheet_writes": 0, "cloud_deploys": 0},
        "sources": inp["status"], "stages": stages, "notes": notes, "outputs": outputs,
    }
    try:
        _write_json(out / "pipeline-report.json", report)
        archive._atomic_text(out / "pipeline-report.md", render_report(report))
    except Exception as exc:  # noqa: BLE001 - 보고서 저장 실패도 실패로 기록
        report["outcome"], report["ok"] = "failed", False
        report["report_error"] = _err(exc)
    return report


def render_report(report: dict) -> str:
    """파이프라인 보고서 Markdown(사람이 읽는 요약)."""
    outcome_label = {"ok": "✓ 정상", "partial": "△ 부분 성공(입력 일부 제외)", "failed": "✗ 실패한 단계 있음"}
    lines = [
        "# 자비스 드라이런 파이프라인 보고서 (v18)",
        "",
        f"- 기준 시각: {report['generated_at']} · 실행 폴더: {report.get('run_dir') or '(저장 안 함)'}",
        f"- 조회 창: {report['window_hours']}시간 · 검증 범위: {report['coverage'] or '없음(부분 표시)'}",
        f"- 외부 호출: 유료 API {report['external']['paid_api_calls']}회 · Slack 게시 {report['external']['slack_posts']}건 · "
        f"시트 쓰기 {report['external']['sheet_writes']}건 · 클라우드 배포 {report['external']['cloud_deploys']}건",
        f"- 결과: {outcome_label.get(report.get('outcome'), report.get('outcome'))}"
        + (f" (제외된 입력: {', '.join(report.get('degraded_inputs') or [])})" if report.get("degraded_inputs") else ""),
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
        lines += ["", "## 입력 커넥터 (커넥터가 캐시한 데이터 기준)"]
        for item in report["sources"]:
            state = "오래됨" if item.get("stale") else ("정상" if item.get("ok") else "오류")
            age = f" · age {item.get('age_hours')}h" if item.get("age_hours") is not None else ""
            lines.append(f"- {item.get('name')}: {state} (source {item.get('source')}{age})")
    lines += ["", "## 산출물"]
    for key in ("weekly_markdown", "digest_markdown", "signals_json", "proactive_txt", "status_html", "report_json"):
        if report.get("outputs", {}).get(key):
            lines.append(f"- {key}: {report['outputs'][key]}")
    if report.get("report_error"):
        lines.append(f"- ✗ 보고서 저장 실패: {report['report_error']}")
    lines.append("")
    lines.append("_이 보고서는 로컬 드라이런 결과입니다 — 공개 저장소에 커밋하지 않습니다._")
    return "\n".join(lines) + "\n"
