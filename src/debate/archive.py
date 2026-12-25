"""Slack 채널 로컬 아카이브 — 무료 플랜(90일 이력) 전환 대비.

dobi 워크스페이스의 Slack Pro 체험이 2027-01-01에 끝나 2027-01-02 무료 플랜으로
전환되면 90일 이전 메시지·파일은 열람할 수 없다. 전환 전에 채널의 최상위 메시지와
스레드 답글을 로컬에 남겨 두려는 도구다.

원칙:
  - conversations.history 는 최상위 메시지만 준다. 스레드가 달린 메시지는
    conversations.replies 로 답글 전체를 따로 받는다.
  - 얻지 못한 구간은 누락(missing_ranges)으로 기록해 '수집 성공'과 구분한다.
    무료 플랜 90일 가드는 SLACK_FREE_PLAN=1 일 때만 적용한다 — 전환 전에 과거
    기록을 백업하면서 90일 제한을 먼저 걸면 오히려 보존해야 할 데이터를 놓친다.
  - 파일은 내려받지 않고 id·name·size·mimetype 메타데이터만 남긴다.
  - manifest.json 에 요청/수집 범위, 개수, 누락 구간, 파일별 SHA-256, complete
    여부를 남겨 나중에 무결성을 확인할 수 있게 한다.
  - 아카이브 폴더(기본 archive/)는 .gitignore 로 커밋에서 제외한다.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))
SCHEMA_VERSION = 1
FREE_PLAN_HISTORY_DAYS = 90
DEFAULT_PAGE_LIMIT = 200
MAX_PAGES = 60
#: 예: 20261226T023000+0900
STAMP_FORMAT = "%Y%m%dT%H%M%S%z"

SIGNAL_PATTERNS: dict[str, re.Pattern[str]] = {
    "dopi_req": re.compile(r"^\s*\[DOPI-REQ\]", re.M),
    "dopi_done": re.compile(r"^\s*\[DOPI-DONE\]", re.M),
    "agenda": re.compile(r"^\s*\[(?:안건|DEBATE)\]", re.M | re.I),
    "status": re.compile(r"^\s*\[(?:상태|STATUS)\]\s*$", re.M | re.I),
    "token_log": re.compile(r"^\s*\[TOKEN-(?:LOG|REPORT)\]", re.M),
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
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf8") as f:
        f.write(text)
        f.flush()
    tmp.replace(path)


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


async def _replies(web, channel: str, ts: str, page_limit: int, max_pages: int) -> tuple[list[dict], bool]:
    collected: list[dict] = []
    cursor = None
    pages = 0
    ok = True
    while True:
        params: dict[str, Any] = {"channel": channel, "ts": ts, "limit": page_limit}
        if cursor:
            params["cursor"] = cursor
        page = await web._call("conversations.replies", params)
        pages += 1
        for m in page.get("messages") or []:
            if isinstance(m, dict) and "ts" in m and m["ts"] != ts:
                collected.append(_trim(m))
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            if page.get("has_more"):
                ok = False
            break
        if pages >= max_pages:
            ok = False
            break
    collected.sort(key=lambda m: float(m["ts"]))
    return collected, ok


async def collect(
    web,
    channel: str,
    *,
    oldest: str | None = None,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    max_pages: int = MAX_PAGES,
    missing: list[dict] | None = None,
) -> dict:
    """채널의 최상위 메시지와 스레드 답글을 모은다. 누락은 missing 에 쌓는다."""
    missing = [] if missing is None else missing
    messages: list[dict] = []
    cursor = None
    pages = 0
    truncated = False
    while True:
        params: dict[str, Any] = {"channel": channel, "limit": page_limit}
        if oldest:
            params["oldest"] = oldest
        if cursor:
            params["cursor"] = cursor
        page = await web._call("conversations.history", params)
        pages += 1
        for m in page.get("messages") or []:
            if isinstance(m, dict) and "ts" in m:
                messages.append(_trim(m))
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            if page.get("has_more"):
                truncated = True
                missing.append({"kind": "history", "reason": "history_pagination_incomplete"})
            break
        if pages >= max_pages:
            truncated = True
            missing.append({"kind": "history", "reason": "max_pages_reached", "pages": pages})
            break
    messages.sort(key=lambda m: float(m["ts"]))

    threads: dict[str, list[dict]] = {}
    for m in messages:
        if m.get("thread_ts") != m.get("ts"):
            continue
        if not (m.get("reply_count") or m.get("latest_reply")):
            continue
        replies, ok = await _replies(web, channel, m["ts"], page_limit, max_pages)
        if replies:
            threads[m["ts"]] = replies
        if not ok:
            missing.append({"kind": "thread", "ts": m["ts"], "reason": "replies_pagination_incomplete"})

    return {"messages": messages, "threads": threads, "pages": pages, "truncated": truncated}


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
            "dir": manifest["dir"],
            "created_at": manifest["created_at"],
            "complete": manifest["complete"],
            "counts": manifest["counts"],
            "manifest_sha256": sha256_file(manifest_path),
        }
    )
    _atomic_text(index_path, json.dumps(index, ensure_ascii=False, indent=2))
    return index_path


def apply_free_plan_guard(oldest: str | None, now: datetime, free_plan: bool) -> tuple[str | None, dict | None]:
    """무료 플랜이면 OLDEST 를 90일 경계로 자른다. (적용값, 누락 기록) 을 돌려준다."""
    if not free_plan:
        return oldest, None
    cutoff_ts = f"{(now - timedelta(days=FREE_PLAN_HISTORY_DAYS)).timestamp():.6f}"
    if not oldest or oldest == "0" or float(oldest) < float(cutoff_ts):
        return cutoff_ts, {
            "kind": "history",
            "from": oldest or "0",
            "to": cutoff_ts,
            "reason": "free_plan_90d_limit",
        }
    return oldest, None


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
) -> dict:
    """한 번의 스냅샷을 만들고 manifest 를 돌려준다."""
    now = now.astimezone(KST) if now else datetime.now(KST)
    missing: list[dict] = []
    applied_oldest, gap = apply_free_plan_guard(oldest, now, free_plan)
    if gap:
        missing.append(gap)

    data = await collect(
        web, channel, oldest=applied_oldest, page_limit=page_limit, max_pages=max_pages, missing=missing
    )
    messages, threads = data["messages"], data["threads"]
    signals = extract_signals(messages, threads)
    pending = pending_tasks(signals)
    stamp = now.strftime(STAMP_FORMAT)
    archive_id = f"{channel}-{stamp}"
    out_root = Path(out_root)
    archive_dir = out_root / team / channel / stamp
    archive_dir.mkdir(parents=True, exist_ok=True)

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
    files = {
        p.name: {"sha256": sha256_file(p), "bytes": p.stat().st_size} for p in (messages_path, summary_path)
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
        "files": files,
        "complete": not missing and not data["truncated"],
    }
    manifest_path = archive_dir / "manifest.json"
    _atomic_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    _update_index(out_root, manifest)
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
                    {"ts": "1733700000.000100", "user": "U1", "text": "[안건] 회의록 자동화 방안", "thread_ts": "1733700000.000100", "reply_count": 2},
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
                        {"ts": "1733700000.000110", "user": "U1", "thread_ts": root, "text": "[TOKEN-LOG]\ngroq-free debate 100+20 tokens USD 0.0000"},
                        {"ts": "1733700000.000120", "user": "U1", "thread_ts": root, "text": "[DOPI-DONE] 토론 종료 — 합의 도달\n• 업무 ID: JARVIS-demo1"},
                    ],
                }
            if root == "1733700000.000300":
                return {
                    "ok": True,
                    "messages": [
                        {"ts": root, "user": "U2", "text": "[DOPI-REQ] 합의안 실행 검토\n• 업무 ID: JARVIS-demo1"},
                        {"ts": "1733700000.000310", "user": "U1", "thread_ts": root, "text": "[DOPI-DONE] 토론 종료 — 합의 도달\n• 업무 ID: JARVIS-demo1"},
                    ],
                }
            return {"ok": True, "messages": [{"ts": root, "user": "U2", "text": "[DOPI-REQ] 합의안 실행 검토"}]}
        raise AssertionError(f"unexpected method {method}")
