"""Slack 채널 로컬 아카이브 — 무료 플랜(90일 이력) 전환 대비.

dobi 워크스페이스의 Slack Pro 체험이 2027-01-01에 끝나 2027-01-02 무료 플랜으로
전환되면 90일 이전 메시지·파일은 열람할 수 없다. 전환 전에 채널의 최상위 메시지와
스레드 답글을 로컬에 남겨 두려는 도구다.

원칙:
  - conversations.history 는 최상위 메시지만 준다. 스레드가 달린 메시지는
    conversations.replies 로 답글 전체를 따로 받는다.
  - 얻지 못한 구간은 누락(missing_ranges)으로 기록해 '수집 성공'과 구분한다.
    API 오류·타임아웃이 나도 이미 받은 페이지는 잃지 않고, 실패 구간만
    누락으로 남기고 계속 간다. 결과는 complete=false, 종료 코드 비정상.
  - 무료 플랜 90일 가드는 SLACK_FREE_PLAN=1 일 때만 적용한다 — 전환 전에 과거
    기록을 백업하면서 90일 제한을 먼저 걸면 오히려 보존해야 할 데이터를 놓친다.
    경계는 inclusive=true 로 요청하고, 90일 경계에 정확히 걸친 구간은 자르지 않는다.
  - 파일은 내려받지 않고 id·name·size·mimetype 메타데이터만 남긴다.
  - manifest.json 에 요청/수집 범위, 개수, 누락 구간, 파일별 SHA-256, complete
    여부를 남겨 나중에 무결성을 확인할 수 있게 한다.
  - 아카이브는 0700/0600 권한으로 쓰고, Git 저장소 안이면서 .gitignore 로
    무시되지 않는 경로에는 쓰지 않는다 (원문이 커밋으로 새는 것을 막는다).
  - v8: 한 번의 스냅샷을 사람이 읽는 대화록(transcript.md) + 구조화 JSON
    (messages.json) + 요약(summary.md) + SHA-256 매니페스트로 묶고,
    `verify_archive()` / `--verify-archive DIR` 로 무결성(파일 해시·크기·건수·
    index)을 다시 확인한다. 무료 플랜 전환 점검표(90일 경계·채널 수·연동 앱 수)도
    만든다.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

KST = timezone(timedelta(hours=9))
#: 2 = transcript.md (사람이 읽는 대화록) + verify_archive 지원
SCHEMA_VERSION = 2
FREE_PLAN_HISTORY_DAYS = 90
#: Slack 무료 플랜에서 함께 쓰는 앱(연동) 한도
FREE_PLAN_APP_LIMIT = 10
#: 아카이브 루트에 함께 남기는 무료 플랜 점검표 파일 이름
CHECKLIST_NAME = "free-plan-checklist.md"
#: 매니페스트에 반드시 있어야 하는 파일 (schema_version 2)
REQUIRED_FILES = ("messages.json", "summary.md", "transcript.md")
DEFAULT_PAGE_LIMIT = 200
MAX_PAGES = 60
DEFAULT_MAX_SECONDS = 600.0
#: 예: 20261226T023000+0900
STAMP_FORMAT = "%Y%m%dT%H%M%S%z"

#: Slack 메시지는 앞에 멘션이 붙을 수 있다(`<@U…|이름> [DOPI-REQ] …`), 여러 명일 수도 있다.
_MENTION = r"(?:<@[^>\s]+>\s*)*"
SIGNAL_PATTERNS: dict[str, re.Pattern[str]] = {
    "dopi_req": re.compile(rf"^\s*{_MENTION}\[DOPI-REQ\]", re.M),
    "dopi_done": re.compile(rf"^\s*{_MENTION}\[DOPI-DONE\]", re.M),
    "agenda": re.compile(rf"^\s*{_MENTION}\[(?:안건|DEBATE)\]", re.M | re.I),
    "status": re.compile(rf"^\s*{_MENTION}\[(?:상태|STATUS)\]\s*$", re.M | re.I),
    "token_log": re.compile(rf"^\s*{_MENTION}\[TOKEN-(?:LOG|REPORT)\]", re.M),
}
TASK_ID_RE = re.compile(r"업무\s*ID\s*[:：]\s*([A-Za-z0-9_.\-]+)")

_KEEP = ("ts", "thread_ts", "user", "bot_id", "username", "text", "subtype", "reply_count", "latest_reply")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_text(path: Path, text: str) -> None:
    """0600 파일, 0700 폴더로 원자적 교체. 아카이브 원문이 남는 곳이다.

    임시 파일은 매번 고유한 이름으로 O_EXCL 생성한다 — 고정 `.tmp` 경로에 심볼릭 링크를
    만들어 두면 대상 밖 파일이 덮어써지는 문제를 막는다. 완성된 파일은 0600 으로 강제한다.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        # v18 — newline="\n": Windows 텍스트 모드의 \n→\r\n 변환을 막아 저장된 바이트가 쓴 텍스트와 같게 한다
        # (저장 전 계산한 SHA-256 과 실제 파일 바이트 해시가 어긋나지 않게).
        with os.fdopen(fd, "w", encoding="utf8", newline="\n") as f:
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


def _atomic_bytes(path: Path, data: bytes) -> None:
    """바이트 그대로 0600 원자적 교체(줄바꿈 변환 없음) — 해시를 계산한 바로 그 바이트를 저장한다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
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


def ensure_safe_out(out_root: Path | str) -> Path:
    """Git 저장소 안이면서 무시되지 않는 경로에는 아카이브를 쓰지 않는다."""
    path = Path(out_root).expanduser().resolve()
    repo_root = next((p for p in (path, *path.parents) if (p / ".git").exists()), None)
    if repo_root is None:
        return path
    if path == repo_root:
        raise ValueError("아카이브 출력 경로가 Git 저장소 루트입니다 — 별도 폴더나 .gitignore 된 경로를 쓰세요")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", str(path)],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"아카이브 경로의 Git 무시 여부를 확인하지 못했습니다: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise ValueError(
            f"아카이브 경로 {path} 가 Git 저장소({repo_root}) 안인데 .gitignore 로 무시되지 않습니다 — "
            "메시지 원문이 커밋될 수 있어 중단합니다 (.gitignore 에 archive/ 를 추가하거나 저장소 밖 경로를 쓰세요)"
        )
    return path


def _trim(message: dict) -> dict:
    """원본 메시지에서 아카이브에 남길 필드만 고른다. 파일은 메타데이터만."""
    out = {k: message[k] for k in _KEEP if k in message}
    files = message.get("files")
    if isinstance(files, list):
        out["files"] = [
            {k: f.get(k) for k in ("id", "name", "size", "mimetype") if isinstance(f, dict) and k in f}
            for f in files
        ]
    return out


def _error_item(kind: str, exc: Exception, **extra: Any) -> dict:
    return {
        "kind": kind,
        "reason": f"{kind}_api_error",
        "error": type(exc).__name__,
        "detail": str(exc)[:200],
        **extra,
    }


async def _replies(
    web, channel: str, ts: str, page_limit: int, max_pages: int,
    deadline: float, clock: Callable[[], float], missing: list[dict],
) -> list[dict]:
    """스레드 답글(부모 제외)을 페이지 단위로 모은다.

    중간 페이지에서 실패하거나 시간 예산을 넘겨도 이미 받은 답글은 돌려준다.
    누락은 missing 에 남긴다.
    """
    collected: list[dict] = []
    seen: set[str] = set()
    cursor = None
    pages = 0
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            missing.append({"kind": "thread", "ts": ts, "reason": "time_budget_exceeded", "pages": pages})
            break
        params: dict[str, Any] = {"channel": channel, "ts": ts, "limit": page_limit}
        if cursor:
            params["cursor"] = cursor
        try:
            page = await asyncio.wait_for(web._call("conversations.replies", params), timeout=remaining)
        except asyncio.TimeoutError:
            missing.append({"kind": "thread", "ts": ts, "reason": "time_budget_exceeded", "pages": pages})
            break
        except Exception as exc:  # noqa: BLE001 - 페이지 실패를 누락으로 남기고 계속
            missing.append(_error_item("thread", exc, ts=ts, pages=pages))
            break
        pages += 1
        duplicates = 0
        for m in page.get("messages") or []:
            if not isinstance(m, dict) or "ts" not in m or m["ts"] == ts:
                continue
            if m["ts"] in seen:
                duplicates += 1
                continue
            seen.add(m["ts"])
            collected.append(_trim(m))
        if duplicates:
            missing.append({"kind": "thread", "ts": ts, "reason": "duplicate_reply_ts", "count": duplicates})
        if page.get("is_limited"):
            missing.append({"kind": "thread", "ts": ts, "reason": "slack_is_limited"})
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            if page.get("has_more"):
                missing.append({"kind": "thread", "ts": ts, "reason": "replies_pagination_incomplete"})
            break
        if pages >= max_pages:
            missing.append({"kind": "thread", "ts": ts, "reason": "max_pages_reached", "pages": pages})
            break
    collected.sort(key=_sort_key)
    return collected


async def collect(
    web,
    channel: str,
    *,
    oldest: str | None = None,
    oldest_inclusive: bool = False,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    max_pages: int = MAX_PAGES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    missing: list[dict] | None = None,
) -> dict:
    """채널의 최상위 메시지와 스레드 답글을 모은다. 누락은 missing 에 쌓는다."""
    missing = [] if missing is None else missing
    deadline = clock() + max_seconds
    collected: list[dict] = []
    seen: set[str] = set()
    duplicate_count = 0
    cursor = None
    pages = 0
    limited = False
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            missing.append({"kind": "history", "reason": "time_budget_exceeded", "pages": pages})
            break
        params: dict[str, Any] = {"channel": channel, "limit": page_limit}
        if oldest:
            params["oldest"] = oldest
            if oldest_inclusive:
                params["inclusive"] = True
        if cursor:
            params["cursor"] = cursor
        try:
            page = await asyncio.wait_for(web._call("conversations.history", params), timeout=remaining)
        except asyncio.TimeoutError:
            missing.append({"kind": "history", "reason": "time_budget_exceeded", "pages": pages})
            break
        except Exception as exc:  # noqa: BLE001 - 페이지 실패를 누락으로 남기고 계속
            missing.append(_error_item("history", exc, pages=pages))
            break
        pages += 1
        if page.get("is_limited"):
            limited = True
            missing.append({"kind": "history", "reason": "slack_is_limited"})
        for m in page.get("messages") or []:
            if not isinstance(m, dict) or "ts" not in m:
                continue
            if m["ts"] in seen:
                duplicate_count += 1
                continue
            seen.add(m["ts"])
            collected.append(_trim(m))
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            if page.get("has_more"):
                missing.append({"kind": "history", "reason": "history_pagination_incomplete"})
            break
        if pages >= max_pages:
            missing.append({"kind": "history", "reason": "max_pages_reached", "pages": pages})
            break
    collected.sort(key=_sort_key)
    if duplicate_count:
        missing.append({"kind": "history", "reason": "duplicate_ts", "count": duplicate_count})

    threads: dict[str, list[dict]] = {}
    for m in collected:
        if m.get("thread_ts") != m.get("ts"):
            continue
        expected = int(m.get("reply_count") or 0)
        if not (expected or m.get("latest_reply")):
            continue
        replies = await _replies(web, channel, m["ts"], page_limit, max_pages, deadline, clock, missing)
        if replies:
            threads[m["ts"]] = replies
        if expected and len(replies) < expected:
            missing.append(
                {"kind": "thread", "ts": m["ts"], "reason": "reply_count_mismatch", "expected": expected, "actual": len(replies)}
            )

    return {
        "messages": collected,
        "threads": threads,
        "pages": pages,
        "duplicate_ts": duplicate_count,
        "is_limited": limited,
    }


def _ts_value(value: Any) -> float | None:
    """Slack ts 를 숫자로. 깨진 값·NaN·무한대는 None (정렬·계산을 멈추지 않는다)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _sort_key(item: dict) -> tuple[int, float]:
    """ts 오름차순 정렬 키. 숫자가 아닌 ts 는 뒤로 보내고 원래 순서를 유지한다."""
    number = _ts_value((item or {}).get("ts"))
    return (0, number) if number is not None else (1, 0.0)


def _minmax_ts(messages: list[dict]) -> tuple[str | None, str | None]:
    """메시지들의 (가장 오래된 ts, 가장 새로운 ts). 숫자 ts 없는 메시지는 범위에서 뺀다."""
    valid = [(v, m.get("ts")) for m in messages if (v := _ts_value((m or {}).get("ts"))) is not None]
    if not valid:
        return None, None
    return min(valid, key=lambda x: x[0])[1], max(valid, key=lambda x: x[0])[1]


_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_QUOTE = re.compile(r"^\s*>")


def _signal_text(text: str | None) -> str:
    """신호를 찾을 때만 보는 본문: 코드 블록(```/~~~) 안과 인용(>) 줄은 예시로 보고 뺀다.

    메시지 원문은 그대로 남고(추출·보존), 신호로 세지 않는 것만 가린다.
    """
    kept: list[str] = []
    fence: str | None = None
    for line in (text or "").splitlines():
        m = _FENCE.match(line)
        if m:
            mark = m.group(1)[0]
            if fence is None:
                fence = mark
            elif fence == mark:
                fence = None
            continue
        if fence is not None or _QUOTE.match(line):
            continue
        kept.append(line)
    return "\n".join(kept)


def extract_signals(messages: list[dict], threads: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """[DOPI-REQ]·[DOPI-DONE]·[안건]·[상태]·[TOKEN-LOG] 신호 후보를 뽑는다.

    이 결과는 '신호가 보인 메시지' 목록이다. 실제 업무 완료 판정은 pending_tasks가 따로 한다.
    코드 블록·인용 줄은 예시로 보고 뺀다. 여러 명을 멘션한 뒤의 태그도 잡는다.
    """
    signals: dict[str, list[dict]] = {k: [] for k in SIGNAL_PATTERNS}
    entries: list[tuple[dict, str | None]] = [(m, m.get("thread_ts")) for m in messages]
    for root, replies in threads.items():
        entries.extend((r, r.get("thread_ts") or root) for r in replies if isinstance(r, dict))
    for m, thread_ts in entries:
        if not isinstance(m, dict):
            continue
        text = m.get("text") or ""
        scannable = _signal_text(text)
        for kind, pattern in SIGNAL_PATTERNS.items():
            if not pattern.search(scannable):
                continue
            match = TASK_ID_RE.search(scannable)
            signals[kind].append(
                {
                    "ts": m.get("ts"),
                    "thread_ts": thread_ts,
                    "user": m.get("user"),
                    "task_id": match.group(1) if match else None,
                    "text": text,
                }
            )
    for items in signals.values():
        items.sort(key=_sort_key)
    return signals


def pending_tasks(signals: dict[str, list[dict]]) -> list[dict]:
    """DOPI-REQ 가 있는데 그 뒤(같은 시각 포함)의 DOPI-DONE 이 없는 업무를 골라낸다.

    같은 업무 ID 라도 요청보다 먼저 온 완료 신호는 이번 요청을 끝낸 것이 아니고,
    시각을 비교할 수 없을 때는 완료로 단정하지 않고 미완료로 남긴다.
    """
    reqs: dict[str, dict] = {}
    for s in signals.get("dopi_req") or []:
        task = s.get("task_id") or f"ts:{s.get('ts')}"
        current = reqs.get(task)
        if current is None or _sort_key(s) >= _sort_key(current):
            reqs[task] = s
    done_by_task: dict[str, list[dict]] = {}
    for s in signals.get("dopi_done") or []:
        if s.get("task_id"):
            done_by_task.setdefault(s["task_id"], []).append(s)
    out = []
    for task, req in reqs.items():
        req_ts = _ts_value(req.get("ts"))
        done = any(
            req_ts is not None and (d_ts := _ts_value(d.get("ts"))) is not None and d_ts >= req_ts
            for d in done_by_task.get(task, [])
        )
        if not done:
            out.append(
                {"task_id": task, "ts": req.get("ts"), "thread_ts": req.get("thread_ts"),
                 "text": (req.get("text") or "")[:400]}
            )
    return out


def _one_line(text: str | None, limit: int = 160) -> str:
    line = " ".join((text or "").split())
    return line[:limit] + ("…" if len(line) > limit else "")


def render_summary(doc: dict) -> str:
    counts = doc["counts"]
    signals = doc["signals"]
    lines = [
        f"# Slack 아카이브 — {doc['channel']} ({doc['team']})",
        "",
        f"- 수집 시각: {doc['captured_at']}",
        f"- 최상위 메시지 {counts['messages']}건 · 스레드 {counts['threads']}개 · 답글 {counts['replies']}건",
        (
            f"- 신호: DOPI-REQ {len(signals['dopi_req'])} · DOPI-DONE {len(signals['dopi_done'])} · "
            f"안건 {len(signals['agenda'])} · 상태 {len(signals['status'])} · TOKEN-LOG {len(signals['token_log'])}"
        ),
        f"- 미완료 업무(DOPI-REQ만 있고 DOPI-DONE 없음): {len(doc['pending_tasks'])}건",
    ]
    missing = doc.get("missing_ranges") or []
    if missing:
        lines.append(f"- 누락 구간 {len(missing)}건:")
        for item in missing:
            lines.append(f"  - {json.dumps(item, ensure_ascii=False)}")
    else:
        lines.append("- 누락 구간: 없음")
    lines += ["", "## 미완료 업무"]
    if doc["pending_tasks"]:
        for task in doc["pending_tasks"]:
            lines.append(f"- `{task['task_id']}` (ts {task['ts']}) — {_one_line(task['text'])}")
    else:
        lines.append("- 없음")
    titles = {
        "dopi_req": "DOPI-REQ",
        "dopi_done": "DOPI-DONE",
        "agenda": "안건",
        "status": "상태",
        "token_log": "TOKEN-LOG",
    }
    for kind, title in titles.items():
        lines += ["", f"## {title} ({len(signals[kind])}건)"]
        if not signals[kind]:
            lines.append("- 없음")
            continue
        for s in signals[kind]:
            who = s.get("user") or "(봇)"
            task = f" `{s['task_id']}`" if s.get("task_id") else ""
            lines.append(f"- ts {s['ts']} · {who}{task} — {_one_line(s['text'])}")
    return "\n".join(lines) + "\n"


def _fmt_ts(ts: Any) -> str:
    """Slack ts 문자열 → 'YYYY-MM-DD HH:MM:SS' (KST). 깨진 값은 원문 그대로."""
    try:
        return datetime.fromtimestamp(float(ts), KST).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(ts)


def _who(message: dict) -> str:
    return " ".join(str(message.get("username") or message.get("user") or ("봇" if message.get("bot_id") else "알 수 없음")).split())


def _md_safe(line: str) -> str:
    """대화록(Markdown)에 원문을 넣을 때 HTML 태그와 외부 이미지 문법을 무력화한다.

    `<script>` 같은 HTML 이 그대로 렌더되지 않게 `<`·`>`·`&` 를 엔티티로 바꾸고,
    `![alt](url)` 처럼 열기만 해도 외부 요청이 나가는 이미지 문법은 `!` 를 이스케이프한다.
    원문 자체는 messages.json 에 그대로 남는다.
    """
    line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"!\[", lambda _m: "\\![\u200b", line)


def _transcript_block(message: dict, *, reply: bool = False) -> list[str]:
    """메시지 하나를 Markdown 블록으로. 답글은 heading 단계를 낮추고 ↳ 로 표시한다."""
    stamp = _fmt_ts(message.get("ts"))
    level = "####" if reply else "###"
    arrow = "↳ " if reply else ""
    meta = [f"ts {message.get('ts')}"]
    thread_ts = message.get("thread_ts")
    if thread_ts and thread_ts != message.get("ts"):
        meta.append(f"thread {thread_ts}")
    if message.get("subtype"):
        meta.append(f"subtype {message['subtype']}")
    out = [f"{level} {arrow}{_md_safe(stamp[11:])} · {_md_safe(_who(message))} · {_md_safe(', '.join(str(x) for x in meta))}", ""]
    text = (message.get("text") or "").rstrip()
    if text:
        out += ["> " + _md_safe(line) if line else ">" for line in text.splitlines()]
    else:
        out.append("> _(본문 없음)_")
    files = message.get("files") or []
    if files:
        out.append("")
        for f in files:
            if not isinstance(f, dict):
                continue
            size = f.get("size")
            size_text = f"{size:,} bytes" if isinstance(size, int) else "크기 미상"
            name = _md_safe(" ".join(str(f.get('name') or f.get('id') or '?').split())).replace("`", "'")
            fmt = _md_safe(str(f["mimetype"])) if f.get("mimetype") else ""
            out.append(f"- 첨부: `{name}` ({size_text}{', ' + fmt if fmt else ''})")
    out.append("")
    return out


def render_transcript(doc: dict) -> str:
    """아카이브 문서를 사람이 읽는 대화록 Markdown 으로. 최상위 메시지를 날짜별로 묶고
    스레드 답글은 부모 바로 아래에 붙인다. 깨진 ts·빈 본문·이상한 자료형에도 중단되지 않는다."""
    counts = doc.get("counts") if isinstance(doc.get("counts"), dict) else {}
    lines = [
        f"# Slack 대화록 — {doc.get('channel', '?')} ({doc.get('team', '?')})",
        "",
        f"- 수집 시각: {doc.get('captured_at')}",
        f"- 최상위 메시지 {counts.get('messages', 0)}건 · 스레드 {counts.get('threads', 0)}개 · "
        f"답글 {counts.get('replies', 0)}건 · 신호 {counts.get('signals', 0)}건",
        "",
    ]
    raw_messages = doc.get("messages") or []
    messages = [m for m in raw_messages if isinstance(m, dict)] if isinstance(raw_messages, list) else []
    raw_threads = doc.get("threads") if isinstance(doc.get("threads"), dict) else {}
    threads: dict[str, list[dict]] = {}
    for key, replies in raw_threads.items():
        if isinstance(replies, list):
            threads[str(key)] = [r for r in replies if isinstance(r, dict)]
    if not messages:
        lines.append("_메시지 없음_")
        lines.append("")
        return "\n".join(lines)
    day = None
    orphans: list[dict] = []
    parents = {m.get("ts") for m in messages}
    for ts, replies in threads.items():
        if ts not in parents:
            orphans.extend(replies)
    for m in sorted(messages + orphans, key=_sort_key):
        this_day = _fmt_ts(m.get("ts"))[:10]
        if this_day != day:
            day = this_day
            lines += [f"## {this_day}", ""]
        lines += _transcript_block(m)
        for r in sorted(threads.get(m.get("ts"), []), key=_sort_key):
            lines += _transcript_block(r, reply=True)
    if not lines[-1]:
        lines.pop()
    lines.append("")
    return "\n".join(lines)


def _index_entry(manifest: dict, manifest_path: Path) -> dict:
    return {
        "archive_id": manifest["archive_id"],
        "channel": manifest.get("channel"),
        "team": manifest.get("team"),
        "dir": manifest["dir"],
        "created_at": manifest.get("created_at"),
        "complete": manifest.get("complete"),
        "counts": manifest.get("counts"),
        "manifest_sha256": sha256_file(manifest_path),
    }


def _update_index(out_root: Path, manifest: dict) -> Path:
    """index.json 에 새 run 을 더한다.

    기존 index.json 이 손상됐으면 덮어쓰지 않고 index.json.corrupt-<시각> 으로 옆에 보존한 뒤,
    루트 안의 manifest.json 들을 훑어 기록을 다시 모은다(복구). 그래야 새 아카이브 하나 때문에
    지난 기록이 조용히 사라지지 않는다.
    """
    index_path = out_root / "index.json"
    existing = None
    corrupt = False
    if index_path.exists():
        try:
            existing = json.loads(index_path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            corrupt = True
        if not corrupt and (not isinstance(existing, dict) or not isinstance(existing.get("runs"), list)):
            corrupt = True
    if corrupt:
        stamp = datetime.now(KST).strftime(STAMP_FORMAT)
        backup = out_root / f"index.json.corrupt-{stamp}"
        n = 1
        while backup.exists():
            n += 1
            backup = out_root / f"index.json.corrupt-{stamp}-{n}"
        os.replace(index_path, backup)
        existing = None
    runs = list(existing["runs"]) if isinstance(existing, dict) and isinstance(existing.get("runs"), list) else []
    known = {r.get("archive_id") for r in runs if isinstance(r, dict)}
    # 루트 안의 다른 아카이브가 index 에 없으면(손상 복구·옛 기록) manifest 에서 다시 채운다.
    for mp in sorted(out_root.rglob("manifest.json")):
        if not _inside_root(mp.parent, out_root):
            continue
        try:
            m = json.loads(mp.read_text(encoding="utf8"))
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict) or not isinstance(m.get("archive_id"), str) or m["archive_id"] in known:
            continue
        runs.append(_index_entry(m, mp))
        known.add(m["archive_id"])
    manifest_path = Path(manifest["dir"]) / "manifest.json"
    if manifest["archive_id"] not in known:
        runs.append(_index_entry(manifest, manifest_path))
    index = {"schema_version": SCHEMA_VERSION, "runs": runs}
    _atomic_text(index_path, json.dumps(index, ensure_ascii=False, indent=2))
    return index_path


def _verify_one(folder: Path) -> dict:
    """아카이브 폴더 하나(manifest.json 이 있는 폴더)를 검증한다.

    파일별 SHA-256·바이트 크기, 필수 파일, 매니페스트/문서의 JSON 구조와 스키마 버전,
    archive_id, counts 와 messages.json 의 실제 건수 일치를 본다.
    해시(무결성)와 수집 완전성(complete)은 따로 표시한다 — problems 가 비어야 ok.
    """
    problems: list[str] = []
    warnings: list[str] = []
    result = {"dir": str(folder), "archive_id": None, "channel": None, "counts": None, "ok": False,
              "complete": None, "checked_files": 0, "problems": problems, "warnings": warnings}
    manifest_path = folder / "manifest.json"
    if manifest_path.is_symlink():
        problems.append("manifest.json 이 심볼릭 링크입니다")
        return result
    if not manifest_path.is_file():
        problems.append("manifest.json 이 없습니다")
        return result
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    except (OSError, ValueError) as exc:
        problems.append(f"manifest.json 을 읽지 못했습니다: {type(exc).__name__}")
        return result
    if not isinstance(manifest, dict):
        problems.append("manifest.json 이 JSON 객체가 아닙니다")
        return result

    schema = manifest.get("schema_version")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        problems.append("manifest.json schema_version 이 1 이상의 정수가 아닙니다")
        schema = None
    archive_id = manifest.get("archive_id")
    if not isinstance(archive_id, str) or not archive_id:
        problems.append("manifest.json archive_id 가 없습니다")
    result["archive_id"] = archive_id if isinstance(archive_id, str) else None
    if not isinstance(manifest.get("channel"), str) or not manifest.get("channel"):
        problems.append("manifest.json channel 이 없습니다")
    else:
        result["channel"] = manifest["channel"]
    if not isinstance(manifest.get("created_at"), str) or not manifest.get("created_at"):
        problems.append("manifest.json created_at 이 없습니다")
    complete = manifest.get("complete")
    if not isinstance(complete, bool):
        problems.append("manifest.json complete 가 true/false 가 아닙니다")
        complete = None
    result["complete"] = complete
    counts = manifest.get("counts")
    if not isinstance(counts, dict):
        problems.append("manifest.json counts 가 객체가 아닙니다")
        counts = None
    result["counts"] = counts

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        problems.append("manifest.json 에 files 객체가 없습니다")
        files = {}
    required = REQUIRED_FILES if schema is not None and schema >= 2 else REQUIRED_FILES[:2]
    for name in required:
        if name not in files:
            problems.append(f"manifest.json 의 files 에 {name} 가 없습니다")
    for name, meta in files.items():
        if not isinstance(name, str) or Path(name).name != name or name in {".", "..", ""}:
            problems.append(f"manifest files[{name!r}] 경로가 폴더 밖을 가리킵니다")
            continue
        if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
            problems.append(f"manifest files[{name}] 형식이 올바르지 않습니다")
            continue
        expected_sha = meta["sha256"].lower()
        if len(expected_sha) != 64 or any(ch not in "0123456789abcdef" for ch in expected_sha):
            problems.append(f"manifest files[{name}] sha256 형식이 올바르지 않습니다")
            continue
        expected_bytes = meta.get("bytes")
        if not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool) or expected_bytes < 0:
            problems.append(f"manifest files[{name}] 에 bytes 정수가 없습니다")
            continue
        fpath = folder / name
        if fpath.is_symlink():
            problems.append(f"심볼릭 링크는 검증하지 않습니다: {name}")
            continue
        if not fpath.is_file():
            problems.append(f"누락된 파일: {name}")
            continue
        size = fpath.stat().st_size
        if size != expected_bytes:
            problems.append(f"크기 불일치: {name} (기대 {expected_bytes} · 실제 {size})")
        digest = sha256_file(fpath)
        if digest != expected_sha:
            problems.append(f"SHA-256 불일치: {name} (기대 {expected_sha[:12]}… · 실제 {digest[:12]}…)")
        result["checked_files"] += 1
    extras = sorted(
        p.name for p in folder.iterdir()
        if p.is_file() and p.name not in files and p.name != "manifest.json"
    )
    if extras:
        warnings.append("매니페스트에 없는 파일: " + ", ".join(extras))

    doc = None
    msg_path = folder / "messages.json"
    if msg_path.is_file() and not msg_path.is_symlink():
        try:
            doc = json.loads(msg_path.read_text(encoding="utf8"))
        except (OSError, ValueError) as exc:
            problems.append(f"messages.json 을 읽지 못했습니다: {type(exc).__name__}")
    if msg_path.is_file() and doc is None and not any("messages.json" in p for p in problems):
        problems.append("messages.json 을 읽지 못했습니다")
    if doc is not None or msg_path.is_file():
        if not isinstance(doc, dict):
            problems.append("messages.json 구조 오류: 최상위가 JSON 객체가 아닙니다")
        else:
            doc_schema = doc.get("schema_version")
            if not isinstance(doc_schema, int) or isinstance(doc_schema, bool) or doc_schema < 1:
                problems.append("messages.json schema_version 이 없거나 정수가 아닙니다")
            elif schema is not None and doc_schema != schema:
                problems.append(f"schema_version 불일치: manifest {schema} · messages.json {doc_schema}")
            if doc.get("archive_id") != archive_id:
                problems.append("archive_id 불일치: manifest 와 messages.json")
            types_ok = True
            for key, typ in (("messages", list), ("threads", dict), ("signals", dict),
                             ("pending_tasks", list), ("counts", dict)):
                if not isinstance(doc.get(key), typ):
                    problems.append(f"messages.json {key} 누락 또는 형식 오류")
                    types_ok = False
            if types_ok:
                threads = doc["threads"]
                signals = doc["signals"]
                if not all(isinstance(v, list) for v in threads.values()):
                    problems.append("messages.json threads 값이 목록이 아닙니다")
                    types_ok = False
                if not all(isinstance(v, list) for v in signals.values()):
                    problems.append("messages.json signals 값이 목록이 아닙니다")
                    types_ok = False
            if types_ok:
                actual = {
                    "messages": len(doc["messages"]),
                    "threads": len(doc["threads"]),
                    "replies": sum(len(v) for v in doc["threads"].values()),
                    "signals": sum(len(v) for v in doc["signals"].values()),
                    "pending_tasks": len(doc["pending_tasks"]),
                }
                if doc["counts"] != actual:
                    problems.append(f"messages.json counts 가 실제 건수와 다릅니다: {doc['counts']} · {actual}")
                if counts is not None and counts != actual:
                    problems.append(f"건수 불일치: manifest {counts} · messages.json {actual}")
    if complete is False:
        warnings.append("수집이 완료되지 않은 아카이브입니다 (complete=false) — missing_ranges 확인")
    result["ok"] = not problems
    return result


def _inside_root(path: Path, root: Path) -> bool:
    """path 가 root 안에 있는가 (심볼릭 링크는 해석한 뒤 비교)."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _resolve_run_dir(root: Path, archive_id: str) -> Path | None:
    """index.json 의 archive_id → 실제 폴더. 루트 안의 같은 archive_id 폴더만 인정한다.

    기록된 절대경로(dir)는 다른 PC 경로·조작된 경로일 수 있으므로 쓰지 않는다.
    """
    if not isinstance(archive_id, str) or not archive_id:
        return None
    for mp in sorted(root.rglob("manifest.json")):
        folder = mp.parent
        if mp.is_symlink() or not _inside_root(folder, root):
            continue
        try:
            manifest = json.loads(mp.read_text(encoding="utf8"))
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict) and manifest.get("archive_id") == archive_id:
            return folder
    return None


def verify_archive(path: Path | str) -> dict:
    """아카이브 폴더(manifest.json 포함) 또는 루트(index.json 포함)를 검증한다.

    돌려주는 값: ok(무결성), complete(수집 완전성 — 별도), path, archives, files_checked,
    problems, warnings, results.
    루트는 index.json 이 반드시 있어야 하고, index 의 모든 run 을 루트 안에서 archive_id 로
    찾아 manifest_sha256·구조·건수까지 대조한다. index 에 없는 폴더는 경고로 남긴다.
    """
    p = Path(path).expanduser()
    report: dict = {"ok": False, "complete": None, "path": str(p), "archives": 0, "files_checked": 0,
                    "problems": [], "warnings": [], "results": []}
    if not p.exists():
        report["problems"].append(f"경로가 없습니다: {p}")
        return report
    problems: list[str] = report["problems"]
    warnings: list[str] = report["warnings"]
    results: list[dict] = report["results"]

    def add(one: dict) -> None:
        results.append(one)
        problems.extend(f"{one['dir']}: {msg}" for msg in one["problems"])
        warnings.extend(f"{one['dir']}: {msg}" for msg in one["warnings"])

    def finish() -> dict:
        report["archives"] = len(results)
        report["files_checked"] = sum(r.get("checked_files", 0) for r in results)
        flags = [r.get("complete") for r in results]
        report["complete"] = all(flag is True for flag in flags) if results else None
        report["ok"] = not problems and bool(results)
        return report

    if p.is_file():
        problems.append("폴더 경로가 아닙니다")
        return finish()
    if (p / "manifest.json").exists() or (p / "manifest.json").is_symlink():
        add(_verify_one(p))
        return finish()

    index_path = p / "index.json"
    if not index_path.exists() and not index_path.is_symlink():
        problems.append("manifest.json 또는 index.json 이 없습니다 (루트 검증에는 index.json 이 필요합니다)")
        return finish()
    if index_path.is_symlink() and not _inside_root(index_path, p):
        problems.append("index.json 이 루트 밖을 가리키는 심볼릭 링크입니다")
        return finish()
    try:
        index = json.loads(index_path.read_text(encoding="utf8"))
    except (OSError, ValueError) as exc:
        problems.append(f"index.json 을 읽지 못했습니다: {type(exc).__name__}")
        return finish()
    if not isinstance(index, dict):
        problems.append("index.json 이 JSON 객체가 아닙니다")
        return finish()
    schema = index.get("schema_version")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        problems.append("index.json schema_version 이 1 이상의 정수가 아닙니다")
    runs = index.get("runs")
    if not isinstance(runs, list) or not runs:
        problems.append("index.json 에 아카이브 run 이 없습니다")
        return finish()

    seen_ids: set[str] = set()
    listed: set[Path] = set()
    for run in runs:
        if not isinstance(run, dict):
            problems.append("index.json runs 항목이 객체가 아닙니다")
            continue
        archive_id = run.get("archive_id")
        if not isinstance(archive_id, str) or not archive_id:
            problems.append("index.json run 에 archive_id 가 없습니다")
            continue
        if archive_id in seen_ids:
            problems.append(f"index.json 에 중복 archive_id: {archive_id}")
            continue
        seen_ids.add(archive_id)
        folder = _resolve_run_dir(p, archive_id)
        if folder is None:
            problems.append(f"index 의 아카이브 폴더를 루트 안에서 찾지 못했습니다: {archive_id}")
            continue
        one = _verify_one(folder)
        if one.get("archive_id") != archive_id:
            one["problems"].append(
                f"index archive_id({archive_id}) 와 manifest archive_id({one.get('archive_id')}) 가 다릅니다"
            )
            one["ok"] = False
        run_channel = run.get("channel")
        if not isinstance(run_channel, str) or not run_channel:
            one["problems"].append("index.json run 에 channel 이 없습니다")
            one["ok"] = False
        elif run_channel != one.get("channel"):
            one["problems"].append(
                f"index channel({run_channel}) 과 manifest channel({one.get('channel')}) 가 다릅니다"
            )
            one["ok"] = False
        run_counts = run.get("counts")
        if isinstance(run_counts, dict) and isinstance(one.get("counts"), dict) and run_counts != one["counts"]:
            one["problems"].append("index counts 와 manifest counts 가 다릅니다")
            one["ok"] = False
        expected_hash = run.get("manifest_sha256")
        mpath = folder / "manifest.json"
        if not isinstance(expected_hash, str) or not expected_hash:
            one["problems"].append("index.json 에 manifest_sha256 이 없습니다")
            one["ok"] = False
        elif mpath.is_file() and sha256_file(mpath) != expected_hash:
            one["problems"].append("manifest_sha256 이 index 기록과 다릅니다 (manifest.json 변조 의심)")
            one["ok"] = False
        add(one)
        listed.add(folder.resolve())
    for mp in sorted(p.rglob("manifest.json")):
        if mp.parent.resolve() not in listed:
            problems.append(f"index 에 없는 아카이브 폴더: {mp.parent}")
    return finish()


def render_verify(report: dict) -> str:
    """--verify-archive 결과를 사람이 읽는 문장으로. 무결성과 수집 완전성을 나눠 보여준다."""
    lines = [f"아카이브 무결성 검증: {report['path']}"]
    lines.append(f"  아카이브 {report['archives']}개 · 파일 {report['files_checked']}개 SHA-256 대조")
    for one in report["results"]:
        mark = "✓" if one["ok"] else "✗"
        complete = {True: "complete", False: "미완료", None: "?"}[one.get("complete")]
        lines.append(f"  [{mark}] {one.get('archive_id') or Path(one['dir']).name} ({complete}) — {one['dir']}")
    if report["problems"]:
        lines.append(f"문제 {len(report['problems'])}건:")
        for msg in report["problems"]:
            lines.append(f"  - {msg}")
    if report["warnings"]:
        lines.append(f"주의 {len(report['warnings'])}건:")
        for msg in report["warnings"]:
            lines.append(f"  - {msg}")
    lines.append("결과: " + ("통과 — 파일 해시·구조·건수가 매니페스트와 일치합니다" if report["ok"]
                             else "실패 — 문제를 해결하기 전에는 이 아카이브를 믿지 마세요"))
    if report["ok"]:
        lines.append("수집 완전성: " + ("모두 complete=true" if report.get("complete") else
                                        "일부 complete=false — 누락 구간이 있는 아카이브가 있습니다(무결성과 별개)"))
    return "\n".join(lines)


def free_plan_cutoff(now: datetime) -> str:
    """무료 플랜 90일 경계의 Slack ts."""
    now = now.astimezone(KST)
    return f"{(now - timedelta(days=FREE_PLAN_HISTORY_DAYS)).timestamp():.6f}"


def apply_free_plan_guard(oldest: str | None, now: datetime, free_plan: bool) -> tuple[str | None, dict | None]:
    """무료 플랜이면 OLDEST 를 90일 경계로 자른다. (적용값, 누락 기록) 을 돌려준다.

    OLDEST 가 정확히 90일 경계와 같으면 자르지 않는다. 그보다 오래됐을 때만
    경계로 올리고, 잘라낸 앞 구간을 누락으로 기록한다.
    """
    if not free_plan:
        return oldest, None
    cutoff_ts = free_plan_cutoff(now)
    if not oldest or oldest == "0" or float(oldest) < float(cutoff_ts):
        return cutoff_ts, {
            "kind": "history",
            "from": oldest or "0",
            "to": cutoff_ts,
            "reason": "free_plan_90d_limit",
        }
    return oldest, None


def _parse_day(value: str | None, name: str) -> datetime | None:
    """'YYYY-MM-DD' → 그 날 KST 00:00. 빈 값은 None, 잘못된 값은 ValueError(name)."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        day = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(name) from None
    if day.tzinfo is None:
        day = day.replace(tzinfo=KST)
    return day.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)


def _parse_dt(value: Any) -> datetime | None:
    """ISO 시각 문자열 → KST aware datetime. tz 없는 값은 KST 로 본다. 깨진 값은 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def free_plan_report(
    now: datetime,
    *,
    transition: datetime | str | None = None,
    channel_count: int | None = None,
    archived_channels: list[str] | None = None,
    app_count: int | None = None,
    manifest: dict | None = None,
) -> dict:
    """Slack 무료 플랜 전환(90일 이력·앱 10개) 점검 결과. 경고 목록과 체크리스트를 만든다.

    transition: 무료 플랜으로 바뀌는 시각(YYYY-MM-DD 또는 datetime). 날짜만 주면 그날 00:00 KST 부터
    무료 플랜이므로 now 가 그 시각 이상이면 이미 전환된 것으로 본다.
    90일 경계 = transition - 90일. 그 시각 이전 메시지·파일은 전환 후 Slack 앱에서 열람 제한.
    """
    now = now.astimezone(KST)
    warnings: list[str] = []
    checks: list[dict] = []
    tr = _parse_day(transition, "SLACK_FREE_PLAN_DATE") if isinstance(transition, str) else transition
    if tr is not None:
        tr = tr.astimezone(KST)
    boundary = (tr - timedelta(days=FREE_PLAN_HISTORY_DAYS)) if tr else None
    days_left = None
    transitioned = None
    if tr is not None:
        transitioned = now >= tr
        days_left = (tr.date() - now.date()).days
        if transitioned:
            days_left = min(days_left, 0)
            warnings.append(
                f"이미 무료 플랜으로 전환된 시점입니다(전환일 {tr.date().isoformat()} 00:00 KST) — "
                f"90일 경계({boundary.date().isoformat()}) 이전 대화는 Slack 앱에서 더 이상 볼 수 없고 로컬 아카이브에만 남습니다."
            )
        elif days_left <= 3:
            warnings.append(f"전환까지 {days_left}일 남았습니다 — 전환 전 마지막 --archive 를 실행하세요.")
        status = "전환됨" if transitioned else f"D-{days_left}"
        checks.append({
            "name": "90일 경계",
            "ok": not transitioned,
            "detail": f"전환 {tr.date().isoformat()} ({status}) · 이 시각 이전 메시지가 잠김: {boundary.date().isoformat()} 00:00 KST 부터",
        })
    else:
        warnings.append("무료 플랜 전환일이 지정되지 않았습니다 — .env 의 SLACK_FREE_PLAN_DATE(YYYY-MM-DD)로 적어 주세요.")
        checks.append({"name": "90일 경계", "ok": None, "detail": "전환일 미지정 — 계산하지 못함"})

    channels = list(archived_channels or [])
    if manifest is not None:
        counts = manifest.get("counts") or {}
        rng = manifest.get("collected_range") or {}
        oldest, newest = rng.get("oldest_ts"), rng.get("newest_ts")
        oldest_day = _fmt_ts(oldest)[:10] if oldest else None
        newest_day = _fmt_ts(newest)[:10] if newest else None
        detail = (f"{manifest.get('channel')} · 메시지 {counts.get('messages', 0)}건 · "
                  f"범위 {oldest_day or '-'} ~ {newest_day or '-'} · 누락 {len(manifest.get('missing_ranges') or [])}건")
        checks.append({"name": "아카이브 수집", "ok": bool(manifest.get("complete")), "detail": detail})
        if not manifest.get("complete"):
            warnings.append("아카이브 수집이 완료되지 않았습니다(complete=false) — 누락 구간을 확인하고 다시 실행하세요.")
        if boundary is not None and oldest and (_ov := _ts_value(oldest)) is not None and _ov < boundary.timestamp():
            warnings.append(
                f"가장 오래된 메시지({oldest_day})는 이미 90일 경계({boundary.date().isoformat()}) 이전입니다 — "
                "전환 후 Slack 에서는 안 보이고 이 로컬 아카이브에만 남습니다."
            )
        if boundary is not None and newest and (_nv := _ts_value(newest)) is not None and _nv < boundary.timestamp():
            warnings.append(f"가장 최근 메시지({newest_day})도 90일 경계 이전입니다 — 최신 메시지가 빠졌을 수 있으니 다시 실행하세요.")
        # 백업 최신성은 메시지 시각이 아니라 백업을 만든 시각(created_at)으로 판단한다.
        created = _parse_dt(manifest.get("created_at"))
        if created is None:
            warnings.append("manifest 에 created_at 이 없어 백업 최신성을 확인하지 못했습니다.")
        elif now - created > timedelta(days=1):
            warnings.append(
                f"마지막 백업이 하루 넘게 지났습니다(created_at {created:%Y-%m-%d %H:%M}) — 전환 전에 다시 --archive 하세요."
            )
        if manifest.get("channel") and manifest.get("complete") is True and manifest["channel"] not in channels:
            channels.append(manifest["channel"])

    if channel_count is not None:
        if channel_count < 0:
            raise ValueError("SLACK_CHANNEL_COUNT")
        archived_n = len(set(channels))
        ok = archived_n >= channel_count or channel_count == 0
        if not ok:
            warnings.append(
                f"검증되고 complete=true 인 아카이브가 덮은 채널이 {archived_n}개뿐입니다(대상 {channel_count}개) — "
                "빠진 채널은 90일 이전 대화가 잠기기 전에 --archive 로 남기세요."
            )
        checks.append({"name": "채널 수", "ok": ok,
                       "detail": f"채널 {channel_count}개 중 검증된 아카이브 채널 {archived_n}개"})
    else:
        checks.append({"name": "채널 수", "ok": None, "detail": "미지정 — SLACK_CHANNEL_COUNT(아카이브할 채널 수)로 적으면 누락 채널을 경고합니다"})
        warnings.append("채널 수가 지정되지 않았습니다 — SLACK_CHANNEL_COUNT 로 아카이브할 채널 수를 적어 주세요 (체크리스트 템플릿).")

    if app_count is not None:
        if app_count < 0:
            raise ValueError("SLACK_APP_COUNT")
        if app_count > FREE_PLAN_APP_LIMIT:
            ok = False
            detail = f"연동 앱 {app_count} / {FREE_PLAN_APP_LIMIT} — 한도 초과"
            warnings.append(f"연동 앱이 {app_count}개로 무료 플랜 한도({FREE_PLAN_APP_LIMIT}개)를 넘었습니다 — 무료 플랜에서 초과분을 정리해야 합니다.")
        elif app_count == FREE_PLAN_APP_LIMIT:
            ok = True
            detail = f"연동 앱 {app_count} / {FREE_PLAN_APP_LIMIT} — 한도 내, 새 앱은 추가 설치 불가"
            warnings.append(f"연동 앱이 한도({FREE_PLAN_APP_LIMIT}개)에 닿았습니다 — 한도 안이지만 새 앱은 더 설치할 수 없습니다.")
        else:
            ok = True
            detail = f"연동 앱 {app_count} / {FREE_PLAN_APP_LIMIT} — 한도 준수"
            if app_count >= FREE_PLAN_APP_LIMIT - 2:
                warnings.append(f"연동 앱이 {app_count}개로 한도({FREE_PLAN_APP_LIMIT}개)에 가깝습니다 — 쓰지 않는 앱을 정리하세요.")
        checks.append({"name": "연동 앱 수", "ok": ok, "detail": detail})
    else:
        # v19 — 읽기 전용 Slack API 로는 설치된 앱 목록을 조회할 수 없다. 세는 곳을 정확히 안내한다.
        checks.append({"name": "연동 앱 수", "ok": None,
                       "detail": f"미지정 — 읽기 전용 Slack API 로는 설치된 앱 목록을 조회할 수 없습니다. "
                                 f"Slack 데스크톱 → 도구 및 설정 → 앱 관리(slack.com/apps/manage)에서 세어 "
                                 f"SLACK_APP_COUNT 로 적으세요 (한도 {FREE_PLAN_APP_LIMIT}개)"})
        warnings.append(f"연동 앱 수가 지정되지 않았습니다 — 읽기 전용 API 로는 셀 수 없으니 Slack → 도구 및 설정 → 앱 관리에서 "
                        f"세어 SLACK_APP_COUNT 로 적어 주세요 (무료 플랜 한도 {FREE_PLAN_APP_LIMIT}개).")

    return {
        "generated_at": now.isoformat(),
        "transition": tr.isoformat() if tr else None,
        "transitioned": transitioned,
        "days_left": days_left,
        "boundary": boundary.isoformat() if boundary else None,
        "history_days": FREE_PLAN_HISTORY_DAYS,
        "app_limit": FREE_PLAN_APP_LIMIT,
        "warnings": warnings,
        "checks": checks,
    }


def render_free_plan_checklist(report: dict) -> str:
    """무료 플랜 전환 점검표(Markdown). 90일 경계·채널 수·연동 앱 수·체크리스트."""
    tr = report.get("transition")
    boundary = report.get("boundary")
    days_left = report.get("days_left")
    lines = [
        "# Slack 무료 플랜 전환 점검표",
        "",
        f"- 만든 시각: {report.get('generated_at')}",
        f"- 무료 플랜 전환일: {tr[:10] if tr else '미지정'}" + (f" (D-{days_left})" if days_left is not None and days_left >= 0 else ""),
        f"- 90일 열람 경계: {boundary[:10] if boundary else '미지정'} — 이 날 00:00 KST 이전 메시지·파일은 전환 후 Slack 앱에서 열람 제한(경계는 날마다 뒤로 밀립니다)",
        f"- 무료 플랜 한도: 이력 {report.get('history_days', FREE_PLAN_HISTORY_DAYS)}일 · 연동 앱 {report.get('app_limit', FREE_PLAN_APP_LIMIT)}개",
        "",
        "## 점검 결과",
    ]
    for c in report.get("checks") or []:
        mark = "✓" if c["ok"] else ("!" if c["ok"] is None else "✗")
        lines.append(f"- [{mark}] {c['name']} — {c['detail']}")
    warnings = report.get("warnings") or []
    lines += ["", f"## 경고 ({len(warnings)}건)"]
    lines += [f"- ⚠ {w}" for w in warnings] or ["- 없음"]
    lines += [
        "",
        "## 체크리스트 (전환 전에 직접 확인)",
        "- [ ] 전환 전날 마지막 `jarvis-daemon --archive` 실행 (완료: complete=true)",
        "- [ ] `jarvis-daemon --verify-archive <아카이브 폴더>` 로 파일 해시·건수 확인",
        "- [ ] 전환 후 `.env` 에 `SLACK_FREE_PLAN=1` 설정 (90일 경계 가드 켜기)",
        "- [ ] 아카이브할 공개·비공개 채널을 모두 목록에 올리고 빠진 채널이 없는지 확인",
        f"- [ ] Slack → 도구 및 설정 → 앱 관리(slack.com/apps/manage)에서 연동 앱 수를 세어 {FREE_PLAN_APP_LIMIT}개 이하인지 확인 (쓰지 않는 앱은 정리 · 읽기 전용 API 로는 셀 수 없음)",
        "- [ ] 90일 경계 이전 메시지의 로컬 아카이브를 외장 드라이브·개인 클라우드 등 두 곳 이상에 보관",
        "- [ ] ⚠ 아카이브 원문을 공개 Git 저장소에 절대 커밋하지 않는다 (.gitignore·별도 폴더 확인)",
        "- [ ] 무료 플랜 전환 후에는 Slack 에서 90일 이전 파일을 내려받을 수 없으니 필요한 파일은 전에 내려받기",
        "",
    ]
    return "\n".join(lines)


def write_checklist(root: Path | str, report: dict) -> Path:
    """점검표를 아카이브 루트에 0600 으로 원자적 저장. v19 — 저장 전 최종 경로 검증(저장소 루트·무시 안 된 Git 경로·심볼릭 링크 거부)."""
    root_p = Path(root)
    ensure_safe_out(root_p)
    path = root_p / CHECKLIST_NAME
    if path.is_symlink() or path.is_dir():
        raise ValueError("점검표 경로가 심볼릭 링크이거나 폴더입니다")
    _atomic_text(path, render_free_plan_checklist(report))
    return path


BACKUP_MAX_AGE_HOURS = 24.0


def _manifest_runs(out_root: Path | str) -> list[dict]:
    """index.json 의 run 마다 폴더의 **manifest.json 을 읽어** 개별 검증 결과를 붙여 돌려준다.

    v19 보강 — index.json 의 created_at·channel 은 신뢰하지 않는다: 최신 선정과 경과시간은 **해시 검증된 manifest** 의
    created_at 으로 계산하고, 채널·팀도 manifest 값으로 본다. index 의 manifest_sha256 과 manifest 파일 해시가
    다르면 그 run 은 검증 실패로 표시한다.
    """
    root = Path(out_root)
    try:
        index = json.loads((root / "index.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return []
    runs = index.get("runs") if isinstance(index, dict) else None
    if not isinstance(runs, list):
        return []
    out: list[dict] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        archive_id = run.get("archive_id")
        if not isinstance(archive_id, str) or not archive_id:
            continue
        folder = _resolve_run_dir(root, archive_id)
        if folder is None:
            continue
        one = _verify_one(folder)
        manifest_path = folder / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            manifest = None
        if not isinstance(manifest, dict):
            manifest = {}
        hash_ok = True
        expected = run.get("manifest_sha256")
        if isinstance(expected, str) and expected:
            try:
                hash_ok = sha256_file(manifest_path) == expected
            except OSError:
                hash_ok = False
        if not hash_ok:
            problems = one.setdefault("problems", [])
            problems.append("index.json 의 manifest_sha256 과 manifest.json 해시가 다릅니다")
            one["ok"] = False
        out.append({"folder": folder, "manifest": manifest, "verify": one, "hash_ok": hash_ok,
                    "channel": manifest.get("channel") if isinstance(manifest.get("channel"), str) else None,
                    "archive_id": manifest.get("archive_id") if isinstance(manifest.get("archive_id"), str) else archive_id,
                    "created": _parse_dt(manifest.get("created_at"))})
    return out


def _oldest_applied_ts(manifest: dict):
    """제한 조회면 조회 시작 타임스탬프, 전체 조회면 None(전체)."""
    req = manifest.get("requested_range") if isinstance(manifest.get("requested_range"), dict) else {}
    applied = req.get("oldest_applied")
    if applied in (None, "", "0"):
        return None
    return _ts_value(applied)


def _range_chain_ok(ch_runs: list[dict], latest: dict, team: str | None = None) -> tuple[bool, str]:
    """조회 범위 검증 — **전체 조회**이거나, 제한 조회면 그 이전 구간을 덮는 **연속 백업 사슬**이 전체 조회까지 이어져야 한다.

    (경계 하루 전에서 시작한 제한 조회는 그보다 오래된 대화가 빠질 수 있으므로 그 자체로는 승인하지 않는다.)
    보강 — 사슬의 고리는 **같은 워크스페이스(manifest.team)** 이고 **수집 범위(newest_ts)가 있어** 지금 백업의 조회 시작까지
    이어지는 백업만 인정한다(빈 목록·워크스페이스가 다른 백업은 고리로 쓰지 않는다).
    """
    chain = {id(latest)}
    cur = latest
    base_team = latest["manifest"].get("team")
    while True:
        applied_ts = _oldest_applied_ts(cur["manifest"])
        if applied_ts is None:
            return True, "전체 조회" if cur is latest else "전체 조회까지 연속 사슬 확인"
        candidates = []
        for run in ch_runs:
            if id(run) in chain or run["created"] is None or cur["created"] is None:
                continue
            if run["created"] >= cur["created"]:
                continue
            if not run["verify"].get("ok") or run["verify"].get("complete") is not True:
                continue
            if run["manifest"].get("missing_ranges"):
                continue
            if run["manifest"].get("team") != base_team or (team is not None and run["manifest"].get("team") != team):
                continue                    # 다른 워크스페이스의 백업은 사슬 고리로 쓰지 않는다
            # 이전 백업이 지금 백업의 조회 시작 지점까지 이어져야 한다(사이 구간 공백 없음 · 빈 목록은 범위 미입증)
            collected = run["manifest"].get("collected_range") if isinstance(run["manifest"].get("collected_range"), dict) else {}
            newest_raw = collected.get("newest_ts")
            newest_ts = _ts_value(newest_raw) if newest_raw not in (None, "") else None
            if newest_ts is None or newest_ts < applied_ts:
                continue                    # 정확한 범위 중첩 — 1초라도 공백이면 사슬로 인정하지 않는다
            older_applied = _oldest_applied_ts(run["manifest"])
            if older_applied is not None and older_applied >= applied_ts:
                continue                    # 더 오래된 구간을 덮지 않는다
            candidates.append(run)
        if not candidates:
            return False, f"조회 시작({applied_ts:.0f}) 이전 구간을 덮는 연속 백업(또는 전체 조회 백업)이 없음 — 과거 대화가 빠질 수 있음"
        cur = max(candidates, key=lambda r: r["created"])
        chain.add(id(cur))


def backup_status(out_root: Path | str, *, now: datetime, boundary_ts: float | None = None,
                  max_age_hours: float = BACKUP_MAX_AGE_HOURS, targets: list[str] | None = None,
                  team: str | None = None, require_full: bool = True) -> dict:
    """v19 — 채널 ID 별 **최신** 백업의 시각·수집 완전성·조회 범위를 점검한다.

    - 최신 선정·경과시간은 index.json 이 아니라 **검증된 manifest 의 created_at** 기준(과거의 완전한 백업은 최신으로 세지 않는다).
    - targets 가 있으면 그 채널 ID 목록만 대상으로 하고(빠진 채널은 실패), team 이 있으면 manifest 의 team 과 대조한다.
    - 최신 run 마다: 폴더 실재 · 개별 무결성(verify) ok · complete=true · missing_ranges 없음 ·
      created_at 경과 <= max_age_hours · (targets/team 대조) · 조회 범위(전체 조회 또는 전체 조회까지 이어지는 연속 사슬).
    """
    now = now.astimezone(KST)
    runs = _manifest_runs(out_root)
    found = sorted({r["channel"] for r in runs if r["channel"]})
    target_list = list(targets) if targets is not None else found
    channels: dict[str, dict] = {}
    problems: list[str] = []
    for channel in target_list:
        ch_runs = [r for r in runs if r["channel"] == channel]
        if not ch_runs:
            channels[channel] = {"channel": channel, "ok": False, "reasons": ["이 채널의 백업이 없습니다"],
                                 "created_at": None, "age_hours": None, "complete": False, "verified": False,
                                 "messages": None}
            problems.append(f"{channel}: 이 채널의 백업이 없습니다")
            continue
        latest = max(ch_runs, key=lambda r: (r["created"] is not None, r["created"] or now.replace(year=1970)))
        manifest = latest["manifest"]
        one = latest["verify"]
        created = latest["created"]
        age_hours = round((now - created).total_seconds() / 3600, 1) if created else None
        reasons: list[str] = []
        if not one.get("ok"):
            reasons.append("무결성 검증 실패")
        if one.get("complete") is not True or manifest.get("complete") is not True:
            reasons.append("수집 미완료(complete=false)")
        if manifest.get("missing_ranges"):
            reasons.append(f"누락 구간 {len(manifest.get('missing_ranges') or [])}건")
        if age_hours is None:
            reasons.append("백업 시각(manifest.created_at) 없음")
        elif age_hours > max_age_hours:
            reasons.append(f"최신 백업이 {age_hours}시간 전(기준 {max_age_hours:.0f}시간 초과) — 다시 --archive 하세요")
        if created is not None and created > now + timedelta(minutes=5):
            reasons.append("백업 시각이 기준 시각보다 미래")
        if team is not None and manifest.get("team") != team:
            reasons.append(f"워크스페이스 불일치(manifest team {manifest.get('team')} ≠ {team})")
        range_ok, range_detail = _range_chain_ok(ch_runs, latest, team)
        if not range_ok:
            reasons.append(range_detail)
        limited = _oldest_applied_ts(manifest) is not None
        if limited and require_full:
            # v24 리뷰 — 제한·증분 백업은 별도로 허용하되, 전체 스레드 재검증(전체 재수집)이 아니므로
            #   무료 전환 준비(prep) 와 resume 건너뜀 판정에는 세지 않는다.
            reasons.append("제한·증분 백업(전체 스레드 재검증 아님) — 전체 재수집(--archive-all)이 필요합니다")
        ok = not reasons
        channels[channel] = {
            "channel": channel, "ok": ok, "reasons": reasons,
            "archive_id": latest["archive_id"],
            "created_at": created.isoformat() if created else None, "age_hours": age_hours,
            "complete": bool(manifest.get("complete")), "verified": bool(one.get("ok")),
            "messages": (manifest.get("counts") or {}).get("messages"),
            "team": manifest.get("team"), "range": range_detail,
            "collected_oldest_ts": (manifest.get("collected_range") or {}).get("oldest_ts"),
            "collected_newest_ts": (manifest.get("collected_range") or {}).get("newest_ts"),
            "requested_oldest_applied": (manifest.get("requested_range") or {}).get("oldest_applied"),
            "limited": limited,
        }
        for reason in reasons:
            problems.append(f"{channel}: {reason}")
    if not target_list:
        problems.append("채널별 백업이 하나도 없습니다 — 먼저 --archive 를 실행하세요")
    return {"ok": not problems, "checked_at": now.isoformat(), "max_age_hours": max_age_hours,
            "targets": list(target_list), "team": team, "channels": channels, "problems": problems}


def render_backup_status(status: dict) -> str:
    """--free-plan-prep 의 채널별 최신 백업 요약."""
    lines = [f"채널별 최신 백업 점검 (기준 {status.get('checked_at')} · 최대 {status.get('max_age_hours'):.0f}시간)"]
    for channel, info in (status.get("channels") or {}).items():
        mark = "✓" if info.get("ok") else "✗"
        age = f" · {info['age_hours']}h 전" if info.get("age_hours") is not None else ""
        tail = "" if info.get("ok") else " — " + "; ".join(info.get("reasons") or [])
        rng = f" · 범위 {info.get('range')}" if info.get("range") else ""
        lines.append(f"- [{mark}] {channel} · 메시지 {info.get('messages')} · complete={info.get('complete')} · "
                     f"검증={'통과' if info.get('verified') else '실패'}{age}{rng}{tail}")
    for problem in status.get("problems") or []:
        lines.append(f"  - {problem}")
    return "\n".join(lines)


def verified_channels(out_root: Path | str) -> list[str]:
    """검증(무결성 ok)과 complete=true 를 모두 만족하는 아카이브가 덮은 채널 목록.

    부분 수집·손상된 아카이브는 채널 수에 세지 않는다.
    """
    root = Path(out_root)
    try:
        index = json.loads((root / "index.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return []
    runs = index.get("runs") if isinstance(index, dict) else None
    if not isinstance(runs, list):
        return []
    out: set[str] = set()
    for run in runs:
        if not isinstance(run, dict):
            continue
        archive_id = run.get("archive_id")
        channel = run.get("channel")
        if not isinstance(archive_id, str) or not isinstance(channel, str) or not channel:
            continue
        folder = _resolve_run_dir(root, archive_id)
        if folder is None:
            continue
        one = _verify_one(folder)
        if not one["ok"] or one.get("complete") is not True:
            continue
        # 채널은 index 의 값이 아니라 검증된 manifest 의 값만 쓴다 — index.channel 변조를 막는다.
        if run.get("channel") != one.get("channel") or not isinstance(one.get("channel"), str):
            continue
        expected = run.get("manifest_sha256")
        mpath = folder / "manifest.json"
        if not isinstance(expected, str) or not mpath.is_file() or sha256_file(mpath) != expected:
            continue
        out.add(one["channel"])
    return sorted(out)


async def export(
    web,
    channel: str,
    *,
    out_root: Path | str = "archive/slack",
    team: str = "default",
    oldest: str | None = None,
    now: datetime | None = None,
    free_plan: bool = False,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    max_pages: int = MAX_PAGES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """한 번의 스냅샷을 만들고 manifest 를 돌려준다.

    API 오류가 나도 이미 받은 데이터는 저장하고, 실패 구간은 missing_ranges 와
    complete=false 로 남긴다.
    """
    now = now.astimezone(KST) if now else datetime.now(KST)
    safe_root = ensure_safe_out(out_root)
    missing: list[dict] = []
    applied_oldest, gap = apply_free_plan_guard(oldest, now, free_plan)
    if gap:
        missing.append(gap)
    # 무료 플랜 경계에 정확히 걸친 OLDEST 도 inclusive 로 요청한다 (그 타임스탬프를 포함).
    cutoff_ts = free_plan_cutoff(now)
    inclusive = bool(
        free_plan and applied_oldest and applied_oldest != "0" and float(applied_oldest) == float(cutoff_ts)
    )

    data = await collect(
        web,
        channel,
        oldest=applied_oldest,
        oldest_inclusive=inclusive,
        page_limit=page_limit,
        max_pages=max_pages,
        max_seconds=max_seconds,
        clock=clock,
        missing=missing,
    )
    messages, threads = data["messages"], data["threads"]
    signals = extract_signals(messages, threads)
    pending = pending_tasks(signals)
    stamp = now.strftime(STAMP_FORMAT)
    archive_id = f"{channel}-{stamp}"
    archive_dir = safe_root / team / channel / stamp
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    doc = {
        "schema_version": SCHEMA_VERSION,
        "archive_id": archive_id,
        "team": team,
        "channel": channel,
        "captured_at": now.isoformat(),
        "requested": {"oldest": oldest, "oldest_applied": applied_oldest, "free_plan_guard": free_plan},
        "counts": {
            "messages": len(messages),
            "threads": len(threads),
            "replies": sum(len(v) for v in threads.values()),
            "signals": sum(len(v) for v in signals.values()),
            "pending_tasks": len(pending),
        },
        "messages": messages,
        "threads": threads,
        "signals": signals,
        "pending_tasks": pending,
        "missing_ranges": missing,
    }
    messages_path = archive_dir / "messages.json"
    _atomic_text(messages_path, json.dumps(doc, ensure_ascii=False, indent=2))
    summary_path = archive_dir / "summary.md"
    _atomic_text(summary_path, render_summary(doc))
    transcript_path = archive_dir / "transcript.md"
    _atomic_text(transcript_path, render_transcript(doc))
    files = {
        p.name: {"sha256": sha256_file(p), "bytes": p.stat().st_size}
        for p in (messages_path, summary_path, transcript_path)
    }
    oldest_ts, newest_ts = _minmax_ts(messages)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "archive_id": archive_id,
        "team": team,
        "channel": channel,
        "created_at": now.isoformat(),
        "dir": str(archive_dir),
        "requested_range": {"oldest": oldest, "oldest_applied": applied_oldest},
        "collected_range": {
            "oldest_ts": oldest_ts,
            "newest_ts": newest_ts,
        },
        "counts": doc["counts"],
        "missing_ranges": missing,
        "duplicate_ts": data["duplicate_ts"],
        "files": files,
        "complete": not missing and not data["is_limited"],
    }
    manifest_path = archive_dir / "manifest.json"
    _atomic_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    _update_index(safe_root, manifest)
    return manifest


async def team_id(web) -> str:
    """auth.test 의 team_id. 실패하면 빈 문자열 (폴더 이름은 호출자가 정한다)."""
    try:
        body = await web._call("auth.test", {})
    except Exception:
        return ""
    value = body.get("team_id")
    return value if isinstance(value, str) and value else ""


# ── v24 — 다채널 --archive-all · 무료 전환 요약 ─────────────────────────────────
CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{8,}$")
MAX_TARGET_CHANNELS = 50


def parse_target_channels(raw) -> list[str]:
    """SLACK_TARGET_CHANNELS(쉼표 구분 문자열 또는 목록) → 검증된 채널 ID 목록(순서 보존 · 중복 제거).

    빈 문자열은 빈 목록(대상 없음). 형식이 틀린 값은 ValueError — 조용히 버리고 다른 채널만 백업하지 않는다.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        raise ValueError("SLACK_TARGET_CHANNELS: 쉼표로 구분한 채널 ID 목록이 필요합니다")
    out: list[str] = []
    for part in parts:
        ch = part.strip()
        if not ch:
            continue
        if not CHANNEL_ID_RE.fullmatch(ch):
            raise ValueError(f"SLACK_TARGET_CHANNELS: 채널 ID 형식이 아닙니다 ({ch[:20]}) — C·G·D + 영숫자 8자 이상")
        if ch not in out:
            out.append(ch)
    if len(out) > MAX_TARGET_CHANNELS:
        raise ValueError(f"SLACK_TARGET_CHANNELS: 한 번에 최대 {MAX_TARGET_CHANNELS}개 채널까지")
    return out


def next_archive_plan(out_root: Path | str, channel: str, *, team: str | None = None,
                      allow_incremental: bool = False) -> dict:
    """다음 아카이브를 증분(incremental)으로 할지 전체(full)로 할지 정한다.

    **기본은 전체 재수집(full)** — 증분(`oldest=newest_ts`)은 conversations.history 가 최상위 메시지만 주므로
    이전에 백업한 메시지에 새로 달린 스레드 답글(conversations.replies)을 놓쳐도 complete=True 가 되는
    유실 위험이 있다. 증분은 `allow_incremental=True` 를 명시할 때만 고르며, 그때도 그 채널의
    **검증(무결성)·완전(complete)·누락 없음** 백업 중 조회 범위 사슬이 전체 조회까지 이어질 때만 증분으로 본다.
    """
    if not allow_incremental:
        return {"mode": "full", "oldest": None,
                "reason": "스레드 새 답글 누락 방지 — 전체 재수집(기본)"}
    runs = _manifest_runs(out_root)
    ch_runs = [r for r in runs
               if r["channel"] == channel and r["verify"].get("ok") and r["verify"].get("complete") is True
               and not (r["manifest"].get("missing_ranges") or []) and r["created"] is not None
               and (team is None or r["manifest"].get("team") == team)]
    if not ch_runs:
        return {"mode": "full", "oldest": None, "reason": "이 채널의 검증된 백업이 없음 — 전체 수집"}
    latest = max(ch_runs, key=lambda r: r["created"])
    chain_ok, detail = _range_chain_ok(ch_runs, latest, team)
    if not chain_ok:
        return {"mode": "full", "oldest": None, "reason": f"조회 범위 미검증({detail}) — 전체 재수집"}
    newest_raw, newest_val = None, None
    for run in ch_runs:
        raw = (run["manifest"].get("collected_range") or {}).get("newest_ts")
        value = _ts_value(raw) if raw not in (None, "") else None
        if value is not None and (newest_val is None or value > newest_val):
            newest_raw, newest_val = raw, value
    if newest_val is None:
        return {"mode": "full", "oldest": None, "reason": "기존 백업에 수집 지점(newest_ts)이 없음 — 전체 수집"}
    return {"mode": "incremental", "oldest": newest_raw, "reason": f"마지막 수집 지점({newest_raw}) 이후만 증분"}


async def export_all(
    web,
    channels,
    *,
    out_root: Path | str = "archive/slack",
    team: str,
    now: datetime | None = None,
    free_plan: bool = False,
    force: bool = False,
    oldest: str | None = None,
    incremental: bool = False,
    max_age_hours: float = BACKUP_MAX_AGE_HOURS,
    sleep=asyncio.sleep,
    backoff_s: float = 5.0,
    max_backoff_s: float = 60.0,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    max_pages: int = MAX_PAGES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
) -> dict:
    """v24 — 여러 채널을 차례로 아카이브한다(읽기 전용 · 부분 실패 뒤 이어서 하기).

    - 채널마다: 24시간 안에 검증된 최신 백업(무결성·완전·조회 범위)이 이미 있으면 건너뛴다(resume).
      `force=True` 면 건너뛰지 않고 증분/전체로 다시 받는다.
    - 실패·미완료 채널은 다음 채널로 계속 진행하고, 실패 뒤 다음 채널 전에는 지수 백오프로 쉰다(429 대비).
    - 메시지를 바꾸는 Slack API 는 부르지 않는다(conversations.history/replies 뿐).
    - 로그에는 채널 ID·건수·오류 종류만 남긴다(메시지 원문·토큰 없음).
    """
    if not isinstance(channels, (list, tuple)) or not channels:
        raise ValueError("channels")
    if backoff_s < 0 or max_backoff_s < backoff_s:
        raise ValueError("backoff")
    now = now.astimezone(KST) if now else datetime.now(KST)
    safe_root = ensure_safe_out(out_root)
    results: list[dict] = []
    consecutive = 0
    for i, channel in enumerate(channels):
        entry: dict = {"channel": channel, "status": "failed", "mode": None, "archive_id": None, "dir": None,
                       "counts": None, "complete": None, "verified": False, "error": None, "reason": None}
        if not force:
            state = backup_status(safe_root, now=now, targets=[channel], team=team, max_age_hours=max_age_hours)
            info = state["channels"].get(channel) or {}
            if state["ok"] and info.get("ok"):
                entry.update({"status": "skipped", "archive_id": info.get("archive_id"),
                              "counts": {"messages": info.get("messages")}, "complete": True, "verified": True,
                              "reason": f"이미 최신 검증 백업 있음({info.get('age_hours')}h 전) — 건너뜀"})
                results.append(entry)
                continue
        plan = next_archive_plan(safe_root, channel, team=team, allow_incremental=incremental)
        chosen = oldest if oldest else plan["oldest"]
        entry["mode"] = "explicit" if oldest else plan["mode"]
        try:
            manifest = await export(
                web, channel, out_root=safe_root, team=team, oldest=chosen, now=now, free_plan=free_plan,
                page_limit=page_limit, max_pages=max_pages, max_seconds=max_seconds,
            )
            verify = _verify_one(Path(manifest["dir"]))
            complete = manifest.get("complete") is True and not manifest.get("missing_ranges")
            entry.update({"archive_id": manifest.get("archive_id"), "dir": manifest.get("dir"),
                          "counts": manifest.get("counts"), "complete": complete, "verified": bool(verify.get("ok"))})
            if verify.get("ok") and complete:
                # v24 리뷰 — 수집 뒤 backup_status 게이트까지 통과해야 성공(전체 조회 사슬 없는 제한 조회 OLDEST 는 실패).
                #   제한·증분(chosen 있음)은 전체 스레드 재검증이 아니므로 연속 사슬만 확인하고, 이어서 할 때는
                #   resume 건너뜀·무료 전환 준비에서 빠진다(require_full=True 기본).
                gate = backup_status(safe_root, now=now, targets=[channel], team=team, max_age_hours=max_age_hours,
                                     require_full=chosen is None)
                info = gate["channels"].get(channel) or {}
                if gate["ok"] and info.get("ok"):
                    entry["status"] = "ok"
                    entry["limited"] = chosen is not None
                    consecutive = 0
                else:
                    entry["status"] = "incomplete"
                    reasons = [str(r) for r in (info.get("reasons") or []) if r][:3]
                    entry["reason"] = ("조회 범위·검증 게이트 실패" +
                                       (f" ({'; '.join(reasons)[:120]})" if reasons else ""))
                    consecutive += 1
            else:
                entry["status"] = "incomplete"
                entry["reason"] = ("무결성 검증 실패" if not verify.get("ok")
                                   else f"수집 미완료(누락 {len(manifest.get('missing_ranges') or [])}건)")
                consecutive += 1
        except Exception as exc:  # noqa: BLE001 - 한 채널 실패가 나머지 채널을 막지 않는다
            detail = " ".join(str(exc).split())[:120]
            entry["error"] = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            entry["rate_limited"] = ("ratelimited" in detail.lower() or "retry-after" in detail.lower()
                                      or "429" in detail)
            consecutive += 1
        results.append(entry)
        if entry["status"] != "ok" and i < len(channels) - 1:
            waited = sleep(min(backoff_s * (2 ** (consecutive - 1)), max_backoff_s))
            if inspect.isawaitable(waited):          # 기본 asyncio.sleep 포함 — 비동기면 반드시 기다린다
                await waited
    index_exists = (safe_root / "index.json").is_file()
    root = verify_archive(safe_root) if index_exists else {"ok": False, "problems": ["index.json 없음"]}
    completed = [r["channel"] for r in results if r["status"] == "ok"]
    skipped = [r["channel"] for r in results if r["status"] == "skipped"]
    failed = [r["channel"] for r in results if r["status"] == "failed"]
    incomplete = [r["channel"] for r in results if r["status"] == "incomplete"]
    return {"ok": not failed and not incomplete and bool(root.get("ok")), "checked_at": now.isoformat(),
            "channels": results, "completed": completed, "skipped": skipped, "failed": failed,
            "incomplete": incomplete, "root_verified": bool(root.get("ok")),
            "root_problems": list(root.get("problems") or [])[:10]}


def archive_all_exit_code(result: dict) -> int:
    """0 = 모두 완료/건너뜀 + 루트 검증 통과 · 2 = 실패·미완료 또는 루트 검증 실패."""
    return 0 if result.get("ok") else 2


def render_archive_all(result: dict) -> str:
    """--archive-all 사람용 요약 — 완료/건너뜀/실패/미완료 채널을 정확히 나열한다(원문·토큰 없음)."""
    lines = [f"다채널 아카이브 --archive-all (기준 {result.get('checked_at')}) — "
             f"{'정상' if result.get('ok') else '확인 필요'}"]
    lines.append(f"- 완료 {len(result.get('completed') or [])}: {', '.join(result.get('completed') or []) or '없음'}")
    lines.append(f"- 건너뜀(이미 최신 검증) {len(result.get('skipped') or [])}: "
                 f"{', '.join(result.get('skipped') or []) or '없음'}")
    lines.append(f"- 실패 {len(result.get('failed') or [])}: {', '.join(result.get('failed') or []) or '없음'}")
    lines.append(f"- 미완료 {len(result.get('incomplete') or [])}: {', '.join(result.get('incomplete') or []) or '없음'}")
    mark = {"ok": "✓", "skipped": "↷", "failed": "✗", "incomplete": "!"}
    for item in result.get("channels") or []:
        counts = item.get("counts") or {}
        tail = item.get("error") or item.get("reason") or ""
        lines.append(f"  [{mark.get(item.get('status'), '?')}] {item['channel']} · {item.get('status')} · "
                     f"모드 {item.get('mode') or '-'} · 메시지 {counts.get('messages', '-')} · "
                     f"complete={item.get('complete')} · 검증={'통과' if item.get('verified') else '실패'}"
                     + (f" — {tail}" if tail else ""))
    lines.append("루트 무결성 검증: " + ("통과" if result.get("root_verified") else "실패"))
    for problem in result.get("root_problems") or []:
        lines.append(f"  - {problem}")
    if not result.get("ok"):
        lines.append("실패·미완료 채널이 있습니다(종료 코드 2) — 다시 --archive-all 하면 완료된 채널은 건너뛰고 이어서 수집합니다.")
    lines.append("읽기 전용(메시지 변경 0) · 유료 호출 0회")
    return "\n".join(lines)


def free_plan_summary(now: datetime, *, env=None, out_root: Path | str | None = None,
                      transition: datetime | str | None = None) -> dict:
    """v24 — 무료 플랜 전환 요약 한 벌: D-day + **아카이브 검증 X/Y** + 연동 앱 수(미지정 안내) + 경고.

    `--free-plan-prep` 와 **같은 검증 기준**을 쓴다: 대상 채널(SLACK_TARGET_CHANNELS)·워크스페이스(SLACK_TEAM_ID)·
    채널 수(SLACK_CHANNEL_COUNT)가 지정돼 있어야 하고, 루트 무결성(verify_archive)과 채널별 최신 24h 검증 백업
    (backup_status — 최신·무결성·complete·조회 범위)이 통과해야 `archive.ok`(그리고 전체 `gate_ok`)가 True 다.
    대상·워크스페이스 미지정, 채널 수 미달, 루트 무결성 실패는 숨기지 않고 사유로 적는다.
    weekly_brief · bot_commands(무료전환) · Daemon 이 이 dict 를 그대로 쓴다(`lines` 포함).
    """
    env = dict(os.environ) if env is None else dict(env)
    now = now.astimezone(KST)
    tr = transition if transition is not None else ((env.get("SLACK_FREE_PLAN_DATE") or "").strip() or None)
    base = Path(out_root) if out_root is not None else Path((env.get("ARCHIVE_DIR") or "archive/slack").strip() or "archive/slack")
    extra_warnings: list[str] = []
    problems: list[str] = []
    try:
        targets = parse_target_channels(env.get("SLACK_TARGET_CHANNELS")) or None
    except ValueError as exc:
        targets = None
        extra_warnings.append(str(exc))
    if targets is None:
        problems.append("대상 채널 미지정(SLACK_TARGET_CHANNELS)")
    team = (env.get("SLACK_TEAM_ID") or "").strip() or None
    if team is None:
        problems.append("워크스페이스 미지정(SLACK_TEAM_ID)")
    backups = None
    if base.is_dir():
        try:
            backups = backup_status(base, now=now, targets=targets, team=team)
        except OSError:
            backups = None
    root_ok = False
    if (base / "index.json").is_file():
        try:
            root = verify_archive(base)
            root_ok = bool(root.get("ok"))
            if not root_ok:
                problems.append("루트 무결성 실패: " + "; ".join(str(x) for x in (root.get("problems") or [])[:2])[:80])
        except OSError:
            root_ok = False
    else:
        problems.append("아카이브 없음")
    total = len(backups["targets"]) if backups is not None else len(targets or [])
    verified = [ch for ch, info in (backups["channels"].items() if backups else []) if info.get("ok")]
    failed = [ch for ch, info in (backups["channels"].items() if backups else []) if not info.get("ok")]
    backups_ok = bool(backups and backups["ok"])
    if backups is not None and not backups_ok:
        for ch in failed[:5]:
            reasons = [str(r) for r in (backups["channels"].get(ch, {}).get("reasons") or []) if r][:1]
            problems.append(f"채널 {ch}: " + (reasons[0] if reasons else "최신 검증 백업 없음/불일치"))
    raw_count = (env.get("SLACK_CHANNEL_COUNT") or "").strip()
    channel_count = None
    if raw_count:
        try:
            channel_count = int(raw_count)
            if channel_count < 0 or channel_count > 100:
                raise ValueError
        except ValueError:
            channel_count = None
            extra_warnings.append("SLACK_CHANNEL_COUNT 형식 오류 — 0~100 정수로 적으세요")
    count_ok = None
    if channel_count is None:
        problems.append("채널 수 미지정(SLACK_CHANNEL_COUNT)")
    else:
        count_ok = len(verified) >= channel_count or channel_count == 0
        if not count_ok:
            problems.append(f"채널 수 미달: 검증 {len(verified)}개 / 대상 {channel_count}개")
    archive_ok = bool(targets and team and backups_ok and root_ok and count_ok is True)
    app_raw = (env.get("SLACK_APP_COUNT") or "").strip()
    app_count = None
    app_reminder = None
    app_line = None
    if not app_raw:
        app_reminder = (f"연동 앱 수 미지정 — Slack → 도구 및 설정 → 앱 관리(slack.com/apps/manage)에서 세어 "
                        f"SLACK_APP_COUNT 로 적으세요 (한도 {FREE_PLAN_APP_LIMIT}개)")
    elif not app_raw.isdigit():
        app_reminder = "SLACK_APP_COUNT 형식 오류 — 0 이상의 정수로 적으세요"
    else:
        app_count = int(app_raw)
        app_line = (f"연동 앱 {app_count}/{FREE_PLAN_APP_LIMIT}" +
                    (" — 한도 초과" if app_count > FREE_PLAN_APP_LIMIT else " — 한도 내"))
    report = free_plan_report(
        now, transition=tr, channel_count=channel_count,
        archived_channels=verified if targets is not None else None, app_count=app_count,
    )
    report["warnings"] = list(extra_warnings) + list(report.get("warnings") or [])
    report["checks"].extend([
        {"name": "채널별 최신 백업", "ok": backups_ok,
         "detail": f"대상 채널 {total}개 · 최신 24시간 이내 · 무결성·완전성·조회 범위 {'통과' if backups_ok else '실패'}"},
        {"name": "대상 채널 목록", "ok": None if targets is None else backups_ok,
         "detail": "SLACK_TARGET_CHANNELS 미지정 — 대상 채널 ID 목록을 적어야 합니다" if targets is None
                   else f"대상 {len(targets)}개 채널 ID 와 대조"},
        {"name": "워크스페이스 ID", "ok": None if team is None else not any(
            "워크스페이스 불일치" in r for info in (backups["channels"].values() if backups else [])
            for r in info.get("reasons") or []),
         "detail": "SLACK_TEAM_ID 미지정 — 워크스페이스 ID 를 적어 manifest.team 과 대조해야 합니다" if team is None
                   else f"SLACK_TEAM_ID {team} — manifest.team 대조"},
        {"name": "루트 무결성", "ok": root_ok, "detail": "verify_archive 통과" if root_ok else "루트 무결성 실패/아카이브 없음"},
    ])
    gate_ok = archive_ok and all(c["ok"] is True for c in report["checks"])
    lines: list[str] = []
    if report["transition"] is None:
        lines.append("무료 플랜 전환일 미지정 (SLACK_FREE_PLAN_DATE)")
    elif report["transitioned"]:
        lines.append(f"이미 무료 플랜으로 전환됨 · 전환일 {report['transition'][:10]} · "
                     f"90일 경계 {report['boundary'][:10]}")
    else:
        lines.append(f"D-{report['days_left']} · 전환일 {report['transition'][:10]} 00:00 KST · "
                     f"90일 경계 {report['boundary'][:10]} (그 전 메시지는 로컬 아카이브에만)")
    if total == 0 and not targets:
        lines.append("아카이브 검증 0/0 채널 — 대상 채널 미지정(SLACK_TARGET_CHANNELS) · 대상 채널 백업이 없습니다")
    elif archive_ok:
        lines.append(f"아카이브 검증 {len(verified)}/{total} 채널 — 최신·무결성·조회 범위 모두 통과")
    else:
        lines.append(f"아카이브 검증 {len(verified)}/{total} 채널 — 확인 필요: " + "; ".join(problems[:3]))
    if app_line:
        lines.append(app_line)
    if app_reminder:
        lines.append(app_reminder)
    if not gate_ok:
        remaining = [f"{c['name']}" for c in report["checks"] if c.get("ok") is not True]
        lines.append("무료 전환 준비 미완료 — 남은 항목: " + ", ".join(remaining[:5]))
    return {**report, "archive": {"verified": len(verified), "total": total, "ok": archive_ok,
                                   "root_ok": root_ok, "backups_ok": backups_ok, "targets": targets or [],
                                   "team": team, "verified_channels": verified, "failed_channels": failed,
                                   "problems": problems},
            "app": {"count": app_count, "limit": FREE_PLAN_APP_LIMIT, "reminder": app_reminder},
            "gate_ok": gate_ok, "lines": lines}

class DemoWeb:
    """--archive --dry-run 용 모의 Slack. 네트워크 요청이 없다."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _call(self, method: str, payload: dict) -> dict:
        self.calls.append((method, dict(payload)))
        if method == "auth.test":
            return {"ok": True, "team_id": "TDEMO"}
        if method == "conversations.history":
            return {
                "ok": True,
                "messages": [
                    {"ts": "1733700000.000100", "user": "U1", "text": "[안건] 회의록 자동화 방안",
                     "thread_ts": "1733700000.000100", "reply_count": 2},
                    {"ts": "1733700000.000200", "user": "U1", "text": "[상태]"},
                    {
                        "ts": "1733700000.000300",
                        "user": "U2",
                        "text": "[DOPI-REQ] 합의안 실행 검토\n• 업무 ID: JARVIS-demo1",
                        "thread_ts": "1733700000.000300",
                        "reply_count": 1,
                    },
                    {
                        "ts": "1733700000.000400",
                        "user": "U2",
                        "text": "[DOPI-REQ] 합의안 실행 검토\n• 업무 ID: JARVIS-demo2",
                        "thread_ts": "1733700000.000400",
                        "reply_count": 0,
                    },
                ],
            }
        if method == "conversations.replies":
            root = payload["ts"]
            if root == "1733700000.000100":
                return {
                    "ok": True,
                    "messages": [
                        {"ts": root, "user": "U1", "text": "[안건] 회의록 자동화 방안"},
                        {"ts": "1733700000.000110", "user": "U1", "thread_ts": root,
                         "text": "[TOKEN-LOG]\ngroq-free debate 100+20 tokens USD 0.0000"},
                        {"ts": "1733700000.000120", "user": "U1", "thread_ts": root,
                         "text": "[DOPI-DONE] 토론 종료 — 합의 도달\n• 업무 ID: JARVIS-demo1"},
                    ],
                }
            if root == "1733700000.000300":
                return {
                    "ok": True,
                    "messages": [
                        {"ts": root, "user": "U2", "text": "[DOPI-REQ] 합의안 실행 검토\n• 업무 ID: JARVIS-demo1"},
                        {"ts": "1733700000.000310", "user": "U1", "thread_ts": root,
                         "text": "[DOPI-DONE] 토론 종료 — 합의 도달\n• 업무 ID: JARVIS-demo1"},
                    ],
                }
            return {"ok": True, "messages": [{"ts": root, "user": "U2", "text": "[DOPI-REQ] 합의안 실행 검토"}]}
        raise AssertionError(f"unexpected method {method}")
