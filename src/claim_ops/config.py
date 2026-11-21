"""Configuration and standard paths for ClaimOps."""

from __future__ import annotations

import os
from pathlib import Path


def _resolve_project_root() -> Path:
    env_root = os.environ.get("CLAIM_OPS_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    # src/claim_ops/config.py -> parents[2] is project root
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT: Path = _resolve_project_root()
DATA_DIR: Path = PROJECT_ROOT / "data"
DEFAULT_DB_PATH: Path = DATA_DIR / "claim_ops.db"
DEMO_DB_PATH: Path = DATA_DIR / "claim_ops_demo.db"
KNOWLEDGE_BASE_DIR: Path = PROJECT_ROOT / "knowledge_base"
DEMO_DATA_PATH: Path = PROJECT_ROOT / "demo_data" / "mock_mailbox.json"
USER_CONFIG_DIR: Path = Path.home() / ".claim-ops"


def ensure_directories() -> None:
    """Create local data and user config directories if they do not exist."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
