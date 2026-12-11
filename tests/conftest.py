import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture(autouse=True)
def homie_home(tmp_path, monkeypatch):
    """Every test gets its own ~/.homie."""
    monkeypatch.setenv("HOMIE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HOMIE_STATIC_PEERS", raising=False)
    return tmp_path / "home"


def docker_available() -> bool:
    try:
        import docker
        docker.from_env().ping()
        return True
    except Exception:
        return False


requires_docker = pytest.mark.skipif(not docker_available(), reason="Docker not available")


@pytest.fixture
def net(tmp_path):
    from harness import Net
    n = Net(tmp_path / "net")
    yield n
    n.close()


@pytest.fixture
def project(tmp_path):
    """A small project folder with the test scripts."""
    proj = tmp_path / "proj"
    proj.mkdir()
    scripts = Path(__file__).parent / "scripts"
    for f in scripts.iterdir():
        if f.is_file():
            (proj / f.name).write_text(f.read_text())
    (proj / ".gitignore").write_text("ignored/\n*.log\n")
    return proj
