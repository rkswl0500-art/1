"""Slack `[안건]` 브리지 — 감지, 중복 방지, 합의 실행, 스레드 회신문, DOPI 호환.

여기서 지키려는 성질은 네 가지입니다.

  1. 안건은 **문장 첫머리의 표식**으로만 잡습니다. 대화 중에 스친 `[안건]` 을
     잡으면 대화가 통째로 토론 주제가 됩니다.
  2. 같은 `ts` 는 두 번 돌지 않습니다. 토론은 비싸고, 스레드에 답이 두 번 달리면
     사람이 어느 쪽이 최종인지 알 수 없습니다.
  3. 회신문의 **사람용 문구가 원장 필드를 오염시키지 않습니다.** 브리지는 메시지의
     모든 줄에서 `이름: 값` 을 읽으므로, 요약에 `• 상태: 합의 도달` 이 한 줄만
     있어도 원장의 상태 칸이 합쳐집니다.
  4. `[DOPI-DONE]` 블록은 길이 때문에 잘리지 않습니다 — 잘린 블록은 원장에서
     무효입니다.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from debate import cli, slack_bridge
from debate.export import ledger_state_known
from debate.slack_bridge import (
    MAX_TEXT_CHARS,
    STATUS_DRY_RUN,
    STATUS_FAILED,
    STATUS_POSTED,
    Agenda,
    ConfigError,
    SlackAgendaLedger,
    SlackError,
    SlackWeb,
    build_reply_text,
    collect_agendas,
    ledger_field_keys_in,
    load_export,
    messages_from_payload,
    parse_agenda,
)

CHANNEL = "C0CPX0X7BAL"
ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "config" / "slack_agendas.example.json"

#: `dobby-os/dopi-bridge.cjs` 의 `FIELD_ALIASES` 를 그대로 옮긴 표(정규화 후 키).
#: 회신문이 원장 필드로 읽히는지 검사하는 데만 씁니다.
_BRIDGE_ALIASES = {
    "업무id": "id", "업무아이디": "id", "id": "id", "작업id": "id", "이슈id": "id",
    "업무번호": "id",
    "필요한작업": "task", "필요작업": "task", "작업내용": "task", "수행할일": "task",
    "할일": "task", "요청": "task", "요청사항": "task", "작업": "task",
    "조건제약": "constraints", "제약조건": "constraints", "조건": "constraints",
    "제약": "constraints", "제한": "constraints", "제한사항": "constraints",
    "마감우선순위": "due", "마감일시": "due", "마감시각": "due", "마감일": "due",
    "마감": "due", "우선순위": "due", "기한": "due", "기한일시": "due",
    "참조링크": "links", "근거링크": "links", "참조": "links", "링크": "links",
    "근거": "links", "원본": "links",
    "상태": "status", "진행상태": "status",
    "결과": "result", "산출물": "result", "완료내용": "result", "처리결과": "result",
    "회신": "result",
}

_DOPI_TAG = re.compile(r"\[DOPI\s*[-–—]\s*DONE\]", re.I)
_BRIDGE_ID = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+){1,6}$")


def _normalize_label(label: str) -> str:
    return re.sub(r"[\s·・/,\-_:()]", "", (label or "").lower())


def bridge_parse(text: str) -> dict:
    """`dopi-bridge.cjs` 의 `parseMessage` 중 완료 회신에 해당하는 부분의 이식.

    JS 쪽 dry-run 을 이 환경에서 돌릴 수 없어(노드 없음), 브리지가 실제로 보는
    규칙 — 태그 위치, 필드 별칭표, 업무 ID 정규식, 필수 필드 — 을 같은 순서로
    옮겨 검사합니다. 규약 문구가 아니라 **파서**를 기준으로 삼는 것이 요점입니다.
    """
    tag = _DOPI_TAG.search(text)
    if tag is None:
        return {"ok": False, "errors": ["no_tag"], "fields": {}, "extras": []}
    after = text[tag.end():]
    title = (after.split("\n")[0] or "").lstrip(" :：-–—").strip()

    fields: dict[str, str] = {}
    extras: list[str] = []
    for raw in text.split("\n"):
        line = re.sub(r"^\s*(?:[•·▪◦]|[-–—*]+|\d+[.)])\s*", "", raw).replace("*", "").strip()
        if not line:
            continue
        match = re.match(r"^([^:：]{1,24})[:：]\s*(.*)$", line)
        key = _BRIDGE_ALIASES.get(_normalize_label(match.group(1))) if match else None
        if not key:
            extras.append(line)
            continue
        value = match.group(2).strip()
        if value:
            fields[key] = f"{fields[key]} {value}".strip() if key in fields else value

    errors: list[str] = []
    warnings: list[str] = []
    work_id = fields.get("id")
    if not work_id:
        errors.append("missing_id")
    else:
        parts = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]{1,63})\s*(.*)$", work_id)
        work_id = parts.group(1) if parts else work_id
        if not _BRIDGE_ID.match(work_id) or len(work_id) > 64:
            errors.append("invalid_id")
    if not fields.get("result"):
        errors.append("missing_result")
    status = fields.get("status")
    if status and not ledger_state_known(status):
        warnings.append("unknown_state")
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "id": work_id, "result": fields.get("result"), "status": status,
            "title": title, "fields": fields, "extras": extras}


# ── 입력 조립 ────────────────────────────────────────────────────────────────


def _msg(text: str, ts: str, **extra) -> dict:
    return {"type": "message", "channel": CHANNEL, "text": text, "ts": ts, **extra}


def _write_input(tmp_path, messages: list[dict], name: str = "slack.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"ok": True, "channel": CHANNEL, "messages": messages},
                               ensure_ascii=False), encoding="utf-8")
    return path


def _run(argv: list[str]) -> int:
    return cli.main(argv)


# ── 감지 ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    "[안건] 후쿠오카 료칸 캐리어 처리 방식 결정",
    "[DEBATE] 후쿠오카 날짜 확정",
    "[debate] 소문자 태그도 받습니다",
    "*[안건]* Slack 굵게 표식",
    "> [안건] 인용으로 시작",
    "<@U0A0PARKJ> [안건] 멘션이 앞에 붙음",
    "[안건]: 콜론이 붙은 표식",
    "[ 안건 ] 공백이 들어간 표식",
])
def test_agenda_tag_at_the_start_is_detected(text):
    agenda = parse_agenda(_msg(text, "1.1"), default_channel=CHANNEL)
    assert agenda is not None
    assert agenda.topic and "[" not in agenda.topic
    assert agenda.channel_id == CHANNEL
    assert agenda.thread_ts == "1.1"


@pytest.mark.parametrize("text", [
    "오늘 [안건] 정리했어요",          # 문장 중간
    "료칸 견적서 다시 보내드릴게요. [안건] 은 다음에",
    "[안건]",                          # 주제가 없음
    "[안건]   ",
    "",                                # 빈 메시지
    "[안건아님] 다른 태그",
])
def test_non_agenda_messages_are_ignored(text):
    assert parse_agenda(_msg(text, "1.2"), default_channel=CHANNEL) is None


def test_agenda_without_ts_is_rejected_loudly():
    """ts 가 없으면 중복 방지 키가 없습니다. 1회용으로 조용히 돌리면 매 실행마다
    같은 안건에 답장이 달립니다."""
    with pytest.raises(ConfigError) as exc:
        parse_agenda({"text": "[안건] ts 없는 안건", "channel": CHANNEL})
    assert "ts" in str(exc.value)


def test_collect_agendas_sorts_oldest_first_and_counts_the_rest():
    messages = [
        _msg("[안건] 두 번째", "1765224000.000200"),
        _msg("[안건] 첫 번째", "1765220400.000100"),
        _msg("그냥 대화", "1765224300.000300"),
        "문자열은 메시지가 아님",
    ]
    agendas, skipped = collect_agendas(messages, default_channel=CHANNEL)
    assert [a.topic for a in agendas] == ["첫 번째", "두 번째"]
    assert skipped == 2


def test_long_topic_is_clipped_for_the_prompt():
    agenda = parse_agenda(_msg("[안건] " + "가" * 900, "1.3"), default_channel=CHANNEL)
    assert agenda is not None
    assert len(agenda.topic) <= slack_bridge.MAX_TOPIC_CHARS
    assert agenda.topic.endswith("…")


def test_messages_from_payload_accepts_api_response_and_bare_list():
    one = {"text": "x", "ts": "1.1"}
    assert messages_from_payload({"ok": True, "messages": [one]}) == [one]
    assert messages_from_payload([one]) == [one]
    with pytest.raises(ConfigError):
        messages_from_payload({"ok": False, "error": "not_in_channel"})
    with pytest.raises(ConfigError):
        messages_from_payload({"nope": 1})


def test_example_sample_file_has_two_agendas_and_one_chatter():
    """저장소의 예제 파일이 README 의 시뮬레이션 그대로 돌아가는지."""
    messages = slack_bridge.load_messages(str(SAMPLE))
    agendas, skipped = collect_agendas(messages, default_channel=CHANNEL)
    assert len(agendas) == 2
    assert skipped == 1
    assert all(a.channel_id == CHANNEL for a in agendas)


# ── 중복 방지 장부 ───────────────────────────────────────────────────────────


def _agenda(ts: str = "1765220400.000100") -> Agenda:
    return Agenda(channel_id=CHANNEL, message_ts=ts, thread_ts=ts,
                  topic="안건", text="[안건] 안건")


def test_ledger_claims_once_then_reports_duplicate(tmp_path):
    ledger = SlackAgendaLedger(tmp_path / "a.db")
    try:
        assert ledger.reserve(_agenda()) == "claimed"
        assert ledger.reserve(_agenda()) == "in_flight"
        ledger.finish(_agenda(), debate_id="d_1", status=STATUS_DRY_RUN)
        assert ledger.reserve(_agenda()) == "duplicate"
        assert ledger.status_of(CHANNEL, "1765220400.000100") == STATUS_DRY_RUN
    finally:
        ledger.close()


def test_failed_agenda_is_retried_only_when_asked(tmp_path):
    ledger = SlackAgendaLedger(tmp_path / "b.db")
    try:
        ledger.reserve(_agenda())
        ledger.finish(_agenda(), debate_id="d_2", status=STATUS_FAILED, note="boom")
        assert ledger.reserve(_agenda()) == "failed_before"
        assert ledger.reserve(_agenda(), retry_failed=True) == "claimed"
    finally:
        ledger.close()


def test_ledger_is_keyed_by_channel_too(tmp_path):
    """다른 채널의 같은 ts 는 다른 안건입니다."""
    ledger = SlackAgendaLedger(tmp_path / "c.db")
    other = Agenda(channel_id="C_OTHER", message_ts="1765220400.000100",
                   thread_ts="x", topic="t", text="t")
    try:
        assert ledger.reserve(_agenda()) == "claimed"
        assert ledger.reserve(other) == "claimed"
    finally:
        ledger.close()


def test_ledger_creates_its_table_even_without_a_debate_record(tmp_path):
    path = tmp_path / "d.db"
    ledger = SlackAgendaLedger(path)
    ledger.close()
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "slack_agendas" in names


# ── 합의 실행 + 회신문 (fake, end-to-end) ───────────────────────────────────


def _run_sample(tmp_path, *extra: str, messages: list[dict] | None = None) -> int:
    messages = messages or slack_bridge.load_messages(str(SAMPLE))
    path = _write_input(tmp_path, messages)
    return _run(["slack-run", "--input", str(path), "--fake", "--fake-latency", "1",
                 "--rounds", "2", "--db", str(tmp_path / "debates.db"), *extra])


def test_dry_run_produces_thread_reply_and_records_it(tmp_path, capsys):
    code = _run_sample(tmp_path, "--max-agendas", "1")
    out = capsys.readouterr().out

    assert code == 0
    assert "[dry-run]" in out and "--post 로 실제 게시" in out
    assert "합의 도달" in out
    assert "*참가자별 표*" in out
    assert "`fake/gemini-3.6-flash`" in out      # 참가자별 모델 표시
    assert "처리 1건 · 실패 0건" in out

    ledger = SlackAgendaLedger(tmp_path / "debates.db")
    try:
        assert ledger.status_of(CHANNEL, "1765220400.000100") == STATUS_DRY_RUN
    finally:
        ledger.close()


def test_second_run_skips_already_answered_agenda(tmp_path, capsys):
    _run_sample(tmp_path, "--max-agendas", "1")
    capsys.readouterr()
    code = _run_sample(tmp_path, "--max-agendas", "1")
    out = capsys.readouterr().out

    assert code == 0
    assert "건너뜀 — 이미 처리한 안건입니다" in out
    assert "처리 0건" in out
    assert "[dry-run]" not in out


def test_max_agendas_cap_is_reported(tmp_path, capsys):
    _run_sample(tmp_path, "--max-agendas", "1")
    out = capsys.readouterr().out
    assert "남은 1건은 다음 실행에서" in out


def test_emit_dopi_done_block_parses_with_bridge_rules(tmp_path, capsys):
    code = _run_sample(tmp_path, "--max-agendas", "1", "--emit-dopi-done")
    out = capsys.readouterr().out

    assert code == 0
    start = out.index("[DOPI-DONE]")
    end = out.index("─" * 60, start)
    block = out[start:end].strip()
    parsed = bridge_parse(block)

    assert parsed["ok"], parsed["errors"]
    assert parsed["errors"] == [] and parsed["warnings"] == []
    assert parsed["id"].startswith("DEBATE-")
    assert re.match(r"^DEBATE-[0-9a-f]{6}$", parsed["id"])
    assert parsed["result"].startswith("「")
    assert "합의 도달" in parsed["result"]
    assert parsed["status"] == "잠정 산출물 · 증거 대조 대기"
    assert parsed["title"].startswith("AI Debate Room")
    # 증거 줄은 별칭표에 없어 extras 로 담기고 원장 패치에는 영향이 없습니다.
    assert any(line.startswith("증거:") for line in parsed["extras"])


def test_whole_message_parses_with_only_the_intended_fields(tmp_path, capsys):
    """사람용 요약이 섞인 **메시지 전체**를 브리지 규칙으로 읽어도, 원장 필드는
    우리가 쓴 네 줄뿐이어야 합니다. 이게 깨지면 원장 상태·결과가 합쳐집니다."""
    _run_sample(tmp_path, "--max-agendas", "1", "--emit-dopi-done")
    out = capsys.readouterr().out
    start = out.index("*[AI 합의 토론]")
    end = out.index("─" * 60, start)
    message = out[start:end].strip()

    parsed = bridge_parse(message)
    assert parsed["ok"], parsed["errors"]
    assert set(parsed["fields"]) == {"id", "status", "result"}
    assert parsed["status"] == "잠정 산출물 · 증거 대조 대기"


def test_human_lines_do_not_look_like_ledger_fields(tmp_path, capsys):
    """사람용 구역만 떼어 봐도 별칭 키로 읽히는 줄이 없어야 합니다."""
    _run_sample(tmp_path, "--max-agendas", "1", "--emit-dopi-done")
    out = capsys.readouterr().out
    start = out.index("*[AI 합의 토론]")
    block_at = out.index("[DOPI-DONE]", start)
    human = out[start:block_at].strip()

    assert ledger_field_keys_in(human) == []
    assert "• 합의문 —" in human          # 콜론이 아니라 줄표를 씁니다


def test_dopi_block_is_never_clipped(tmp_path, capsys):
    """길이 제한에 걸리면 사람용 요약을 줄이고, 블록은 온전히 남깁니다."""
    _run_sample(tmp_path, "--max-agendas", "1", "--emit-dopi-done")
    capsys.readouterr()

    import sqlite3

    conn = sqlite3.connect(tmp_path / "debates.db")
    try:
        debate_id = conn.execute("SELECT debate_id FROM slack_agendas").fetchone()[0]
    finally:
        conn.close()

    record = load_export(tmp_path / "debates.db", debate_id)
    text = build_reply_text(record, emit_dopi_done=True, max_chars=1200)
    block = text[text.index("[DOPI-DONE]"):]

    assert len(text) <= 1200
    assert "• 업무 ID:" in block and "• 결과:" in block and "• 상태:" in block
    assert "• 증거:" in block
    assert block == block.rstrip() and not block.endswith("…")
    assert bridge_parse(text)["ok"]
    assert MAX_TEXT_CHARS >= 1200


def test_dopi_task_id_is_validated_before_sending(tmp_path, capsys):
    code = _run_sample(tmp_path, "--max-agendas", "1", "--emit-dopi-done",
                       "--task-id", "잘못된 id!")
    err = capsys.readouterr().err
    assert code == 1
    assert "업무 ID 형식이 아닙니다" in err

    ledger = SlackAgendaLedger(tmp_path / "debates.db")
    try:
        assert ledger.status_of(CHANNEL, "1765220400.000100") == STATUS_FAILED
    finally:
        ledger.close()


def test_bad_option_fails_before_the_ledger_is_touched(tmp_path, capsys):
    """옵션 오타로 안건이 failed 가 되면, 고친 뒤 --retry-failed 로 전부 다시
    잡아야 합니다. 실행 전에 막습니다."""
    code = _run_sample(tmp_path, "--quorum", "0.3")
    err = capsys.readouterr().err

    assert code == 2
    assert "--quorum" in err
    assert not (tmp_path / "debates.db").exists()   # 장부조차 열지 않았습니다


def test_missing_channel_is_reported_per_agenda(tmp_path, capsys):
    messages = [{"text": "[안건] 채널 없는 안건", "ts": "1765220400.000100"}]
    path = tmp_path / "no-channel.json"
    path.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
    code = _run(["slack-run", "--input", str(path), "--fake", "--fake-latency", "1",
                 "--rounds", "2", "--db", str(tmp_path / "debates.db")])
    err = capsys.readouterr().err

    assert code == 1
    assert "채널 ID 가 없어" in err


# ── 게시 (--post) ────────────────────────────────────────────────────────────


def test_post_sends_thread_reply_through_chat_post_message(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        assert request.url.path.endswith("/chat.postMessage")
        return httpx.Response(200, json={"ok": True, "ts": "1765220500.000900"})

    def fake_web(token: str) -> SlackWeb:
        return SlackWeb(token, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(slack_bridge, "SlackWeb", fake_web)

    code = _run_sample(tmp_path, "--max-agendas", "1", "--post", "--emit-dopi-done")
    out = capsys.readouterr().out

    assert code == 0
    assert len(sent) == 1
    body = sent[0]
    assert body["channel"] == CHANNEL
    assert body["thread_ts"] == "1765220400.000100"   # 안건 메시지의 스레드
    assert body["mrkdwn"] is True and body["unfurl_links"] is False
    assert "[DOPI-DONE]" in body["text"]
    assert "합의 도달" in body["text"]
    assert bridge_parse(body["text"])["ok"]
    assert "게시했습니다" in out

    ledger = SlackAgendaLedger(tmp_path / "debates.db")
    try:
        assert ledger.status_of(CHANNEL, "1765220400.000100") == STATUS_POSTED
    finally:
        ledger.close()
    import sqlite3

    conn = sqlite3.connect(tmp_path / "debates.db")
    try:
        note = conn.execute("SELECT note FROM slack_agendas").fetchone()[0]
    finally:
        conn.close()
    assert note == "1765220500.000900"


def test_post_without_token_fails_before_calling_models(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    code = _run_sample(tmp_path, "--max-agendas", "1", "--post")
    err = capsys.readouterr().err

    assert code == 2
    assert "SLACK_BOT_TOKEN" in err


def test_slack_error_carries_an_actionable_hint():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "not_in_channel"})

    import asyncio

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(SlackError) as exc:
            asyncio.run(web.post(CHANNEL, "hi"))
    finally:
        asyncio.run(web.aclose())
    message = str(exc.value)
    assert "not_in_channel" in message
    assert "/invite" in message
    assert "xoxb-test" not in message          # 토큰이 메시지에 새지 않음


def test_channel_mode_reads_history_with_the_token(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers["authorization"] == "Bearer xoxb-test"
        payload = json.loads(request.content)
        assert payload["channel"] == CHANNEL and payload["limit"] == 10
        return httpx.Response(200, json={"ok": True, "messages": [
            {"text": "[안건] 채널에서 읽은 안건", "ts": "1765220400.000100"},
        ]})

    monkeypatch.setattr(
        slack_bridge, "SlackWeb",
        lambda token: SlackWeb(token, transport=httpx.MockTransport(handler)))

    code = _run(["slack-run", "--channel", CHANNEL, "--limit", "10", "--fake",
                 "--fake-latency", "1", "--rounds", "2",
                 "--db", str(tmp_path / "debates.db")])
    out = capsys.readouterr().out

    assert code == 0
    assert calls == ["/api/conversations.history"]
    assert "채널에서 읽은 안건" in out
    assert "처리 1건" in out


# ── Slack Web API 전송 형식 ──────────────────────────────────────────────────
# 2026-12-27 실측: `conversations.replies` 를 JSON POST 로 보내면 Slack 이
# invalid_arguments 로 거절해 dobi-briefing 스레드 답글이 누락됐다. GET + 쿼리
# 파라미터로 보내면 같은 인자(channel·ts·cursor·limit)가 그대로 통했다.


def test_slackweb_replies_uses_get_query_params_and_preserves_arguments():
    import asyncio

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "messages": [
            {"ts": "1796644574.860229", "thread_ts": "1796644574.860229", "text": "부모"},
            {"ts": "1796644574.860230", "thread_ts": "1796644574.860229", "text": "답글"},
        ]})

    async def run():
        web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
        try:
            return await web._call("conversations.replies", {
                "channel": CHANNEL, "ts": "1796644574.860229", "limit": 200, "cursor": "dXNlcjpVMEc=",
            })
        finally:
            await web.aclose()

    body = asyncio.run(run())
    assert body["ok"] is True and len(body["messages"]) == 2
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/api/conversations.replies"
    assert request.content == b""                              # 본문 없는 GET — JSON POST 가 아니다
    assert dict(request.url.params) == {
        "channel": CHANNEL, "ts": "1796644574.860229", "limit": "200", "cursor": "dXNlcjpVMEc=",
    }
    assert request.headers["authorization"] == "Bearer xoxb-test"


def test_slackweb_query_params_drop_none_and_encode_booleans():
    assert slack_bridge._query_params({
        "channel": CHANNEL, "ts": "1.1", "limit": 50, "cursor": None, "include_all_metadata": True,
    }) == {"channel": CHANNEL, "ts": "1.1", "limit": "50", "include_all_metadata": "true"}


def test_slackweb_keeps_json_post_for_history_and_post_message():
    """실제 워크스페이스에서 JSON POST 로 정상 동작이 확인된 메서드는 그대로 둔다."""
    import asyncio

    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/conversations.history"):
            return httpx.Response(200, json={"ok": True, "messages": [{"ts": "1.1", "text": "hi"}]})
        return httpx.Response(200, json={"ok": True, "ts": "1.2"})

    async def run():
        web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
        try:
            await web.history(CHANNEL, limit=10, oldest="1.0")
            await web.post(CHANNEL, "hi")
        finally:
            await web.aclose()

    asyncio.run(run())
    assert [(m, p) for m, p, _ in seen] == [
        ("POST", "/api/conversations.history"), ("POST", "/api/chat.postMessage"),
    ]
    assert json.loads(seen[0][2])["channel"] == CHANNEL and json.loads(seen[0][2])["limit"] == 10
    assert json.loads(seen[1][2])["text"] == "hi"


def test_slackweb_replies_get_retries_429_and_ratelimited_with_same_params():
    import asyncio

    sleeps: list[float] = []
    requests_seen: list[httpx.Request] = []
    responses = [
        httpx.Response(429, headers={"retry-after": "0.5"}, json={"ok": False, "error": "ratelimited"}),
        httpx.Response(200, json={"ok": False, "error": "ratelimited", "retry_after": 2}),
        httpx.Response(200, json={"ok": True, "messages": [{"ts": "1.2", "text": "답글"}]}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return responses.pop(0)

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    async def run():
        web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), sleep=fake_sleep)
        try:
            return await web._call("conversations.replies", {
                "channel": CHANNEL, "ts": "1.1", "limit": 200, "cursor": "c2",
            })
        finally:
            await web.aclose()

    body = asyncio.run(run())
    assert body["ok"] is True and sleeps == [0.5, 2.0]
    assert len(requests_seen) == 3
    assert all(r.method == "GET" and r.url.path == "/api/conversations.replies" for r in requests_seen)
    assert [dict(r.url.params) for r in requests_seen] == [
        {"channel": CHANNEL, "ts": "1.1", "limit": "200", "cursor": "c2"},
    ] * 3
    assert all(r.content == b"" for r in requests_seen)


def test_slackweb_replies_retry_after_over_cap_defers_without_resending():
    import asyncio

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"retry-after": "60"}, json={"ok": False, "error": "ratelimited"})

    async def fake_sleep(seconds):
        raise AssertionError("상한을 넘은 대기는 하지 않는다")

    async def run():
        web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler), max_retry_after_s=30, sleep=fake_sleep)
        try:
            await web._call("conversations.replies", {"channel": CHANNEL, "ts": "1.1", "limit": 200})
        finally:
            await web.aclose()

    with pytest.raises(SlackError, match="상한"):
        asyncio.run(run())
    assert attempts == 1


def test_slackweb_invalid_arguments_hint_mentions_transport_format():
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "invalid_arguments"})

    web = SlackWeb("xoxb-test", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(SlackError) as exc:
            asyncio.run(web._call("conversations.replies", {"channel": CHANNEL, "ts": "1.1"}))
    finally:
        asyncio.run(web.aclose())
    assert "invalid_arguments" in str(exc.value) and "GET/POST" in str(exc.value)
