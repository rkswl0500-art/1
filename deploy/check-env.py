#!/usr/bin/env python3
"""배포 전 점검 — .env 필수/선택 키·값 검증과 하드코딩 시크릿 스캔.

    python3 deploy/check-env.py [--mode cloud|hybrid|local]
    jarvis-daemon --check-deploy [--deploy-mode cloud]

외부 호출(유료 모델·Slack) 0회. 실패 항목이 있으면 종료 코드 1.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from debate.preflight import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], root=ROOT))
