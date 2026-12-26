"""한 state 폴더를 두 실행 주체(로컬 PC·클라우드 작업·수동 --once)가 동시에 쓰지 못하게 하는 임대.

`state/lease.json` 에 owner·token(실행별 고유 ID)·heartbeat 를 남긴다.

  - acquire(root, owner, ttl_s): 임대를 잡고 이번 실행의 token 을 돌려준다(실패하면 None).
    같은 owner 이름을 쓰는 다른 실행이 살아 있으면(다른 token) 거부한다 — 이름이 같다고 덮어쓰지 않는다.
    다른 owner 의 임대가 아직 살아 있으면 거부한다. heartbeat 가 ttl_s 를 넘긴 죽은 임대는 인계한다.
  - renew(root, owner, token, ttl_s): 내 token 의 임대가 살아 있을 때만 heartbeat 를 갱신.
  - release(root, owner, token): 내 token 일 때만 지운다. 다른 실행이 잡은 임대는 못 지운다.
  - 모든 읽기-쓴기-바꾸기는 FileLock(state/lease.lock)으로 감싼다.

운영 주체 모드(`state/owner-mode.json`, pc | cloud):
  - 한 state 는 한 번에 한 주체만 쓴다. 처음 실행이 모드를 고정하고, 반대 주체는 명시적으로
    `jarvis-daemon --set-owner-mode cloud|pc` 로 바뀐 뒤에만 실행된다(로컬↔클라우드 중복 게시 방지).

적용 범위(중요):
  이 임대·운영 주체 모드는 **같은 state 폴더를 쓰는 실행끼리만** 유효하다. 로컬 PC 와 클라우드가
  서로 다른 state 를 쓰면 상대의 임대도 운영 주체 모드도 보이지 않으므로, 조용히 둘 다 돌면 같은 글이
  두 번 게시된다(split-brain). 그래서 24시간 클라우드 단독 운영을 기본으로 한다:
    - 클라우드(VM·compose·Actions)만 `JARVIS_ROLE=cloud` 로 켜고, PC 데몬·자동 시작 작업·스케줄러는 끈다.
    - 클라우드로 옮길 때는 PC 데몬을 먼저 멈추고(state/ 복사, 살아 있는 lease.json 은 지우거나 ttl 경과)
      `jarvis-daemon --set-owner-mode cloud` 로 운영 주체를 명시적으로 바꾼 뒤 켠다.
    - PC 로 되돌릴 때도 반대 순서로: 클라우드 정지 → `--set-owner-mode pc`.
  이 규칙은 `SINGLE_WRITER_SCOPE` 로 노출하고, 역할이 어긋난 실행을 거부할 때 메시지에 붙인다.
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from filelock import FileLock, Timeout

KST = timezone(timedelta(hours=9))
NAME = "lease.json"
LOCK_NAME = "lease.lock"
MODE_NAME = "owner-mode.json"
MODES = ("pc", "cloud")

#: 임대·운영 주체 모드의 적용 범위. state 폴더를 함께 쓰는 실행끼리만 서로 보인다.
#: PC 와 클라우드가 각자의 state 를 쓰면 split-brain 을 막지 못하므로 클라우드 단독이면 PC 는 끈다.
SINGLE_WRITER_SCOPE = (
    "임대·운영 주체 모드는 같은 state 폴더를 쓰는 실행끼리만 유효합니다 — PC 와 클라우드는 한쪽만 켜세요 "
    "(24시간 클라우드 단독이면 VM·compose 를 JARVIS_ROLE=cloud 로 돌리고 PC 데몬·자동 시작 작업은 끔)."
)


def default_owner() -> str:
    """임대 주인 이름. JARVIS_OWNER 가 있으면 그것, 없으면 호스트:pid."""
    env_owner = (os.getenv("JARVIS_OWNER") or "").strip()
    return env_owner or f"{socket.gethostname()}:{os.getpid()}"


def _state_dir(root: Path | str) -> Path:
    path = Path(root) / "state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _lock(root: Path | str) -> FileLock:
    return FileLock(str(_state_dir(root) / LOCK_NAME), timeout=5)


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


def _stamp(now_epoch: float) -> str:
    return datetime.fromtimestamp(now_epoch, KST).isoformat()


def acquire(root: Path | str, owner: str, ttl_s: int, *, now_epoch: float | None = None,
            token: str | None = None) -> str | None:
    """임대를 잡고 이번 실행의 token 을 돌려준다. 못 잡으면 None."""
    now_epoch = time.time() if now_epoch is None else now_epoch
    token = token or uuid.uuid4().hex
    try:
        with _lock(root):
            current = _read(root)
            if current and _alive(current, now_epoch):
                same_run = current.get("owner") == owner and current.get("token") == token
                if not same_run:
                    return None
            _write(root, {
                "owner": owner, "token": token, "ttl_s": int(ttl_s), "heartbeat_epoch": now_epoch,
                "heartbeat_at": _stamp(now_epoch), "host": socket.gethostname(), "pid": os.getpid(),
            })
            return token
    except Timeout:
        return None


def renew(root: Path | str, owner: str, token: str, ttl_s: int, *, now_epoch: float | None = None) -> bool:
    """내 token 의 임대가 살아 있을 때만 heartbeat 를 갱신한다."""
    now_epoch = time.time() if now_epoch is None else now_epoch
    try:
        with _lock(root):
            current = _read(root)
            if not current or current.get("owner") != owner or current.get("token") != token:
                return False
            if not _alive(current, now_epoch):
                return False
            current.update(ttl_s=int(ttl_s), heartbeat_epoch=now_epoch, heartbeat_at=_stamp(now_epoch))
            _write(root, current)
            return True
    except Timeout:
        return False


def release(root: Path | str, owner: str, token: str) -> bool:
    """내 token 일 때만 지운다."""
    try:
        with _lock(root):
            current = _read(root)
            if current and current.get("owner") == owner and current.get("token") == token:
                try:
                    _path(root).unlink()
                except OSError:
                    return False
                return True
            return False
    except Timeout:
        return False


def describe(root: Path | str) -> str:
    current = _read(root)
    if not current:
        return "임대 없음"
    return f"owner={current.get('owner')} · heartbeat={current.get('heartbeat_at')} · ttl={current.get('ttl_s')}s"


# ── 운영 주체 모드 (pc | cloud) ──────────────────────────────────────────────
def _mode_path(root: Path | str) -> Path:
    return Path(root) / "state" / MODE_NAME


def read_mode(root: Path | str) -> str | None:
    try:
        data = json.loads(_mode_path(root).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    mode = data.get("mode") if isinstance(data, dict) else None
    return mode if mode in MODES else None


def set_mode(root: Path | str, mode: str, *, now: datetime | None = None) -> dict:
    """운영 주체 모드를 명시적으로 바꾼다."""
    if mode not in MODES:
        raise ValueError("JARVIS_ROLE")
    now = (now or datetime.now(KST)).astimezone(KST)
    data = {"mode": mode, "switched_at": now.isoformat()}
    path = _mode_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    os.replace(tmp, path)
    return data


def ensure_mode(root: Path | str, role: str, *, now: datetime | None = None) -> tuple[bool, str]:
    """이 실행의 역할이 이 state 의 운영 주체 모드와 맞는지. 처음이면 지금 역할로 고정한다."""
    if role not in MODES:
        raise ValueError("JARVIS_ROLE")
    current = read_mode(root)
    if current is None:
        set_mode(root, role, now=now)
        return True, f"운영 주체 모드를 {role} 로 고정했습니다 (state/{MODE_NAME})"
    if current == role:
        return True, f"운영 주체 모드: {current}"
    return False, (
        f"이 state 는 '{current}' 운영 주체로 고정돼 있어 '{role}' 실행을 거부합니다 — "
        f"한 state 를 두 주체가 동시에 쓰면 같은 글이 두 번 게시됩니다. 정말 옮기려면 먼저 "
        f"`jarvis-daemon --set-owner-mode {role}` 로 전환하고, 다른 쪽(PC 또는 클라우드) 스케줄을 끄세요. "
        f"(state/{MODE_NAME}) {SINGLE_WRITER_SCOPE}"
    )


def switch_mode(root: Path | str, mode: str, *, now: datetime | None = None,
                now_epoch: float | None = None) -> tuple[bool, str]:
    """운영 주체 모드를 바꾸는 명시적 전환. 임대 잠금을 잡고, 실행 중인 데몬(살아 있는 임대)이 있으면 거부한다."""
    if mode not in MODES:
        raise ValueError("JARVIS_ROLE")
    now_epoch = time.time() if now_epoch is None else now_epoch
    try:
        with _lock(root):
            current = _read(root)
            if current and _alive(current, now_epoch):
                return False, (
                    "실행 중인 데몬이 state/lease.json 임대를 쥐고 있습니다 — 먼저 그 실행을 멈춘 뒤 다시 시도하세요: "
                    + describe(root)
                )
            set_mode(root, mode, now=now)
            return True, f"운영 주체 모드: {mode}"
    except Timeout:
        return False, "임대 잠금(state/lease.lock)을 잡지 못했습니다 — 잠시 뒤 다시 시도하세요"
