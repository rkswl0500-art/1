"""클라우드 배포 준비(체크포인트 백업·compose gog 마운트·lease 범위·Oracle 체크리스트) 회귀 테스트.

2026-12-27 PC 세팅·Oracle Always Free 준비 중 드러난 4가지 빈틈을 고정합니다:

  1. `deploy/jarvis-cloud.yml` 체크포인트가 `state/memory.jsonl`·`state/chat_sessions`·
     `state/proposals.jsonl`·`state/snapshots`·`state/decisions.jsonl` 을 빠뜨려,
     Actions 로 옮기면 기억·대화·제안·스냅샷이 사라졌다. 없는 선택 파일 때문에 실패하면 안 된다.
  2. `docker-compose.yml` 에 gog 실행 파일·Google 키링 마운트가 없었다. 기본 compose 는
     gog 없이도 뜨고, 쓸 때만 주석을 푸는 선택 마운트여야 한다.
  3. `lease.py` 의 임대·운영 주체 모드는 같은 state 폴더를 쓰는 실행끼리만 유효하다 —
     클라우드 단독(JARVIS_ROLE=cloud) + PC 데몬 OFF 라는 범위를 문서와 메시지에 못 박는다.
  4. `ALLOW_PAID_API=0` 은 앱 내부 가드일 뿐 — 외부 제공자 콘솔의 청구 알림·예산 상한이
     함께 필요하다는 안내를 `.env.example`·`deploy/ORACLE-ALWAYS-FREE.md` 에 둔다.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tarfile
from pathlib import Path

import yaml

from debate import lease

ROOT = Path(__file__).resolve().parents[1]
CLOUD_YML = ROOT / "deploy" / "jarvis-cloud.yml"
COMPOSE_YML = ROOT / "docker-compose.yml"
ORACLE_DOC = ROOT / "deploy" / "ORACLE-ALWAYS-FREE.md"
ENV_EXAMPLE = ROOT / ".env.example"
CLOUD_DOC = ROOT / "CLOUD.md"

#: 체크포인트에 들어가야 하는 새 항목(2026-12-27 보완).
OPTIONAL_STATE = (
    "state/memory.jsonl",
    "state/chat_sessions",
    "state/proposals.jsonl",
    "state/snapshots",
    "state/decisions.jsonl",
)
REQUIRED_STATE = ("state/processed.json", "state/budget.json")


def _save_step_script() -> str:
    doc = yaml.safe_load(CLOUD_YML.read_text(encoding="utf8"))
    steps = doc["jobs"]["poll"]["steps"]
    step = next(s for s in steps if s.get("name") == "Encrypt checkpoint")
    return step["run"]


def _run_save_step(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess:
    """워크플로의 Encrypt checkpoint 스텝 bash 를 gpg 대신 shim 으로 실행한다."""
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf8")

    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir()
    gpg = shim_dir / "gpg"
    # gpg 는 패스프레이즈를 fd 0(표준입력)에서 받고 입력 파일은 인자 checkpoint.tar 로 받는다.
    # 암호화 대신 checkpoint.tar 를 그대로 -o 경로(state.gpg)로 복사한다.
    gpg.write_text(
        "#!/bin/sh\n"
        "out=state.gpg\n"
        "src=''\n"
        "prev=''\n"
        "for a in \"$@\"; do\n"
        "  [ \"$prev\" = '-o' ] && out=\"$a\"\n"
        "  case \"$a\" in -*) ;; *) [ -f \"$a\" ] && src=\"$a\" ;; esac\n"
        "  prev=\"$a\"\n"
        "done\n"
        "cat \"$src\" > \"$out\"\n",
        encoding="utf8",
    )
    gpg.chmod(gpg.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ, PASS="pw", PATH=f"{shim_dir}:{os.environ['PATH']}")
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", _save_step_script()],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf8", timeout=60,
    )


def _tar_names(path: Path) -> set[str]:
    with tarfile.open(path, "r") as tf:
        return set(tf.getnames())


def test_cloud_checkpoint_tar_includes_memory_sessions_proposals_snapshots_decisions(tmp_path):
    files = {
        "state/processed.json": "{}",
        "state/budget.json": "{}",
        "state/memory.jsonl": '{"id":"m1"}\n',
        "state/chat_sessions/demo-day.json": "{}",
        "state/proposals.jsonl": '{"id":"p1"}\n',
        "state/snapshots/cards.json": "{}",
        "state/decisions.jsonl": '{"id":"d1"}\n',
        "logs/token_usage.jsonl": "",
        "state/demo.bak": "bak",
        "logs/fallback/fallback-2026-12-27.md": "x",
    }
    proc = _run_save_step(tmp_path, files)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "state.gpg").is_file()
    names = _tar_names(tmp_path / "state.gpg")
    for rel in (*REQUIRED_STATE, *OPTIONAL_STATE):
        assert rel in names, f"{rel} 이 체크포인트에 없습니다: {sorted(names)}"
    assert "state/chat_sessions/demo-day.json" in names
    assert "state/snapshots/cards.json" in names
    assert "state/demo.bak" in names and "logs/fallback/fallback-2026-12-27.md" in names
    # tar 파일(checkpoint.tar)은 암호화 전 임시 파일로만 남고 git 추적 대상이 아니다(.gitignore state/·logs/)
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf8").splitlines()
    assert "state/" in gitignore and "logs/" in gitignore and ".env" in gitignore


def test_cloud_checkpoint_skips_missing_optional_files_without_failing(tmp_path):
    """선택 항목(기억·세션·제안·스냅샷·결정 일지)이 하나도 없어도 성공하고, 필수만 담는다."""
    proc = _run_save_step(tmp_path, {"state/processed.json": "{}", "state/budget.json": "{}"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    names = _tar_names(tmp_path / "state.gpg")
    assert names == {"state/processed.json", "state/budget.json"}


def test_cloud_checkpoint_exits_zero_when_state_is_empty(tmp_path):
    proc = _run_save_step(tmp_path, {})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (tmp_path / "state.gpg").exists()      # 담을 파일이 없으면 암호화 파일도 만들지 않는다


def test_compose_gog_mounts_are_commented_optional_and_default_volumes_stay_safe():
    compose_text = COMPOSE_YML.read_text(encoding="utf8")
    doc = yaml.safe_load(compose_text)
    volumes = doc["services"]["jarvis"]["volumes"]
    assert volumes == ["./state:/app/state", "./logs:/app/logs", "./archive:/app/archive"]  # 기본은 gog 없이 동작
    assert "JARVIS_ROLE: cloud" in compose_text
    # 선택 마운트는 주석으로만 존재하고, 실행 파일·키링 경로·환경값이 함께 안내돼야 한다.
    assert "# - /usr/local/bin/gog:/usr/local/bin/gog:ro" in compose_text
    assert "# - ./secrets/gogcli:/home/jarvis/.config/gogcli:ro" in compose_text
    assert "GOG_KEYRING_BACKEND=file" in compose_text and "GOG_KEYRING_PASSWORD" in compose_text
    assert "WATCH_CALENDAR=1" in compose_text and "WATCH_GMAIL=1" in compose_text
    assert "ORACLE-ALWAYS-FREE.md" in compose_text
    # 주석을 푼 두 줄을 넣어도 YAML 이 깨지지 않는다(사용자가 그대로 따라 할 수 있어야 함).
    uncommented = compose_text.replace(
        "      # - /usr/local/bin/gog:/usr/local/bin/gog:ro",
        "      - /usr/local/bin/gog:/usr/local/bin/gog:ro",
    ).replace(
        "      # - ./secrets/gogcli:/home/jarvis/.config/gogcli:ro",
        "      - ./secrets/gogcli:/home/jarvis/.config/gogcli:ro",
    )
    assert "./secrets/gogcli:/home/jarvis/.config/gogcli:ro" in yaml.safe_load(uncommented)["services"]["jarvis"]["volumes"]


def test_oracle_always_free_checklist_covers_required_steps():
    assert ORACLE_DOC.is_file()
    text = ORACLE_DOC.read_text(encoding="utf8")
    # 홈 리전·무료 셰이프·유료 전환 금지
    assert "Always Free" in text and "Seoul" in text and "Chuncheon" in text
    assert "Pay As You Go" in text and "Always Free-eligible" in text
    assert "VM.Standard.A1.Flex" in text and "VM.Standard.E2.1.Micro" in text
    # state/ + .env 이전은 SSH/SCP — Git 금지
    assert "ssh" in text and "scp" in text and "Git" in text
    # tzdata
    assert "tzdata" in text and "Asia/Seoul" in text and "apt-get install" in text
    # JARVIS_ROLE=cloud 전환 + PC 데몬 OFF (임대 범위 = shared state only)
    assert "JARVIS_ROLE=cloud" in text and "--set-owner-mode cloud" in text
    assert "같은 state 폴더" in text and "PC 데몬" in text
    # ALLOW_PAID_API=0 은 앱 내부 가드 — 외부 제공자 청구 알림·한도도 설정
    assert "ALLOW_PAID_API=0" in text and "앱 안쪽" in text and "청구 알림" in text
    assert "Google AI Studio" in text and "OpenRouter" in text and "Groq" in text
    # 1페이지 분량(간결) 유지
    assert len(text) < 9000


def test_env_example_and_cloud_doc_state_paid_api_is_in_app_guard_only():
    env_text = ENV_EXAMPLE.read_text(encoding="utf8")
    assert "ALLOW_PAID_API=0" in env_text
    assert "앱 안쪽" in env_text and "청구 알림" in env_text
    assert "ORACLE-ALWAYS-FREE.md" in env_text
    assert "JARVIS_ROLE=" in env_text and "추측하지 않습니다" in env_text
    cloud_doc = CLOUD_DOC.read_text(encoding="utf8")
    assert "deploy/ORACLE-ALWAYS-FREE.md" in cloud_doc
    assert "앱 안쪽 가드일 뿐" in cloud_doc
    assert "state/memory.jsonl" in cloud_doc and "state/snapshots" in cloud_doc


def test_lease_scope_only_shared_state_and_cloud_role_is_primary(tmp_path):
    # 문구 자체가 범위를 밝힌다: 같은 state 폴더를 쓰는 실행끼리만 유효 · 클라우드 단독이면 PC 데몬 끔.
    scope = lease.SINGLE_WRITER_SCOPE
    assert "같은 state 폴더" in scope and "PC" in scope and "cloud" in scope and "PC 데몬" in scope

    # 같은 state: cloud 로 고정하면 pc 역할은 거부되고, 거부 메시지에 범위 안내가 붙는다.
    ok, _ = lease.ensure_mode(tmp_path, "cloud")
    assert ok and lease.read_mode(tmp_path) == "cloud"
    denied, message = lease.ensure_mode(tmp_path, "pc")
    assert denied is False and "--set-owner-mode pc" in message and lease.SINGLE_WRITER_SCOPE in message

    # 서로 다른 state(PC 폴더와 VM 폴더): 임대가 서로 보이지 않는다 — 그래서 PC 데몬을 끄고
    # 클라우드 단독으로 돌려야 한다는 문서·메시지 규칙이 필요하다.
    pc_root, vm_root = tmp_path / "pc", tmp_path / "vm"
    assert lease.acquire(pc_root, "DESKTOP:1", 600, now_epoch=1000)
    assert lease.acquire(vm_root, "compose", 600, now_epoch=1000)
    assert lease.describe(pc_root) != lease.describe(vm_root)


def test_lease_module_docstring_documents_split_brain_scope():
    doc = lease.__doc__ or ""
    assert "같은 state 폴더를 쓰는 실행끼리만" in doc
    assert "JARVIS_ROLE=cloud" in doc and "--set-owner-mode cloud" in doc


def test_workflow_still_has_preflight_and_role_cloud():
    doc = yaml.safe_load(CLOUD_YML.read_text(encoding="utf8"))
    steps = doc["jobs"]["poll"]["steps"]
    assert any("--check-deploy --deploy-mode cloud" in (s.get("run") or "") for s in steps)
    poll = next(s for s in steps if s.get("name") == "Poll")
    assert poll["env"]["JARVIS_ROLE"] == "cloud"
    # state 는 암호화(state.gpg) 후에만 아티팩트/캐시로 나간다 — 평문 state 업로드 스텝 금지
    upload = next(s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact"))
    assert upload["with"]["path"] == "state.gpg"


def test_oracle_doc_mentions_no_real_secrets_or_personal_data():
    """문서 예시에 실제 토큰·개인정보가 섞이지 않았는지(placeholder 만)."""
    text = ORACLE_DOC.read_text(encoding="utf8")
    for bad in ("xoxb-", "xoxp-", "AIza", "sk-", "ghp_", "BEGIN PRIVATE KEY"):
        assert bad not in text
    assert "ubuntu@<VM_IP>" in text
