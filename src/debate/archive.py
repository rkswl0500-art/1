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
import json
import os
import re
import subprocess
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

#: Slack 메시지는 앞에 멘션이 붙을 수 있다(`<@U…|이름> [DOPI-REQ] …`). 태그는 줄 앞이나 멘션 뒤에 온다.
_MENTION = r"(?:<@[^>\s]+>\s*)?"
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
    """0600 파일, 0700 폴더로 원자적 교체. 아카이브 원문이 남는 곳이다."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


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
    collected.sort(key=lambda m: float(m["ts"]))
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
    collected.sort(key=lambda m: float(m["ts"]))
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


def extract_signals(messages: list[dict], threads: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """[DOPI-REQ]·[DOPI-DONE]·[안건]·[상태]·[TOKEN-LOG] 신호를 뽑는다."""
    signals: dict[str, list[dict]] = {k: [] for k in SIGNAL_PATTERNS}
    entries: list[tuple[dict, str | None]] = [(m, m.get("thread_ts")) for m in messages]
    for root, replies in threads.items():
        entries.extend((r, r.get("thread_ts") or root) for r in replies)
    for m, thread_ts in entries:
        text = m.get("text") or ""
        for kind, pattern in SIGNAL_PATTERNS.items():
            if not pattern.search(text):
                continue
            match = TASK_ID_RE.search(text)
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
        items.sort(key=lambda s: float(s["ts"]))
    return signals


def pending_tasks(signals: dict[str, list[dict]]) -> list[dict]:
    """DOPI-REQ 가 있는데 DOPI-DONE 이 없는 업무를 골라낸다."""
    reqs: dict[str, dict] = {}
    for s in signals["dopi_req"]:
        task = s.get("task_id") or f"ts:{s['ts']}"
        reqs[task] = s
    done = {s["task_id"] for s in signals["dopi_done"] if s.get("task_id")}
    return [
        {"task_id": task, "ts": s["ts"], "thread_ts": s.get("thread_ts"), "text": (s["text"] or "")[:400]}
        for task, s in reqs.items()
        if task not in done
    ]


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
    return str(message.get("username") or message.get("user") or ("봇" if message.get("bot_id") else "알 수 없음"))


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
    out = [f"{level} {arrow}{stamp[11:]} · {_who(message)} · {', '.join(meta)}", ""]
    text = (message.get("text") or "").rstrip()
    if text:
        out += ["> " + line if line else ">" for line in text.splitlines()]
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
            out.append(f"- 첨부: `{f.get('name') or f.get('id') or '?'}` ({size_text}{', ' + str(f['mimetype']) if f.get('mimetype') else ''})")
    out.append("")
    return out


def render_transcript(doc: dict) -> str:
    """아카이브 문서를 사람이 읽는 대화록 Markdown 으로. 최상위 메시지를 날짜별로 묶고
    스레드 답글은 부모 바로 아래에 붙인다."""
    counts = doc.get("counts") or {}
    lines = [
        f"# Slack 대화록 — {doc.get('channel', '?')} ({doc.get('team', '?')})",
        "",
        f"- 수집 시각: {doc.get('captured_at')}",
        f"- 최상위 메시지 {counts.get('messages', 0)}건 · 스레드 {counts.get('threads', 0)}개 · "
        f"답글 {counts.get('replies', 0)}건 · 신호 {counts.get('signals', 0)}건",
        "",
    ]
    messages = doc.get("messages") or []
    threads = doc.get("threads") or {}
    if not messages:
        lines.append("_메시지 없음_")
        lines.append("")
        return "\n".join(lines)
    day = None
    orphans: list[dict] = []
    parents = {m.get("ts") for m in messages}
    for ts, replies in threads.items():
        if ts not in parents:
            orphans.extend(replies or [])
    for m in sorted(messages + orphans, key=lambda x: float(x.get("ts") or 0)):
        this_day = _fmt_ts(m.get("ts"))[:10]
        if this_day != day:
            day = this_day
            lines += [f"## {day}", ""]
        lines += _transcript_block(m)
        for r in sorted(threads.get(m.get("ts"), []) or [], key=lambda x: float(x.get("ts") or 0)):
            lines += _transcript_block(r, reply=True)
    if not lines[-1]:
        lines.pop()
    lines.append("")
    return "\n".join(lines)


def _update_index(out_root: Path, manifest: dict) -> Path:
    index_path = out_root / "index.json"
    try:
        index = json.loads(index_path.read_text(encoding="utf8"))
    except (FileNotFoundError, ValueError):
        index = {"schema_version": SCHEMA_VERSION, "runs": []}
    if not isinstance(index, dict) or not isinstance(index.get("runs"), list):
        index = {"schema_version": SCHEMA_VERSION, "runs": []}
    manifest_path = Path(manifest["dir"]) / "manifest.json"
    index["runs"].append(
        {
            "archive_id": manifest["archive_id"],
            "channel": manifest.get("channel"),
            "team": manifest.get("team"),
            "dir": manifest["dir"],
            "created_at": manifest["created_at"],
            "complete": manifest["complete"],
            "counts": manifest["counts"],
            "manifest_sha256": sha256_file(manifest_path),
        }
    )
    _atomic_text(index_path, json.dumps(index, ensure_ascii=False, indent=2))
    return index_path


def _verify_one(folder: Path) -> dict:
    """아카이브 폴더 하나(manifest.json 이 있는 폴더)를 검증한다.

    파일별 SHA-256·바이트 크기, 필수 파일, manifest counts 와 messages.json 의 실제 건수,
    archive_id 일치를 본다. problems 가 비어야 ok.
    """
    problems: list[str] = []
    warnings: list[str] = []
    result = {"dir": str(folder), "archive_id": None, "ok": False, "checked_files": 0,
              "problems": problems, "warnings": warnings}
    manifest_path = folder / "manifest.json"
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
    result["archive_id"] = manifest.get("archive_id")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        problems.append("manifest.json 에 files 객체가 없습니다")
        files = {}
    schema = manifest.get("schema_version")
    required = REQUIRED_FILES if isinstance(schema, int) and schema >= 2 else REQUIRED_FILES[:2]
    for name in required:
        if name not in files:
            problems.append(f"manifest.json 의 files 에 {name} 가 없습니다")
    for name, meta in files.items():
        if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
            problems.append(f"manifest files[{name}] 형식이 올바르지 않습니다")
            continue
        if Path(name).name != name or name in {".", ".."}:
            problems.append(f"manifest files[{name}] 경로가 폴더 밖을 가리킵니다")
            continue
        fpath = folder / name
        if not fpath.is_file():
            problems.append(f"누락된 파일: {name}")
            continue
        size = fpath.stat().st_size
        if "bytes" in meta and size != meta["bytes"]:
            problems.append(f"크기 불일치: {name} (기대 {meta['bytes']} · 실제 {size})")
        digest = sha256_file(fpath)
        if digest != meta["sha256"]:
            problems.append(f"SHA-256 불일치: {name} (기대 {meta['sha256'][:12]}… · 실제 {digest[:12]}…)")
        result["checked_files"] += 1
    extras = sorted(
        p.name for p in folder.iterdir()
        if p.is_file() and p.name not in files and p.name != "manifest.json"
    )
    if extras:
        warnings.append("매니페스트에 없는 파일: " + ", ".join(extras))

    doc = None
    msg_path = folder / "messages.json"
    if msg_path.is_file():
        try:
            doc = json.loads(msg_path.read_text(encoding="utf8"))
        except (OSError, ValueError) as exc:
            problems.append(f"messages.json 을 읽지 못했습니다: {type(exc).__name__}")
    if isinstance(doc, dict):
        threads = doc.get("threads") if isinstance(doc.get("threads"), dict) else {}
        signals = doc.get("signals") if isinstance(doc.get("signals"), dict) else {}
        actual = {
            "messages": len(doc.get("messages") or []),
            "threads": len(threads),
            "replies": sum(len(v) for v in threads.values() if isinstance(v, list)),
            "signals": sum(len(v) for v in signals.values() if isinstance(v, list)),
            "pending_tasks": len(doc.get("pending_tasks") or []),
        }
        expected = manifest.get("counts")
        if expected != actual:
            problems.append(f"건수 불일치: manifest {expected} · messages.json {actual}")
        if doc.get("archive_id") != manifest.get("archive_id"):
            problems.append("archive_id 불일치: manifest 와 messages.json")
    if manifest.get("complete") is False:
        warnings.append("수집이 완료되지 않은 아카이브입니다 (complete=false) — missing_ranges 확인")
    result["ok"] = not problems
    return result


def _resolve_run_dir(root: Path, run: dict) -> Path | None:
    """index.json 의 run 항목 → 실제 폴더. 루트 안에서 archive_id 로 먼저 찾고, 없으면 기록된 dir 를 본다.

    다른 PC 로 복사한 아카이브나 다른 경로에 같은 이름으로 복원한 경우에도 루트 안의
    사본을 검증하도록, 루트 밖의 오래된 절대경로를 그대로 믿지 않는다.
    """
    archive_id = run.get("archive_id")
    if isinstance(archive_id, str) and archive_id:
        for mp in sorted(root.rglob("manifest.json")):
            try:
                manifest = json.loads(mp.read_text(encoding="utf8"))
            except (OSError, ValueError):
                continue
            if isinstance(manifest, dict) and manifest.get("archive_id") == archive_id:
                return mp.parent
    raw = run.get("dir")
    if isinstance(raw, str) and raw:
        candidate = Path(raw)
        if candidate.is_dir() and (candidate / "manifest.json").is_file():
            return candidate
    return None


def verify_archive(path: Path | str) -> dict:
    """아카이브 폴더(manifest.json 포함) 또는 루트(index.json 포함)를 검증한다.

    돌려주는 값: ok, path, archives, files_checked, problems, warnings, results.
    index.json 이 있으면 모든 run 의 manifest_sha256 도 대조하고, index 에 없는
    아카이브 폴더는 경고로 남긴다.
    """
    p = Path(path).expanduser()
    report: dict = {"ok": False, "path": str(p), "archives": 0, "files_checked": 0,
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

    if p.is_file():
        problems.append("폴더 경로가 아닙니다")
        return report
    if (p / "manifest.json").is_file():
        add(_verify_one(p))
    else:
        index_path = p / "index.json"
        index = None
        if index_path.is_file():
            try:
                index = json.loads(index_path.read_text(encoding="utf8"))
            except (OSError, ValueError) as exc:
                problems.append(f"index.json 을 읽지 못했습니다: {type(exc).__name__}")
            if index is not None and (not isinstance(index, dict) or not isinstance(index.get("runs"), list)):
                problems.append("index.json 형식이 올바르지 않습니다")
                index = None
        if index is not None and index.get("runs"):
            listed: set[Path] = set()
            for run in index["runs"]:
                if not isinstance(run, dict):
                    problems.append("index.json runs 항목이 객체가 아닙니다")
                    continue
                folder = _resolve_run_dir(p, run)
                if folder is None:
                    problems.append(f"index 의 run 을 찾지 못했습니다: {run.get('archive_id')} ({run.get('dir')})")
                    continue
                one = _verify_one(folder)
                expected_hash = run.get("manifest_sha256")
                mpath = folder / "manifest.json"
                if isinstance(expected_hash, str) and mpath.is_file() and sha256_file(mpath) != expected_hash:
                    one["problems"].append("manifest_sha256 이 index 기록과 다릅니다 (manifest.json 변조 의심)")
                    one["ok"] = False
                add(one)
                listed.add(folder.resolve())
            for mp in sorted(p.rglob("manifest.json")):
                if mp.parent.resolve() not in listed:
                    warnings.append(f"index 에 없는 아카이브 폴더: {mp.parent}")
        elif index is not None:
            problems.append("index.json 에 아카이브 run 이 없습니다")
        else:
            found = sorted(mp.parent for mp in p.rglob("manifest.json"))
            if not found:
                problems.append("manifest.json 또는 index.json 이 없습니다")
            for folder in found:
                add(_verify_one(folder))
    report["archives"] = len(results)
    report["files_checked"] = sum(r.get("checked_files", 0) for r in results)
    report["ok"] = not problems and bool(results)
    return report


def render_verify(report: dict) -> str:
    """--verify-archive 결과를 사람이 읽는 문장으로."""
    lines = [f"아카이브 무결성 검증: {report['path']}"]
    lines.append(f"  아카이브 {report['archives']}개 · 파일 {report['files_checked']}개 SHA-256 대조")
    for one in report["results"]:
        mark = "✓" if one["ok"] else "✗"
        lines.append(f"  [{mark}] {one.get('archive_id') or Path(one['dir']).name} — {one['dir']}")
    if report["problems"]:
        lines.append(f"문제 {len(report['problems'])}건:")
        for msg in report["problems"]:
            lines.append(f"  - {msg}")
    if report["warnings"]:
        lines.append(f"주의 {len(report['warnings'])}건:")
        for msg in report["warnings"]:
            lines.append(f"  - {msg}")
    lines.append("결과: " + ("통과 — 파일 해시·건수가 매니페스트와 일치합니다" if report["ok"] else "실패 — 문제를 해결하기 전에는 이 아카이브를 믿지 마세요"))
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

    transition: 무료 플랜으로 바뀌는 날(YYYY-MM-DD 또는 datetime, 기본 00:00 KST).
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
    if tr is not None:
        days_left = (tr.date() - now.date()).days
        if days_left < 0:
            warnings.append(
                f"이미 무료 플랜으로 전환된 날({tr.date().isoformat()})이 지났습니다 — "
                f"90일 경계({boundary.date().isoformat()}) 이전 대화는 Slack 앱에서 더 이상 볼 수 없고 로컬 아카이브에만 남습니다."
            )
        elif days_left == 0:
            warnings.append("오늘이 무료 플랜 전환일입니다 — 남은 시간 안에 마지막 --archive 를 실행하세요.")
        elif days_left <= 3:
            warnings.append(f"전환까지 {days_left}일 남았습니다 — 전환 전 마지막 --archive 를 실행하세요.")
        checks.append({
            "name": "90일 경계",
            "ok": days_left > 0,
            "detail": f"전환 {tr.date().isoformat()} (D-{days_left}) · 이 시각 이전 메시지가 잠김: {boundary.date().isoformat()} 00:00 KST 부터",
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
        if boundary is not None and oldest and float(oldest) < boundary.timestamp():
            warnings.append(
                f"가장 오래된 메시지({oldest_day})는 이미 90일 경계({boundary.date().isoformat()}) 이전입니다 — "
                "전환 후 Slack 에서는 안 보이고 이 로컬 아카이브에만 남습니다."
            )
        if boundary is not None and newest and float(newest) < boundary.timestamp():
            warnings.append(f"가장 최근 메시지({newest_day})도 90일 경계 이전입니다 — 최신 메시지가 빠졌을 수 있으니 다시 실행하세요.")
        if newest and (now - datetime.fromtimestamp(float(newest), KST)).total_seconds() > 86400:
            warnings.append(f"최신 수집 시각({newest_day})이 하루 넘게 지났습니다 — 전환 전에 다시 --archive 하세요.")
        if manifest.get("channel") and manifest["channel"] not in channels:
            channels.append(manifest["channel"])

    if channel_count is not None:
        if channel_count < 0:
            raise ValueError("SLACK_CHANNEL_COUNT")
        archived_n = len(set(channels))
        ok = archived_n >= channel_count or channel_count == 0
        if not ok:
            warnings.append(f"아카이브하지 않은 채널이 {channel_count - archived_n}개 있습니다 — 90일 이전 대화가 잠기기 전에 --archive 로 각 채널을 남기세요.")
        checks.append({"name": "채널 수", "ok": ok, "detail": f"채널 {channel_count}개 중 아카이브한 채널 {archived_n}개"})
    else:
        checks.append({"name": "채널 수", "ok": None, "detail": "미지정 — SLACK_CHANNEL_COUNT(아카이브할 채널 수)로 적으면 누락 채널을 경고합니다"})
        warnings.append("채널 수가 지정되지 않았습니다 — SLACK_CHANNEL_COUNT 로 아카이브할 채널 수를 적어 주세요 (체크리스트 템플릿).")

    if app_count is not None:
        if app_count < 0:
            raise ValueError("SLACK_APP_COUNT")
        ok = app_count < FREE_PLAN_APP_LIMIT
        if app_count >= FREE_PLAN_APP_LIMIT:
            warnings.append(f"연동 앱이 {app_count}개로 무료 플랜 한도({FREE_PLAN_APP_LIMIT}개)에 닿았습니다 — 넘으면 새 앱을 설치할 수 없습니다.")
        elif app_count >= FREE_PLAN_APP_LIMIT - 2:
            warnings.append(f"연동 앱이 {app_count}개로 한도({FREE_PLAN_APP_LIMIT}개)에 가깝습니다 — 쓰지 않는 앱을 정리하세요.")
        checks.append({"name": "연동 앱 수", "ok": ok, "detail": f"연동 앱 {app_count} / {FREE_PLAN_APP_LIMIT}"})
    else:
        checks.append({"name": "연동 앱 수", "ok": None, "detail": f"미지정 — Slack 관리 → 앱에서 세어 SLACK_APP_COUNT 로 적으세요 (한도 {FREE_PLAN_APP_LIMIT}개)"})
        warnings.append(f"연동 앱 수가 지정되지 않았습니다 — SLACK_APP_COUNT 로 세어 적어 주세요 (무료 플랜 한도 {FREE_PLAN_APP_LIMIT}개).")

    return {
        "generated_at": now.isoformat(),
        "transition": tr.isoformat() if tr else None,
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
        f"- [ ] Slack 관리 → 앱 에서 연동 앱 수를 세어 {FREE_PLAN_APP_LIMIT}개 이하인지 확인 (쓰지 않는 앱은 정리)",
        "- [ ] 90일 경계 이전 메시지의 로컬 아카이브를 외장 드라이브·개인 클라우드 등 두 곳 이상에 보관",
        "- [ ] ⚠ 아카이브 원문을 공개 Git 저장소에 절대 커밋하지 않는다 (.gitignore·별도 폴더 확인)",
        "- [ ] 무료 플랜 전환 후에는 Slack 에서 90일 이전 파일을 내려받을 수 없으니 필요한 파일은 전에 내려받기",
        "",
    ]
    return "\n".join(lines)


def write_checklist(root: Path | str, report: dict) -> Path:
    """점검표를 아카이브 루트에 0600 으로 원자적 저장."""
    path = Path(root) / CHECKLIST_NAME
    _atomic_text(path, render_free_plan_checklist(report))
    return path


def channel_count_from_index(out_root: Path | str) -> list[str]:
    """index.json 에 기록된 아카이브 채널 목록(중복 제거)."""
    try:
        index = json.loads((Path(out_root) / "index.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return []
    runs = index.get("runs") if isinstance(index, dict) else None
    if not isinstance(runs, list):
        return []
    return sorted({r.get("channel") for r in runs if isinstance(r, dict) and r.get("channel")})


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
    ts_values = [m["ts"] for m in messages]
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "archive_id": archive_id,
        "team": team,
        "channel": channel,
        "created_at": now.isoformat(),
        "dir": str(archive_dir),
        "requested_range": {"oldest": oldest, "oldest_applied": applied_oldest},
        "collected_range": {
            "oldest_ts": min(ts_values) if ts_values else None,
            "newest_ts": max(ts_values) if ts_values else None,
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
