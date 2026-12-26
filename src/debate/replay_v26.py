"""v26 — 귀가 즉시 퀵스타트 통합 스트레스 리플레이 (오프라인 · 외부 HTTP 0 · 유료 호출 0).

 ① 다중 출처 FX 스프레드/모순 경고 (같은 값 허용 · 오래된 출처 제외)
 ② 브리핑 직전 재수집(갱신 성공 vs 타임아웃·429·회로 열림 폴백) — 기존 신선 스냅샷 보존
 ③ 다채널 --archive-all 부분 실패·백오프·이어서(resume) + 무료 플랜 전환 게이트(free_plan_summary)
 ④ --update-card 원시 카드번호(Luhn) 거부 → 별칭 수용 → daily_digest·weekly_brief 반영
 ⑤ --init-env-check 비밀값 미노출 · --write-env-template 덮어쓰기 거부 · 기본 OFF 스위치
 ⑥ ALLOW_PAID_API=0 · 리플레이 동안 실제 외부 HTTP·DNS·httpx 호출 0회 · 원장/시트 쓰기 0

실행: python -m debate.jarvis --replay-v26 [--out DIR]
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import stat
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import archive, daily_digest, onboarding, signals, signals_live, weekly_brief

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 26, 20, 30, tzinfo=KST)
LATER = NOW + timedelta(minutes=10)
OFF_ENV = {"SIGNALS_ENABLED": "0", "ALLOW_PAID_API": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}
LIVE_ENV = {"SIGNALS_ENABLED": "1", "ALLOW_PAID_API": "0", "SLACK_FREE_PLAN_DATE": "2027-01-02"}
FX_A = "https://fx.example.com/a.json"
FX_B = "https://fx.example.com/b.json"


def _iso(when: datetime) -> str:
    return when.astimezone(KST).isoformat()


def _report_check(rp: list[dict], name: str, ok: bool, detail="") -> bool:
    rp.append({"ok": bool(ok), "name": name, "detail": str(detail)[:300]})
    return bool(ok)


def _is_windows() -> bool:
    """Windows 판정 — 테스트에서 monkeypatch 로 두 갈래(POSIX · Windows)를 모두 검증한다."""
    return os.name == "nt"


def _report_permission(rp: list[dict], base: str, path: Path) -> dict:
    """파일 권한(0600) 단언 — POSIX 는 실측, Windows 는 '확인 필요(skipped)'로 남긴다(거짓 PASS 금지).

    Windows 의 chmod() 는 NTFS ACL 을 POSIX 권한 방식으로 설정하지 못하므로 S_IMODE 가 0o600 으로 보이지 않는다.
    그래서 Windows 에서는 0600 을 pass 로 세지 않고 skipped 로 기록해 "NTFS ACL 별도 확인 필요"를 드러낸다.
    """
    if _is_windows():
        rp.append({"ok": False, "skipped": True,
                   "name": f"{base} — Windows: POSIX 0600 자동 검사 불가 · NTFS ACL 별도 확인 필요",
                   "detail": "Windows chmod() 는 NTFS ACL 을 POSIX 0600 처럼 설정하지 못합니다 — 파일 속성 → 보안에서 ACL 을 직접 확인하세요"})
        return {"checked": False, "ok": None, "mode": None}
    mode = stat.S_IMODE(path.stat().st_mode)
    ok = mode == 0o600
    rp.append({"ok": ok, "name": f"{base} — POSIX 0600 실측(stat.S_IMODE={oct(mode)})", "detail": f"mode={oct(mode)}"})
    return {"checked": True, "ok": ok, "mode": oct(mode)}


def _fx_item(value, observed: datetime, *, source: str, url: str = FX_A, pair: str = "USD/KRW") -> dict:
    return {"type": "fx", "pair": pair, "value": value, "observed_at": _iso(observed), "source": source, "url": url}


def _registry(adapters: list[dict]) -> dict:
    return {"schema": 1, "allowed_domains": ["example.com"],
            "limits": {"timeout_s": 2, "max_bytes": 60000, "max_attempts": 1, "backoff_s": 0.01,
                       "max_backoff_s": 0.02, "min_interval_s": 0, "max_redirects": 2},
            "adapters": adapters}


FX_ADAPTERS = [
    {"id": "fx-a", "template": "fx_json", "url": FX_A, "source": "환율 출처 A", "pair": "USD/KRW",
     "rate_field": "rate", "time_field": "updated_at"},
    {"id": "fx-b", "template": "fx_json", "url": FX_B, "source": "환율 출처 B", "pair": "USD/KRW",
     "rate_field": "rate", "time_field": "updated_at"},
]


def _write_yaml(path: Path, data: dict) -> Path:
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf8")
    return path


def _fixture_dir(path: Path, payloads: dict[str, dict]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for adapter_id, payload in payloads.items():
        (path / f"{adapter_id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")
    return path


class _StubHTTP:
    """4인자 http_get 대역 — 요청 기록·응답/예외 순환. 실제 네트워크 없음."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, timeout_s, max_bytes, extra_headers):
        self.calls.append({"url": url, "headers": dict(extra_headers or {})})
        item = self.responses.pop(0) if self.responses else (_ for _ in ()).throw(TimeoutError("no response"))
        if isinstance(item, Exception):
            raise item
        return item


def _resp(body: bytes = b"{}", status: int = 200, ctype: str = "application/json", headers=None):
    return status, {"content-type": ctype, **(headers or {})}, body


class _CountingHTTP:
    """한 번이라도 불리면 기록하는 http_get 대역 — 드라이런에서 호출 0을 확인한다."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, timeout_s, max_bytes, extra_headers):
        self.calls.append(url)
        raise TimeoutError("must not be called in dry-run")


def _fetcher(http_get, **kwargs):
    kwargs.setdefault("resolver", lambda _h: ["93.184.216.34"])
    kwargs.setdefault("sleep", lambda _s: None)
    kwargs.setdefault("min_interval_s", 0.0)
    # 레지스트리 limits 와 같은 값(시도 1회 · 짧은 백오프) — 스텁 응답 수를 정확히 셀 수 있다
    kwargs.setdefault("max_attempts", 1)
    kwargs.setdefault("backoff_s", 0.01)
    kwargs.setdefault("max_backoff_s", 0.02)
    return signals.PublicFetcher(http_get=http_get, **kwargs)


# ── ① 다중 출처 FX 스프레드/모순 경고 ─────────────────────────────────────────
def _replay_spread(rp: list[dict]) -> dict:
    items = [
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 출처 A", url="https://example.com/a"),
        _fx_item(1339.40, NOW - timedelta(minutes=20), source="환율 출처 B", url="https://example.com/b"),
    ]
    collected = signals.collect_payloads([("다중 출처", items)], now=NOW, env=OFF_ENV)
    rec = collected["signals"][0]
    spread = rec["spread"]
    _report_check(rp, "다중 출처 환율(1332.78~1339.40) → 최저·최고·차이 0.497% 기록, conflict=True",
                  spread["min"] == 1332.78 and spread["max"] == 1339.40 and spread["spread_pct"] == 0.497
                  and spread["sources"] == 2 and spread["conflict"] is True, spread)
    _report_check(rp, "스프레드 경고가 수집 경고·한 줄 요약에 표시",
                  any("값 차이가 0.497%" in w for w in collected["_warnings"])
                  and "출처 2곳 차이 0.497%" in signals.render_signal_line(rec))
    # 두 출처가 같은 값이면 정상(차이 0) 통과
    same = signals.build_snapshot([("다중 출처", [
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 출처 A", url="https://example.com/a"),
        _fx_item(1332.78, NOW - timedelta(minutes=10), source="환율 출처 B", url="https://example.com/b"),
    ])], now=NOW, env=OFF_ENV)
    same_spread = same["signals"][0]["spread"]
    _report_check(rp, "두 출처가 같은 값 → 차이 0%·conflict=False 로 검증 통과",
                  same_spread["spread_pct"] == 0 and same_spread["conflict"] is False
                  and signals.validate_signals(same, now=NOW, env=OFF_ENV)["signals"] == 1)
    # 100일 전 관측값은 범위 비교에서 빠지고 stale_sources 로 따로 표시
    stale_mix = signals.collect_payloads([("다중 출처", [
        _fx_item(1200.0, NOW - timedelta(days=100), source="옛 출처", url="https://example.com/old"),
        _fx_item(1332.78, NOW - timedelta(minutes=30), source="환율 출처 A", url="https://example.com/a"),
        _fx_item(1339.40, NOW - timedelta(minutes=20), source="환율 출처 B", url="https://example.com/b"),
    ])], now=NOW, env=OFF_ENV)
    mix_spread = stale_mix["signals"][0]["spread"]
    _report_check(rp, "오래된 출처(100일 전)는 범위에서 제외 · stale_sources 로 별도 표시",
                  mix_spread["min"] == 1332.78 and mix_spread["max"] == 1339.40
                  and mix_spread["stale_sources"] == ["옛 출처"]
                  and any("오래된 출처 1곳은 범위에서 제외" in w for w in stale_mix["_warnings"]), mix_spread)
    # 브리핑 시그널 절에도 경고 줄이 나온다
    snap = {k: v for k, v in collected.items() if not k.startswith("_")}
    block = daily_digest.signal_lines(snap, NOW, env=OFF_ENV)
    _report_check(rp, "통합 브리핑 시그널 절에 스프레드 경고 줄 포함",
                  any("값 차이가 0.497%" in line for line in block["lines"])
                  and any("출처 간 차이" in w for w in block["warnings"]))
    return snap


# ── ② 브리핑 직전 재수집: 성공 vs 타임아웃·429·회로 열림 폴백 ───────────────────────
def _replay_refresh(rp: list[dict], work: Path) -> dict:
    base = work / "refresh"
    base.mkdir(parents=True, exist_ok=True)
    registry_path = _write_yaml(base / "registry.yaml", _registry(FX_ADAPTERS))
    out = base / "snap"
    fixtures = _fixture_dir(base / "fixtures", {
        "fx-a": {"rate": 1332.78, "updated_at": _iso(NOW - timedelta(minutes=30))},
        "fx-b": {"rate": 1339.40, "updated_at": _iso(NOW - timedelta(minutes=20))},
    })
    first = signals_live.refresh_before_brief(registry_path, out, now=NOW, env=OFF_ENV, fixture_dir=fixtures)
    _report_check(rp, "재수집 성공(픽스처) → signals.json 갱신 · 신선 1건 · 스프레드 경고",
                  first["written"] is True and first["usable"] == 1 and first["status"] == "refreshed"
                  and any("값 차이가 0.497%" in n for n in first["notices"]), first["status"])
    saved_bytes = (out / "signals.json").read_bytes()

    # 타임아웃 폴백 — 기존 신선 스냅샷 유지, 예외 없음
    timeout_http = _StubHTTP([TimeoutError("timed out"), TimeoutError("timed out")])
    r_timeout = signals_live.refresh_before_brief(registry_path, out, now=LATER, env=LIVE_ENV,
                                                   fetcher=_fetcher(timeout_http))
    _report_check(rp, "타임아웃 → 갱신 실패해도 예외 없음 · 기존 신선 스냅샷 사용(usable 1 · existing_used)",
                  r_timeout["written"] is False and r_timeout["existing_used"] is True and r_timeout["usable"] == 1
                  and any("기존 시그널 스냅샷 사용" in n for n in r_timeout["notices"]), r_timeout["status"])
    _report_check(rp, "타임아웃 폴백 뒤 signals.json 바이트 동일(덮어쓰지 않음)",
                  (out / "signals.json").read_bytes() == saved_bytes
                  and all(a["error"] == "timeout" for a in r_timeout["adapters"]),
                  [a["error"] for a in r_timeout["adapters"]])

    # 429 폴백 — 백오프 시도 후 실패, 기존 스냅샷 유지
    rl_http = _StubHTTP([_resp(status=429, body=b"", headers={"retry-after": "0"}),
                         _resp(status=429, body=b"", headers={"retry-after": "0"})])
    r_429 = signals_live.refresh_before_brief(registry_path, out, now=LATER + timedelta(minutes=1), env=LIVE_ENV,
                                               fetcher=_fetcher(rl_http))
    _report_check(rp, "429 rate limited → 실패 처리 · 기존 스냅샷 보존 · 브리핑은 계속(ok=True)",
                  r_429["written"] is False and r_429["ok"] is True and r_429["usable"] == 1
                  and (out / "signals.json").read_bytes() == saved_bytes
                  and all(a["error"] == "rate_limited" for a in r_429["adapters"]),
                  [a["error"] for a in r_429["adapters"]])

    # 회로 차단기: 같은 호스트 연속 실패 3회 → 열림 → 이후 circuit_open 으로 즉시 실패, 스냅샷은 그대로
    breaker_dir = work / "refresh" / "state"
    breaker_dir.mkdir(parents=True, exist_ok=True)
    breaker_http = _StubHTTP([_resp(status=500, body=b"")] * 6)
    b_fetcher = _fetcher(breaker_http, breaker_path=breaker_dir / "breaker.json")
    for i in range(2):
        signals_live.refresh_before_brief(registry_path, out, now=LATER + timedelta(minutes=2 + i), env=LIVE_ENV,
                                           fetcher=b_fetcher)
    calls_before = len(breaker_http.calls)
    r_open = signals_live.refresh_before_brief(registry_path, out, now=LATER + timedelta(minutes=5), env=LIVE_ENV,
                                                fetcher=b_fetcher)
    _report_check(rp, "회로 열림 → 외부 요청 없이 circuit_open 실패 · 기존 스냅샷 유지",
                  all(a["error"] == "circuit_open" for a in r_open["adapters"])
                  and len(breaker_http.calls) == calls_before and r_open["usable"] == 1
                  and (out / "signals.json").read_bytes() == saved_bytes,
                  [a["error"] for a in r_open["adapters"]])

    # 드라이런: 실네트워크·저장 0
    dry_http = _CountingHTTP()
    r_dry = signals_live.refresh_before_brief(registry_path, out, now=LATER, env=LIVE_ENV, fixture_dir=fixtures,
                                               dry_run=True)
    r_dry_live = signals_live.refresh_before_brief(registry_path, out, now=LATER, env=LIVE_ENV,
                                                    fetcher=_fetcher(dry_http), dry_run=True)
    _report_check(rp, "드라이런은 실네트워크 0 · signals.json 불변(픽스처 결과도 운영 스냅샷에 섞지 않음)",
                  r_dry["status"] == "dry_run" and r_dry["written"] is False and r_dry_live["written"] is False
                  and dry_http.calls == [] and (out / "signals.json").read_bytes() == saved_bytes,
                  f"status={r_dry['status']}/{r_dry_live['status']} calls={len(dry_http.calls)}")

    # 폴백 뒤 브리핑은 여전히 신선 스냅샷으로 만들어진다
    view = json.loads((out / "signals.json").read_text(encoding="utf8"))
    digest = daily_digest.build_digest(LATER + timedelta(minutes=5), signals=view, env=OFF_ENV)
    sig_sec = next(s for s in digest["sections"] if s["id"] == "signals")
    _report_check(rp, "폴백 뒤 통합 브리핑에 기존 환율·스프레드 경고가 그대로 나온다",
                  any("USD/KRW" in line and "1332.78" in line for line in sig_sec["lines"])
                  and any("값 차이가 0.497%" in line for line in sig_sec["lines"]))
    return {"out": str(out), "timeout_http_calls": len(timeout_http.calls), "rate_limited_http_calls": len(rl_http.calls)}


# ── ③ 다채널 --archive-all 부분 실패·resume + 무료 플랜 게이트 ───────────────────
class _ArchiveWeb:
    def __init__(self, msgs: dict[str, list], fail: dict[str, Exception] | None = None):
        self.msgs = msgs
        self.fail = dict(fail or {})
        self.calls: list[tuple[str, dict]] = []

    async def _call(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "auth.test":
            return {"ok": True, "team_id": "TDEMO"}
        channel = params.get("channel")
        if method == "conversations.history":
            if channel in self.fail:
                raise self.fail.pop(channel)
            return {"ok": True, "messages": list(self.msgs.get(channel, [])), "has_more": False,
                    "response_metadata": {"next_cursor": ""}}
        if method == "conversations.replies":
            return {"ok": True, "messages": []}
        raise AssertionError(f"unexpected Slack method in replay: {method}")


def _archive_messages(start_ts: float) -> list[dict]:
    return [{"ts": f"{start_ts + i:.6f}", "user": "U1", "text": f"[안건] 리플레이 논의 {i}"} for i in range(2)]


async def _archive_scenario(rp: list[dict], work: Path) -> dict:
    base = work / "archive-check"
    channels = ["C0AAA11111", "C0BBB22222", "C0CCC33333"]
    msgs = {ch: _archive_messages(1733700000 + i * 1000) for i, ch in enumerate(channels)}
    sleeps: list[float] = []
    web = _ArchiveWeb(msgs, fail={"C0BBB22222": RuntimeError("Slack: ratelimited (Retry-After 5초)")})
    first = await archive.export_all(web, channels, out_root=base, team="TDEMO", now=NOW,
                                     sleep=sleeps.append, backoff_s=2.0, max_backoff_s=8.0)
    _report_check(rp, "--archive-all 부분 실패: 완료 2 · 미완료 1(B) · 종료 코드 2 · 429 백오프 [2.0]",
                  first["ok"] is False and archive.archive_all_exit_code(first) == 2
                  and first["completed"] == ["C0AAA11111", "C0CCC33333"] and first["incomplete"] == ["C0BBB22222"]
                  and sleeps == [2.0], f"sleeps={sleeps} incomplete={first['incomplete']}")
    methods = {m for m, _ in web.calls}
    _report_check(rp, "아카이브는 읽기 전용 — conversations.history/replies 만 호출(게시·수정 0)",
                  methods <= {"conversations.history", "conversations.replies"}, sorted(methods))
    text = archive.render_archive_all(first)
    _report_check(rp, "부분 실패 요약에 미완료 채널·종료 코드 2·이어서 안내 표시",
                  "미완료 1: C0BBB22222" in text and "종료 코드 2" in text and "이어서" in text)

    # 게이트: 2/3 검증 상태 — free_plan_summary 는 확인 필요, 앱 수 미지정 안내 포함
    env = {**OFF_ENV, "SLACK_TEAM_ID": "TDEMO", "SLACK_TARGET_CHANNELS": ",".join(channels),
           "SLACK_CHANNEL_COUNT": str(len(channels)), "ARCHIVE_DIR": str(base)}
    gate_before = archive.free_plan_summary(NOW, env=env, out_root=base)
    gate_text = "\n".join(gate_before["lines"])
    _report_check(rp, "무료 플랜 게이트(부분 상태): 아카이브 검증 2/3 · 확인 필요(C0BBB22222) · 앱 수 미지정 안내",
                  gate_before["archive"]["verified"] == 2 and gate_before["archive"]["total"] == 3
                  and gate_before["archive"]["ok"] is False and "아카이브 검증 2/3 채널" in gate_text
                  and "확인 필요" in gate_text and "C0BBB22222" in gate_text
                  and "연동 앱 수 미지정" in gate_text, gate_text)

    # 이어서(resume): 완료 채널은 건너뛰고 실패했던 B 만 다시 받는다
    web2 = _ArchiveWeb({ch: _archive_messages(1733710000 + i * 100) for i, ch in enumerate(channels)})
    second = await archive.export_all(web2, channels, out_root=base, team="TDEMO", now=LATER, sleep=lambda _s: None)
    _report_check(rp, "재실행(resume): 완료 2곳은 건너뜀(API 0) · B 만 수집 완료 · exit 0 · 루트 무결성 통과",
                  second["ok"] is True and archive.archive_all_exit_code(second) == 0
                  and second["skipped"] == ["C0AAA11111", "C0CCC33333"]
                  and second["completed"] == ["C0BBB22222"] and second["root_verified"] is True
                  and {p.get("channel") for m, p in web2.calls if m == "conversations.history"} == {"C0BBB22222"}
                  and archive.verified_channels(base) == sorted(channels))
    gate_after = archive.free_plan_summary(LATER, env=env, out_root=base)
    gate_after_text = "\n".join(gate_after["lines"])
    _report_check(rp, "무료 플랜 게이트(완료 상태): 아카이브 검증 3/3 · D-7 · 앱 수 미지정이면 gate_ok False(남은 항목 안내)",
                  gate_after["archive"]["verified"] == 3 and gate_after["archive"]["ok"] is True
                  and "아카이브 검증 3/3 채널 — 최신·무결성·조회 범위 모두 통과" in gate_after_text
                  and "D-7" in gate_after_text and gate_after["days_left"] == 7
                  and gate_after["gate_ok"] is False and "무료 전환 준비 미완료" in gate_after_text
                  and "연동 앱 수 미지정" in gate_after_text, gate_after_text)
    gate_with_app = archive.free_plan_summary(LATER, env={**env, "SLACK_APP_COUNT": "3"}, out_root=base)
    _report_check(rp, "무료 플랜 전체 게이트: 앱 수 정상(3/10) 입력 → gate_ok True · 미완료 안내 없음",
                  gate_with_app["gate_ok"] is True and gate_with_app["archive"]["ok"] is True
                  and "연동 앱 3/10 — 한도 내" in "\n".join(gate_with_app["lines"])
                  and "무료 전환 준비 미완료" not in "\n".join(gate_with_app["lines"]),
                  gate_with_app["lines"])
    weekly = weekly_brief.build_weekly(LATER, free_plan=gate_after)
    fp_sec = next(s for s in weekly["sections"] if s["id"] == "free_plan")
    _report_check(rp, "주간 브리핑 무료 플랜 절에 D-day · 아카이브 3/3 · 앱 수 안내가 그대로 들어간다",
                  any("아카이브 검증 3/3 채널" in line for line in fp_sec["lines"])
                  and any("연동 앱 수 미지정" in line for line in fp_sec["lines"])
                  and any("D-7" in line for line in fp_sec["lines"]))
    read_methods = {"conversations.history", "conversations.replies"}
    all_calls = list(web.calls) + list(web2.calls)
    write_calls = [m for m, _ in all_calls if m not in read_methods]
    _report_check(rp, "Slack 호출 실측 — 읽기 전용 호출만(읽기 N회 · 게시/수정 등 쓰기 0회)",
                  len(write_calls) == 0 and len(all_calls) > 0,
                  f"read={len(all_calls) - len(write_calls)} write={len(write_calls)}")
    return {"out": str(base), "channels": channels, "sleeps": sleeps,
            "slack_read_calls": len(all_calls) - len(write_calls), "slack_write_calls": len(write_calls)}


# ── ④ --update-card: 카드번호 거부 → 별칭 수용 → 브리핑 반영 ─────────────────────────
def _replay_card(rp: list[dict], work: Path) -> dict:
    out = work / "card-snaps"
    luhn = "4242" + "4242" + "4242" + "4242"
    rejected = False
    try:
        onboarding.update_card(out, alias=luhn, spent=1000, now=NOW)
    except onboarding.QuickUpdateError as exc:
        rejected = "카드번호" in str(exc)
    _report_check(rp, "--update-card: 원시 카드번호(Luhn 통과 16자리) 별칭 거부 · 파일 생성 0",
                  rejected and not (out / "cards.json").exists())
    for bad_alias in (" ".join(["4242"] * 4), "010-" + "1234-" + "5678", "me@example.com", "카드 1234"):
        try:
            onboarding.update_card(out, alias=bad_alias, spent=1000, now=NOW)
            rejected = False
        except onboarding.QuickUpdateError:
            pass
    _report_check(rp, "카드번호(공백)·전화번호·이메일·4자리 숫자 별칭도 모두 거부", rejected)
    result = onboarding.update_card(out, alias="신한 B.Big", spent="247990", target="270000", rate="0.05",
                                    cap="30000", deadline="2026-12-31", now=NOW)
    saved = json.loads((out / "cards.json").read_text(encoding="utf8"))
    _report_check(rp, "별칭 카드 갱신(as_of=now · 바로 validate_snapshots 통과 · 남은 실적 22,010원)",
                  result["ok"] is True and result["observed_at"] == NOW.isoformat() and saved["as_of"] == NOW.isoformat()
                  and result["remaining_to_target"] == 22010 and result["progress_pct"] == 91.8
                  and result["verification"]["ok"] is True,
                  f"remaining={result['remaining_to_target']} verification={result['verification'].get('ok')}")
    _report_permission(rp, "카드 스냅샷(cards.json) 저장 권한", out / "cards.json")
    digest = daily_digest.build_digest(NOW, cards_snapshot=saved)
    card_sec = next(s for s in digest["sections"] if s["id"] == "cards")
    weekly = weekly_brief.build_weekly(NOW, cards_snapshot=saved)
    weekly_cards = next(s for s in weekly["sections"] if s["id"] == "cards")
    _report_check(rp, "갱신한 카드 실적이 통합 브리핑·주간 브리핑에 바로 반영(247,990원 · 91.8%)",
                  any("247,990원" in line and "91.8%" in line for line in card_sec["lines"])
                  and any("247,990원" in line for line in weekly_cards["lines"]),
                  card_sec["lines"][:2])
    budget = onboarding.update_budget(out, now=NOW, tokens="1200", usd="0", limit_tokens="100000", limit_usd="1",
                                      paused=False)
    budget_sec = next(s for s in daily_digest.build_digest(NOW, cards_snapshot=saved, budget=json.loads(
        (out / "budget.json").read_text(encoding="utf8")))["sections"] if s["id"] == "api")
    _report_check(rp, "--update-budget: 오늘 날짜·1,200/100,000 토큰 · 검증 통과 · 브리핑 한도 줄 반영",
                  budget["ok"] is True and budget["day"] == NOW.date().isoformat()
                  and any("1,200 / 100,000" in line for line in budget_sec["lines"]),
                  budget_sec["lines"][:2])
    _report_permission(rp, "예산 스냅샷(budget.json) 저장 권한", out / "budget.json")
    return {"out": str(out)}


# ── ⑤ --init-env-check: 비밀값 미노출 · 템플릿 · 기본 OFF 스위치 ─────────────────────
def _replay_env(rp: list[dict], work: Path) -> dict:
    token = "xoxb-" + "A" * 10 + "0" * 10
    gemini = "AIza" + "B" * 30
    good_env = {
        "SLACK_BOT_TOKEN": token, "SLACK_CHANNEL": "C0AAA11111", "SHEET_ID": "sheet_replay_example",
        "GEMINI_API_KEY": gemini, "ALLOW_PAID_API": "0", "DAILY_TOKENS": "100000", "DAILY_USD": "1",
        "RATES": '{"gemini-free/gemini-3.6-flash":[0,0]}', "SLACK_TARGET_CHANNELS": "C0AAA11111,C0BBB22222",
        "SLACK_TEAM_ID": "T0ABC12", "SLACK_FREE_PLAN_DATE": "2027-01-02", "SLACK_CHANNEL_COUNT": "2",
        "SLACK_APP_COUNT": "3", "DIGEST_BRIEFING": "0", "SIGNALS_ENABLED": "0", "AUTO_REFRESH_SIGNALS": "0",
        "ARCHIVE_ALL_ENABLED": "0", "BOT_COMMANDS_ENABLED": "0", "PROACTIVE": "0", "WEEKLY_BRIEF": "0",
        "JARVIS_ROLE": "pc",
    }
    env_path = work / "onboarding" / ".env"
    missing = onboarding.check_env(env_path, env={})
    _report_check(rp, "환경 점검(빈 환경): 필수 3키 실패 · 한국어 할 일 단계 · 종료 코드 1",
                  missing["ok"] is False and {"SLACK_BOT_TOKEN", "SLACK_CHANNEL", "SHEET_ID"}
                  <= {c["key"] for c in missing["checks"] if c["status"] == "fail"}
                  and "지금 할 일:" in onboarding.render_env_check(missing)
                  and "--write-env-template" in onboarding.render_env_check(missing))
    created = onboarding.write_env_template(env_path)
    text = env_path.read_text(encoding="utf8")
    _report_check(rp, "--write-env-template: BOM 없는 UTF-8 · 비밀값 빈칸 · 아카이브 스위치 0",
                  created == env_path and not env_path.read_bytes().startswith(b"\xef\xbb\xbf")
                  and "SLACK_BOT_TOKEN=\n" in text and "ARCHIVE_ALL_ENABLED=0" in text
                  and "ALLOW_PAID_API=0" in text)
    _report_permission(rp, "환경 템플릿(.env) 저장 권한", env_path)
    overwrite_refused = False
    try:
        onboarding.write_env_template(env_path, force=True)
    except onboarding.QuickUpdateError:
        overwrite_refused = True
    _report_check(rp, "기존 .env 덮어쓰기 거부(force 포함) — 비밀값 보호", overwrite_refused)
    result = onboarding.check_env(env_path, env=good_env)
    rendered = onboarding.render_env_check(result)
    dumped = json.dumps(result, ensure_ascii=False)
    _report_check(rp, "정상 .env 점검 통과 · 비밀값(봇 토큰·무료 키·시트 ID)은 출력·결과 어디에도 없음",
                  result["ok"] is True and result["fails"] == 0
                  and token not in rendered and token not in dumped and gemini not in rendered
                  and gemini not in dumped and "sheet_replay_example" not in rendered
                  and "비밀값은 출력하지 않습니다" in rendered)
    bad = onboarding.check_env(env_path, env={**good_env, "ALLOW_PAID_API": "1", "SLACK_BOT_TOKEN": "not-a-token"})
    _report_check(rp, "형식 오류(ALLOW_PAID_API=1 · xoxb- 아님)는 실패로 표시",
                  bad["ok"] is False and {"ALLOW_PAID_API", "SLACK_BOT_TOKEN"}
                  <= {c["key"] for c in bad["checks"] if c["status"] == "fail"})
    return {"env_file": str(env_path)}


# ── ⑥ 기본 OFF 스위치 · 유료/외부 호출 0 ─────────────────────────────────────────
def _replay_switches_and_offline(rp: list[dict], work: Path, net: dict, stub_calls: int) -> dict:
    template = onboarding.env_template_text()
    pairs = dict(line.split("=", 1) for line in template.splitlines() if "=" in line and not line.startswith("#"))
    switches = ("DIGEST_BRIEFING", "PROACTIVE", "WEEKLY_BRIEF", "SIGNALS_ENABLED", "AUTO_REFRESH_SIGNALS",
                "BOT_COMMANDS_ENABLED", "PROACTIVE_SIGNAL_P0", "ARCHIVE_ALL_ENABLED", "SLACK_FREE_PLAN")
    _report_check(rp, "새 스위치 전부 기본 OFF (템플릿) · ALLOW_PAID_API=0",
                  all(pairs.get(key) == "0" for key in switches) and pairs.get("ALLOW_PAID_API") == "0",
                  {k: pairs.get(k) for k in switches})
    _report_check(rp, "리플레이 동안 실제 외부 HTTP·DNS 호출 0회(차단 계수 0)", net["blocked"] == 0,
                  f"blocked={net['blocked']} · 스텁 http 호출={stub_calls}")
    _report_check(rp, "httpx 외부 호출 경로 차단·계측 — 호출 0회", net["httpx_blocked"] == 0,
                  f"httpx_blocked={net['httpx_blocked']}")
    usage_hits: list[str] = []
    for path in work.rglob("token_usage.jsonl"):
        for line in path.read_text(encoding="utf8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                usage_hits.append(f"{path.name}: bad line")
                continue
            if (row.get("tokens") or row.get("input_tokens") or row.get("output_tokens")
                    or float(row.get("usd") or 0) > 0):
                usage_hits.append(f"{path.name}: paid usage")
    usage_files = len(list(work.rglob("token_usage.jsonl")))
    _report_check(rp, "실측 — ALLOW_PAID_API=0 · token_usage.jsonl 0개 · 유료 사용 흔적 0건",
                  usage_hits == [] and usage_files == 0, f"files={usage_files} hits={usage_hits}")
    return {"usage_files": usage_files, "usage_hits": len(usage_hits)}


def _new_run_dir(out: Path) -> Path:
    for _ in range(50):
        candidate = out / f"run-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        if not candidate.exists() and not candidate.is_symlink():
            candidate.mkdir(parents=True)
            return candidate
    raise RuntimeError("실행 폴더 이름을 만들지 못했습니다")


def run_replay_v26(out_dir: Path | str | None = None) -> dict:
    """v26 통합 스트레스 리플레이 한 번 — 외부 HTTP·유료 호출 0을 스스로 차단·계측하며 검증한다."""
    net = {"blocked": 0, "httpx_blocked": 0}
    original_get = signals._default_http_get
    original_resolver = signals._default_resolver

    def blocked_get(*_args, **_kwargs):
        net["blocked"] += 1
        raise RuntimeError("external HTTP blocked in replay-v26")

    def blocked_resolver(host):
        net["blocked"] += 1
        raise RuntimeError(f"external DNS blocked in replay-v26: {host}")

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
            raise RuntimeError(f"external httpx call blocked in replay-v26: {request.method} {request.url}")

        def _blocked_sync_send(self, request, *args, **kwargs):
            net["httpx_blocked"] += 1
            raise RuntimeError(f"external httpx call blocked in replay-v26: {request.method} {request.url}")

        transport_patches = [(httpx.AsyncClient, "send", httpx.AsyncClient.send, _blocked_async_send),
                             (httpx.Client, "send", httpx.Client.send, _blocked_sync_send)]
        for cls, name, _old, new in transport_patches:
            setattr(cls, name, new)
    try:
        out = Path(out_dir) if out_dir is not None else Path("reports") / f"replay-v26-{NOW:%Y-%m-%d}"
        if out.is_symlink():
            raise ValueError("출력 경로가 심볼릭 링크입니다")
        out = archive.ensure_safe_out(out)                           # v26 — 공개 저장소 안이면 무시된 경로만(리플레이 리포트 보호)
        out = _new_run_dir(out)
        work = out / "work"
        work.mkdir(parents=True, exist_ok=True)
        rp: list[dict] = []
        snap = _replay_spread(rp)
        refresh_info = _replay_refresh(rp, work)
        archive_info = asyncio.run(_archive_scenario(rp, work))
        card_info = _replay_card(rp, work)
        env_info = _replay_env(rp, work)
        stub_calls = refresh_info["timeout_http_calls"] + refresh_info["rate_limited_http_calls"]
        usage = _replay_switches_and_offline(rp, work, net, stub_calls)
        slack_read = int(archive_info.get("slack_read_calls") or 0)
        slack_write = int(archive_info.get("slack_write_calls") or 0)
        passed = sum(1 for a in rp if a["ok"] and not a.get("skipped"))
        skipped = sum(1 for a in rp if a.get("skipped"))
        failed = len(rp) - passed - skipped
        windows = _is_windows()
        report = {
            "version": "26", "generated_at": NOW.isoformat(), "replay_at": datetime.now().isoformat(),
            "result": {"ok": failed == 0 and passed > 0, "passed": passed, "failed": failed, "skipped": skipped,
                       "total": len(rp)},
            "permissions": {"posix_0600_checked": not windows,
                            "skipped": skipped,
                            "note": ("Windows — chmod() 가 NTFS ACL 을 POSIX 0600 으로 설정하지 못해 자동 검사 생략 · NTFS ACL 별도 확인 필요"
                                     if windows else "POSIX — stat.S_IMODE 로 0600 실측")},
            "network": {"real_external_calls_blocked": net["blocked"],
                        "httpx_calls_blocked": net["httpx_blocked"], "stub_http_calls": stub_calls},
            "external": {"paid_api_calls": usage["usage_hits"], "paid_usage_files": usage["usage_files"],
                         "slack_posts": slack_write, "slack_read_calls": slack_read,
                         "not_exercised": ["sheet_writes", "cloud_deploys"]},
            "scenarios": {
                "spread": {"signals": len(snap["signals"]),
                           "spread": snap["signals"][0].get("spread") if snap["signals"] else None},
                "refresh": refresh_info,
                "archive": archive_info,
                "card": card_info,
                "env": env_info,
            },
            "assertions": rp,
            "files": {"json": str(out / "replay-v26-report.json"), "markdown": str(out / "replay-v26-report.md")},
        }
        archive._atomic_text(out / "replay-v26-report.json", json.dumps(report, ensure_ascii=False, indent=2))
        archive._atomic_text(out / "replay-v26-report.md", render_markdown(report))   # 0600 · 원자적 저장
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
        "# jarvis-daemon v26 리플레이 보고서",
        "",
        f"- 결과: **{mark}** — {res['passed']}/{res['total']} 단언"
        + (f" · 확인 필요 {skipped}건(Windows ACL 별도 확인 필요 — 자동 PASS 아님)" if skipped else ""),
        f"- 권한 검사: {'POSIX 0600 실측' if report.get('permissions', {}).get('posix_0600_checked') else report.get('permissions', {}).get('note', '확인 필요')}",
        f"- 기준 시각: {report['generated_at']}",
        f"- 외부 호출: 실제 HTTP·DNS {report['network']['real_external_calls_blocked']}회(차단) · "
        f"httpx 차단 {report['network']['httpx_calls_blocked']}회 · 스텁 http {report['network']['stub_http_calls']}회 · "
        f"유료 사용 흔적 {report['external']['paid_api_calls']}건(token_usage.jsonl {report['external']['paid_usage_files']}개)",
        f"- 실측 외부 효과: Slack 게시 {report['external']['slack_posts']}회 · Slack 읽기 {report['external']['slack_read_calls']}회 · "
        f"시트 쓰기·클라우드 배포는 이 리플레이에서 경로 미실행({', '.join(report['external']['not_exercised'])})",
        "- 시나리오: 다중 출처 FX 스프레드 경고 · 브리핑 직전 재수집(성공 vs 타임아웃/429/회로 열림 폴백) · "
        "다채널 archive-all 부분 실패·resume + 무료 플랜 게이트 · update-card 카드번호 거부→브리핑 반영 · "
        "init-env-check 비밀값 미노출 · 기본 OFF 스위치",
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
