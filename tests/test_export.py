"""내보내기 — 저장된 기록을 md / dopi-done / json 으로.

`dopi-done` 검증은 **브리지가 실제로 요구하는 것**을 기준으로 씁니다. 여기서
통과해도 진짜 브리지가 거부하면 의미가 없으므로, 형식 검사(태그·필드 이름·업무
ID 정규식)를 브리지 코드와 같게 두고, 실제 파싱은 `dobby-os` 쪽 dry-run 으로
한 번 더 확인합니다.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from decimal import Decimal

import pytest

from debate import cli
from debate.config import PricingTable
from debate.cost import CostMeter
from debate.export import (
    DEFAULT_DONE_STATUS, DOPI_ID_RE, ExportError, default_task_id,
    ledger_state_known, load_export, render, render_dopi_done, render_json,
    render_markdown, validate_task_id,
)
from debate.judge import IssueScore, Verdict
from debate.models import AgentSpec, DebateResult, Issue, RoundResult, Usage, Utterance
from debate.storage import SqliteStore

SPECS = (
    AgentSpec("p1", "참가자 A", "fake", "fake-a", "실증주의자", stance="찬성"),
    AgentSpec("p2", "참가자 B", "fake", "fake-b", "현장주의자", stance="반대"),
)


def _result(debate_id: str = "d_ab12cd") -> DebateResult:
    first = (
        Utterance("p1", 1, "R1: 측정 지표가 있어야 한다.", Usage(100, 50), 120,
                  Decimal("0.001"), finish_reason="stop"),
        Utterance("p2", 1, "R1: 현장의 암묵지를 무시했다.", Usage(90, 40), 110,
                  Decimal("0.001"), finish_reason="stop"),
    )
    second = (
        Utterance("p1", 2, "R2: 지표와 암묵지는 함께 봐야 한다.", Usage(120, 60), 130,
                  Decimal("0.002"), finish_reason="stop"),
        Utterance("p2", 2, "", Usage(0, 0), 0, Decimal(0), status="failed",
                  error="timeout"),
    )
    return DebateResult(
        debate_id=debate_id,
        topic="원격근무는 팀 생산성을 높이는가",
        participants=SPECS,
        rounds=(RoundResult(1, first, 130, 230, 1),
                RoundResult(2, second, 140, 130, 1)),
        issues=(Issue("i1", "측정 지표"), Issue("i2", "온보딩")),
        warnings=("요약 호출 실패",),
    )


def _meter(debate_id: str = "d_ab12cd") -> CostMeter:
    meter = CostMeter(PricingTable({}), debate_id)
    meter.record(purpose="debate", agent_id="p1", provider="fake", model="fake-a",
                 usage=Usage(100, 50), latency_ms=120, round_no=1)
    meter.record(purpose="judge", agent_id=None, provider="fake", model="fake-judge",
                 usage=Usage(400, 200), latency_ms=900)
    return meter


def _verdict() -> Verdict:
    return Verdict(
        per_issue=(
            IssueScore("i1", {"참가자 A": 8, "참가자 B": 6}, "A 가 지표를 구체화했다."),
            IssueScore("i2", {"참가자 A": 7, "참가자 B": 7}, "양쪽 다 약하다."),
        ),
        rubric={"참가자 A": {"근거": 8, "논리": 7, "반박": 7, "명료성": 8, "일관성": 9},
                "참가자 B": {"근거": 6, "논리": 7, "반박": 6, "명료성": 7, "일관성": 7}},
        winner="참가자 A", margin="narrow",
        conclusion="A 가 측정 가능한 형태로 주장을 세웠다.",
        dissent="온보딩 비용은 아직 반박되지 않았다 | 부분적으로 남음",
        judge_model="fake-judge", prompt_tokens=400, finish_reason="stop",
    )


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "debates.db"
    store = SqliteStore(path)
    try:
        store.save(_result(), _meter(), _verdict())
    finally:
        store.close()
    return path


def _export(db, debate_id="d_ab12cd"):
    return load_export(db, debate_id)


# ── 읽기 ─────────────────────────────────────────────────────────────────────


def test_missing_db_is_reported(tmp_path):
    with pytest.raises(ExportError) as exc:
        load_export(tmp_path / "nope.db", "d_ab12cd")
    assert exc.value.code == "db_missing"
    assert "먼저 토론을 실행하세요" in str(exc.value)


def test_unknown_debate_lists_recent_ids(db):
    with pytest.raises(ExportError) as exc:
        load_export(db, "d_zzzzzz")
    assert exc.value.code == "debate_not_found"
    # 오타일 때 무엇을 써야 하는지 알려야 합니다.
    assert "d_ab12cd" in str(exc.value)


def test_export_reads_without_writing(db):
    """내보내기가 기록을 바꾸는 경로가 없어야 합니다 (mode=ro)."""
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    record = load_export(db, "d_ab12cd")
    render_markdown(record)
    render_dopi_done(record)
    render_json(record)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_load_collects_every_layer(db):
    record = _export(db)
    assert record.topic == "원격근무는 팀 생산성을 높이는가"
    assert [p.label for p in record.participants] == ["참가자 A", "참가자 B"]
    assert record.issues == (("i1", "측정 지표"), ("i2", "온보딩"))
    assert [r.round_no for r in record.round_metrics] == [1, 2]
    assert len([u for u in record.utterances if u.status == "ok"]) == 3
    assert record.verdict is not None and record.verdict.totals["참가자 A"] == 39
    assert record.cost.calls == 2
    assert record.cost.total_tokens == 750
    assert record.warnings == ("요약 호출 실패",)
    # 실패한 발언의 사유가 사라지면 왜 발언이 적은지 알 수 없습니다.
    assert any(u.error == "timeout" for u in record.utterances)


# ── 마크다운 ─────────────────────────────────────────────────────────────────


def test_markdown_reports_verdict_and_arguments(db):
    text = render_markdown(_export(db))

    assert text.startswith("# 원격근무는 팀 생산성을 높이는가")
    assert "`d_ab12cd`" in text
    for heading in ("## 참가자", "## 쟁점", "## 판정", "## 주요 논거", "## 라운드 지표"):
        assert heading in text
    assert "**승자**: 참가자 A" in text
    assert "**미해결 반론**: 온보딩 비용은 아직 반박되지 않았다" in text
    # 쟁점별 점수와 루브릭이 둘 다 보여야 합니다.
    assert "### 쟁점별 점수" in text and "### 루브릭 합계" in text
    assert "i1. 측정 지표" in text and "일관성" in text
    # 주요 논거: 첫 라운드 전문과 마지막 라운드 발언.
    assert "**R1 입론**" in text and "**R2 최종 발언**" in text
    assert "지표와 암묵지는 함께 봐야 한다" in text
    # 모델 대응은 사용자가 읽는 기록이므로 드러냅니다.
    assert "fake/fake-a" in text
    assert "요약 호출 실패" in text


def test_markdown_escapes_pipes_in_table_cells(db):
    """표 셀의 `|` 는 표를 깨뜨립니다. 주제가 그런 경우를 막습니다."""
    record = replace(_export(db), topic="원격|근무")
    text = render_markdown(record)
    assert "| 주제 | 원격\\|근무 |" in text
    # 표 밖(불릿)에서는 그대로 둘 수 있습니다 — 이스케이프는 셀에서만 필요합니다.
    assert "**미해결 반론**: 온보딩 비용은 아직 반박되지 않았다 | 부분적으로 남음" in text


def test_markdown_without_verdict_says_so(tmp_path):
    path = tmp_path / "no-verdict.db"
    store = SqliteStore(path)
    try:
        store.save(_result(), _meter(), None)
    finally:
        store.close()

    text = render_markdown(load_export(path, "d_ab12cd"))
    assert "### 판정" not in text
    assert "## 판정" in text
    assert "심판 판정이 저장되지 않았습니다" in text
    assert "없음 (심판을 쓰지 않았거나" in text


def test_markdown_reports_truncated_verdict(tmp_path):
    path = tmp_path / "truncated.db"
    verdict = Verdict(
        per_issue=(), rubric={}, winner=None, margin="tie", conclusion="",
        dissent="", status="unparsed", failure_kind="truncated",
        judge_model="fake-judge", finish_reason="length", parse_attempts=2,
        raw='{"winner": "참가자 A"',
    )
    store = SqliteStore(path)
    try:
        store.save(_result(), _meter(), verdict)
    finally:
        store.close()

    text = render_markdown(load_export(path, "d_ab12cd"))
    assert "길이 제한에 걸려 잘렸습니다" in text
    assert "시도: 2회" in text


# ── DOPI-DONE ────────────────────────────────────────────────────────────────


def test_dopi_id_pattern_matches_bridge_examples():
    """브리지 README 예시와 러너가 쓰는 ID 가 같은 정규식을 통과해야 합니다."""
    for good in ("DEBATE-20261209-01", "OPS-20261207-V2-05", "d_ab12cd".replace("_", "-")):
        assert DOPI_ID_RE.match(good), good
    for bad in ("DEBATE", "1ABC-2", "DEBATE 01", "A" * 70):
        assert not DOPI_ID_RE.match(bad), bad


def test_dopi_done_block_shape(db):
    """브리지가 요구하는 최소 필드(업무 ID · 결과)와 태그 위치를 지킵니다."""
    lines = render_dopi_done(_export(db)).strip().split("\n")

    assert lines[0].startswith("[DOPI-DONE] ")
    assert lines[1] == "• 업무 ID: DEBATE-ab12cd"
    assert lines[2] == f"• 상태: {DEFAULT_DONE_STATUS}"
    assert lines[3].startswith("• 결과: ")
    assert lines[4].startswith("• 증거: ")
    assert len(lines) == 5

    # 필드 값은 한 줄이어야 합니다 — 브리지는 줄 단위로 필드를 읽습니다.
    for line in lines[1:]:
        assert line.count("• ") == 1
    assert "승자 참가자 A" in lines[3]
    assert "토론 ID d_ab12cd" in lines[3]
    # 태그는 메시지에서 가장 먼저 나오는 하나만 쓰입니다.
    assert lines[0].count("[") == 1


def test_dopi_done_never_emits_a_result_summary_label(db):
    """`결과 요약:` 은 브리지 별칭표에 없어 missing_result 가 됩니다."""
    text = render_dopi_done(_export(db))
    assert "결과 요약" not in text


def test_dopi_done_accepts_task_id_and_status(db):
    text = render_dopi_done(_export(db), task_id="DEBATE-20261209-01",
                            status="진행 중", evidence="https://example.com/r/1")
    assert "• 업무 ID: DEBATE-20261209-01" in text
    assert "• 상태: 진행 중" in text
    assert "• 증거: https://example.com/r/1" in text


@pytest.mark.parametrize("bad", ["", " ", "DEBATE", "1ABC-2", "DEBATE 2026-01",
                                 "D" * 65, " DEBATE-1", "DEBATE-1 "])
def test_dopi_done_rejects_invalid_task_id(db, bad):
    with pytest.raises(ExportError) as exc:
        render_dopi_done(_export(db), task_id=bad)
    assert exc.value.code == "invalid_task_id"


def test_validate_task_id_names_the_expected_shape():
    with pytest.raises(ExportError) as exc:
        validate_task_id("not an id")
    assert "DEBATE-20261209-01" in str(exc.value)


def test_default_task_id_derives_from_debate_id(db):
    record = _export(db)
    task_id = default_task_id(record)
    assert task_id == "DEBATE-ab12cd"
    validate_task_id(task_id)                # 브리지 정규식을 통과해야 합니다


def test_dopi_done_without_verdict_still_valid(db, tmp_path):
    path = tmp_path / "no-verdict2.db"
    store = SqliteStore(path)
    try:
        store.save(_result(), _meter(), None)
    finally:
        store.close()

    text = render_dopi_done(load_export(path, "d_ab12cd"))
    assert "• 결과: " in text and "판정 없음" in text
    # 실패를 성공으로 적지 않습니다.
    assert "판정 완료" not in text


def test_dopi_done_reports_unparsed_verdict(tmp_path):
    path = tmp_path / "unparsed.db"
    verdict = Verdict(
        per_issue=(), rubric={}, winner="참가자 A", margin="tie", conclusion="",
        dissent="", status="unparsed", failure_kind="malformed",
        judge_model="fake-judge", finish_reason="stop", parse_attempts=1,
        raw="not json",
    )
    store = SqliteStore(path)
    try:
        store.save(_result(), _meter(), verdict)
    finally:
        store.close()

    text = render_dopi_done(load_export(path, "d_ab12cd"))
    assert "판정 실패(형식 오류)" in text


def test_ledger_state_vocabulary():
    for good in ("진행 중", "잠정 산출물 · 증거 대조 대기", "완료", "대기", "검수 수용"):
        assert ledger_state_known(good), good
    for bad in ("", None, "보류", "확인 필요", "미완료"):
        assert not ledger_state_known(bad), bad


# ── JSON ─────────────────────────────────────────────────────────────────────


def test_json_carries_the_full_transcript(db):
    payload = json.loads(render_json(_export(db)))

    assert payload["debate"]["id"] == "d_ab12cd"
    assert payload["debate"]["rounds"] == 2
    assert [p["label"] for p in payload["participants"]] == ["참가자 A", "참가자 B"]
    # json 은 md 와 달리 중간 라운드까지 전부 담습니다.
    rounds = [u["round_no"] for u in payload["utterances"]]
    assert rounds == [1, 1, 2, 2]
    assert payload["verdict"]["winner"] == "참가자 A"
    assert payload["verdict"]["per_issue"][0]["title"] == "측정 지표"
    assert payload["verdict"]["totals"]["참가자 A"] == 39
    assert payload["cost"]["calls"] == 2
    assert payload["utterances"][2]["truncated"] is False
    assert any(u["status"] == "failed" and u["error"] == "timeout"
               for u in payload["utterances"])


def test_unknown_format_is_rejected(db):
    with pytest.raises(ExportError) as exc:
        render(_export(db), "pdf")
    assert exc.value.code == "unknown_format"


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_export_prints_markdown(db, monkeypatch, capsys):
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    code = cli.main(["export", "d_ab12cd"])
    out = capsys.readouterr().out

    assert code == 0
    assert out.startswith("# 원격근무는 팀 생산성을 높이는가")


def test_cli_export_dopi_done_to_stdout(db, monkeypatch, capsys):
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    code = cli.main(["export", "d_ab12cd", "--format", "dopi-done",
                     "--task-id", "DEBATE-20261209-01"])
    out = capsys.readouterr().out

    assert code == 0
    assert out.startswith("[DOPI-DONE] ")
    assert "• 업무 ID: DEBATE-20261209-01" in out


def test_cli_export_unknown_id_exits_2(db, monkeypatch, capsys):
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    code = cli.main(["export", "d_nope"])
    err = capsys.readouterr().err

    assert code == 2
    assert "ExportError:" in err


def test_cli_export_writes_file(db, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    out = tmp_path / "reports" / "debate.md"
    code = cli.main(["export", "d_ab12cd", "--out", str(out)])
    printed = capsys.readouterr().out

    assert code == 0
    assert out.is_file()
    assert out.read_text(encoding="utf-8").startswith("# 원격근무는")
    assert "저장:" in printed


def test_cli_export_warns_on_unknown_status(db, monkeypatch, capsys):
    """브리지는 모르는 상태를 경고만 합니다. 여기서도 막지 않고 알려만 줍니다."""
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    code = cli.main(["export", "d_ab12cd", "--format", "dopi-done",
                     "--status", "보류"])
    captured = capsys.readouterr()

    assert code == 0
    assert "• 상태: 보류" in captured.out
    assert "원장 상태 어휘가 아닙니다" in captured.err


def test_cli_export_uses_explicit_db(tmp_path, capsys):
    path = tmp_path / "elsewhere.db"
    store = SqliteStore(path)
    try:
        store.save(_result(), _meter(), _verdict())
    finally:
        store.close()

    code = cli.main(["export", "d_ab12cd", "--db", str(path), "--format", "json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["debate"]["id"] == "d_ab12cd"


def test_price_table_is_not_needed_for_export(db, monkeypatch):
    """내보내기는 견적/단가표를 읽지 않습니다 — 기록에 이미 비용이 있습니다."""
    monkeypatch.setenv("DEBATE_DB_PATH", str(db))
    monkeypatch.setenv("DEBATE_PRICING_PATH", "/nonexistent/pricing.yaml")
    assert cli.main(["export", "d_ab12cd", "--format", "json"]) == 0


def test_db_without_schema_is_reported(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    with pytest.raises(ExportError) as exc:
        load_export(path, "d_ab12cd")
    assert exc.value.code == "db_schema"
