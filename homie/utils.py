"""System utilities for resource monitoring."""

import platform
import socket
import subprocess
from dataclasses import dataclass
from typing import Optional

import psutil


@dataclass
class SystemStats:
    """System resource statistics."""

    hostname: str
    cpu_count: int
    cpu_percent_used: float
    ram_total_gb: float
    ram_free_gb: float
    gpu_name: Optional[str] = None
    gpu_memory_total_gb: Optional[float] = None
    gpu_memory_free_gb: Optional[float] = None
    gpu_count: int = 0


def get_local_ip() -> str:
    """Get the local IP address for LAN communication."""
    try:
        # Connect to a public DNS to determine local IP (doesn't actually send data)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def get_hostname() -> str:
    """Get the system hostname."""
    return socket.gethostname()


def get_cpu_count() -> int:
    """Get number of CPU cores."""
    return psutil.cpu_count(logical=True) or 1


def get_cpu_percent() -> float:
    """Get CPU usage percentage (0-100)."""
    return psutil.cpu_percent(interval=0.1)


def get_ram_total_gb() -> float:
    """Get total RAM in GB."""
    return psutil.virtual_memory().total / (1024**3)


def get_ram_free_gb() -> float:
    """Get available RAM in GB."""
    return psutil.virtual_memory().available / (1024**3)


def get_gpu_info() -> tuple[Optional[str], Optional[float], Optional[float]]:
    """First NVIDIA GPU's (name, total GB, free GB), or Nones. See get_gpus()."""
    gpus = get_gpus()
    if not gpus:
        return None, None, None
    return gpus[0]["name"], gpus[0]["total_gb"], gpus[0]["free_gb"]


def get_gpus() -> list[dict]:
    """Every NVIDIA GPU: [{name, total_gb, free_gb}], empty if none or no nvidia-smi."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return []
    gpus = []
    if result.returncode == 0:
        for line in result.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                try:
                    gpus.append({
                        "name": parts[0],
                        "total_gb": float(parts[1]) / 1024,
                        "free_gb": float(parts[2]) / 1024,
                    })
                except ValueError:
                    pass
    return gpus


def get_apple_gpu() -> Optional[str]:
    """Chip name on Apple Silicon Macs (whose GPU PyTorch reaches as 'mps'), else None."""
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return None
    try:
        out = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        return out or "Apple Silicon"
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return "Apple Silicon"


def get_system_stats() -> SystemStats:
    """Get comprehensive system statistics."""
    gpus = get_gpus()
    gpu_name = gpus[0]["name"] if gpus else None
    gpu_total = gpus[0]["total_gb"] if gpus else None
    # A job gets whole GPUs, so the most free memory on any one GPU is what counts
    gpu_free = max(g["free_gb"] for g in gpus) if gpus else None

    return SystemStats(
        hostname=get_hostname(),
        cpu_count=get_cpu_count(),
        cpu_percent_used=get_cpu_percent(),
        ram_total_gb=get_ram_total_gb(),
        ram_free_gb=get_ram_free_gb(),
        gpu_name=gpu_name,
        gpu_memory_total_gb=gpu_total,
        gpu_memory_free_gb=gpu_free,
        gpu_count=len(gpus),
    )
