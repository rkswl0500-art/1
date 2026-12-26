"""v19 — 실운영 스위치 롤백 도우미 (.env 의 DIGEST_BRIEFING · PROACTIVE · WEEKLY_BRIEF → 0).

문자열 검색이 아니라 **dotenv 파싱 결과**로 실제 활성화 여부를 판정한다 —
`PROACTIVE=0` 뒤에 `PROACTIVE = "true"` 가 또 있거나 `=yes`·`=on` 이어도 실제 값은 켜짐으로 읽히므로
롤백은 세 키의 모든 줄을 지우고 `KEY=0` 한 줄로 다시 쓴 뒤 dotenv 로 다시 확인한다.
"""

from __future__ import annotations

import io
from pathlib import Path

from dotenv import dotenv_values

from . import archive

SWITCH_KEYS = ("DIGEST_BRIEFING", "PROACTIVE", "WEEKLY_BRIEF")
TRUTHY = {"1", "true", "yes", "on"}
_LINE = __import__("re").compile(r"^\s*(?:export\s+)?(DIGEST_BRIEFING|PROACTIVE|WEEKLY_BRIEF)\s*=")


def _values(text: str) -> dict:
    """dotenv 파싱(따옴표·주석·중복 키 마지막 값 우선) — 문자열 검색이 아니다."""
    parsed = dotenv_values(stream=io.StringIO(text))
    out = {}
    for key in SWITCH_KEYS:
        value = parsed.get(key)
        out[key] = "" if value is None else str(value)
    return out


def active_switches(text: str) -> list[str]:
    """지금 실제로 켜짐으로 읽히는 스위치 목록(dotenv 파싱 기준 · 1/true/yes/on)."""
    values = _values(text)
    return [key for key in SWITCH_KEYS if values[key].strip().lower() in TRUTHY]


def all_zero(text: str) -> bool:
    """세 스위치가 dotenv 파싱 결과 각각 정확히 0 인지."""
    values = _values(text)
    return all(values[key].strip() == "0" for key in SWITCH_KEYS)


def rollback_env_text(text: str) -> str:
    """세 스위치의 모든 줄(공백·따옴표·중복 포함)을 지우고 각각 `KEY=0` 한 줄로 다시 쓴다."""
    kept = [line for line in text.splitlines() if not _LINE.match(line)]
    while kept and kept[-1].strip() == "":
        kept.pop()
    kept += [f"{key}=0" for key in SWITCH_KEYS]
    return "\n".join(kept) + "\n"


def rollback_file(path: Path | str) -> dict:
    """파일을 UTF-8(무BOM) 으로 원자적 저장하고 dotenv 파싱으로 결과를 확인한다."""
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise ValueError("env 파일이 없거나 심볼릭 링크입니다")
    original = path.read_text(encoding="utf-8-sig")
    new_text = rollback_env_text(original)
    archive._atomic_text(path, new_text)
    saved = path.read_text(encoding="utf-8")
    return {"active_before": active_switches(original), "active": active_switches(saved), "all_zero": all_zero(saved)}
