"""합의 수렴 엔진 — 파서, 정족수, 조기 종료, 절충안 마감, 내보내기 연동.

여기서 지키려는 성질은 세 가지입니다.

  1. 합의는 **참가자가 쓴 표시**로만 인정합니다. 판단 블록을 쓰지 않은 모델이
     합의를 만들어 내면 안 됩니다(형식 위반을 동의로 세지 않음).
  2. 합의에 닿으면 **그 라운드에서 멈춥니다.** 이미 합의한 안을 다음 라운드에서
     서로 공격하게 만들지 않습니다.
  3. 합의에 닿지 못해도 라운드 상한에서 **절충안과 남은 이견**을 남기고 끝납니다.
     토론 기록을 잃지 않는 것이 여기서 지켜야 할 성질입니다.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from debate.agent import Agent, Anonymizer, Moderator
from debate.config import PricingTable
from debate.consensus import (
    ConsensusWriter,
    collect_votes,
    parse_consensus_block,
    synthesize_from_votes,
    tally_votes,
)
from debate.context import ContextBuilder
from debate.cost import CostMeter
from debate.engine import DebateEngine
from debate.export import load_export, render
from debate.models import (
    AgentSpec,
    Consensus,
    ConsensusCheck,
    ConsensusReached,
    ConsensusVote,
    DebateConfig,
    DebateResult,
    DebateState,
    Issue,
    RoundResult,
    Usage,
    Utterance,
)
from debate.provider import FakeBehavior, FakeProvider, MeteredProvider, RetryingProvider
from debate.storage import SqliteStore

PRICING = PricingTable({})


# ── 조립 도우미 ──────────────────────────────────────────────────────────────


def _spec(i: int, model: str) -> AgentSpec:
    return AgentSpec(
        id=f"p{i}", label=f"참가자 {chr(65 + i - 1)}",
        provider="fake", model=model, persona="토론자",
    )


async def _no_sleep(_: float) -> None:
    return None


def _agents(behaviors: dict[str, FakeBehavior], *, attempts: int = 3):
    fake = FakeProvider(behaviors)
    meter = CostMeter(PRICING, "d_test")
    shared = MeteredProvider(
        RetryingProvider(fake, attempts=attempts, sleep=_no_sleep), meter
    )
    specs = [_spec(i, m) for i, m in enumerate(behaviors, start=1)]
    return [Agent(s, shared, PRICING) for s in specs], specs, meter, shared


def _engine(agents, specs, *, sink=None, writer=None):
    anon = Anonymizer(specs)
    mod = Moderator(agents[0]._provider, specs[0].model)
    return DebateEngine(agents, ContextBuilder(anon), mod, anon,
                        sink=sink, consensus_writer=writer), anon


def _cfg(specs, **kw) -> DebateConfig:
    kw.setdefault("rounds", 5)
    return DebateConfig(debate_id="d_t", topic="원격근무는 생산성을 높이는가",
                        participants=tuple(specs), mode="consensus", **kw)


async def _collect(bucket: list, event) -> None:
    bucket.append(event)


# ── 판단 블록 파서 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text,stance,proposal", [
    ("[합의 판단] AGREE\n[합의안] 지표를 분리해 발표한다.\n[잔여 이견] 없음",
     "agree", "지표를 분리해 발표한다."),
    ("[합의 판단] COUNTER\n[합의안] 시범 기간이면 받아들인다.\n[잔여 이견] 비용 부담",
     "counter", "시범 기간이면 받아들인다."),
    ("[합의 판단]: 동의\n[합의안] 좋다", "agree", "좋다"),
    ("[합의 판단] 미동의\n[합의안] 아직 아니다", "counter", "아직 아니다"),
    ("[합의 판단] COUNTER\n[절충안] 절충안 문구", "counter", "절충안 문구"),
])
def test_parse_reads_the_marker_block(text, stance, proposal):
    parsed, got_proposal, _ = parse_consensus_block(text)
    assert parsed == stance
    assert got_proposal == proposal


def test_parse_returns_unknown_when_no_block_is_written():
    """형식 위반은 예외가 아니라 '판단 불명' 입니다. 토론을 죽일 이유는 없습니다."""
    assert parse_consensus_block("그냥 반박만 했습니다.") == ("unknown", "", "")


def test_parse_uses_the_last_block_when_the_model_revises_itself():
    text = ("[합의 판단] COUNTER\n[합의안] 안 된다\n\n"
            "[합의 판단] AGREE\n[합의안] 결국 받아들인다\n[잔여 이견] 없음")
    stance, proposal, _ = parse_consensus_block(text)
    assert (stance, proposal) == ("agree", "결국 받아들인다")


# ── 정족수 판정 ──────────────────────────────────────────────────────────────


def _votes(*stances: str) -> tuple[ConsensusVote, ...]:
    return tuple(
        ConsensusVote(agent_id=f"p{i}", label=f"참가자 {chr(65 + i - 1)}", stance=s)
        for i, s in enumerate(stances, start=1)
    )


def test_unanimity_needs_every_participant():
    assert tally_votes(1, _votes("agree", "agree")).reached
    assert not tally_votes(1, _votes("agree", "counter")).reached


def test_missing_marker_blocks_unanimity():
    """블록을 안 쓴 모델을 동의로 세면, 형식을 무시한 쪽이 합의를 만들어 냅니다."""
    tally = tally_votes(1, _votes("agree", "unknown"))
    assert tally.agree == 1 and tally.unknown == 1
    assert not tally.unanimous
    assert not tally.reached


def test_quorum_of_two_thirds_stops_with_one_dissent():
    tally = tally_votes(1, _votes("agree", "agree", "counter"), threshold=0.66)
    assert tally.needed == 2
    assert tally.reached
    assert not tally.unanimous


def test_threshold_is_clamped_into_zero_one():
    assert tally_votes(1, _votes("agree"), threshold=4.0).threshold == 1.0
    assert tally_votes(1, _votes("counter"), threshold=0.0).needed == 1
    assert not tally_votes(1, _votes("counter"), threshold=0.0).reached


# ── 조기 종료 ────────────────────────────────────────────────────────────────


async def test_unanimous_consensus_stops_early_and_skips_later_rounds():
    """R1 은 이견, R2 에 전원 동의 — rounds=5 지만 두 라운드에서 멈춥니다."""
    agents, specs, meter, shared = _agents({
        "m1": FakeBehavior(latency_ms=1),
        "m2": FakeBehavior(latency_ms=1),
        "m3": FakeBehavior(latency_ms=1),
    })
    events: list = []
    writer = ConsensusWriter(shared, "m1", finisher="moderator")
    engine, _ = _engine(agents, specs, sink=lambda e: _collect(events, e), writer=writer)

    result = await engine.run(_cfg(specs))

    assert len(result.rounds) == 2
    assert result.rounds[-1].round_no == 2
    assert result.consensus is not None
    assert result.consensus.reached
    assert result.consensus.round_no == 2
    assert result.consensus.summary
    # 참가자가 쓴 합의안이 결과에 남습니다.
    assert result.consensus.agreed_points
    checks = [e for e in events if isinstance(e, ConsensusCheck)]
    assert [c.tally.round_no for c in checks] == [1, 2]
    assert [c.tally.agree for c in checks] == [0, 3]
    assert len([e for e in events if isinstance(e, ConsensusReached)]) == 1
    # 합의문 호출은 토론 전체에 한 번입니다(라운드마다 부르지 않음).
    assert [r.purpose for r in meter.records].count("consensus") == 1


async def test_no_consensus_runs_every_round_and_closes_with_a_compromise():
    agents, specs, meter, shared = _agents({
        "m1": FakeBehavior(latency_ms=1, consensus="counter"),
        "m2": FakeBehavior(latency_ms=1, consensus="counter"),
    })
    engine, _ = _engine(
        agents, specs, writer=ConsensusWriter(shared, "m1", finisher="moderator"))

    result = await engine.run(_cfg(specs, rounds=3))

    assert len(result.rounds) == 3
    assert result.consensus is not None
    assert not result.consensus.reached
    assert result.consensus.round_no == 3
    assert result.consensus.summary
    assert result.consensus.remaining_dissents      # 남은 이견이 남아야 합니다
    assert result.consensus.finisher == "moderator"
    assert [r.purpose for r in meter.records].count("consensus") == 1
    assert result.status == "completed"


async def test_one_unmarked_participant_keeps_the_debate_going():
    """한 명이 형식을 안 지키면 만장일치가 아닙니다 — 조기 종료하지 않습니다."""
    agents, specs, _, shared = _agents({
        "m1": FakeBehavior(latency_ms=1, consensus="agree"),
        "m2": FakeBehavior(latency_ms=1, consensus="unknown"),
    })
    engine, _ = _engine(
        agents, specs, writer=ConsensusWriter(shared, "m1", finisher="moderator"))

    result = await engine.run(_cfg(specs, rounds=2))

    assert len(result.rounds) == 2
    assert not result.consensus.reached


async def test_consensus_event_payloads_are_structured_for_sse():
    from debate.session import event_to_dict

    tally = tally_votes(2, _votes("agree", "agree"))
    payload = event_to_dict(ConsensusCheck(tally))
    assert payload["type"] == "consensus_check"
    assert (payload["agree"], payload["total"], payload["reached"]) == (2, 2, True)
    assert payload["votes"][0]["label"] == "참가자 A"

    reached = event_to_dict(ConsensusReached(Consensus(
        reached=True, round_no=2, summary="합의", finisher="moderator")))
    assert reached["type"] == "consensus_reached"
    assert reached["summary"] == "합의"
    assert reached["votes"] == []


# ── 프롬프트 ─────────────────────────────────────────────────────────────────


def test_consensus_context_asks_for_the_marker_block_not_rebuttal():
    """대립 모드 문구를 그대로 쓰면 합의 모드 참가자가 반박만 하고 끝납니다."""
    specs = [_spec(1, "m1"), _spec(2, "m2")]
    builder = ContextBuilder(Anonymizer(specs))
    state = DebateState(topic="주제", round_no=2, mode="consensus")

    rendered = "\n".join(m.content for m in builder.build_for(specs[0], state).render())

    assert "[합의 판단] AGREE 또는 COUNTER" in rendered
    assert "[잔여 이견]" in rendered
    assert "이 라운드의 목적은 **합의**" in rendered
    assert "이 라운드의 목적은 **반박**" not in rendered


def test_adversarial_context_keeps_the_rebuttal_instruction():
    specs = [_spec(1, "m1"), _spec(2, "m2")]
    builder = ContextBuilder(Anonymizer(specs))
    state = DebateState(topic="주제", round_no=2)

    rendered = "\n".join(m.content for m in builder.build_for(specs[0], state).render())

    assert "이 라운드의 목적은 **반박**" in rendered
    assert "[합의 판단]" not in rendered


# ── 실패 경로 ────────────────────────────────────────────────────────────────


class _BrokenWriter:
    async def finish(self, **kwargs):
        raise RuntimeError("429 rate limited")


async def test_writer_failure_falls_back_to_the_votes_without_losing_the_debate():
    """합의문 호출이 429 로 죽어도 토론 결과는 남아야 합니다."""
    agents, specs, _, _ = _agents({
        "m1": FakeBehavior(latency_ms=1),
        "m2": FakeBehavior(latency_ms=1),
    })
    engine, _ = _engine(agents, specs, writer=_BrokenWriter())

    result = await engine.run(_cfg(specs))

    assert result.consensus is not None
    assert result.consensus.reached
    assert result.consensus.finisher == "votes"
    assert result.consensus.summary
    assert any("합의문 작성 실패" in w for w in result.warnings)


async def test_no_writer_still_produces_a_deterministic_consensus():
    agents, specs, _, _ = _agents({
        "m1": FakeBehavior(latency_ms=1, consensus="agree"),
        "m2": FakeBehavior(latency_ms=1, consensus="agree"),
    })
    engine, _ = _engine(agents, specs, writer=None)

    result = await engine.run(_cfg(specs))

    assert result.consensus.reached
    assert len(result.rounds) == 1
    assert result.consensus.finisher == "votes"
    assert result.consensus.agreed_points


def test_synthesize_from_votes_ignores_the_empty_dissent_marker():
    consensus = synthesize_from_votes(
        topic="t", reached=True, round_no=2,
        votes=(ConsensusVote("p1", "참가자 A", "agree", "A안", "없음"),),
    )
    assert consensus.remaining_dissents == ()
    assert consensus.agreed_points == ("A안",)


def test_collect_votes_skips_failed_utterances():
    result = RoundResult(
        round_no=1,
        utterances=(
            Utterance("p1", 1, "[합의 판단] AGREE\n[합의안] 좋다", Usage(1, 1), 1, Decimal(0)),
            Utterance("p2", 1, "", Usage(0, 0), 0, Decimal(0), status="failed",
                      error="boom"),
        ),
        wall_ms=1, sum_latency_ms=1, waves=1,
    )
    votes = collect_votes(result, lambda agent_id: {"p1": "참가자 A"}.get(agent_id, agent_id))
    assert [v.label for v in votes] == ["참가자 A"]


# ── 저장·내보내기 연동 ───────────────────────────────────────────────────────


def _consensus_result(debate_id: str = "d_c0ns01") -> tuple:
    specs = (_spec(1, "m1"), _spec(2, "m2"))
    utterance = Utterance(
        "p1", 2, "[합의 판단] AGREE\n[합의안] 지표를 나눠 발표한다.\n[잔여 이견] 없음",
        Usage(10, 20), 5, Decimal(0), finish_reason="stop")
    result = DebateResult(
        debate_id=debate_id, topic="원격근무는 생산성을 높이는가",
        participants=specs,
        rounds=(RoundResult(2, (utterance,), 5, 5, 1),),
        consensus=Consensus(
            reached=True, round_no=2,
            summary="참가자 전원이 지표를 나눠 발표하는 안에 합의했습니다.",
            agreed_points=("지표를 나눠 발표한다.",),
            remaining_dissents=(),
            finisher="judge", finisher_model="judge-model",
            votes=(ConsensusVote("p1", "참가자 A", "agree", "지표를 나눠 발표한다."),
                   ConsensusVote("p2", "참가자 B", "agree", "지표를 나눠 발표한다.")),
        ),
        issues=(Issue("i1", "생산성 측정 지표"),),
    )
    return result, CostMeter(PRICING, debate_id)


def test_consensus_survives_storage_and_reaches_every_export_format(tmp_path):
    result, meter = _consensus_result()
    path = tmp_path / "debates.db"
    store = SqliteStore(path)
    try:
        store.save(result, meter)
    finally:
        store.close()

    record = load_export(path, result.debate_id)

    assert record.consensus is not None
    assert record.consensus.reached
    assert record.consensus.round_no == 2
    assert record.consensus.finisher == "judge"
    assert record.consensus.votes_agree == 2

    markdown = render(record, "md")
    assert "## 합의 결과" in markdown
    assert "합의 도달" in markdown
    assert "지표를 나눠 발표한다." in markdown
    assert "심판 판정이 저장되지 않았습니다" not in markdown

    done = render(record, "dopi-done")
    assert done.startswith("[DOPI-DONE]")
    assert "합의 도달" in done
    assert "최대 R" not in done

    payload = json.loads(render(record, "json"))
    assert payload["consensus"]["reached"] is True
    assert payload["consensus"]["agreed_points"] == ["지표를 나눠 발표한다."]
    assert payload["consensus"]["consensus_summary"] == payload["consensus"]["summary"]
    assert payload["verdict"] is None


def test_dopi_done_reports_an_unreached_consensus_as_a_compromise(tmp_path):
    result, meter = _consensus_result("d_c0ns02")
    result = DebateResult(
        debate_id=result.debate_id, topic=result.topic,
        participants=result.participants, rounds=result.rounds,
        consensus=Consensus(
            reached=False, round_no=3,
            summary="시범 기간을 두는 절충안으로 마감합니다.",
            agreed_points=("시범 기간 6개월",),
            remaining_dissents=("비용 부담 주체가 정해지지 않았다.",),
            finisher="moderator", finisher_model="m1",
            votes=(ConsensusVote("p1", "참가자 A", "counter", "", "비용 부담"),
                   ConsensusVote("p2", "참가자 B", "counter", "", "비용 부담")),
        ),
    )
    path = tmp_path / "debates.db"
    store = SqliteStore(path)
    try:
        store.save(result, meter)
    finally:
        store.close()

    record = load_export(path, result.debate_id)
    done = render(record, "dopi-done")

    assert "미합의" in done
    assert "최종 절충안" in done
    assert "시범 기간을 두는 절충안" in done


def test_old_databases_without_the_consensus_table_still_export(tmp_path):
    """합의 표는 나중에 생겼습니다. 예전 DB 를 열었다고 내보내기가 죽으면 안 됩니다."""
    import re
    import sqlite3

    from debate.storage import _SCHEMA

    path = tmp_path / "old.db"
    # 합의 표 없이 스키마를 만듭니다(합의 기능 이전 DB 를 흉내).
    legacy = re.sub(r"CREATE TABLE IF NOT EXISTS consensus \(.*?\);", "", _SCHEMA,
                    flags=re.S)
    assert "consensus" not in legacy
    conn = sqlite3.connect(path)
    try:
        conn.executescript(legacy)
        conn.execute(
            "INSERT INTO debates VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("d_old001", "주제", "completed", 1, "2026-12-09T00:00:00+00:00",
             None, None, None, None, "[]"))
        conn.commit()
    finally:
        conn.close()

    record = load_export(path, "d_old001")
    assert record.consensus is None
    assert "## 합의 결과" not in render(record, "md")


# ── API 경로 — 합의 모드가 실제로 SSE 이벤트까지 흐르는가 ───────────────────


async def test_api_session_runs_consensus_mode_and_persists_it(tmp_path, monkeypatch):
    from debate import api

    db = tmp_path / "debates.db"
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    api._SESSIONS.clear()

    created = await api.create(api.CreateDebate(
        topic="원격근무는 팀 생산성을 높이는가",
        participants=[api.Participant(provider="fake", model="fake-a"),
                      api.Participant(provider="fake", model="fake-b")],
        rounds=4, use_fake=True, mode="consensus", consensus_quorum=1.0,
        fake_latency_ms={"fake-a": 1, "fake-b": 1},
        gate_timeout_s=0,
    ))
    assert created["mode"] == "consensus"

    session = api._SESSIONS[created["debate_id"]]
    assert session.config.mode == "consensus"
    await session.run()

    types = [e["type"] for e in session.events]
    assert types.count("consensus_check") >= 1
    assert "consensus_reached" in types
    assert "verdict" not in types                      # 합의 모드는 채점하지 않습니다
    assert session.result is not None and session.result.consensus is not None
    assert session.result.consensus.reached
    assert len(session.result.rounds) == 2             # R2 에서 조기 종료

    record = load_export(db, created["debate_id"])
    assert record.consensus is not None and record.consensus.reached
    assert "## 합의 결과" in render(record, "md")


async def test_api_adversarial_mode_still_scores_with_the_judge(tmp_path, monkeypatch):
    """기본값(대립)은 그대로여야 합니다 — 합의 모드가 기존 경로를 바꾸면 안 됩니다."""
    from debate import api

    monkeypatch.setenv("DEBATE_DB_PATH", str(tmp_path / "d.db"))
    api._SESSIONS.clear()
    created = await api.create(api.CreateDebate(
        topic="주제",
        participants=[api.Participant(provider="fake", model="fake-a"),
                      api.Participant(provider="fake", model="fake-b")],
        rounds=1, use_fake=True, judge="fake/fake-judge",
        fake_latency_ms={"fake-a": 1, "fake-b": 1}, gate_timeout_s=0,
    ))
    session = api._SESSIONS[created["debate_id"]]
    await session.run()

    assert session.config.mode == "adversarial"
    assert session.verdict is not None
    assert session.result is not None and session.result.consensus is None
    assert "verdict" in [e["type"] for e in session.events]
