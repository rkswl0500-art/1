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

중복 게시 방지(같은 메시지를 두 번 보내지 않는다):
  - 모든 게시에 고유 메시지 ID(본문 해시 12자)를 붙이고, Slack `chat.postMessage` 에는
    `client_msg_id`(같은 ID → UUID5)와 `metadata.event_payload.id` 를 함께 보낸다(Slack 이 중복을 거절).
  - 실패를 **확정 실패**(Slack 이 받지 않았다)와 **게시 여부 불명**(시간 초과·응답 유실)으로 나눈다.
    불명인 항목은 큐에 status="ambiguous" 로 두고, 복구 뒤 채널 이력에서 같은 ID(metadata)를 찾아
    이미 게시됐으면 delivered 로 넘기고, 못 찾았을 때만 다시 보낸다.

원칙:
  - 이메일은 절대 실제로 보내지 않는다 — 파일로만 만든다.
  - 상태·파일은 원자적으로 쓰고 0600 권한(폴더 0700)으로 둔다. 원문이 들어가므로 logs/ 아래에만 둔다.
  - 같은 (채널·스레드·본문) 알림이 반복되면 큐에 중복으로 쌓지 않는다.
  - `post()` 는 Slack 오류를 밖으로 던지지 않는다 — 실패하면 `{"ts": None, "fallback": True, ...}` 를 돌려준다.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import httpx

from .breaker import redact

KST = timezone(timedelta(hours=9))
SCHEMA = 1
PENDING = ("queued", "ambiguous")


def _default_clock() -> datetime:
    return datetime.now(KST)


def _atomic_text(path: Path, text: str) -> None:
    """0600 파일로 원자적 교체 — 고유 이름 임시 파일(O_EXCL)을 써서 고정 `.tmp` 심볼릭 링크 공격을 막는다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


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


def message_id(channel: str, thread_ts: str | None, text: str) -> str:
    """같은 (채널·스레드·본문) 알림의 고유 ID. 재시도·중복 판정에 쓴다."""
    return hashlib.sha256(f"{channel}|{thread_ts or ''}|{text}".encode()).hexdigest()[:12]


def client_msg_id(entry_id: str) -> str:
    """Slack client_msg_id — 같은 항목이면 항상 같은 UUID 라 Slack 이 중복 게시를 거절한다."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"jarvis-alert:{entry_id}"))


def is_ambiguous(exc: BaseException | str | None) -> bool:
    """Slack 이 메시지를 받았는지 알 수 없는 실패인가 (시간 초과·응답 유실)."""
    if exc is None:
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return False                      # 연결 자체를 못 맺음 → 확정 실패
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True
    text = str(exc).lower()
    if any(k in text for k in ("readerror", "remoteprotocolerror", "connection reset", "연결이 끊")):
        return True
    return any(k in text for k in ("시간 초과", "timeout", "timed out", "json 이 아닌 응답"))


def _display_text(entry: dict) -> str:
    """사람이 읽는 본문 — fallback_text(Markdown 등)가 있으면 그것, 없으면 Slack text."""
    return str(entry.get("fallback_text") or entry.get("text") or "")


def email_draft(entry: dict, to: str, *, date: datetime | None = None) -> str:
    """실제로 보내지 않는 이메일 초안(.eml 텍스트). 헤더 줄바꿈 주입을 막는다."""
    subject = " ".join(_display_text(entry).split())[:60] or "(제목 없음)"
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
        _display_text(entry),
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
        #: 복구(flush) 때도 지킬 정책(예: 조용한 시간 — Daemon 이 틱마다 설정). None 이면 제한 없음.
        self._policy = None

    def set_policy(self, policy) -> None:
        """대기 항목을 지금 보내도 되는지 판단하는 함수(entry -> bool). Daemon 이 quiet 설정을 넘긴다."""
        self._policy = policy

    def cancel_queued(self, predicate, reason: str = "cancelled") -> list[str]:
        """대기(queued) 항목 중 predicate(entry) 가 참인 것을 보내지 않고 취소한다.

        ambiguous(게시 여부 불명) 항목은 이력 대조 규칙을 그대로 따르므로 건드리지 않는다.
        취소된 항목은 status="cancelled" — 전달·제한 시도 대상(PENDING)이 아니다.
        """
        cancelled: list[str] = []
        now = self._now()
        for e in self.entries:
            if e.get("status") != "queued":
                continue
            if predicate(e):
                e["status"] = "cancelled"
                e["cancelled_at"] = now.isoformat()
                e["cancel_reason"] = reason
                cancelled.append(e.get("id"))
        if cancelled:
            self._save_queue()
        return cancelled

    def _find_active(self, content: str, key_id: str | None) -> dict | None:
        """같은 업무 키(있으면 키만으로) 또는 키 없는 알림은 같은 내용으로 대기 항목을 찾는다.

        키가 있는데 내용으로 다른 키의 항목까지 합치지 않는다 — 미리보기 text 가 같아도 다른 업무다.
        """
        active = [e for e in self.entries if e.get("status") in {"queued", "ambiguous"}]
        if key_id:
            return next((e for e in active if e.get("id") == key_id), None)
        return next((e for e in active if e.get("content_id") == content), None)

    @staticmethod
    def _is_expired(entry: dict, now: datetime) -> bool:
        expires = _parse_iso(entry.get("expires"))
        return expires is not None and expires <= now

    def _expired_key(self, key_id: str | None) -> bool:
        """이미 만료 처리된 같은 업무 키가 있는지 — 재호출로 되살리지 않는다."""
        return bool(key_id) and any(e.get("id") == key_id and e.get("status") == "expired" for e in self.entries)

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
        ambiguous = [e for e in self.entries if e.get("status") == "ambiguous"]
        delivered = [e for e in self.entries if e.get("status") == "delivered"]
        dead = [e for e in self.entries if e.get("status") == "dead"]
        expired = [e for e in self.entries if e.get("status") == "expired"]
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
            f"- 큐: 대기 {len(queued)}건 · 게시 여부 불명 {len(ambiguous)}건 · 전달 {len(delivered)}건 · 실패(dead) {len(dead)}건",
        ]
        if st.get("last_error"):
            lines.append(f"- 마지막 오류: {st['last_error']}")
        lines += ["", "## 경보"]
        alerts = [a for a in st.get("alert_log") or [] if str(a.get("at", "")).startswith(day)]
        lines += [f"- [{str(a.get('at'))[11:16]}] {a.get('text')}" for a in alerts] or ["- 없음"]
        lines += ["", f"## 대기 중인 알림 ({len(queued) + len(ambiguous)}건)"]
        if not queued and not ambiguous:
            lines.append("- 없음")
        for i, e in enumerate(queued + ambiguous, 1):
            first = " ".join(_display_text(e).split())[:90]
            where = f"채널 `{e.get('channel')}`" + (f" · thread {e.get('thread_ts')}" if e.get("thread_ts") else "")
            mark = " [게시 여부 불명 — 복구 시 이력에서 확인]" if e.get("status") == "ambiguous" else ""
            lines.append(f"{i}. [{str(e.get('created_at'))[:16].replace('T', ' ')}] id `{e.get('id')}` · {where} — {first}{mark}")
            lines.append(f"   - 재시도 {e.get('attempts', 0)}/{self.max_retries} · 이메일 초안 `{e.get('email_file')}`")
        if dead:
            lines += ["", f"## 실패(dead) 알림 ({len(dead)}건)"]
            for e in dead:
                lines.append(f"- [{str(e.get('created_at'))[:16].replace('T', ' ')}] id {e.get('id')} · 시도 {e.get('attempts', 0)}회 — "
                             f"{' '.join(_display_text(e).split())[:80]}")
        if expired:
            lines += ["", f"## 만료된 알림 ({len(expired)}건) — 기한이 지나 보내지 않음"]
            for e in expired:
                lines.append(f"- [{str(e.get('created_at'))[:16].replace('T', ' ')}] id {e.get('id')} · 만료 {e.get('expires')} — "
                             f"{' '.join(_display_text(e).split())[:80]}")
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
            "subject": " ".join(_display_text(entry).split())[:60], "text": _display_text(entry),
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
    def _queue(self, channel: str, text: str, thread_ts: str | None, now: datetime, error=None, *,
               ambiguous=False, key: str | None = None, entry_id: str | None = None,
               blocks: list | None = None, fallback_text: str | None = None,
               priority: str | None = None, expires: str | None = None,
               proactive_digest: str | None = None) -> dict:
        content = hashlib.sha256(f"{channel}|{thread_ts or ''}|{text}".encode()).hexdigest()[:12]
        reason = redact(f"{type(error).__name__}: {error}")[:300] if isinstance(error, Exception) else (redact(str(error))[:300] if error else None)
        key_id = hashlib.sha256(f"key|{key}".encode()).hexdigest()[:12] if key else None
        # 같은 업무 키가 대기 중이면 그것을 돌려준다. 키가 없을 때만 같은 내용으로 맞춘다(다른 업무를 합치지 않음).
        for e in self.entries:
            if e.get("status") in {"queued", "ambiguous", "dead"} and (
                (key_id and e.get("id") == key_id) or (not key_id and e.get("content_id") == content)
            ):
                if reason:
                    e["last_error"] = reason
                # 최초 payload(channel·text·blocks·fallback_text·메시지 ID)는 고정 — 다시 쓰지 않는다.
                if ambiguous and e.get("status") == "queued":
                    e["status"] = "ambiguous"
                self._save_queue()
                return e
        # 메시지 ID: 요청이 보낸 ID(entry_id)를 그대로 쓴다 — metadata 로 Slack 에 보낸 ID 와 큐의 ID 가 같아야 대조된다.
        eid = entry_id or key_id or uuid.uuid4().hex[:12]
        n = 1
        existing = {e.get("id") for e in self.entries}
        while eid in existing:
            n += 1
            eid = f"{eid}-{n}"
        entry = {
            "id": eid, "key": key, "content_id": content, "created_at": now.isoformat(),
            "channel": channel, "thread_ts": thread_ts,
            "text": text, "attempts": 0, "status": "ambiguous" if ambiguous else "queued",
            "last_error": reason, "delivered_at": None, "ts": None, "email_file": None, "payload_file": None,
        }
        if blocks:
            # Slack Block Kit 블록 — 복구 뒤에도 같은 모양으로 다시 보낸다.
            entry["blocks"] = blocks
        if fallback_text:
            entry["fallback_text"] = fallback_text
        if priority:
            entry["priority"] = priority                 # 복구(flush) 때 조용한 시간 정책을 다시 적용한다
        if expires:
            entry["expires"] = expires                   # 기한(ISO)이 지나면 보내지 않고 만료 처리
        if proactive_digest:
            entry["proactive_digest"] = proactive_digest   # 발송 직전 내용 지문 대조(바뀌면 취소)
        self._write_email(entry, now)
        self.entries.append(entry)
        self._save_queue()
        self._write_summary(now)
        return entry

    def _send_kwargs(self, thread_ts: str | None, entry_id: str, blocks: list | None = None) -> dict:
        """SlackWeb 처럼 client_msg_id·metadata·blocks 를 받는 web 이면 함께 보낸다. 모르는 스텁은 기존 서명으로."""
        kwargs: dict = {"thread_ts": thread_ts}
        try:
            params = inspect.signature(self.web.post).parameters
        except (TypeError, ValueError):
            params = {}
        var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "client_msg_id" in params or var_kw:
            kwargs["client_msg_id"] = client_msg_id(entry_id)
            kwargs["metadata"] = {"event_type": "jarvis_alert", "event_payload": {"id": entry_id}}
        if blocks and ("blocks" in params or var_kw):
            kwargs["blocks"] = blocks
        return kwargs

    async def _send(self, channel: str, text: str, thread_ts: str | None, entry_id: str,
                    blocks: list | None = None) -> dict:
        self.slack_calls += 1
        return await self.web.post(channel, text, **self._send_kwargs(thread_ts, entry_id, blocks))

    async def _reconcile(self, entry: dict) -> tuple[str, str | None]:
        """게시 여부 불명 항목을 채널 이력에서 같은 ID(metadata)로 찾는다.

        반환: ("found", ts) — 이미 게시됨 / ("unknown", None) — 확인하지 못함.
        원칙: 불명 항목은 확인되었을 때만 delivered 로 넘기고, 확인하지 못하면 ambiguous 로 두며
        자동 재전송하지 않는다(재전송은 사람이 대조한 뒤 `--fallback-approve <id>` 로만).
        """
        history = getattr(self.web, "history", None)
        if history is None:
            return "unknown", None
        kwargs: dict = {"limit": 200}
        try:
            params = inspect.signature(history).parameters
            accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            accepts_oldest = "oldest" in params or accepts_kw
        except (TypeError, ValueError):
            accepts_oldest = False
        epoch = _parse_iso(entry.get("created_at"))
        if epoch is not None and accepts_oldest:
            # 실패 시각 이후의 메시지만 본다.
            kwargs["oldest"] = f"{epoch.timestamp():.6f}"
        try:
            messages = await history(entry.get("channel"), **kwargs)
        except Exception:  # noqa: BLE001 - 조회 실패는 '모름'이다. 추측으로 재전송하지 않는다.
            return "unknown", None
        if messages is None:
            return "unknown", None
        for m in messages:
            if not isinstance(m, dict):
                continue
            meta = m.get("metadata")
            payload = meta.get("event_payload") if isinstance(meta, dict) else None
            if isinstance(payload, dict) and payload.get("id") == entry.get("id"):
                ts = m.get("ts")
                return "found", ts if isinstance(ts, str) else None
        return "unknown", None

    async def _flush(self, channel: str, now: datetime) -> dict:
        """대기 중인 알림을 순서대로 Slack 에 전달한다(불명 항목은 이력 대조 후 필요한 것만)."""
        pending = [e for e in self.entries if e.get("status") in PENDING]
        delivered = dead = 0
        items: list[dict] = []
        for e in pending:
            if e.get("status") == "ambiguous":
                # 불명 항목은 만료보다 이력 대조가 먼저다 — 실제로는 게시됐는데 응답만 유실된 경우를 expired 로 잘못 적지 않는다.
                verdict, found = await self._reconcile(e)
                if verdict == "found":
                    e["status"] = "delivered"
                    e["delivered_at"] = now.isoformat()
                    e["ts"] = found if found else e.get("ts")
                    delivered += 1
                    items.append({"id": e["id"], "ts": e["ts"]})
                    self._save_queue()
                # 확인하지 못한 불명 항목은 ambiguous 로 둔다 — 자동 재전송 금지(사람이 대조 후 --fallback-approve)
                continue
            if self._is_expired(e, now):
                # 아직 안 나간 대기 항목 중 기한이 지난 것은 보내지 않는다(예: 지나간 일정의 임박 알림·출근 시각이 지난 브리핑).
                e["status"] = "expired"
                e["expired_at"] = now.isoformat()
                self._save_queue()
                continue
            if self._policy is not None and not self._policy(e):
                # 지금 정책으로 보낼 수 없는 항목(예: 조용한 시간에 P1)은 큐에 그대로 둔다 — 다음 틱에 다시 판단.
                continue
            target = e.get("channel") or channel
            thread = e.get("thread_ts")
            body = e["text"]
            blocks = e.get("blocks")
            try:
                if thread:
                    # 원래 스레드를 유지해 회신한다. 부모가 없으면 채널로 내려보낸다.
                    try:
                        res = await self._send(target, body, thread, e["id"], blocks)
                    except Exception as exc:  # noqa: BLE001
                        if "thread_not_found" not in str(exc):
                            raise
                        res = await self._send(target, f"↪ (원래 thread {thread} 회신)\n{body}", None, e["id"], blocks)
                else:
                    res = await self._send(target, body, None, e["id"], blocks)
            except Exception as exc:  # noqa: BLE001 - 다시 실패하면 폴백 모드로 되돌아간다
                message = redact(f"{type(exc).__name__}: {exc}")[:300]
                e["attempts"] = int(e.get("attempts") or 0) + 1
                e["last_error"] = message
                if is_ambiguous(exc):
                    e["status"] = "ambiguous"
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
                return {"delivered": delivered, "dead": dead, "failed": True, "delivered_items": items}
            e["status"] = "delivered"
            e["delivered_at"] = now.isoformat()
            e["ts"] = res.get("ts") if isinstance(res, dict) else None
            e.pop("last_error", None)
            delivered += 1
            items.append({"id": e["id"], "ts": e.get("ts")})
            self._save_queue()
        # 하나라도 전달됐으면 Slack 은 살아 있다 — 연속 실패를 0 으로
        if delivered and not dead:
            self._record_success(now, bool(self.state.get("fallback_active")))
        remaining = sum(1 for e in self.entries if e.get("status") in PENDING)
        if delivered or dead:
            notice = f"🛠 *Slack 연결 복구* — 폴백 보관 알림 {delivered}건을 전달했습니다."
            if dead:
                notice += f" 실패(dead) {dead}건."
            notice += f" 남은 대기 {remaining}건." if remaining else " 대기 없음."
            try:
                await self._send(channel, notice, None, message_id(channel, None, notice))
            except Exception as exc:  # noqa: BLE001
                self.record_failure("post", exc, now)
                if not self.state.get("fallback_active"):
                    self._enter_fallback(now, "⚠ Slack 게시 연속 실패 — 폴백 모드로 전환")
                return {"delivered": delivered, "dead": dead, "failed": True, "delivered_items": items}
        self._write_summary(now)
        return {"delivered": delivered, "dead": dead, "failed": False, "delivered_items": items}

    async def flush_pending(self, channel: str, now: datetime | None = None) -> dict | None:
        """새 알림이 없어도 보관된 알림이 있으면 복구를 확인해 전달한다(Daemon 이 매 틱 호출).

        폴백 모드이고 아직 쿨다운 전이면 아무것도 하지 않는다. 반환 None 은 '할 일 없음'.
        """
        now = now or self._now()
        if not any(e.get("status") in PENDING for e in self.entries):
            return None
        if self.state.get("fallback_active"):
            nxt = _parse_iso(self.state.get("next_probe_at"))
            if nxt is not None and now < nxt:
                return None
        try:
            result = await self._flush(channel, now)
        except Exception as exc:  # noqa: BLE001 - 예상 밖 오류도 폴백으로 흡수
            self.record_failure("post", exc, now)
            if not self.state.get("fallback_active"):
                self._enter_fallback(now, "⚠ Slack 게시 연속 실패 — 폴백 모드로 전환")
            return {"delivered": 0, "dead": 0, "failed": True, "delivered_items": []}
        if result.get("failed") and not self.state.get("fallback_active"):
            self._enter_fallback(now, "⚠ Slack 게시 연속 실패 — 폴백 모드로 전환")
        return result

    def approve(self, entry_id: str) -> str | None:
        """불명(ambiguous) 항목을 사람이 대조한 뒤 다시 보내도록 queued 로 되돌린다(관리자 승인).

        다음 틱의 flush 가 같은 메시지 ID(client_msg_id·metadata)로 다시 보낸다.
        """
        for e in self.entries:
            if e.get("id") == entry_id:
                if e.get("status") != "ambiguous":
                    return f"{entry_id}: 게시 여부 불명 항목이 아닙니다 (status={e.get('status')}) — 승인 불필요"
                e["status"] = "queued"
                e["approved_at"] = self._now().isoformat()
                self._save_queue()
                self._write_summary(self._now())
                return f"{entry_id}: 승인됨 — 다음 틱에 같은 메시지 ID 로 다시 보냅니다"
        return None

    # ── 게시 ────────────────────────────────────────────────────────────────
    async def post(self, channel: str, text: str, *, thread_ts: str | None = None, key: str | None = None,
                   blocks: list | None = None, fallback_text: str | None = None,
                   priority: str | None = None, expires: str | None = None,
                   proactive_digest: str | None = None) -> dict:
        """Slack 게시를 시도한다. 안 되면 로컬 요약·이메일 초안으로 보관하고 fallback 응답을 돌려준다.

        key: 업무별 고유 키(예: 잡 키 ts). 같은 키면 메시지 ID 로 써서 재시도·이력 대조에 쓴다.
        blocks: 선택. 주면 Slack Block Kit 블록으로 보내고, 폴백 큐에 함께 보관해 복구 뒤에도 같은 블록으로 보낸다.
        fallback_text: 선택. 폴백 요약·이메일 초안에 쓸 사람이 읽는 본문(Markdown). 없으면 text 를 쓴다.
        priority·expires: 선택. 큐에 저장해 복구(flush) 때도 조용한 시간 정책·만료를 적용한다.
        실패 시 text·blocks·fallback_text·메시지 ID·channel·thread_ts·priority·expires 를 하나의 payload 로 고정하고,
        같은 키로 다시 들어오면 최초 payload 그대로만 보낸다(재렌더링·덮어쓰기 금지).
        반환: Slack 성공 시 Slack 응답(dict, ts 포함) · 폴백 시
        {"ts": None, "fallback": True, "queued_id": … , "fallback_file": "logs/fallback/…json", "ambiguous": bool}.
        """
        now = self._now()
        st = self.state
        active = bool(st.get("fallback_active"))
        probe_due = True
        if active:
            nxt = _parse_iso(st.get("next_probe_at"))
            probe_due = nxt is None or now >= nxt
        if not active or probe_due:
            content = hashlib.sha256(f"{channel}|{thread_ts or ''}|{text}".encode()).hexdigest()[:12]
            key_id = hashlib.sha256(f"key|{key}".encode()).hexdigest()[:12] if key else None
            prior = self._find_active(content, key_id)
            if prior is not None and prior.get("status") == "ambiguous":
                # 같은 업무를 다시 보내려 할 때도 먼저 이력으로 대조한다 — 대조 없이 바로 보내면 중복 게시.
                verdict, found = await self._reconcile(prior)
                if verdict == "found":
                    prior["status"] = "delivered"
                    prior["delivered_at"] = now.isoformat()
                    prior["ts"] = found or prior.get("ts")
                    prior.pop("last_error", None)
                    self._save_queue()
                    self._record_success(now, active)
                    return {"ok": True, "ts": prior.get("ts")}
                if verdict == "unknown":
                    return {"ts": None, "fallback": True, "queued_id": prior["id"],
                            "fallback_file": prior.get("payload_file"), "ambiguous": True, "skipped": True}
                # found → 위에서 처리. 그 밖의 결과는 없으므로 여기 도달하지 않는다.
            if prior is not None and self._is_expired(prior, now):
                # 대기 중인 같은 키라도 기한이 지났으면 보내지 않는다(post() 직접 재전송 경로 포함).
                prior["status"] = "expired"
                prior["expired_at"] = now.isoformat()
                self._save_queue()
                return {"ts": None, "fallback": True, "queued_id": prior["id"],
                        "fallback_file": prior.get("payload_file"), "skipped": True}
            if prior is None and self._expired_key(key_id):
                # 이미 expired 처리된 같은 업무 키는 재호출로 부활하지 않는다.
                return {"ts": None, "fallback": True, "queued_id": key_id, "fallback_file": None, "skipped": True}
            if prior is not None and self._policy is not None and not self._policy(prior):
                # 대기 중인 같은 키라도 지금 정책(조용한 시간 등)으로 보낼 수 없으면 재전송하지 않는다.
                return {"ts": None, "fallback": True, "queued_id": prior["id"],
                        "fallback_file": prior.get("payload_file"), "skipped": True}
            if prior is not None:
                # 대기 중인 같은 업무 키는 큐에 고정된 최초 payload 를 그대로 다시 보낸다(새 인자로 바꾸지 않는다).
                channel = prior.get("channel") or channel
                text = prior["text"]
                thread_ts = prior.get("thread_ts")
                blocks = prior.get("blocks")
                fallback_text = prior.get("fallback_text")
                priority = prior.get("priority", priority)
                expires = prior.get("expires", expires)
            entry_id = prior["id"] if prior else (key_id or uuid.uuid4().hex[:12])
            try:
                reply = await self._send(channel, text, thread_ts, entry_id, blocks)
            except Exception as exc:  # noqa: BLE001 - Slack 장애는 폴백으로 흡수한다
                was_active = active
                ambiguous = is_ambiguous(exc)
                self.record_failure("post", exc, now)
                entry = self._queue(channel, text, thread_ts, now, exc, ambiguous=ambiguous, key=key,
                                    entry_id=entry_id, blocks=blocks, fallback_text=fallback_text,
                                    priority=priority, expires=expires, proactive_digest=proactive_digest)
                if was_active:
                    st["next_probe_at"] = (now + timedelta(seconds=self.cooldown_s)).isoformat()
                    self._save_state()
                return {"ts": None, "fallback": True, "queued_id": entry["id"],
                        "fallback_file": entry.get("payload_file"), "ambiguous": ambiguous}
            self._record_success(now, active)
            if prior is not None:
                # 대기 중이던 같은 알림이 이번 게시로 실제 전달됐다 — 대기 항목도 delivered 로
                prior["status"] = "delivered"
                prior["delivered_at"] = now.isoformat()
                prior["ts"] = reply.get("ts") if isinstance(reply, dict) else None
                prior.pop("last_error", None)
                self._save_queue()
            # 성공했다면 이전에 쌓인 다른 대기 항목도 함께 전달해 보관된 알림이 영원히 남지 않게 한다
            if any(e.get("status") in PENDING for e in self.entries):
                await self._flush(channel, now)
            return reply if isinstance(reply, dict) else {"ok": True, "ts": None}
        # 폴백 모드이고 아직 시도할 때가 아니다 — Slack 을 부르지 않고 로컬에 쌓는다
        blocked_key = hashlib.sha256(f"key|{key}".encode()).hexdigest()[:12] if key else None
        if self._expired_key(blocked_key):
            return {"ts": None, "fallback": True, "queued_id": blocked_key, "fallback_file": None, "skipped": True}
        entry = self._queue(channel, text, thread_ts, now, key=key, blocks=blocks, fallback_text=fallback_text,
                            priority=priority, expires=expires, proactive_digest=proactive_digest)
        return {"ts": None, "fallback": True, "queued_id": entry["id"],
                "fallback_file": entry.get("payload_file"), "skipped": True}

    # ── 상태 ────────────────────────────────────────────────────────────────
    def status(self) -> dict:
        """상태 줄·리포트용 요약."""
        queued = sum(1 for e in self.entries if e.get("status") == "queued")
        ambiguous = sum(1 for e in self.entries if e.get("status") == "ambiguous")
        delivered = sum(1 for e in self.entries if e.get("status") == "delivered")
        dead = sum(1 for e in self.entries if e.get("status") == "dead")
        expired = sum(1 for e in self.entries if e.get("status") == "expired")
        return {
            "fallback_active": bool(self.state.get("fallback_active")),
            "consecutive_failures": int(self.state.get("consecutive_failures", 0)),
            "poll_consecutive_failures": int(self.state.get("poll_consecutive_failures", 0)),
            "total_failures": int(self.state.get("total_failures", 0)),
            "queued": queued + ambiguous, "ambiguous": ambiguous, "delivered": delivered, "dead": dead,
            "expired": expired,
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
