"""Configuration handling for Homie Compute."""

import dataclasses
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .compat import default_username


def homie_dir() -> Path:
    """Folder holding config, caches, runs and history.

    HOMIE_HOME overrides ~/.homie, so several peers can run on one machine
    (tests, simulated networks) without sharing state.
    """
    override = os.environ.get("HOMIE_HOME")
    return Path(override).expanduser() if override else Path.home() / ".homie"


def config_file() -> Path:
    return homie_dir() / "config.yaml"


@dataclass
class HomieConfig:
    """Configuration for a Homie node."""

    name: str = field(default_factory=default_username)
    discovery_port: int = 5555
    worker_port: int = 5556
    group_secret: str = field(default_factory=lambda: secrets.token_urlsafe(16))

    # Container settings (for plug)
    container_cpu_limit: float = 2.0
    container_memory_limit: str = "4g"
    container_timeout: int = 86400  # seconds; 0 or less means no limit
    container_network: str = "none"
    container_pids_limit: int = 512  # processes + threads (PyTorch uses many threads)
    max_concurrent_jobs: int = 1  # jobs this machine runs at once; extra jobs are refused
    result_retention: int = 3600  # seconds a finished job's output is kept for re-attach

    # What this machine lets other people's jobs do (for plug)
    allow_builds: bool = True  # build dependency images (pip install, with internet)
    allow_network_jobs: bool = False  # jobs asking for --net get internet access
    allow_native_runs: bool = False  # run jobs outside Docker (needed for Apple GPUs); trusted friends only
    cache_max_gb: float = 30.0  # cached code, data and checkpoints kept on disk
    checkpoint_poll_seconds: float = 10.0  # how often /checkpoints is synced back
    preempt_grace_seconds: int = 30  # time a job gets to save before it's stopped

    # Environment settings (for mooch)
    envs: dict = field(default_factory=lambda: {"py": "python:3.11-slim"})
    default_env: str = "py"

    # Broadcast settings
    heartbeat_interval: float = 2.0
    peer_timeout: float = 10.0


_FIELDS = {f.name for f in dataclasses.fields(HomieConfig)}


def ensure_homie_dir() -> Path:
    """Ensure the .homie directory exists."""
    d = homie_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_config() -> HomieConfig:
    """Load configuration from file, or create default."""
    path = config_file()
    if path.exists():
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        # Ignore fields from older or newer versions
        return HomieConfig(**{k: v for k, v in data.items() if k in _FIELDS})
    return HomieConfig()


def save_config(config: HomieConfig) -> None:
    """Save configuration to file."""
    ensure_homie_dir()
    path = config_file()
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(dataclasses.asdict(config), f, default_flow_style=False, allow_unicode=True)
    os.chmod(path, 0o600)  # holds the group secret


def get_or_create_config() -> HomieConfig:
    """Get existing config or create and save a new one."""
    if config_file().exists():
        return load_config()
    config = HomieConfig()
    save_config(config)
    return config
