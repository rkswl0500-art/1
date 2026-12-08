"""토론 기록 저장. stdlib sqlite3 만 씁니다.

재개(resume)는 지원하지 않습니다 — 사후 기록만 필요하다는 결정에 따라 체크포인트
없이 완료 시점에 한 번 씁니다. 그래서 스키마도 진행 상태가 아니라 결과를 담는
모양입니다.

`slack_agendas` 는 성격이 다릅니다 — 토론 결과가 아니라 **실행 장부**이고, 완료
시점이 아니라 시작 전에 씁니다(중복 실행 방지). 표 정의만 여기 두고 쓰기는
`slack_bridge.SlackAgendaLedger` 가 합니다.

**anon_label 매핑은 여기에만 있습니다.** 어느 라벨이 어느 모델인지는 참가자
테이블에 기록되지만 프롬프트에는 절대 들어가지 않습니다. judge_prompt 컬럼에
실제로 보낸 프롬프트를 그대로 넣어두는 것도 그 사실을 grep 으로 증명하기
위해서입니다.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from .cost import CostMeter
from .judge import FamilyNote, Verdict
from .models import DebateResult

#: `debate slack-run` 의 중복 방지 장부. `SlackAgendaLedger`(slack_bridge.py)가 같은
#: 표를 직접 쓰므로 정의를 여기 한 곳에 두고 둘 다 이 문자열을 씁니다 — 두 벌로
#: 나누면 한쪽만 고쳐져서 표 모양이 어긋납니다.
#:
#: `(channel_id, message_ts)` 가 기본키입니다. 토론을 시작하기 **전에**
#: `running` 으로 선점해야 같은 안건에 두 번 답하지 않습니다.
SLACK_AGENDA_SCHEMA = """
CREATE TABLE IF NOT EXISTS slack_agendas (
    channel_id TEXT NOT NULL, message_ts TEXT NOT NULL, debate_id TEXT,
    status TEXT NOT NULL, topic TEXT, note TEXT,
    created_at TEXT NOT NULL, updated_at TEXT,
    PRIMARY KEY (channel_id, message_ts)
);
CREATE INDEX IF NOT EXISTS idx_agendas_status ON slack_agendas(status, created_at);
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS debates (
    debate_id TEXT PRIMARY KEY, topic TEXT NOT NULL, status TEXT NOT NULL,
    rounds INTEGER NOT NULL, created_at TEXT NOT NULL,
    judge_model TEXT, judge_family TEXT, participant_families TEXT,
    judge_shares_family INTEGER, warnings TEXT
);
CREATE TABLE IF NOT EXISTS participants (
    debate_id TEXT NOT NULL, agent_id TEXT NOT NULL,
    anon_label TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
    persona TEXT, stance TEXT, dropped INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (debate_id, agent_id)
);
CREATE TABLE IF NOT EXISTS issues (
    debate_id TEXT NOT NULL, issue_id TEXT NOT NULL, title TEXT NOT NULL,
    PRIMARY KEY (debate_id, issue_id)
);
CREATE TABLE IF NOT EXISTS utterances (
    debate_id TEXT NOT NULL, round_no INTEGER NOT NULL, agent_id TEXT NOT NULL,
    content TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
    in_tok INTEGER, out_tok INTEGER, latency_ms INTEGER, cost_usd TEXT,
    finish_reason TEXT,
    PRIMARY KEY (debate_id, round_no, agent_id)
);
CREATE TABLE IF NOT EXISTS rounds (
    debate_id TEXT NOT NULL, round_no INTEGER NOT NULL,
    wall_ms INTEGER, sum_latency_ms INTEGER, waves INTEGER,
    ok_count INTEGER, failed_count INTEGER,
    PRIMARY KEY (debate_id, round_no)
);
CREATE TABLE IF NOT EXISTS llm_calls (
    call_id TEXT PRIMARY KEY, debate_id TEXT NOT NULL, purpose TEXT NOT NULL,
    agent_id TEXT, provider TEXT, model TEXT, round_no INTEGER,
    in_tok INTEGER, out_tok INTEGER, cost_usd TEXT, priced INTEGER,
    latency_ms INTEGER, attempts INTEGER, finish_reason TEXT,
    reasoning_effort TEXT
);
CREATE TABLE IF NOT EXISTS verdicts (
    debate_id TEXT PRIMARY KEY, judge_model TEXT, status TEXT,
    winner TEXT, margin TEXT, conclusion TEXT, dissent TEXT,
    rubric TEXT, per_issue TEXT, totals TEXT,
    prompt_tokens INTEGER, finish_reason TEXT, parse_attempts INTEGER,
    judge_prompt TEXT, raw TEXT
);
CREATE TABLE IF NOT EXISTS consensus (
    debate_id TEXT PRIMARY KEY, reached INTEGER NOT NULL, round_no INTEGER,
    summary TEXT, agreed_points TEXT, remaining_dissents TEXT,
    finisher TEXT, finisher_model TEXT, votes TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_debate ON llm_calls(debate_id, purpose);
""" + SLACK_AGENDA_SCHEMA


class Store(Protocol):
    def save(self, result: DebateResult, meter: CostMeter,
             verdict: Verdict | None, family: FamilyNote | None) -> None: ...


class SqliteStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()

    #: (테이블, 컬럼, 타입). `CREATE TABLE IF NOT EXISTS` 는 이미 있는 테이블에
    #: 컬럼을 더하지 않으므로, 기존 DB 에는 여기서 붙입니다. 옛 행은 NULL 로
    #: 남습니다 — reasoning_effort 가 NULL 이면 "보내지 않았음(모델 기본값)" 과
    #: 같은 뜻이라 그대로 맞습니다.
    _ADDED_COLUMNS = (("llm_calls", "reasoning_effort", "TEXT"),)

    def _migrate(self) -> None:
        for table, column, kind in self._ADDED_COLUMNS:
            have = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def save(self, result: DebateResult, meter: CostMeter,
             verdict: Verdict | None = None, family: FamilyNote | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        dropped = set(result.dropped)
        with self._conn:                      # 하나의 트랜잭션 — 부분 저장 방지
            self._conn.execute(
                "INSERT OR REPLACE INTO debates VALUES (?,?,?,?,?,?,?,?,?,?)",
                (result.debate_id, result.topic, result.status, len(result.rounds), now,
                 verdict.judge_model if verdict else None,
                 family.judge_family if family else None,
                 json.dumps(sorted(set(family.participant_families)), ensure_ascii=False)
                 if family else None,
                 int(family.shares_family) if family else None,
                 json.dumps(list(result.warnings), ensure_ascii=False)),
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO participants VALUES (?,?,?,?,?,?,?,?)",
                [(result.debate_id, s.id, s.label, s.provider, s.model,
                  s.persona, s.stance, int(s.id in dropped)) for s in result.participants],
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO issues VALUES (?,?,?)",
                [(result.debate_id, i.id, i.title) for i in result.issues],
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO rounds VALUES (?,?,?,?,?,?,?)",
                [(result.debate_id, r.round_no, r.wall_ms, r.sum_latency_ms,
                  r.waves, r.ok_count, r.failed_count) for r in result.rounds],
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO utterances VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(result.debate_id, u.round_no, u.agent_id, u.content, u.status, u.error,
                  u.usage.prompt_tokens, u.usage.completion_tokens, u.latency_ms,
                  str(u.cost_usd), u.finish_reason)
                 for r in result.rounds for u in r.utterances],
            )
            # 컬럼을 이름으로 적습니다. 마이그레이션으로 붙은 컬럼은 맨 뒤에 오므로
            # 위치로 쓰면 스키마 순서가 바뀌는 날 조용히 엉뚱한 칸에 들어갑니다.
            self._conn.executemany(
                "INSERT OR REPLACE INTO llm_calls (call_id, debate_id, purpose, agent_id,"
                " provider, model, round_no, in_tok, out_tok, cost_usd, priced,"
                " latency_ms, attempts, finish_reason, reasoning_effort)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(c.call_id, c.debate_id, c.purpose, c.agent_id, c.provider, c.model,
                  c.round_no, c.usage.prompt_tokens, c.usage.completion_tokens,
                  str(c.cost_usd), int(c.priced), c.latency_ms, c.attempts,
                  c.finish_reason, c.reasoning_effort) for c in meter.records],
            )
            if verdict is not None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO verdicts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (result.debate_id, verdict.judge_model, verdict.status,
                     verdict.winner, verdict.margin, verdict.conclusion, verdict.dissent,
                     json.dumps(verdict.rubric, ensure_ascii=False),
                     json.dumps([{"issue_id": s.issue_id, "scores": dict(s.scores),
                                  "reasoning": s.reasoning} for s in verdict.per_issue],
                                ensure_ascii=False),
                     json.dumps(verdict.totals(), ensure_ascii=False),
                     verdict.prompt_tokens, verdict.finish_reason, verdict.parse_attempts,
                     verdict.prompt_text, verdict.raw),
                )
            if result.consensus is not None:
                # 합의 모드는 verdict 가 없습니다. 같은 토론의 결과가 어느 표에
                # 들어가는지가 모드에 따라 다를 뿐, 읽는 쪽(export)은 둘 다 봅니다.
                c = result.consensus
                self._conn.execute(
                    "INSERT OR REPLACE INTO consensus VALUES (?,?,?,?,?,?,?,?,?)",
                    (result.debate_id, int(c.reached), c.round_no, c.summary,
                     json.dumps(list(c.agreed_points), ensure_ascii=False),
                     json.dumps(list(c.remaining_dissents), ensure_ascii=False),
                     c.finisher, c.finisher_model,
                     json.dumps([{"agent_id": v.agent_id, "label": v.label,
                                  "stance": v.stance, "proposal": v.proposal,
                                  "dissent": v.dissent} for v in c.votes],
                                ensure_ascii=False)),
                )

    def close(self) -> None:
        self._conn.close()
