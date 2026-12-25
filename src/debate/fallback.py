"""Slack 장애 시 폴백 알림 계층 (fallback_notifier).

Slack 게시가 실패하거나 무료 플랜 한도·네트워크 장애가 이어질 때:
  - 알림을 사람이 읽는 로컬 요약 파일(`logs/fallback/fallback-YYYY-MM-DD.md`)에 남기고,
  - 실제로 보내지 않는 이메일 초안(`logs/fallback/email-*.eml`)과 페이로드(`email-*.json`)를 만든다.
  - 게시 연속 실패가 `FALLBACK_AFTER`회(기본 2)에 닿으면 폴백 모드로 들어가
    `FALLBACK_COOLDOWN_S`초(기본 300) 동안 Slack 호출을 쉬고, 시간이 지나면 한 번 시도(probe)한다.
    시도가 성공하면 폴백 모드를 끄고 대기 큐를 다시 Slack 으로 전달한 뒤 복구 알림을 남긴다.
  - 큐 항목마다 재시도 횟수(attempts)를 세고 `FALLBACK_MAX_RETRIES`(기본 5)를 넘으면 dead 로 표시한다.
  - 연속 실패가 이어지면 `FALLBACK_ALERT_EVERY`(기본 10)회마다 경보 항목을 하나 더 남긴다.
  - Slack 조회(폴링) 실패도 따로 세어 `FALLBACK_AFTER`회 연속이면 경보를 남긴다.

원칙:
  - 이메일은 절대 실제로 보내지 않는다 — 파일로만 만든다.
  - 상태·파일은 원자적으로 쓰고 0600 권한(폴더 0700)으로 둔다. 원문이 들어가므로 logs/ 아래에만 둔다.
  - 같은 (채널·스레드·본문) 알림이 반복되면 큐에 중복으로 쌓지 않는다.
  - `post()` 는 Slack 오류를 밖으로 던지지 않는다 — 실패하면 `{"ts": None, "fallback": True, ...}` 를 돌려준다.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

from .breaker import redact

KST = timezone(timedelta(hours=9))
SCHEMA = 1
SUM_LIMIT = 4000


def _default_clock() -> datetime:
    return datetime.now(KST)


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _env_int(env, name: str, default: int, minimum: int = 1) -> int:
    raw = env.get(name) if hasattr(env, "get") else None
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ValueError(name) from None
    if value < minimum:
        raise ValueError(name)
    return value


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def email_draft(entry: dict, to: str, *, date: datetime | None = None) -> str:
    """실제로 보내지 않는 이메일 초안(.eml 텍스트). 헤더 줄바꿈 주입을 막는다."""
    subject = " ".join(str(entry.get("text") or "").split())[:60] or "(제목 없음)"
    subject = subject.replace("\r", " ").replace("\n", " ")
    to = " ".join(str(to or "").split()) or "owner@example.invalid"
    stamp = date or _parse_iso(entry.get("created_at")) or datetime.now(KST)
    lines = [
        f"To: {to}",
        "From: jarvis-daemon@localhost",
        f"Subject: [Jarvis 폴백] {subject}",
        f"Date: {format_datetime(stamp)}",
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "X-Jarvis-Fallback: draft-not-sent",
        f"X-Jarvis-Channel: {entry.get('channel') or ''}",
        f"X-Jarvis-Thread: {entry.get('thread_ts') or ''}",
        "",
        str(entry.get("text") or ""),
        "",
        "— 이 초안은 실제로 발송되지 않았습니다. Slack 대신 로컬에 보관된 알림입니다.",
    ]
    if entry.get("last_error"):
        lines.append(f"— 마지막 오류: {entry['last_error']}")
    return "\n".join(lines) + "\n"


class FallbackNotifier:
    """SlackWeb 대신 쓰는 알림 게시기. Slack 이 되면 그대로 보내고, 안 되면 로컬로 보관한다."""

    def __init__(self, web, root: Path | str, env, *, clock=None):
        self.web = web
        self.root = Path(root)
        self.dir = self.root / "logs" / "fallback"
        self.state_path = self.root / "state" / "fallback.json"
        self.queue_path = self.dir / "queue.jsonl"
        self.after = _env_int(env, "FALLBACK_AFTER", 2)
        self.cooldown_s = _env_int(env, "FALLBACK_COOLDOWN_S", 300)
        self.max_retries = _env_int(env, "FALLBACK_MAX_RETRIES", 5)
        self.alert_every = _env_int(env, "FALLBACK_ALERT_EVERY", 10)
        self.to = (env.get("FALLBACK_EMAIL_TO") or "").strip() or "owner@example.invalid"
        self._clock = clock or _default_clock
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.state = self._load_state()
        self.entries = self._load_queue()
        #: 실제로 Slack 을 부른 횟수(테스트·상태 확인용). 폴백 모드에서는 0 으로 유지된다.
        self.slack_calls = 0

    # ── 상태·큐 파일 ─────────────────────────────────────────────────────────
    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        return now.astimezone(KST)

    def _load_state(self) -> dict:
        default = {
            "schema": SCHEMA, "consecutive_failures": 0, "poll_consecutive_failures": 0,
            "total_failures": 0, "fallback_active": False, "fallback_since": None,
            "next_probe_at": None, "recovered_at": None, "last_error": None,
            "alerts": 0, "dead": 0, "alert_log": [],
        }
        for path in (self.state_path, self.state_path.with_name(self.state_path.name + ".bak")):
            try:
                data = json.loads(path.read_text(encoding="utf8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                out = dict(default)
                out.update(data)
                if not isinstance(out.get("alert_log"), list):
                    out["alert_log"] = []
                return out
        return default

    def _save_state(self) -> None:
        _atomic_text(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2))

    def _load_queue(self) -> list[dict]:
        try:
            text = self.queue_path.read_text(encoding="utf8")
        except OSError:
            return []
        out: list[dict] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("text"), str):
                out.append(item)
        return out

    def _save_queue(self) -> None:
        _atomic_text(self.queue_path, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in self.entries))

    # ── 요약 파일·이메일 초안 ────────────────────────────────────────────────
    def summary_path(self, now: datetime) -> Path:
        return self.dir / f"fallback-{now.strftime('%Y-%m-%d')}.md"

    def _write_summary(self, now: datetime | None = None) -> Path:
        now = now or self._now()
        st = self.state
        queued = [e for e in self.entries if e.get("status") == "queued"]
        delivered = [e for e in self.entries if e.get("status") == "delivered"]
        dead = [e for e in self.entries if e.get("status") == "dead"]
        day = now.strftime("%Y-%m-%d")
        lines = [
            f"# Slack 폴백 요약 — {day} (KST)",
            "",
            f"- 갱신: {now.isoformat()}",
            f"- 게시 연속 실패 {st.get('consecutive_failures', 0)}회 · 조회 연속 실패 {st.get('poll_consecutive_failures', 0)}회 · "
            f"총 실패 {st.get('total_failures', 0)}회",
            f"- 폴백 모드: {'켜짐' if st.get('fallback_active') else '꺼짐'}"
            + (f" · 다음 시도 {st.get('next_probe_at')}" if st.get("next_probe_at") else "")
            + (f" · 마지막 복구 {st.get('recovered_at')}" if st.get("recovered_at") else ""),
            f"- 큐: 대기 {len(queued)}건 · 전달 {len(delivered)}건 · 실패(dead) {len(dead)}건",
        ]
        if st.get("last_error"):
            lines.append(f"- 마지막 오류: {st['last_error']}")
        lines += ["", "## 경보"]
        alerts = [a for a in st.get("alert_log") or [] if str(a.get("at", "")).startswith(day)]
        lines += [f"- [{str(a.get('at'))[11:16]}] {a.get('text')}" for a in alerts] or ["- 없음"]
        lines += ["", f"## 대기 중인 알림 ({len(queued)}건)"]
        if not queued:
            lines.append("- 없음")
        for i, e in enumerate(queued, 1):
            first = " ".join(e["text"].split())[:90]
            where = f"채널 `{e.get('channel')}`" + (f" · thread {e.get('thread_ts')}" if e.get("thread_ts") else "")
            lines.append(f"{i}. [{str(e.get('created_at'))[:16].replace('T', ' ')}] {where} — {first}")
            lines.append(f"   - 재시도 {e.get('attempts', 0)}/{self.max_retries} · 이메일 초안 `{e.get('email_file')}`")
        if dead:
            lines += ["", f"## 실패(dead) 알림 ({len(dead)}건)"]
            for e in dead:
                lines.append(f"- [{str(e.get('created_at'))[:16].replace('T', ' ')}] id {e.get('id')} · 시도 {e.get('attempts', 0)}회 — "
                             f"{' '.join(e['text'].split())[:80]}")
        path = self.summary_path(now)
        _atomic_text(path, "\n".join(lines) + "\n")
        return path

    def _write_email(self, entry: dict, now: datetime) -> None:
        stamp = now.strftime("%Y%m%dT%H%M%S%z")
        base = f"email-{stamp}-{entry['id']}"
        eml = self.dir / f"{base}.eml"
        payload = self.dir / f"{base}.json"
        _atomic_text(eml, email_draft(entry, self.to, date=now))
        body = {
            "schema": SCHEMA, "id": entry["id"], "created_at": entry["created_at"], "to": self.to,
            "subject": " ".join(entry["text"].split())[:60], "text": entry["text"],
            "channel": entry.get("channel"), "thread_ts": entry.get("thread_ts"),
            "attempts": entry.get("attempts", 0), "status": entry.get("status"),
            "note": "draft only — 실제로 발송되지 않았습니다.",
        }
        _atomic_text(payload, json.dumps(body, ensure_ascii=False, indent=2))
        entry["email_file"] = f"logs/fallback/{eml.name}"
        entry["payload_file"] = f"logs/fallback/{payload.name}"

    # ── 알림·실패 기록 ───────────────────────────────────────────────────────
    def _alert(self, now: datetime, text: str) -> None:
        log = self.state.setdefault("alert_log", [])
        log.append({"at": now.isoformat(), "text": redact(text)})
        del log[:-50]
        self.state["alerts"] = int(self.state.get("alerts", 0)) + 1

    def _enter_fallback(self, now: datetime, text: str) -> None:
        st = self.state
        was = bool(st.get("fallback_active"))
        st["fallback_active"] = True
        st["fallback_since"] = st.get("fallback_since") or now.isoformat()
        st["next_probe_at"] = (now + timedelta(seconds=self.cooldown_s)).isoformat()
        if not was:
            self._alert(now, text)

    def record_failure(self, kind: str = "post", error: Exception | str | None = None, now: datetime | None = None) -> None:
        """Slack 실패 한 건을 센다. 게시 실패가 이어지면 폴백 모드로 들어간다."""
        now = now or self._now()
        st = self.state
        st["total_failures"] = int(st.get("total_failures", 0)) + 1
        message = redact(f"{type(error).__name__}: {error}")[:300] if isinstance(error, Exception) else redact(str(error or ""))[:300]
        if kind == "poll":
            st["poll_consecutive_failures"] = int(st.get("poll_consecutive_failures", 0)) + 1
            count = st["poll_consecutive_failures"]
            if count == self.after:
                self._alert(now, f"⚠ Slack 조회 연속 실패 {count}회 — 마지막 오류: {message}")
            elif count > self.after and count % self.alert_every == 0:
                self._alert(now, f"⚠ Slack 조회 장애 지속 — 연속 {count}회 — 마지막 오류: {message}")
            self._save_state()
            self._write_summary(now)
            return
        st["consecutive_failures"] = int(st.get("consecutive_failures", 0)) + 1
        st["last_error"] = message
        count = st["consecutive_failures"]
        if not st.get("fallback_active") and count >= self.after:
            self._enter_fallback(
                now,
                f"⚠ Slack 게시 연속 실패 {count}회 — 폴백 모드로 전환: 알림을 로컬 요약과 이메일 초안으로 보관합니다 "
                f"(재시도 {self.cooldown_s}초 뒤 · 마지막 오류: {message})",
            )
        elif st.get("fallback_active") and count % self.alert_every == 0:
            self._alert(now, f"⚠ Slack 장애 지속 — 연속 실패 {count}회 (마지막 오류: {message})")
        self._save_state()
        self._write_summary(now)

    def note_poll_failure(self, error: Exception | str, now: datetime | None = None) -> None:
        self.record_failure("poll", error, now)

    def note_poll_success(self, now: datetime | None = None) -> None:
        if self.state.get("poll_consecutive_failures"):
            self.state["poll_consecutive_failures"] = 0
            self._save_state()

    def _record_success(self, now: datetime, was_active: bool) -> None:
        st = self.state
        st["consecutive_failures"] = 0
        st["last_error"] = None
        st["next_probe_at"] = None
        if was_active or st.get("fallback_active"):
            st["fallback_active"] = False
            st["fallback_since"] = None
            st["recovered_at"] = now.isoformat()
        self._save_state()

    # ── 큐 ───────────────────────────────────────────────────────────────────
    def _queue(self, channel: str, text: str, thread_ts: str | None, now: datetime, error=None) -> dict:
        base = hashlib.sha256(f"{channel}|{thread_ts or ''}|{text}".encode()).hexdigest()[:12]
        reason = redact(f"{type(error).__name__}: {error}")[:300] if isinstance(error, Exception) else (redact(str(error))[:300] if error else None)
        for e in self.entries:
            if e.get("id") == base and e.get("status") in {"queued", "dead"}:
                if reason:
                    e["last_error"] = reason
                self._save_queue()
                return e
        eid = base
        n = 1
        existing = {e.get("id") for e in self.entries}
        while eid in existing:
            n += 1
            eid = f"{base}-{n}"
        entry = {
            "id": eid, "created_at": now.isoformat(), "channel": channel, "thread_ts": thread_ts,
            "text": text, "attempts": 0, "status": "queued", "last_error": reason,
            "delivered_at": None, "email_file": None, "payload_file": None,
        }
        self._write_email(entry, now)
        self.entries.append(entry)
        self._save_queue()
        self._write_summary(now)
        return entry

    async def _flush(self, channel: str, now: datetime) -> dict:
        """복구 직후: 대기 큐를 순서대로 Slack 에 다시 전달한다."""
        queued = [e for e in self.entries if e.get("status") == "queued"]
        delivered = dead = 0
        for e in queued:
            body = e["text"]
            if e.get("thread_ts"):
                body = f"↪ (원래 thread {e['thread_ts']} 회신)\n{body}"
            try:
                self.slack_calls += 1
                await self.web.post(e.get("channel") or channel, body)
            except Exception as exc:  # noqa: BLE001 - 다시 실패하면 폴백 모드로 되돌아간다
                message = redact(f"{type(exc).__name__}: {exc}")[:300]
                e["attempts"] = int(e.get("attempts") or 0) + 1
                e["last_error"] = message
                if e["attempts"] >= self.max_retries:
                    e["status"] = "dead"
                    self.state["dead"] = int(self.state.get("dead", 0)) + 1
                    self._alert(now, f"⚠ 폴백 알림 전달 실패 {e['attempts']}회 — dead 처리 (id {e['id']})")
                    dead += 1
                self.record_failure("post", exc, now)
                if not self.state.get("fallback_active"):
                    self._enter_fallback(now, f"⚠ Slack 게시 연속 실패 — 폴백 모드로 전환 (마지막 오류: {message})")
                self._save_queue()
                self._write_summary(now)
                return {"delivered": delivered, "dead": dead, "failed": True}
            e["status"] = "delivered"
            e["delivered_at"] = now.isoformat()
            e.pop("last_error", None)
            delivered += 1
            self._save_queue()
        remaining = sum(1 for e in self.entries if e.get("status") == "queued")
        if delivered or dead:
            notice = f"🛠 *Slack 연결 복구* — 폴백 보관 알림 {delivered}건을 전달했습니다."
            if dead:
                notice += f" 실패(dead) {dead}건."
            notice += f" 남은 대기 {remaining}건." if remaining else " 대기 없음."
            try:
                self.slack_calls += 1
                await self.web.post(channel, notice)
            except Exception as exc:  # noqa: BLE001
                self.record_failure("post", exc, now)
                if not self.state.get("fallback_active"):
                    self._enter_fallback(now, "⚠ Slack 게시 연속 실패 — 폴백 모드로 전환")
                return {"delivered": delivered, "dead": dead, "failed": True}
        self._write_summary(now)
        return {"delivered": delivered, "dead": dead, "failed": False}

    # ── 게시 ────────────────────────────────────────────────────────────────
    async def post(self, channel: str, text: str, *, thread_ts: str | None = None) -> dict:
        """Slack 게시를 시도한다. 안 되면 로컬 요약·이메일 초안으로 보관하고 fallback 응답을 돌려준다.

        반환: Slack 성공 시 Slack 응답(dict, ts 포함) · 폴백 시
        {"ts": None, "fallback": True, "queued_id": … , "fallback_file": "logs/fallback/…json"}.
        """
        now = self._now()
        st = self.state
        active = bool(st.get("fallback_active"))
        probe_due = True
        if active:
            nxt = _parse_iso(st.get("next_probe_at"))
            probe_due = nxt is None or now >= nxt
        if not active or probe_due:
            try:
                self.slack_calls += 1
                reply = await self.web.post(channel, text, thread_ts=thread_ts)
            except Exception as exc:  # noqa: BLE001 - Slack 장애는 폴백으로 흡수한다
                was_active = active
                self.record_failure("post", exc, now)
                entry = self._queue(channel, text, thread_ts, now, exc)
                if was_active:
                    st["next_probe_at"] = (now + timedelta(seconds=self.cooldown_s)).isoformat()
                    self._save_state()
                return {"ts": None, "fallback": True, "queued_id": entry["id"],
                        "fallback_file": entry.get("payload_file")}
            self._record_success(now, active)
            if active:
                await self._flush(channel, now)
            return reply if isinstance(reply, dict) else {"ok": True, "ts": None}
        # 폴백 모드이고 아직 시도할 때가 아니다 — Slack 을 부르지 않고 로컬에 쌓는다
        entry = self._queue(channel, text, thread_ts, now)
        return {"ts": None, "fallback": True, "queued_id": entry["id"],
                "fallback_file": entry.get("payload_file"), "skipped": True}

    # ── 상태 ────────────────────────────────────────────────────────────────
    def status(self) -> dict:
        """상태 줄·리포트용 요약."""
        queued = sum(1 for e in self.entries if e.get("status") == "queued")
        delivered = sum(1 for e in self.entries if e.get("status") == "delivered")
        dead = sum(1 for e in self.entries if e.get("status") == "dead")
        return {
            "fallback_active": bool(self.state.get("fallback_active")),
            "consecutive_failures": int(self.state.get("consecutive_failures", 0)),
            "poll_consecutive_failures": int(self.state.get("poll_consecutive_failures", 0)),
            "total_failures": int(self.state.get("total_failures", 0)),
            "queued": queued, "delivered": delivered, "dead": dead,
            "last_error": self.state.get("last_error"),
            "next_probe_at": self.state.get("next_probe_at"),
            "recovered_at": self.state.get("recovered_at"),
        }

    def status_line(self) -> str:
        s = self.status()
        if not (s["fallback_active"] or s["queued"] or s["total_failures"]):
            return "폴백 없음"
        state = "폴백 모드" if s["fallback_active"] else "정상"
        return (f"{state} · 연속 실패 {s['consecutive_failures']}회 · 큐 대기 {s['queued']} · "
                f"전달 {s['delivered']} · dead {s['dead']}")
