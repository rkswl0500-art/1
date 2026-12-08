"""토론 기록 내보내기 — 저장된 SQLite 기록을 md / dopi-done / json 으로.

`storage.py` 는 쓰기만 합니다(완료 시점에 한 번). 여기서는 **읽기 전용**으로 열어
이미 끝난 토론을 (1) 사람이 읽는 마크다운, (2) DOBBY OS 의
`dobby-os/dopi-bridge.cjs` 가 파싱하는 `[DOPI-DONE]` 블록, (3) 구조화 JSON 으로
바꿉니다. DB 를 고치지 않으므로 `mode=ro` 로 엽니다 — 내보내기가 기록을 바꾸는
경로가 아예 없어야 합니다.

`dopi-done` 형식은 **브리지의 실제 파서**가 기준입니다(README 규약이 아니라 코드):

  - `[DOPI-DONE]` 이 메시지에서 가장 먼저 나오는 태그여야 합니다. 그래서 태그를
    맨 앞에 두고, 본문에 다른 태그가 섞여도 첫 태그가 이깁니다.
  - 완료 회신의 필수 필드는 **업무 ID · 결과** 둘뿐입니다. `상태:` 는 선택이고
    없으면 브리지가 `잠정 산출물 · 증거 대조 대기` 를 씁니다.
  - 필드 이름은 브리지의 별칭표(`FIELD_ALIASES`)로 정규화됩니다. 그래서
    `• 결과 요약:` 이 아니라 `• 결과:` 를 씁니다 — `결과 요약` 은 별칭표에 없어
    `missing_result` 로 **무효**가 됩니다(`결과`/`산출물`/`완료내용`/`회신` 만
    인정). 사람에게 보이는 라벨을 규약 문구에 맞추려다 원장에 못 쓰는 메시지를
    만드는 쪽이 더 나쁜 실패입니다.
  - `• 증거:` 는 별칭표에 없는 줄이라 브리지가 `extras` 로 담고 무시합니다.
    사람이 읽는 근거 표시로는 남기고, 원장 패치에는 영향이 없습니다.
  - 업무 ID 는 `^[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+){1,6}$` (최대 64자)
    여야 합니다. 아니면 브리지가 `invalid_id` 로 거부하므로 **보내기 전에**
    여기서 막습니다.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

KST = timezone(timedelta(hours=9))

EXPORT_FORMATS = ("md", "dopi-done", "json")

#: 브리지가 완료 회신에 요구하는 업무 ID 형식. `dopi-bridge.cjs` 의 검증과 같습니다.
DOPI_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+){1,6}$")
DOPI_ID_MAX = 64

#: `--status` 기본값. 브리지의 DEFAULT_DONE_STATE 와 같은 문구입니다.
DEFAULT_DONE_STATUS = "잠정 산출물 · 증거 대조 대기"

#: 원장 상태 어휘(`ledger.gs` stateStage). 브리지는 모르는 상태를 **경고만** 하고
#: 통과시키므로, 여기서도 막지 않고 알려만 줍니다.
_STATE_STAGES = (
    re.compile(r"^(예정|대기|미착수|신규|접수\s*전)(\s|$|·)"),
    re.compile(r"^(진행\s*중?|진행|착수|처리\s*중)(\s|$|·)"),
    re.compile(r"(잠정|검수\s*수용|증거\s*대조|인증\s*대기)"),
    re.compile(r"(완료|종결)"),
)


class ExportError(Exception):
    """내보낼 수 없음. 사용자에게 그대로 보여줄 수 있는 문장을 담습니다."""

    def __init__(self, message: str, *, code: str = "export_error") -> None:
        super().__init__(message)
        self.code = code


def ledger_state_known(value: str | None) -> bool:
    """원장 상태 어휘에 있는 값인가. `미완료` 는 서열 밖(null)입니다."""
    text = " ".join(str(value or "").split())
    if not text:
        return False
    if "미완료" in text:
        return False
    return any(pattern.search(text) for pattern in _STATE_STAGES)


# ── 읽기 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ExportParticipant:
    agent_id: str
    label: str
    provider: str
    model: str
    persona: str
    stance: str | None
    dropped: bool

    @property
    def shown_model(self) -> str:
        """내보내기는 사람이 읽는 문서라 라벨↔모델 대응을 드러냅니다.

        익명성은 **Judge 와 다른 참가자**에게만 필요한 것이고, 이 파일은 이미
        끝난 토론을 사용자가 다시 읽는 기록입니다.
        """
        return f"{self.provider}/{self.model}" if self.provider else self.model


@dataclass(frozen=True, slots=True)
class ExportUtterance:
    round_no: int
    agent_id: str
    status: str
    content: str
    finish_reason: str | None
    error: str | None
    cost_usd: Decimal

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


@dataclass(frozen=True, slots=True)
class ExportRound:
    round_no: int
    wall_ms: int
    sum_latency_ms: int
    waves: int
    ok_count: int
    failed_count: int


@dataclass(frozen=True, slots=True)
class ExportIssueScore:
    issue_id: str
    scores: dict[str, int]
    reasoning: str


@dataclass(frozen=True, slots=True)
class ExportVerdict:
    status: str
    judge_model: str
    winner: str | None
    margin: str | None
    conclusion: str
    dissent: str
    rubric: dict[str, dict[str, int]]
    per_issue: tuple[ExportIssueScore, ...]
    totals: dict[str, int]
    finish_reason: str | None
    parse_attempts: int

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


@dataclass(frozen=True, slots=True)
class ExportConsensusVote:
    agent_id: str
    label: str
    stance: str
    proposal: str
    dissent: str


@dataclass(frozen=True, slots=True)
class ExportConsensus:
    """합의 모드의 결과. `reached=False` 면 summary 는 최종 절충안입니다."""

    reached: bool
    round_no: int
    summary: str
    agreed_points: tuple[str, ...]
    remaining_dissents: tuple[str, ...]
    finisher: str
    finisher_model: str
    votes: tuple[ExportConsensusVote, ...]

    @property
    def votes_agree(self) -> int:
        return sum(1 for v in self.votes if v.stance == "agree")

    @property
    def consensus_summary(self) -> str:
        """합의안/절충안 본문. json 내보내기에서 인계용 이름으로도 나갑니다."""
        return self.summary

    @property
    def votes_counter(self) -> int:
        return sum(1 for v in self.votes if v.stance == "counter")

    @property
    def votes_unknown(self) -> int:
        return sum(1 for v in self.votes if v.stance == "unknown")


@dataclass(frozen=True, slots=True)
class ExportCost:
    calls: int
    prompt_tokens: int
    completion_tokens: int
    total_usd: Decimal
    unpriced_calls: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True, slots=True)
class DebateExport:
    debate_id: str
    topic: str
    status: str
    rounds: int
    created_at: str
    participants: tuple[ExportParticipant, ...]
    issues: tuple[tuple[str, str], ...]
    round_metrics: tuple[ExportRound, ...]
    utterances: tuple[ExportUtterance, ...]
    verdict: ExportVerdict | None
    cost: ExportCost
    warnings: tuple[str, ...]
    consensus: ExportConsensus | None = None
    judge_family: str | None = None
    judge_shares_family: bool | None = None

    # ── 조회 도우미 ─────────────────────────────────────────────────────
    def label_of(self, agent_id: str) -> str:
        for p in self.participants:
            if p.agent_id == agent_id:
                return p.label
        return agent_id

    def participant(self, agent_id: str) -> ExportParticipant | None:
        for p in self.participants:
            if p.agent_id == agent_id:
                return p
        return None

    def texts_for(self, agent_id: str) -> list[ExportUtterance]:
        return sorted(
            (u for u in self.utterances
             if u.agent_id == agent_id and u.status == "ok" and u.content.strip()),
            key=lambda u: u.round_no,
        )

    def issue_title(self, issue_id: str) -> str:
        for iid, title in self.issues:
            if iid == issue_id:
                return title
        return issue_id

    @property
    def created_kst(self) -> str:
        return _kst_label(self.created_at)


def _kst_label(raw: str) -> str:
    try:
        moment = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return raw or "미상"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def _decimal(raw: Any) -> Decimal:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


def _json_or(default: Any, raw: Any) -> Any:
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _connect_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(path.as_posix())}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_export(db_path: Path | str, debate_id: str) -> DebateExport:
    """저장된 토론 1건을 읽습니다. DB 를 쓰지 않습니다(`mode=ro`)."""
    path = Path(db_path)
    if not path.is_file():
        raise ExportError(
            f"기록 DB 가 없습니다: {path} — 먼저 토론을 실행하세요 "
            "(DEBATE_DB_PATH 로 위치를 바꿀 수 있습니다)", code="db_missing")

    try:
        conn = _connect_ro(path)
    except sqlite3.Error as exc:                      # pragma: no cover - 방어
        raise ExportError(f"기록 DB 를 열 수 없습니다: {path} ({exc})",
                          code="db_unreadable") from exc

    try:
        try:
            row = conn.execute(
                "SELECT * FROM debates WHERE debate_id = ?", (debate_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise ExportError(
                f"기록 DB 스키마가 아닙니다: {path} ({exc})", code="db_schema") from exc
        if row is None:
            known = [r[0] for r in conn.execute(
                "SELECT debate_id FROM debates ORDER BY created_at DESC LIMIT 5")]
            hint = f" 최근 기록: {', '.join(known)}" if known else ""
            raise ExportError(
                f"토론 {debate_id!r} 이 기록에 없습니다.{hint}", code="debate_not_found")

        participants = tuple(
            ExportParticipant(
                agent_id=r["agent_id"], label=r["anon_label"],
                provider=r["provider"] or "", model=r["model"] or "",
                persona=r["persona"] or "", stance=r["stance"],
                dropped=bool(r["dropped"]),
            )
            for r in conn.execute(
                "SELECT * FROM participants WHERE debate_id = ? ORDER BY agent_id",
                (debate_id,))
        )
        issues = tuple(
            (r["issue_id"], r["title"])
            for r in conn.execute(
                "SELECT issue_id, title FROM issues WHERE debate_id = ? ORDER BY rowid",
                (debate_id,))
        )
        round_metrics = tuple(
            ExportRound(round_no=r["round_no"], wall_ms=r["wall_ms"] or 0,
                        sum_latency_ms=r["sum_latency_ms"] or 0, waves=r["waves"] or 0,
                        ok_count=r["ok_count"] or 0, failed_count=r["failed_count"] or 0)
            for r in conn.execute(
                "SELECT * FROM rounds WHERE debate_id = ? ORDER BY round_no", (debate_id,))
        )
        utterances = tuple(
            ExportUtterance(
                round_no=r["round_no"], agent_id=r["agent_id"], status=r["status"],
                content=r["content"] or "", finish_reason=r["finish_reason"],
                error=r["error"], cost_usd=_decimal(r["cost_usd"]),
            )
            for r in conn.execute(
                "SELECT * FROM utterances WHERE debate_id = ? ORDER BY round_no, agent_id",
                (debate_id,))
        )
        verdict = _load_verdict(conn, debate_id)
        consensus = _load_consensus(conn, debate_id)
        cost = _load_cost(conn, debate_id)
    finally:
        conn.close()

    return DebateExport(
        debate_id=row["debate_id"],
        topic=row["topic"],
        status=row["status"],
        rounds=row["rounds"] or len(round_metrics),
        created_at=row["created_at"] or "",
        participants=participants,
        issues=issues,
        round_metrics=round_metrics,
        utterances=utterances,
        verdict=verdict,
        cost=cost,
        warnings=tuple(_json_or([], row["warnings"])),
        consensus=consensus,
        judge_family=row["judge_family"],
        judge_shares_family=(None if row["judge_shares_family"] is None
                             else bool(row["judge_shares_family"])),
    )


def _load_consensus(conn: sqlite3.Connection, debate_id: str) -> ExportConsensus | None:
    """합의 표는 나중에 생겼습니다. 예전 DB 에는 테이블이 없으므로 그때는 None."""
    try:
        row = conn.execute(
            "SELECT * FROM consensus WHERE debate_id = ?", (debate_id,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    votes = tuple(
        ExportConsensusVote(
            agent_id=str(v.get("agent_id", "")),
            label=str(v.get("label", "")),
            stance=str(v.get("stance", "unknown")),
            proposal=str(v.get("proposal") or ""),
            dissent=str(v.get("dissent") or ""),
        )
        for v in _json_or([], row["votes"]) if isinstance(v, Mapping)
    )
    return ExportConsensus(
        reached=bool(row["reached"]),
        round_no=int(row["round_no"] or 0),
        summary=row["summary"] or "",
        agreed_points=tuple(str(x) for x in _json_or([], row["agreed_points"])),
        remaining_dissents=tuple(str(x) for x in _json_or([], row["remaining_dissents"])),
        finisher=row["finisher"] or "",
        finisher_model=row["finisher_model"] or "",
        votes=votes,
    )


def _load_verdict(conn: sqlite3.Connection, debate_id: str) -> ExportVerdict | None:
    row = conn.execute(
        "SELECT * FROM verdicts WHERE debate_id = ?", (debate_id,)).fetchone()
    if row is None:
        return None
    raw_per_issue = _json_or([], row["per_issue"])
    per_issue = tuple(
        ExportIssueScore(
            issue_id=str(item.get("issue_id", "")),
            scores={str(k): int(v) for k, v in (item.get("scores") or {}).items()},
            reasoning=str(item.get("reasoning") or ""),
        )
        for item in raw_per_issue if isinstance(item, Mapping)
    )
    rubric = {
        str(label): {str(k): int(v) for k, v in (scores or {}).items()}
        for label, scores in (_json_or({}, row["rubric"]) or {}).items()
    }
    totals = {str(k): int(v) for k, v in (_json_or({}, row["totals"]) or {}).items()}
    if not totals:
        totals = {label: sum(scores.values()) for label, scores in rubric.items()}
    return ExportVerdict(
        status=row["status"] or "unparsed",
        judge_model=row["judge_model"] or "",
        winner=row["winner"],
        margin=row["margin"],
        conclusion=row["conclusion"] or "",
        dissent=row["dissent"] or "",
        rubric=rubric,
        per_issue=per_issue,
        totals=totals,
        finish_reason=row["finish_reason"],
        parse_attempts=row["parse_attempts"] or 1,
    )


def _load_cost(conn: sqlite3.Connection, debate_id: str) -> ExportCost:
    rows = list(conn.execute(
        "SELECT in_tok, out_tok, cost_usd, priced FROM llm_calls WHERE debate_id = ?",
        (debate_id,)))
    return ExportCost(
        calls=len(rows),
        prompt_tokens=sum(int(r["in_tok"] or 0) for r in rows),
        completion_tokens=sum(int(r["out_tok"] or 0) for r in rows),
        total_usd=sum((_decimal(r["cost_usd"]) for r in rows), Decimal(0)),
        unpriced_calls=sum(1 for r in rows if not r["priced"]),
    )


# ── 공통 표기 ────────────────────────────────────────────────────────────────


def default_task_id(record: DebateExport) -> str:
    """`d_ab12cd` → `DEBATE-ab12cd`. 대화 ID 를 업무 ID 로 그대로 쓸 수 있게."""
    tail = record.debate_id
    for prefix in ("d_", "d-", "D_"):
        if tail.startswith(prefix):
            tail = tail[len(prefix):]
            break
    candidate = f"DEBATE-{tail}"
    return candidate if DOPI_ID_RE.match(candidate) and len(candidate) <= DOPI_ID_MAX \
        else f"DEBATE-{record.debate_id}"


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def _clip(text: str, limit: int) -> str:
    flat = _one_line(text)
    if len(flat) <= limit:
        return flat
    return flat[: max(0, limit - 1)].rstrip() + "…"


def _cell(value: Any) -> str:
    """마크다운 표 셀. `|` 와 개행이 표를 깨뜨립니다."""
    return _one_line(str(value)).replace("|", "\\|") or "—"


def _winner_label(record: DebateExport) -> str:
    verdict = record.verdict
    if verdict is None or not verdict.ok:
        return "판정 없음"
    return verdict.winner or "무승부"


def _margin_label(record: DebateExport) -> str:
    verdict = record.verdict
    if verdict is None or not verdict.ok:
        return ""
    return verdict.margin or ""


# ── 마크다운 ─────────────────────────────────────────────────────────────────


def render_markdown(record: DebateExport) -> str:
    verdict = record.verdict
    out: list[str] = [f"# {_one_line(record.topic)}", ""]
    out.append(f"> AI Debate Room 토론 기록 · `{record.debate_id}`")
    out.append("")

    out += [
        "| 항목 | 값 |",
        "| --- | --- |",
        f"| 토론 ID | `{record.debate_id}` |",
        f"| 주제 | {_cell(record.topic)} |",
        f"| 상태 | {_cell(record.status)} |",
        f"| 라운드 | {record.rounds} |",
        f"| 생성 (KST) | {_cell(record.created_kst)} |",
        f"| 판정 | {_verdict_line(record)} |",
        f"| 비용 | ${record.cost.total_usd.quantize(Decimal('0.0001'))} · "
        f"호출 {record.cost.calls}회 · 토큰 {record.cost.total_tokens:,} |",
        "",
    ]

    out += ["## 참가자", "", "| 라벨 | 모델 | 역할 | 입장 | 비고 |",
            "| --- | --- | --- | --- | --- |"]
    for p in record.participants:
        out.append(
            f"| {_cell(p.label)} | {_cell(p.shown_model)} | {_cell(p.persona)} | "
            f"{_cell(p.stance or '미지정')} | "
            f"{_cell('중도 이탈' if p.dropped else '—')} |")
    out.append("")

    if record.issues:
        out += ["## 쟁점", ""]
        for n, (issue_id, title) in enumerate(record.issues, start=1):
            out.append(f"{n}. **{issue_id}** — {_one_line(title)}")
        out.append("")

    out += _markdown_verdict(record, verdict)
    out += _markdown_consensus(record.consensus)
    out += _markdown_arguments(record)
    out += _markdown_metrics(record)

    if record.warnings:
        out += ["## 경고", ""]
        out += [f"- {_one_line(w)}" for w in record.warnings]
        out.append("")

    return "\n".join(out).rstrip() + "\n"


def _verdict_line(record: DebateExport) -> str:
    verdict = record.verdict
    if verdict is None and record.consensus is not None:
        state = ("합의 도달" if record.consensus.reached else "미합의 — 최종 절충안")
        return f"없음 (합의 모드: R{record.consensus.round_no} {state})"
    if verdict is None:
        return "없음 (심판을 쓰지 않았거나 판정 전에 끝남)"
    if not verdict.ok:
        reason = ("길이 제한으로 잘림" if verdict.truncated
                  else "형식 오류")
        return f"실패 — {reason} (시도 {verdict.parse_attempts}회, {_cell(verdict.judge_model)})"
    return f"정상 — {_cell(verdict.judge_model)}"


def _markdown_verdict(record: DebateExport,
                      verdict: ExportVerdict | None) -> list[str]:
    out: list[str] = ["## 판정", ""]
    if verdict is None:
        if record.consensus is not None:
            # 합의 모드에서는 승자 채점을 하지 않습니다. "판정 없음"만 적으면
            # 실패로 읽히므로, 대신 무엇을 얻었는지 가리킵니다.
            out += ["이 토론은 합의 수렴 모드입니다. 승자 채점 대신 합의 결과를 "
                    "아래에 적습니다.", ""]
        else:
            out += ["심판 판정이 저장되지 않았습니다. 토론 발언과 비용만 기록되어 있습니다.", ""]
        return out
    if not verdict.ok:
        if verdict.truncated:
            out += ["판정이 길이 제한에 걸려 잘렸습니다(finish_reason=length). "
                    "형식 문제가 아니라 출력 예산 문제입니다.", ""]
        else:
            out += ["심판이 올바른 JSON 을 반환하지 않았습니다(형식 오류). "
                    "원문은 `verdicts.raw` 에 남아 있습니다.", ""]
        out.append(f"- 시도: {verdict.parse_attempts}회")
        out.append("")
        return out

    out += [
        f"- **승자**: {verdict.winner or '무승부'}",
        f"- **차이**: {verdict.margin or '미상'}",
        f"- **결론**: {_one_line(verdict.conclusion) or '—'}",
        f"- **미해결 반론**: {_one_line(verdict.dissent) or '—'}",
        "",
    ]

    labels = _score_labels(record, verdict)
    if verdict.per_issue and labels:
        out += ["### 쟁점별 점수", "",
                "| 쟁점 | " + " | ".join(_cell(x) for x in labels) + " |",
                "| --- | " + " | ".join("---" for _ in labels) + " |"]
        for score in verdict.per_issue:
            title = record.issue_title(score.issue_id)
            row = " | ".join(str(score.scores.get(label, "—")) for label in labels)
            out.append(f"| {_cell(f'{score.issue_id}. {title}')} | {row} |")
        out.append("")
        reasoned = [s for s in verdict.per_issue if s.reasoning.strip()]
        if reasoned:
            out += ["쟁점별 근거:", ""]
            for score in reasoned:
                out.append(f"- **{score.issue_id}** — {_one_line(score.reasoning)}")
            out.append("")

    if verdict.rubric:
        axes = sorted({axis for row in verdict.rubric.values() for axis in row})
        out += ["### 루브릭 합계", "",
                "| 참가자 | " + " | ".join(_cell(a) for a in axes) + " | 합계 |",
                "| --- | " + " | ".join("---" for _ in axes) + " | --- |"]
        for label in sorted(verdict.rubric):
            row = verdict.rubric[label]
            cells = " | ".join(str(row.get(axis, "—")) for axis in axes)
            out.append(f"| {_cell(label)} | {cells} | {verdict.totals.get(label, '—')} |")
        out.append("")
    return out


def _markdown_consensus(consensus: ExportConsensus | None) -> list[str]:
    if consensus is None:
        return []
    out: list[str] = ["## 합의 결과", ""]
    state = ("합의 도달" if consensus.reached else "미합의 — 최종 절충안")
    who = consensus.finisher or "votes"
    if consensus.finisher_model:
        who += f" ({consensus.finisher_model})"
    out += [
        f"- **상태**: {state}",
        f"- **라운드**: R{consensus.round_no}",
        f"- **정리**: {who}",
        f"- **동의/이견**: {consensus.votes_agree} / {consensus.votes_counter}"
        + (f" (판단 불명 {consensus.votes_unknown})" if consensus.votes_unknown else ""),
        f"- **합의문**: {_one_line(consensus.summary) or '—'}",
        "",
    ]
    if consensus.agreed_points:
        out += ["합의된 항목:", ""]
        out += [f"- {_one_line(p)}" for p in consensus.agreed_points]
        out.append("")
    if consensus.remaining_dissents:
        out += ["남은 이견:", ""]
        out += [f"- {_one_line(d)}" for d in consensus.remaining_dissents]
        out.append("")
    if consensus.votes:
        out += ["| 참가자 | 판단 | 합의안 | 잔여 이견 |", "| --- | --- | --- | --- |"]
        for vote in consensus.votes:
            out.append(
                f"| {_cell(vote.label)} | {_cell(vote.stance)} | "
                f"{_cell(vote.proposal)} | {_cell(vote.dissent)} |")
        out.append("")
    return out


def _score_labels(record: DebateExport, verdict: ExportVerdict) -> list[str]:
    """표의 열 순서. 참가자 순서를 먼저 따르고, 판정에만 있는 라벨을 뒤에 붙입니다."""
    seen: list[str] = []
    for p in record.participants:
        if any(p.label in score.scores for score in verdict.per_issue) and p.label not in seen:
            seen.append(p.label)
    for score in verdict.per_issue:
        for label in score.scores:
            if label not in seen:
                seen.append(label)
    return seen


def _markdown_arguments(record: DebateExport) -> list[str]:
    """주요 논거 — 참가자마다 첫 라운드 입론과 마지막 라운드 발언.

    중간 라운드는 json 에만 담습니다. md 는 사람이 훑는 문서라 입론과 결론이
    있으면 논의의 뼈대가 잡히고, 중간 라운드 전문까지 넣으면 읽히지 않습니다.
    """
    out: list[str] = ["## 주요 논거", ""]
    wrote = False
    for p in record.participants:
        turns = record.texts_for(p.agent_id)
        if not turns:
            continue
        wrote = True
        out += [f"### {p.label} — {p.shown_model}", ""]
        first = turns[0]
        out += [f"**R{first.round_no} 입론**", "", first.content.strip(), ""]
        last = turns[-1]
        if last.round_no != first.round_no:
            out += [f"**R{last.round_no} 최종 발언**", "", last.content.strip(), ""]
    if not wrote:
        out += ["성공한 발언이 없습니다.", ""]
    return out


def _markdown_metrics(record: DebateExport) -> list[str]:
    out: list[str] = ["## 라운드 지표", ""]
    if not record.round_metrics:
        return out + ["기록 없음", ""]
    out += ["| 라운드 | wall | 지연 합(성공) | 웨이브 | 성공 | 실패 |",
            "| --- | --- | --- | --- | --- | --- |"]
    for r in record.round_metrics:
        out.append(f"| R{r.round_no} | {r.wall_ms:,}ms | {r.sum_latency_ms:,}ms | "
                   f"{r.waves} | {r.ok_count} | {r.failed_count} |")
    out.append("")
    truncated = [u for u in record.utterances
                 if u.status == "ok" and u.truncated]
    if truncated:
        who = ", ".join(sorted({record.label_of(u.agent_id) for u in truncated}))
        out += [f"⚠ 발언이 잘렸습니다(finish_reason=length): {who}. "
                "잘린 발언은 Judge 채점을 오염시킵니다.", ""]
    failed = [u for u in record.utterances if u.status != "ok"]
    if failed:
        out += ["실패한 발언:", ""]
        for u in failed:
            out.append(f"- R{u.round_no} {record.label_of(u.agent_id)} — "
                       f"{_one_line(u.error or '사유 미기록')}")
        out.append("")
    return out


# ── DOPI-DONE ────────────────────────────────────────────────────────────────


def render_dopi_done(record: DebateExport, *, task_id: str | None = None,
                     status: str | None = None,
                     evidence: str | None = None) -> str:
    """`#dobi-briefing` 에 그대로 붙일 수 있는 완료 회신 블록.

    브리지가 요구하는 것은 업무 ID 와 결과 둘입니다. `증거` 는 브리지가 무시하는
    줄이지만, 원장을 나중에 읽는 사람과 다음 회차가 근거를 찾을 수 있게 남깁니다.
    """
    task = default_task_id(record) if task_id is None else task_id
    validate_task_id(task)
    state = status or DEFAULT_DONE_STATUS

    result = _done_result(record)
    lines = [
        f"[DOPI-DONE] AI Debate Room 판정 리포트 — {_clip(record.topic, 80)}",
        f"• 업무 ID: {task}",
        f"• 상태: {_one_line(state)}",
        f"• 결과: {result}",
        f"• 증거: {_one_line(evidence or _default_evidence(record))}",
    ]
    return "\n".join(lines) + "\n"


def _default_evidence(record: DebateExport) -> str:
    verdict = record.verdict
    judge = f" · 심판 {verdict.judge_model}" if verdict and verdict.ok else ""
    consensus = ""
    if record.consensus is not None:
        state = "합의 도달" if record.consensus.reached else "미합의"
        consensus = f" · {state} R{record.consensus.round_no}"
    return (f"토론 ID {record.debate_id} · 라운드 {record.rounds} · "
            f"발언 {sum(1 for u in record.utterances if u.status == 'ok')}건{judge}{consensus}")


def _done_result(record: DebateExport) -> str:
    """한 줄 결과. 브리지는 이 값을 원장 `다음 행동 / 결과` 에 `도피 완료: ` 로 붙입니다."""
    head = f"「{_clip(record.topic, 60)}」"
    consensus = record.consensus
    if consensus is not None:
        tail = (f" · R{consensus.round_no} · 동의 {consensus.votes_agree}/"
                f"{len(consensus.votes)} · 토론 ID {record.debate_id}")
        if consensus.reached:
            body = _clip(consensus.summary, 240)
            return f"{head} 합의 도달 — {body}{tail}"
        body = _clip(consensus.summary, 240)
        return f"{head} 최대 R{consensus.round_no} 라운드까지 미합의 — 최종 절충안: {body}{tail}"
    verdict = record.verdict
    if verdict is None:
        return (f"{head} 토론 완료({record.status}) — 판정 없음. "
                f"쟁점 {len(record.issues)}개 · 라운드 {record.rounds} · "
                f"토론 ID {record.debate_id}")
    if not verdict.ok:
        reason = "길이 제한으로 잘림" if verdict.truncated else "형식 오류"
        return (f"{head} 토론은 끝났지만 판정 실패({reason}) — 쟁점 "
                f"{len(record.issues)}개 · 라운드 {record.rounds} · "
                f"토론 ID {record.debate_id}")
    winner = verdict.winner or "무승부"
    parts = [f"{head} 토론 판정 완료 — 승자 {winner}"]
    if verdict.margin:
        parts.append(f" ({verdict.margin})")
    conclusion = _clip(verdict.conclusion, 240)
    if conclusion:
        parts.append(f". {conclusion}")
    tail = (f" · 쟁점 {len(record.issues)}개 · 라운드 {record.rounds} · "
            f"토론 ID {record.debate_id}")
    return "".join(parts) + tail


def validate_task_id(task_id: str) -> None:
    """브리지가 `invalid_id` 로 거부할 값을 **보내기 전에** 잡습니다."""
    text = str(task_id or "").strip()
    if not text:
        raise ExportError("업무 ID 가 비어 있습니다 (--task-id)", code="invalid_task_id")
    if text != task_id:
        raise ExportError(
            f"업무 ID 앞뒤에 공백이 있습니다: {task_id!r}", code="invalid_task_id")
    if len(text) > DOPI_ID_MAX or not DOPI_ID_RE.match(text):
        raise ExportError(
            f"업무 ID 형식이 아닙니다: {text!r} — "
            "`^[A-Za-z][A-Za-z0-9]*(-[A-Za-z0-9]+){1,6}$` (예: DEBATE-20261209-01). "
            "dopi-bridge 가 이 형식만 원장에 씁니다.", code="invalid_task_id")


# ── JSON ─────────────────────────────────────────────────────────────────────


def render_json(record: DebateExport) -> str:
    verdict = record.verdict
    payload: dict[str, Any] = {
        "debate": {
            "id": record.debate_id,
            "topic": record.topic,
            "status": record.status,
            "rounds": record.rounds,
            "created_at": record.created_at,
            "created_at_kst": record.created_kst,
            "warnings": list(record.warnings),
            "judge_family": record.judge_family,
            "judge_shares_family": record.judge_shares_family,
        },
        "participants": [
            {"agent_id": p.agent_id, "label": p.label, "provider": p.provider,
             "model": p.model, "persona": p.persona, "stance": p.stance,
             "dropped": p.dropped}
            for p in record.participants
        ],
        "issues": [{"issue_id": i, "title": t} for i, t in record.issues],
        "rounds": [
            {"round_no": r.round_no, "wall_ms": r.wall_ms,
             "sum_latency_ms": r.sum_latency_ms, "waves": r.waves,
             "ok_count": r.ok_count, "failed_count": r.failed_count}
            for r in record.round_metrics
        ],
        "utterances": [
            {"round_no": u.round_no, "agent_id": u.agent_id,
             "label": record.label_of(u.agent_id), "status": u.status,
             "content": u.content, "finish_reason": u.finish_reason,
             "error": u.error, "truncated": u.truncated,
             "cost_usd": str(u.cost_usd)}
            for u in record.utterances
        ],
        "verdict": None if verdict is None else {
            "status": verdict.status,
            "judge_model": verdict.judge_model,
            "winner": verdict.winner,
            "margin": verdict.margin,
            "conclusion": verdict.conclusion,
            "dissent": verdict.dissent,
            "rubric": verdict.rubric,
            "totals": verdict.totals,
            "per_issue": [
                {"issue_id": s.issue_id, "title": record.issue_title(s.issue_id),
                 "scores": s.scores, "reasoning": s.reasoning}
                for s in verdict.per_issue
            ],
            "finish_reason": verdict.finish_reason,
            "parse_attempts": verdict.parse_attempts,
            "truncated": verdict.truncated,
        },
        "consensus": None if record.consensus is None else {
            "reached": record.consensus.reached,
            "round_no": record.consensus.round_no,
            "summary": record.consensus.summary,
            # 인계 규약이 `consensus_summary` 라는 이름을 써서 같이 넣었습니다.
            # 값은 같은 문자이고, 새로 생긴 리더가 둘 중 어느 쪽을 읽어도 됩니다.
            "consensus_summary": record.consensus.consensus_summary,
            "agreed_points": list(record.consensus.agreed_points),
            "remaining_dissents": list(record.consensus.remaining_dissents),
            "finisher": record.consensus.finisher,
            "finisher_model": record.consensus.finisher_model,
            "votes": [
                {"agent_id": v.agent_id, "label": v.label, "stance": v.stance,
                 "proposal": v.proposal, "dissent": v.dissent}
                for v in record.consensus.votes
            ],
        },
        "cost": {
            "calls": record.cost.calls,
            "prompt_tokens": record.cost.prompt_tokens,
            "completion_tokens": record.cost.completion_tokens,
            "total_tokens": record.cost.total_tokens,
            "total_usd": str(record.cost.total_usd),
            "unpriced_calls": record.cost.unpriced_calls,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def render(record: DebateExport, fmt: str, *, task_id: str | None = None,
           status: str | None = None, evidence: str | None = None) -> str:
    if fmt == "md":
        return render_markdown(record)
    if fmt == "dopi-done":
        return render_dopi_done(record, task_id=task_id, status=status,
                                evidence=evidence)
    if fmt == "json":
        return render_json(record)
    raise ExportError(f"모르는 형식입니다: {fmt!r} (가능: {', '.join(EXPORT_FORMATS)})",
                      code="unknown_format")
