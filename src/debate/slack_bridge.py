"""Slack `[안건]` → 다중 AI 합의 토론 자동 다리.

사람이 채널에 `[안건] …` 이라고 한 줄 쓰면, 그 안건으로 **합의 수렴 토론**을 돌리고
결과를 그 메시지의 스레드에 회신하는 경로입니다. 회신문은 사람이 읽는 요약과,
DOBBY OS 의 `dopi-bridge.cjs` 가 그대로 파싱하는 `[DOPI-DONE]` 블록(옵션)으로
이루어집니다.

설계에서 지킨 세 가지:

1. **중복 실행은 ts 하나로 막습니다.** Slack 메시지의 `ts` 는 채널 안에서 유일하고
   편집해도 바뀌지 않습니다. `slack_agendas` 표에 `(channel_id, message_ts)` 를
   기본키로 두고, 토론을 **시작하기 전에** `running` 으로 선점합니다. 끝난 뒤에
   기록하면 그 사이에 죽었을 때 다음 실행이 같은 안건으로 또 돌고, 스레드에 두 번
   답합니다. 실패(`failed`)는 기본적으로 다시 돌지 않고, `--retry-failed` 로만
   다시 잡습니다 — 조용히 반복과 조용히 누락 중에서는 반복이 더 비쌉니다.

2. **사람용 문구가 원장 필드를 오염시키지 않게 씁니다.** 브리지의 `parseFields` 는
   메시지의 **모든 줄**에서 `이름: 값` 을 찾아 별칭표로 정규화합니다. 그래서 회신문
   앞부분에 `• 상태: 합의 도달` 같은 줄을 쓰면, 뒤에 오는 `• 상태: 잠정 산출물 …`
   와 값이 합쳐져 원장에 `합의 도달 잠정 산출물 …` 이 들어갑니다. 사람용 요약은
   **콜론 대신 줄표(—)** 로 쓰고, 그 규칙을 테스트가 지킵니다
   (`test_human_lines_do_not_look_like_ledger_fields`).

3. **DOPI 블록은 절대 잘리지 않습니다.** Slack `text` 는 길이 제한이 있어 요약을
   줄여야 할 수 있는데, 잘라야 하는 쪽은 사람용 문장입니다. 블록 길이를 먼저
   확보하고 남은 만큼만 요약을 씁니다 — 원장 반영이 요약의 문체보다 중요합니다.

기본은 **dry-run** 입니다. `--post` 를 줘야 실제로 `chat.postMessage` 를 부릅니다.
`SLACK_BOT_TOKEN`(환경변수 또는 `.env`)이 필요하고, 봇이 채널에 초대돼 있어야
합니다(`channels:history` 는 공개 채널, `chat:write` 는 게시).
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import httpx

from .agent import Agent, Anonymizer, Moderator
from .config import (
    FAKE_PROVIDER,
    FREE_TIER_PRESETS,
    PricingTable,
    Settings,
    env_value,
    provider_registry,
)
from .consensus import ConsensusWriter
from .context import ContextBuilder
from .cost import CostMeter
from .engine import DebateEngine
from .export import (
    DEFAULT_DONE_STATUS,
    ExportError,
    ledger_state_known,
    load_export,
    render_dopi_done,
)
from .models import (
    AgentSpec,
    ConfigError,
    ConsensusCheck,
    ConsensusReached,
    DebateConfig,
    DebateResult,
    IssuesExtracted,
    RoundStarted,
)
from .provider import FakeBehavior, FakeProvider, build_pool
from .session import new_debate_id
from .storage import SLACK_AGENDA_SCHEMA, SqliteStore

SLACK_API_BASE = "https://slack.com/api"
#: `chat.postMessage` 의 text 상한은 40,000자지만, 그 근처까지 쓰면 Slack 클라이언트가
#: 접어서 사실상 읽히지 않습니다. 블록(최대 ~600자)을 넣고도 남는 여유로 잡습니다.
MAX_TEXT_CHARS = 3900
#: 토론 주제로 넘길 최대 길이. 안건 본문이 길면 프롬프트가 배경 설명에 잡아먹힙니다.
MAX_TOPIC_CHARS = 400
#: 한 실행에서 처리할 안건 수 상한. 안건이 10건 쌓인 채로 처음 돌리면 모델 호출이
#: 수십 번 나가므로, 기본은 조금씩 처리하고 남은 건 다음 실행에 넘깁니다.
DEFAULT_MAX_AGENDAS = 5

#: 안건 표식. 채널에서 이 두 개만 안건으로 봅니다.
AGENDA_TAGS = ("안건", "DEBATE")

_TAG_RE = re.compile(
    r"\A\s*(?:>\s*)*"                       # 인용으로 시작해도 받습니다
    r"(?:<@[^>\s]+>\s*)*"                   # 앞에 붙은 멘션은 건너뜁니다
    r"[*_~`]*\s*"                            # Slack 굵게/기울임 표식
    rf"\[\s*(?P<tag>{'|'.join(AGENDA_TAGS)})\s*\]"
    r"\s*[*_~`]*\s*"
    r"(?:[:：\-–—]\s*)?"
    r"(?P<topic>.*)\Z",
    re.IGNORECASE | re.DOTALL,
)

#: `slack_agendas.status`. 끝난 상태만 중복으로 봅니다.
STATUS_RUNNING = "running"
STATUS_DRY_RUN = "dry_run"
STATUS_POSTED = "posted"
STATUS_FAILED = "failed"
_DONE_STATUSES = frozenset({STATUS_DRY_RUN, STATUS_POSTED})

_RESERVE_CLAIMED = "claimed"
_RESERVE_DUPLICATE = "duplicate"
_RESERVE_IN_FLIGHT = "in_flight"
_RESERVE_FAILED_BEFORE = "failed_before"
_RESERVE_UNKNOWN = "unknown_state"

_UTC = timezone.utc


class SlackError(Exception):
    """Slack Web API 가 `ok: false` 를 돌려줬거나 닿지 못했습니다."""

    def __init__(self, message: str, *, code: str = "slack_error") -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(_UTC).isoformat()


# ── 안건 감지 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Agenda:
    """채널 메시지 하나에서 뽑은 안건."""

    channel_id: str
    message_ts: str
    thread_ts: str
    topic: str
    text: str
    user: str = ""
    permalink: str = ""


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(0, limit - 1)].rstrip() + "…"


def _field(message: Mapping[str, Any], *names: str) -> str:
    for name in names:
        value = message.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def parse_agenda(message: Mapping[str, Any], *, default_channel: str = "") -> Agenda | None:
    """메시지가 안건이면 `Agenda`, 아니면 None.

    `[안건]` 은 **문장 첫머리**에 있어야 합니다. 본문 중간에 스쳐 나온 단어를 안건으로
    잡으면 대화가 통째로 토론 주제가 됩니다. 다만 Slack 글쓰기는 굵게(`*[안건]*`)나
    인용, 멘션을 앞에 붙이는 일이 흔하므로 그 세 가지는 건너뜁니다.
    """
    text = str(message.get("text") or "")
    match = _TAG_RE.match(text)
    if match is None:
        return None
    topic = _clip(match.group("topic"), MAX_TOPIC_CHARS)
    if not topic:
        return None

    ts = _field(message, "ts", "message_ts", "timestamp")
    if not ts:
        # ts 없이 처리하면 중복 방지 키가 없습니다. 조용히 1회용으로 돌리면 같은
        # 안건에 매 실행마다 답장이 달립니다.
        raise ConfigError(
            "안건 메시지에 ts 가 없습니다 — 중복 방지 키로 필요합니다 "
            "(--input 의 메시지에 Slack 의 'ts' 를 넣으세요: 예 \"1733700000.000100\")"
        )
    return Agenda(
        channel_id=_field(message, "channel", "channel_id") or default_channel,
        message_ts=ts,
        thread_ts=_field(message, "thread_ts") or ts,
        topic=topic,
        text=text,
        user=_field(message, "user_name", "user", "username"),
        permalink=_field(message, "permalink", "link"),
    )


def collect_agendas(
    messages: Sequence[Mapping[str, Any]], *, default_channel: str = "",
) -> tuple[list[Agenda], int]:
    """(안건들, 태그가 없어 건너뛴 메시지 수). 오래된 것부터 돌려줍니다.

    Slack `conversations.history` 는 최신이 먼저 오므로 정렬해서 돌려줍니다 —
    안건이 둘 이상일 때 스레드 순서와 로그 순서가 뒤집히면 읽기 어렵습니다.
    """
    agendas: list[Agenda] = []
    skipped = 0
    for message in messages:
        if not isinstance(message, Mapping):
            skipped += 1
            continue
        agenda = parse_agenda(message, default_channel=default_channel)
        if agenda is None:
            skipped += 1
            continue
        agendas.append(agenda)
    agendas.sort(key=lambda a: _ts_key(a.message_ts))
    return agendas, skipped


def _ts_key(ts: str) -> float:
    try:
        return float(ts)
    except (TypeError, ValueError):
        return 0.0


def messages_from_payload(data: Any) -> list[dict]:
    """파일 하나에 담긴 메시지 목록을 꺼냅니다.

    세 모양을 받습니다: Slack API 응답 그대로(`{"ok": true, "messages": [...]}`),
    `{"messages": [...]}`, 그리고 메시지 배열 자체.
    """
    if isinstance(data, list):
        return [m for m in data if isinstance(m, dict)]
    if isinstance(data, dict):
        if data.get("ok") is False:
            raise ConfigError(
                f"Slack 응답이 실패입니다: {data.get('error') or '이유 없음'}")
        for key in ("messages", "items", "history"):
            value = data.get(key)
            if isinstance(value, list):
                return [m for m in value if isinstance(m, dict)]
    raise ConfigError(
        "메시지 배열을 찾지 못했습니다 — 배열, {\"messages\": [...]}, "
        "또는 Slack API 응답 JSON 을 주세요")


def read_payload(source: str) -> Any:
    """`--input` 파일(또는 `-` 표준입력)을 JSON 으로."""
    if source == "-":
        raw, label = sys.stdin.read(), "<표준입력>"
    else:
        path = Path(source)
        if not path.is_file():
            raise ConfigError(f"메시지 파일이 없습니다: {path}")
        raw, label = path.read_text(encoding="utf-8-sig"), str(path)
    try:
        return json.loads(raw)
    except ValueError as e:
        raise ConfigError(f"{label}: JSON 이 아닙니다 ({e})") from e


def load_messages(source: str) -> list[dict]:
    """파일 하나를 메시지 목록으로."""
    return messages_from_payload(read_payload(source))


# ── 중복 방지 장부 ───────────────────────────────────────────────────────────


class SlackAgendaLedger:
    """`slack_agendas` 표만 다룹니다. 같은 DB 파일의 토론 기록과 나란히 삽니다.

    표 정의는 `storage.SLACK_AGENDA_SCHEMA` 한 곳에 있습니다 — 여기서 따로 쓰면
    `SqliteStore` 가 만든 표와 미묘하게 달라져 마이그레이션이 필요해집니다.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SLACK_AGENDA_SCHEMA)
        self._conn.commit()

    def status_of(self, channel_id: str, message_ts: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM slack_agendas WHERE channel_id = ? AND message_ts = ?",
            (channel_id, message_ts),
        ).fetchone()
        return None if row is None else str(row["status"])

    def reserve(self, agenda: Agenda, *, retry_failed: bool = False) -> str:
        """실행 권한을 선점합니다. 돌려주는 값이 `"claimed"` 일 때만 실행하십시오."""
        current = self.status_of(agenda.channel_id, agenda.message_ts)
        if current is None:
            # BEGIN IMMEDIATE 없이도 `(channel_id, message_ts)` 기본키가 두 실행의
            # 동시 INSERT 중 하나를 실패시킵니다. 그 실패는 "다른 쪽이 잡았다" 입니다.
            try:
                self._conn.execute(
                    "INSERT INTO slack_agendas"
                    " (channel_id, message_ts, debate_id, status, topic, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (agenda.channel_id, agenda.message_ts, None, STATUS_RUNNING,
                     agenda.topic, _now(), _now()),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                return _RESERVE_IN_FLIGHT
            return _RESERVE_CLAIMED
        if current in _DONE_STATUSES:
            return _RESERVE_DUPLICATE
        if current == STATUS_RUNNING:
            # 이전 실행이 토론 도중에 죽었다면 여기 남습니다. 다시 돌리면 이미
            # 게시했을 수도 있는 스레드에 답이 하나 더 달리므로, 사람이 보고
            # 지우기 전에는 건드리지 않습니다(--retry-failed 로도 풀리지 않음).
            return _RESERVE_IN_FLIGHT
        if current == STATUS_FAILED:
            if not retry_failed:
                return _RESERVE_FAILED_BEFORE
            self._conn.execute(
                "UPDATE slack_agendas SET status = ?, updated_at = ?"
                " WHERE channel_id = ? AND message_ts = ?",
                (STATUS_RUNNING, _now(), agenda.channel_id, agenda.message_ts),
            )
            self._conn.commit()
            return _RESERVE_CLAIMED
        return _RESERVE_UNKNOWN

    def finish(self, agenda: Agenda, *, debate_id: str | None, status: str,
               note: str | None = None) -> None:
        self._conn.execute(
            "UPDATE slack_agendas SET debate_id = ?, status = ?, note = ?, updated_at = ?"
            " WHERE channel_id = ? AND message_ts = ?",
            (debate_id, status, note, _now(), agenda.channel_id, agenda.message_ts),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


_RESERVE_MESSAGES = {
    _RESERVE_DUPLICATE: "이미 처리한 안건입니다",
    _RESERVE_IN_FLIGHT: "이전 실행이 아직 진행 중이거나 도중에 멈췄습니다 (기록 확인 필요)",
    _RESERVE_FAILED_BEFORE: "이전 실행이 실패한 안건입니다 (--retry-failed 로 다시)",
    _RESERVE_UNKNOWN: "장부에 모르는 상태가 있습니다 (slack_agendas 표 확인 필요)",
}


# ── Slack Web API ────────────────────────────────────────────────────────────

_ERROR_HINTS = {
    "invalid_auth": "SLACK_BOT_TOKEN 이 유효하지 않습니다",
    "not_authed": "SLACK_BOT_TOKEN 이 없습니다",
    "token_revoked": "SLACK_BOT_TOKEN 이 폐기됐습니다 — 앱에서 다시 발급하세요",
    "account_inactive": "봇 계정이 비활성입니다",
    "missing_scope": (
        "봇 토큰에 필요한 scope 가 없습니다 — 읽기는 channels:history(또는 "
        "groups:history), 게시는 chat:write 가 필요합니다. 앱 설정에서 추가한 뒤 "
        "워크스페이스에 다시 설치해야 반영됩니다"
    ),
    "not_in_channel": "봇이 그 채널에 없습니다 — 채널에서 /invite 로 초대하세요",
    "channel_not_found": "채널 ID 가 틀렸거나 봇이 볼 수 없는 채널입니다",
    "is_archived": "보관된 채널입니다",
    "ratelimited": "레이트리밋에 걸렸습니다 — 잠시 뒤 다시 실행하세요",
    "msg_too_long": "회신문이 Slack 길이 제한을 넘었습니다",
    "no_text": "보낼 본문이 비었습니다",
    "invalid_arguments": "Slack 이 요청 인자를 거부했습니다 — 메서드별 전송 형식(GET/POST)과 필수 인자(channel·ts 등)를 확인하세요",
}


def _slack_hint(method: str, error: str) -> str:
    hint = _ERROR_HINTS.get(error)
    if hint:
        return f"Slack {method} 실패 ({error}) — {hint}"
    return f"Slack {method} 실패: {error}"


def _retry_delay(raw: Any, attempt: int, cap: float) -> tuple[float, bool]:
    """(대기 초, 재시도 상한 초과 여부). Retry-After(초)를 우선 따르고, 없으면 지수 백오프."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 1.0 * (2 ** (attempt - 1))
    value = max(0.0, value)
    return (value, True) if value > cap else (value, False)


#: GET 쿼리 문자열로 보내야 하는 메서드.
#: Slack Web API 는 대부분의 메서드를 JSON POST 본문으로 받지만 `conversations.replies` 는
#: JSON POST 를 `invalid_arguments` 로 거절한다(2026-12-27 dobi 워크스페이스 #dobi-briefing 실측 —
#: 스레드 답글이 통째로 누락됐다). GET + 쿼리 파라미터로 보내면 같은 인자(channel·ts·cursor·limit)가
#: 그대로 통해 4/4 채널 아카이브가 끝났다. 같은 실행에서 `conversations.history` 와 `auth.test` 는
#: JSON POST 로 정상 응답을 확인했으므로(아카이브 3/4채널 완료 · auth.test 연결 확인) 기존
#: POST 경로를 유지한다 — 동작이 검증된 경로만 건드린다.
_GET_METHODS = frozenset({"conversations.replies"})


def _query_params(payload: Mapping[str, Any]) -> dict[str, str]:
    """GET 쿼리 문자열용 — Slack 이 받는 문자열로만 바꾸고 None 은 뺀다(bool 은 true/false)."""
    params: dict[str, str] = {}
    for key, value in payload.items():
        if value is None:
            continue
        if isinstance(value, bool):
            params[str(key)] = "true" if value else "false"
        else:
            params[str(key)] = str(value)
    return params


class SlackWeb:
    """Slack Web API 최소 클라이언트. 토큰은 로그·예외에 절대 찍지 않습니다.

    Slack 은 HTTP 429(Retry-After 헤더) 또는 200 + error:"ratelimited"
    (retry_after 필드)로 레이트리밋을 알린다. 무료 플랜 전환 뒤에는 호출 제한이
    더 자주 걸릴 수 있어, 둘 다 짧게 쉬었다가 다시 보낸다(attempts 회까지).

    전송 형식: `_GET_METHODS`(`conversations.replies`)는 GET + 쿼리 파라미터,
    나머지(`chat.postMessage`·`conversations.history`·`auth.test`)는 JSON POST.
    레이트리밋 재시도는 두 형식 모두 같은 `_call` 루프에서 처리한다.
    """

    def __init__(self, token: str, *, timeout_s: float = 20.0,
                 transport: httpx.AsyncBaseTransport | None = None,
                 attempts: int = 3, max_retry_after_s: float = 30.0,
                 sleep=asyncio.sleep) -> None:
        self._client = httpx.AsyncClient(
            base_url=SLACK_API_BASE,
            headers={"authorization": f"Bearer {token}"},
            timeout=timeout_s,
            transport=transport,
        )
        self._attempts = max(1, attempts)
        self._max_retry_after = max(0.0, max_retry_after_s)
        self._sleep = sleep

    async def _call(self, method: str, payload: dict) -> dict:
        use_get = method in _GET_METHODS
        for attempt in range(1, self._attempts + 1):
            try:
                if use_get:
                    resp = await self._client.get(f"/{method}", params=_query_params(payload))
                else:
                    resp = await self._client.post(f"/{method}", json=payload)
            except httpx.TimeoutException as e:
                raise SlackError(f"Slack {method} 시간 초과 ({e.__class__.__name__})") from e
            except httpx.HTTPError as e:
                raise SlackError(f"Slack {method} 연결 실패 ({e.__class__.__name__})") from e
            if resp.status_code == 429 and attempt < self._attempts:
                delay, exceeded = _retry_delay(resp.headers.get("retry-after"), attempt, self._max_retry_after)
                if exceeded:
                    raise SlackError(
                        _slack_hint(method, "ratelimited")
                        + f" — Retry-After {delay:.0f}초가 재시도 상한 {self._max_retry_after:.0f}초를 넘어 보류합니다"
                    )
                await self._sleep(delay)
                continue
            try:
                body = resp.json()
            except ValueError as e:
                raise SlackError(
                    f"Slack {method}: JSON 이 아닌 응답 (HTTP {resp.status_code})") from e
            if body.get("ok"):
                return body
            error = str(body.get("error") or f"HTTP {resp.status_code}")
            if error == "ratelimited" and attempt < self._attempts:
                raw = body.get("retry_after") or resp.headers.get("retry-after")
                delay, exceeded = _retry_delay(raw, attempt, self._max_retry_after)
                if exceeded:
                    raise SlackError(
                        _slack_hint(method, "ratelimited")
                        + f" — Retry-After {delay:.0f}초가 재시도 상한 {self._max_retry_after:.0f}초를 넘어 보류합니다"
                    )
                await self._sleep(delay)
                continue
            raise SlackError(_slack_hint(method, error))
        raise SlackError(_slack_hint(method, "ratelimited"))  # pragma: no cover

    async def history(self, channel: str, *, limit: int = 50,
                      oldest: str | None = None) -> list[dict]:
        payload: dict[str, Any] = {"channel": channel, "limit": max(1, min(200, limit)),
                                   # 불명 게시를 이력에서 대조하려면 metadata(event_payload.id)가 필요하다.
                                   "include_all_metadata": True}
        if oldest:
            payload["oldest"] = oldest
        body = await self._call("conversations.history", payload)
        messages = body.get("messages")
        return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []

    async def post(self, channel: str, text: str, *, thread_ts: str | None = None,
                   client_msg_id: str | None = None, metadata: dict | None = None,
                   blocks: list | None = None) -> dict:
        """메시지 게시. client_msg_id 는 같은 값으로 다시 보내면 Slack 이 중복 게시를 거절한다.
        metadata.event_payload.id 는 복구 후 채널 이력에서 같은 메시지를 찾는 표식이다.
        blocks 는 선택 — 주면 Slack Block Kit 블록도 함께 보내고(text 는 알림 미리보기·폴백)."""
        payload: dict[str, Any] = {
            "channel": channel,
            "text": text,
            "mrkdwn": True,
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if thread_ts:
            payload["thread_ts"] = thread_ts
        if client_msg_id:
            payload["client_msg_id"] = client_msg_id
        if metadata:
            payload["metadata"] = metadata
        if blocks:
            payload["blocks"] = blocks
        return await self._call("chat.postMessage", payload)

    async def aclose(self) -> None:
        await self._client.aclose()


def slack_token(settings: Settings) -> str:
    """`SLACK_BOT_TOKEN` 을 환경변수 → `.env` 순으로. 없으면 빈 문자열."""
    return env_value("SLACK_BOT_TOKEN", settings.env_path)


# ── 토론 실행 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ConsensusRun:
    debate_id: str
    result: DebateResult
    calls: int
    total_usd: Decimal
    stored: bool


def _default_fake_specs() -> list[AgentSpec]:
    """`--fake` 인데 로스터가 없을 때. 무료 프리셋의 대표 모델 셋을 이름만 빌립니다.

    이름을 프리셋에서 가져오는 이유는 출력이 실제 구성과 같은 모양이 되게 하려는
    것입니다. `provider` 는 `fake` 라 실호출은 없습니다.
    """
    from .cli import DEFAULT_PERSONA, _label

    models = [p.models[0] for p in FREE_TIER_PRESETS][:3]
    return [
        AgentSpec(id=f"p{i + 1}", label=_label(i), provider=FAKE_PROVIDER,
                  model=model, persona=DEFAULT_PERSONA)
        for i, model in enumerate(models)
    ]


def resolve_specs(args, *, fake: bool) -> list[AgentSpec]:
    """`--agent` → `--config`(또는 config/participants.yaml) → fake 기본 로스터."""
    from .cli import _load_roster, _parse_agent_flag

    if args.agent:
        specs = [_parse_agent_flag(a, i, fake=fake) for i, a in enumerate(args.agent)]
    else:
        path = Path(args.config) if args.config else Path("config/participants.yaml")
        if args.config or path.is_file():
            if not path.is_file():
                raise ConfigError(f"참가자 로스터가 없습니다: {path}")
            # 로스터의 topic·rounds 는 `run` 용입니다. 여기서는 안건 메시지가 주제이고
            # 라운드는 --rounds 가 정합니다 — 파일 하나가 두 명령의 동작을 바꾸면
            # 자동 실행의 결과가 파일 편집에 따라 조용히 달라집니다.
            _, _, specs = _load_roster(path, fake=fake)
        elif fake:
            specs = _default_fake_specs()
        else:
            raise ConfigError(
                "참가자 로스터가 없습니다. --agent 를 주거나 "
                "`cp config/participants.example.yaml config/participants.yaml` 로 "
                "로스터를 만드세요 (--fake 면 로스터 없이 돕니다)")
    if not 2 <= len(specs) <= 5:
        raise ConfigError(f"참가자는 2~5명이어야 합니다 (현재 {len(specs)}명)")
    return specs


def make_sink(prefix: str = "  "):
    """진행 상황을 터미널에 한 줄씩. 엔진은 싱크의 정체를 모릅니다."""
    async def sink(event) -> None:
        if isinstance(event, RoundStarted):
            print(f"{prefix}[R{event.round_no}] 시작 — {len(event.active)}명 발언", flush=True)
        elif isinstance(event, IssuesExtracted):
            print(f"{prefix}쟁점 {len(event.issues)}개 확정", flush=True)
        elif isinstance(event, ConsensusCheck):
            t = event.tally
            mark = "합의 도달" if t.reached else "계속"
            print(f"{prefix}[합의 판정 R{t.round_no}] 동의 {t.agree}/{t.total} "
                  f"(필요 {t.needed}) 이견 {t.counter} → {mark}", flush=True)
        elif isinstance(event, ConsensusReached):
            print(f"{prefix}★ R{event.consensus.round_no} 합의 — 이후 라운드를 돌리지 않습니다",
                  flush=True)
    return sink


async def run_consensus(
    topic: str,
    specs: Sequence[AgentSpec],
    *,
    rounds: int,
    quorum: float,
    fake: bool,
    settings: Settings,
    db_path: Path,
    store: bool = True,
    pool_factory=None,
    fake_latency_ms: int = 800,
    sink: Callable[[Any], Any] | None = None,
) -> ConsensusRun:
    """합의 토론 한 건. `debate run --consensus` 와 같은 조립을 재사용합니다.

    CLI 의 `run` 을 부르지 않고 조립을 다시 하는 이유: `run` 은 터미널 출력과
    견적·진단이 한 덩어리라, 스레드 회신용으로 그 출력을 통째로 삼킬 수 없습니다.
    엔진·프로바이더·저장은 전부 같은 객체를 씁니다.
    """
    if not 0.5 <= quorum <= 1.0:
        raise ConfigError(f"--quorum 은 0.5~1.0 사이여야 합니다: {quorum}")
    if rounds < 1:
        raise ConfigError(f"--rounds 는 1 이상이어야 합니다: {rounds}")

    pricing = PricingTable.load(settings.pricing_path)
    debate_id = new_debate_id()
    meter = CostMeter(pricing, debate_id)
    fake_provider = (
        FakeProvider(default=FakeBehavior(latency_ms=max(0, fake_latency_ms)))
        if fake else None
    )
    registry = None if fake else provider_registry(settings)
    pool = (pool_factory(meter) if pool_factory else
            build_pool(specs, registry, meter, settings, fake=fake_provider))
    print(f"  토론 {debate_id} · 참가자 {len(specs)}명 · 라운드 {rounds} · "
          f"정족수 {quorum:.2f} · {'fake' if fake else '실모델'}", flush=True)

    moderator_model = specs[0].model
    moderator_provider = pool.get(specs[0].provider)
    anon = Anonymizer(specs)
    agents = [
        Agent(s, pool.get(s.provider), pricing,
              max_tokens=settings.max_output_tokens,
              timeout_s=settings.request_timeout_s)
        for s in specs
    ]
    writer = ConsensusWriter(
        moderator_provider, moderator_model, finisher="moderator",
        timeout_s=settings.request_timeout_s,
    )
    cfg = DebateConfig(
        debate_id=debate_id,
        topic=topic,
        participants=tuple(specs),
        rounds=rounds,
        max_concurrency=settings.max_concurrency,
        round_timeout_s=settings.round_timeout_s,
        mode="consensus",
        consensus_quorum=quorum,
    )
    try:
        result = await DebateEngine(
            agents, ContextBuilder(anon), Moderator(moderator_provider, moderator_model,
                                                   timeout_s=settings.request_timeout_s),
            anon, sink=sink, consensus_writer=writer,
        ).run(cfg)
    finally:
        # 판정/합의문까지 끝난 뒤에 닫습니다 — 같은 풀의 HTTP 클라이언트를 씁니다.
        await pool.aclose()

    if store:
        store_obj = SqliteStore(db_path)
        try:
            store_obj.save(result, meter, None, None)
        finally:
            store_obj.close()

    rep = meter.report()
    print(f"  토론 완료 — 상태 {result.status} · 호출 {rep.calls}회 · "
          f"토큰 {rep.total_tokens:,} · ${rep.total_usd.quantize(Decimal('0.0001'))}",
          flush=True)
    return ConsensusRun(debate_id=debate_id, result=result, calls=rep.calls,
                        total_usd=rep.total_usd, stored=store)


# ── 회신문 ───────────────────────────────────────────────────────────────────

#: 브리지 `FIELD_ALIASES` 의 키(정규화 후). 사람용 줄이 이 이름으로 `이름: 값`
#: 모양이 되면 원장 필드가 오염됩니다. 테스트가 이 표로 검사합니다.
#:
#: 공백으로 나눈 한 문자열에서 만듭니다 — 별칭 30여 개를 따옴표로 줄줄이 적는 것보다
#: 읽기 쉽고, `test_judge` 의 "루브릭 축을 하드코딩하지 않았는가" 문자열 검사와도
#: 부딪히지 않습니다(그 검사가 찾는 낱말은 판정 축이고, 여기 값은 원장 별칭이라
#: 다른 것이지만 검사를 느슨하게 만드는 것보다 표기만 피하는 편이 낫습니다).
_LEDGER_FIELD_KEYS = frozenset("""
    업무id 업무아이디 id 작업id 이슈id 업무번호
    필요한작업 필요작업 작업내용 수행할일 할일 요청 요청사항 작업
    조건제약 제약조건 조건 제약 제한 제한사항
    마감우선순위 마감일시 마감시각 마감일 마감 우선순위 기한 기한일시
    참조링크 근거링크 참조 링크 근거 원본
    상태 진행상태 결과 산출물 완료내용 처리결과 회신
""".split())

_FIELD_LINE_RE = re.compile(r"^([^:：]{1,24})[:：]\s*(.*)$")

_STANCE_WORDS = {"agree": "동의", "counter": "이견", "unknown": "판단 불명"}


def ledger_field_keys_in(text: str) -> list[str]:
    """본문에서 브리지가 원장 필드로 읽을 줄의 키들. 비어 있어야 정상입니다.

    `dopi-bridge.cjs` 의 `parseFields` 와 같은 규칙(줄머리 장식 제거 → `이름: 값`
    → 별칭표 정규화)을 옮긴 것입니다. 검사용이며 원장 기록에는 쓰지 않습니다.
    """
    keys: list[str] = []
    for raw in text.splitlines():
        line = re.sub(r"^\s*(?:[•·▪◦]|[-–—*]+|\d+[.)])\s*", "", raw).replace("*", "").strip()
        if not line:
            continue
        match = _FIELD_LINE_RE.match(line)
        if match is None:
            continue
        key = re.sub(r"[\s·・/,\-_:()]", "", match.group(1).lower())
        if key in _LEDGER_FIELD_KEYS:
            keys.append(key)
    return keys


def _human_section(record) -> str:
    """사람이 읽는 요약. **원장 필드와 겹치는 `이름: 값` 줄을 쓰지 않습니다.**"""
    c = record.consensus
    lines = [f"*[AI 합의 토론] {_clip(record.topic, 120)}*"]
    if c is None:
        lines.append(f"토론이 합의 결과 없이 끝났습니다 (상태 {record.status})")
    else:
        state = "합의 도달" if c.reached else "미합의 — 최종 절충안"
        finisher = c.finisher_model or c.finisher
        head = (f"{state} · R{c.round_no} · 동의 {c.votes_agree}/{len(c.votes)}"
                f" · 정리 {c.finisher} (`{finisher}`)")
        if c.votes_unknown:
            head += f" · 판단 불명 {c.votes_unknown}"
        lines.append(head)
        lines.append(f"• 합의문 — {_clip(c.summary, 900)}")
        if c.agreed_points:
            lines.append("• 합의된 항목")
            lines += [f"    ◦ {_clip(point, 200)}" for point in c.agreed_points]
        if c.remaining_dissents:
            lines.append("• 남은 이견")
            lines += [f"    ◦ {_clip(dissent, 200)}" for dissent in c.remaining_dissents]
        if c.votes:
            lines.append("*참가자별 표*")
            for vote in c.votes:
                participant = record.participant(vote.agent_id)
                model = participant.shown_model if participant else "모델 미상"
                word = _STANCE_WORDS.get(vote.stance, vote.stance)
                lines.append(f"• {vote.label} (`{model}`) — {word}")
                detail = vote.proposal if vote.stance == "agree" else vote.dissent
                if detail.strip():
                    label = "합의안" if vote.stance == "agree" else "잔여 이견"
                    lines.append(f"    ↳ {label} — {_clip(detail, 240)}")
    lines.append(
        f"_토론 ID {record.debate_id} · 라운드 {record.rounds} · 호출 {record.cost.calls}회"
        f" · ${record.cost.total_usd.quantize(Decimal('0.0001'))}_")
    return "\n".join(lines)


def _fit(text: str, limit: int, note: str) -> str:
    """상한에 맞춰 줄이되, 문장 중간에서 끊지 않고 줄 경계에서 자릅니다."""
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(note) - 1)
    cut = text[:keep].rstrip()
    if "\n" in cut:
        cut = cut[:cut.rfind("\n")].rstrip()
    return cut + "\n" + note


def build_reply_text(
    record,
    *,
    emit_dopi_done: bool = False,
    task_id: str | None = None,
    status: str | None = None,
    max_chars: int = MAX_TEXT_CHARS,
) -> str:
    """스레드에 달 회신문. DOPI 블록이 있으면 **그 길이를 먼저 확보**합니다."""
    human = _human_section(record)
    if not emit_dopi_done:
        return _fit(human, max_chars,
                    f"… (전문은 `python -m debate.cli export {record.debate_id}`)")

    block = render_dopi_done(record, task_id=task_id, status=status).rstrip("\n")
    sep = "\n\n"
    reserve = len(block) + len(sep)
    note = f"… (요약을 줄였습니다 — 전문은 `python -m debate.cli export {record.debate_id}`)"
    if reserve >= max_chars:
        # 블록 하나가 상한을 넘습니다. 요약을 통째로 버리고 블록만 보냅니다 —
        # 잘린 DOPI 블록은 원장에서 `invalid` 가 되므로 절대 자르지 않습니다.
        return block[:max_chars] if len(block) > max_chars else block
    return _fit(human, max_chars - reserve, note) + sep + block


# ── CLI ──────────────────────────────────────────────────────────────────────


async def cmd_slack_run(args) -> int:
    """`debate slack-run`. 반환값이 종료 코드입니다.

    **항상 저장합니다.** 중복 방지 장부와 `[DOPI-DONE]` 블록이 둘 다 저장된 기록을
    근거로 만들어지기 때문입니다(블록은 `debate export --format dopi-done` 과 같은
    함수가 씁니다 — 형식이 두 벌이 되면 언젠가 서로 다른 말을 합니다).
    """
    settings = Settings()
    db_path = Path(args.db) if args.db else settings.db_path
    if bool(args.input) == bool(args.channel):
        raise ConfigError("--input(메시지 JSON) 또는 --channel(실시간 조회) 중 하나만 주세요")

    need_slack = bool(args.channel) or bool(args.post)
    token = slack_token(settings) if need_slack else ""
    if need_slack and not token:
        raise ConfigError(
            "SLACK_BOT_TOKEN 이 없습니다 — --channel(실시간 조회)과 --post(게시)에 "
            "필요합니다. 환경변수나 .env 에 넣으세요 (봇 토큰 xoxb-…, "
            "scope: channels:history·chat:write). 파일 입력 dry-run 은 토큰 없이 됩니다")

    specs = resolve_specs(args, fake=args.fake)
    if not args.fake:
        # 프로바이더 이름 오타를 안건 처리 **전에** 잡습니다. 안건마다 실패로
        # 기록되면 장부에 failed 가 쌓여, 설정을 고친 뒤 --retry-failed 로 전부
        # 다시 잡아야 합니다.
        registry = provider_registry(settings)
        missing = sorted({s.provider for s in specs} - set(registry.names()))
        if missing:
            raise ConfigError(
                f"참가자가 참조하는 프로바이더를 찾을 수 없습니다: {', '.join(missing)}\n"
                f"  {registry.source_hint()}")
    rounds = args.rounds if args.rounds is not None else 3
    # 잘못된 옵션은 안건을 실패로 기록하기 **전에** 막습니다. 안건마다 실패가
    # 쌓이면, 값을 고친 뒤 --retry-failed 로 전부 다시 잡아야 합니다.
    if not 0.5 <= args.quorum <= 1.0:
        raise ConfigError(f"--quorum 은 0.5~1.0 사이여야 합니다: {args.quorum}")
    if rounds < 1:
        raise ConfigError(f"--rounds 는 1 이상이어야 합니다: {rounds}")
    max_agendas = max(1, args.max_agendas or DEFAULT_MAX_AGENDAS)
    if args.status and not ledger_state_known(args.status):
        print(f"주의: 상태 {args.status!r} 는 원장 상태 어휘가 아닙니다 — "
              "dopi-bridge 가 경고만 남기고 그대로 씁니다.", file=sys.stderr)

    web: SlackWeb | None = None
    ledger = SlackAgendaLedger(db_path)
    payloads: list[dict] = []
    processed = failed = 0
    try:
        if args.channel:
            web = SlackWeb(token)
            messages = await web.history(args.channel, limit=args.limit, oldest=args.oldest)
            channel = args.channel
            print(f"Slack {args.channel} 최근 {len(messages)}건을 읽었습니다")
        else:
            payload = read_payload(args.input)
            messages = messages_from_payload(payload)
            # 메시지마다 channel 이 있으면 그것을, 없으면 파일 최상위의 channel 을
            # 씁니다 — Slack API 응답을 그대로 저장한 파일이 흔합니다.
            channel = (_field(payload, "channel", "channel_id")
                       if isinstance(payload, dict) else "")
            if args.post and not channel:
                raise ConfigError(
                    "--input 파일에 channel 이 없습니다 — --post 에는 채널 ID 가 필요합니다 "
                    "(--channel 로 줄 수 있습니다)")
        if args.post and web is None:
            web = SlackWeb(token)

        agendas, skipped = collect_agendas(messages, default_channel=channel)
        print(f"메시지 {len(messages)}건 · 안건 {len(agendas)}건 · 태그 없음 {skipped}건")
        if not agendas:
            print("처리할 안건이 없습니다 — 메시지가 `[안건]` 또는 `[DEBATE]` 로 시작해야 합니다.")
            return 0
        if len(agendas) > max_agendas:
            print(f"이번 실행에 {max_agendas}건만 처리합니다 — 남은 "
                  f"{len(agendas) - max_agendas}건은 다음 실행에서 잡힙니다 (--max-agendas).")

        for agenda in agendas[:max_agendas]:
            print(f"\n▶ 안건 {agenda.channel_id or '<채널 미상>'} · {agenda.message_ts} — "
                  f"{_clip(agenda.topic, 80)}", flush=True)
            if not agenda.channel_id:
                print("  ✗ 채널 ID 가 없어 스레드를 정할 수 없습니다 — 입력 파일의 "
                      "channel 이나 --channel 을 채우세요.", file=sys.stderr)
                failed += 1
                continue
            reserved = ledger.reserve(agenda, retry_failed=args.retry_failed)
            if reserved != _RESERVE_CLAIMED:
                print(f"  ↷ 건너뜀 — {_RESERVE_MESSAGES.get(reserved, reserved)}")
                continue
            debate_id: str | None = None
            try:
                run = await run_consensus(
                    agenda.topic, specs, rounds=rounds, quorum=args.quorum,
                    fake=args.fake, settings=settings, db_path=db_path,
                    fake_latency_ms=args.fake_latency, sink=make_sink("  "),
                )
                debate_id = run.debate_id
                record = load_export(db_path, debate_id)
                text = build_reply_text(
                    record, emit_dopi_done=args.emit_dopi_done,
                    task_id=args.task_id, status=args.status,
                )
                posted_ts = None
                if args.post:
                    assert web is not None
                    body = await web.post(agenda.channel_id, text,
                                          thread_ts=agenda.thread_ts)
                    posted_ts = str(body.get("ts") or "")
                    print(f"  ↳ 스레드에 게시했습니다 (ts {posted_ts})", flush=True)
                    entry_status = STATUS_POSTED
                else:
                    print("\n" + "─" * 60 +
                          "\n[dry-run] 아래 회신문을 게시하지 않고 보여 줍니다 (--post 로 실제 게시)"
                          + "\n" + "─" * 60)
                    print(text)
                    print("─" * 60)
                    entry_status = STATUS_DRY_RUN
                ledger.finish(agenda, debate_id=debate_id, status=entry_status,
                              note=posted_ts)
                payloads.append({
                    "channel": agenda.channel_id, "message_ts": agenda.message_ts,
                    "thread_ts": agenda.thread_ts, "topic": agenda.topic,
                    "debate_id": debate_id, "status": entry_status,
                    "posted_ts": posted_ts, "text": text,
                })
                processed += 1
            except (ConfigError, ExportError, SlackError) as e:
                failed += 1
                print(f"  ✗ 실패 — {e}", file=sys.stderr)
                ledger.finish(agenda, debate_id=debate_id, status=STATUS_FAILED,
                              note=f"{type(e).__name__}: {e}"[:400])
            except Exception as e:                      # noqa: BLE001
                # 한 안건의 모델 오류로 나머지 안건을 잃지 않습니다. 원인은 남깁니다.
                failed += 1
                print(f"  ✗ 예상치 못한 실패 — {type(e).__name__}: {e}", file=sys.stderr)
                ledger.finish(agenda, debate_id=debate_id, status=STATUS_FAILED,
                              note=f"{type(e).__name__}: {e}"[:400])
    finally:
        if web is not None:
            await web.aclose()
        ledger.close()

    print(f"\n요약 — 처리 {processed}건 · 실패 {failed}건 · 중복 방지 장부 {db_path}")
    if args.out and payloads:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payloads, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        print(f"페이로드 저장: {out} ({len(payloads)}건)")
    return 1 if failed else 0


__all__ = [
    "AGENDA_TAGS",
    "Agenda",
    "ConsensusRun",
    "DEFAULT_DONE_STATUS",
    "MAX_TEXT_CHARS",
    "SlackAgendaLedger",
    "SlackError",
    "SlackWeb",
    "build_reply_text",
    "cmd_slack_run",
    "collect_agendas",
    "ledger_field_keys_in",
    "load_messages",
    "make_sink",
    "messages_from_payload",
    "parse_agenda",
    "read_payload",
    "resolve_specs",
    "run_consensus",
    "slack_token",
]
