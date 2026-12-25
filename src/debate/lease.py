"""한 state 폴더를 두 실행 주체(로컬 PC·클라우드 작업·수동 --once)가 동시에 쓰지 못하게 하는 임대.

`state/lease.json` 에 owner·heartbeat_at·ttl_s 를 남긴다.

  - acquire(root, owner, ttl_s): 같은 owner 면 갱신. 다른 owner 의 임대가 아직 살아 있으면 False.
    오래된 heartbeat(ttl_s 초과)는 만료로 보고 넘겨받는다(죽은 프로세스가 잠그지 않게).
  - renew(root, owner, ttl_s): 임대가 여전히 내 것이면 heartbeat 를 갱신하고 True.
  - release(root, owner): 내 임대일 때만 지운다.

이 임대는 같은 state 폴더를 공유할 때만 유효하다 — 로컬 PC 와 클라우드가 서로 다른 state 를 쓰면
서로를 보지 못한다. 그래서 CLOUD.md 는 "둘 중 하나만 켜라"고 안내한다.
"""

from __future__ import annotations

import json
import os
import socket
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
NAME = "lease.json"


def default_owner() -> str:
    """임대 주인 이름. JARVIS_OWNER 가 있으면 그것, 없으면 호스트:pid."""
    env_owner = (os.getenv("JARVIS_OWNER") or "").strip()
    return env_owner or f"{socket.gethostname()}:{os.getpid()}"


def _path(root: Path | str) -> Path:
    return Path(root) / "state" / NAME


def _read(root: Path | str) -> dict | None:
    try:
        data = json.loads(_path(root).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(root: Path | str, data: dict) -> None:
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _alive(entry: dict | None, now_epoch: float) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        heartbeat = float(entry.get("heartbeat_epoch"))
        ttl = float(entry.get("ttl_s"))
    except (TypeError, ValueError):
        return False
    return now_epoch - heartbeat < ttl


def acquire(root: Path | str, owner: str, ttl_s: int, *, now_epoch: float | None = None) -> bool:
    """임대를 잡는다. 다른 주인이 살아 있는 임대를 쥐고 있으면 False."""
    now_epoch = time.time() if now_epoch is None else now_epoch
    current = _read(root)
    if current and current.get("owner") not in (None, owner) and _alive(current, now_epoch):
        return False
    _write(root, {
        "owner": owner, "ttl_s": int(ttl_s), "heartbeat_epoch": now_epoch,
        "heartbeat_at": datetime.fromtimestamp(now_epoch, KST).isoformat(),
        "host": socket.gethostname(), "pid": os.getpid(),
    })
    return True


def renew(root: Path | str, owner: str, ttl_s: int, *, now_epoch: float | None = None) -> bool:
    """내 임대면 heartbeat 를 갱신한다. 임대가 없거나 다른 주인이면 False."""
    now_epoch = time.time() if now_epoch is None else now_epoch
    current = _read(root)
    if not current or current.get("owner") != owner:
        return False
    if not _alive(current, now_epoch):
        return False
    current.update(ttl_s=int(ttl_s), heartbeat_epoch=now_epoch,
                   heartbeat_at=datetime.fromtimestamp(now_epoch, KST).isoformat())
    _write(root, current)
    return True


def release(root: Path | str, owner: str) -> bool:
    """내 임대일 때만 지운다."""
    current = _read(root)
    if current and current.get("owner") == owner:
        try:
            _path(root).unlink()
        except OSError:
            return False
        return True
    return False


def describe(root: Path | str) -> str:
    current = _read(root)
    if not current:
        return "임대 없음"
    return f"owner={current.get('owner')} · heartbeat={current.get('heartbeat_at')} · ttl={current.get('ttl_s')}s"
