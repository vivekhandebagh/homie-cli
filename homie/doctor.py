"""`homie doctor`: check this machine is ready, and say how to fix what isn't."""

import ipaddress
import os
import platform
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .compat import IS_MAC, IS_WINDOWS, connect_docker, docker_endpoint_of
from .config import config_file, load_config
from .utils import get_local_ip

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


@dataclass
class Check:
    status: str
    title: str
    detail: str = ""
    fix: str = ""


def _run(cmd: list[str], timeout: float = 15) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _powershell(script: str) -> Optional[str]:
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        return None
    r = _run([exe, "-NoProfile", "-NonInteractive", "-Command", script])
    return r.stdout.strip() if r and r.returncode == 0 else None


def check_python() -> Check:
    v = sys.version_info
    where = sys.executable
    if v < (3, 10):
        return Check(FAIL, "Python", f"{v.major}.{v.minor} at {where}", "Homie needs Python 3.10 or newer.")
    return Check(OK, "Python", f"{v.major}.{v.minor}.{v.micro} at {where}")


def check_on_path() -> Check:
    found = shutil.which("homie")
    if found:
        return Check(OK, "homie command", found)
    # The folder this command was started from (a symlink or shim, not the venv)
    scripts = Path(os.path.abspath(sys.argv[0])).parent if sys.argv and sys.argv[0] else Path(sys.executable).parent
    if IS_WINDOWS:
        fix = f"Open a new PowerShell window. If it's still missing, add this folder to your PATH: {scripts}"
    else:
        fix = f'Add to your shell profile, then open a new terminal: export PATH="{scripts}:$PATH"'
        if shutil.which("uv"):
            fix += "\n(or run: uv tool update-shell)"
    return Check(WARN, "homie command", "not on PATH; it only works with its full path", fix)


def check_config() -> Check:
    path = config_file()
    if not path.exists():
        return Check(WARN, "Config", "not set up yet", "Run: homie setup")
    cfg = load_config()
    return Check(OK, "Config", f"name '{cfg.name}', secret {cfg.group_secret[:4]}... ({path})")


def check_docker(cfg) -> tuple[list[Check], object]:
    """Docker reachable, in Linux-container mode. Returns (checks, client or None)."""
    checks: list[Check] = []
    try:
        client = connect_docker()
    except Exception as e:
        if not shutil.which("docker"):
            fix = ("Install Docker Desktop: https://www.docker.com/products/docker-desktop/"
                   + (" (it sets up WSL2 for you)" if IS_WINDOWS else ""))
            detail = "not installed"
        else:
            fix = "Start Docker Desktop and wait for it to say it's running, then re-run 'homie doctor'."
            detail = f"installed but not reachable ({type(e).__name__})"
        native = " You can still send jobs; sharing your machine needs Docker"
        native += " (or native runs, see 'homie config --allow-native')." if IS_MAC else "."
        checks.append(Check(WARN, "Docker", detail + "." + native, fix))
        return checks, None

    endpoint = docker_endpoint_of(client) or "default"
    try:
        info = client.info()
    except Exception:
        info = {}
    os_type = info.get("OSType", "linux")
    arch = info.get("Architecture", "?")
    if os_type != "linux":
        checks.append(Check(
            FAIL, "Docker", f"running Windows containers ({endpoint})",
            "Right-click the Docker Desktop tray icon and choose 'Switch to Linux containers...'.",
        ))
    else:
        detail = f"{info.get('ServerVersion', '?')}, {arch}, {info.get('NCPU', '?')} CPUs for containers ({endpoint})"
        checks.append(Check(OK, "Docker", detail))
        from .compat import missing_credential_helpers
        missing = missing_credential_helpers()  # after connect_docker added Docker's own folder
        if missing:
            names = ", ".join(f"docker-credential-{n}" for n in missing)
            checks.append(Check(
                FAIL, "Docker credentials", f"{names} not found, so building job environments fails",
                "Reinstall or update Docker Desktop, or remove the \"credsStore\" line from ~/.docker/config.json.",
            ))
        mem = info.get("MemTotal")
        if mem:
            gb = mem / 1024**3
            want = _parse_gb(cfg.container_memory_limit)
            if want and want > gb:
                checks.append(Check(
                    WARN, "Docker memory", f"jobs may use {cfg.container_memory_limit} but Docker only has {gb:.1f} GB",
                    "Raise it in Docker Desktop > Settings > Resources, or: homie config --memory "
                    f"{max(1, int(gb) - 1)}g",
                ))
    return checks, client


def _parse_gb(s: str) -> Optional[float]:
    try:
        s = str(s).strip().lower()
        if s.endswith("g"):
            return float(s[:-1])
        if s.endswith("m"):
            return float(s[:-1]) / 1024
    except ValueError:
        pass
    return None


def check_gpu(cfg, client) -> list[Check]:
    from .utils import get_apple_gpu

    checks = []
    if shutil.which("nvidia-smi"):
        r = _run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
        name = (r.stdout.strip().splitlines() or ["NVIDIA GPU"])[0] if r and r.returncode == 0 else "NVIDIA GPU"
        if client is None:
            checks.append(Check(WARN, "GPU", f"{name} found, but Docker isn't available to use it"))
        else:
            from .container import ContainerExecutor
            ex = ContainerExecutor()
            ex._client = client
            if ex.has_gpu_support():
                checks.append(Check(OK, "GPU", f"{name}, usable from Docker"))
            else:
                fix = ("Update Docker Desktop and your NVIDIA driver (WSL2 GPU support comes with the driver)."
                       if IS_WINDOWS else
                       "Install the NVIDIA Container Toolkit: https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html")
                checks.append(Check(WARN, "GPU", f"{name} found, but Docker can't use it", fix))
        return checks
    apple = get_apple_gpu()
    if apple:
        if cfg.allow_native_runs:
            checks.append(Check(OK, "GPU", f"{apple} (shared through native runs)"))
        else:
            checks.append(Check(
                INFO, "GPU", f"{apple}: Docker can't reach Apple GPUs, so it isn't shared",
                "To share it with friends you trust: homie config --allow-native",
            ))
        return checks
    checks.append(Check(INFO, "GPU", "none found; this machine shares CPU only"))
    return checks


def check_ports(cfg) -> list[Check]:
    from .scheduler import read_peer_cache

    daemon_running = read_peer_cache() is not None
    checks = []
    for proto, port in (("TCP", cfg.worker_port), ("UDP", cfg.discovery_port)):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if proto == "TCP" else socket.SOCK_DGRAM)
        try:
            if proto == "UDP":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if hasattr(socket, "SO_REUSEPORT"):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            s.bind(("", port))
            checks.append(Check(OK, f"Port {port}/{proto}", "free"))
        except OSError:
            if daemon_running:
                checks.append(Check(OK, f"Port {port}/{proto}", "in use by 'homie up'"))
            else:
                checks.append(Check(
                    FAIL, f"Port {port}/{proto}", "in use by another program",
                    "Close it, or pick other ports in the config file (every friend must use the same ones).",
                ))
        finally:
            s.close()
    return checks


def tailscale_ips() -> list[str]:
    """This machine's Tailscale addresses (100.64.0.0/10), if it's on a tailnet."""
    try:
        import psutil
        net = ipaddress.ip_network("100.64.0.0/10")
        return sorted({a.address for addrs in psutil.net_if_addrs().values() for a in addrs
                       if a.family == socket.AF_INET and ipaddress.ip_address(a.address) in net})
    except Exception:
        return []


def check_remote() -> list[Check]:
    """Tailscale and direct peers (homie add)."""
    from .discovery import read_peers_file

    checks = []
    direct = read_peers_file()
    ts = tailscale_ips()
    if ts:
        name = ""
        r = _run(["tailscale", "status", "--self", "--json"]) if shutil.which("tailscale") else None
        if r and r.returncode == 0:
            try:
                import json
                name = json.loads(r.stdout).get("Self", {}).get("DNSName", "").rstrip(".")
            except ValueError:
                pass
        me = name.split(".")[0] if name else ts[0]
        detail = f"{ts[0]}" + (f" ({name})" if name else "")
        if direct:
            checks.append(Check(OK, "Tailscale", f"{detail}; direct peers: {', '.join(direct)}"))
        else:
            checks.append(Check(
                INFO, "Tailscale", f"{detail}; no direct peers yet",
                f"Friends on your tailnet can join with: homie add {me}\n"
                "Or add one of them: homie add <their tailscale name or 100.x ip>",
            ))
        if IS_WINDOWS:
            rule = _powershell("(Get-NetFirewallRule -DisplayName 'Homie*Tailscale' -ErrorAction SilentlyContinue | Measure-Object).Count")
            if rule is not None and rule.strip() in ("", "0"):
                checks.append(Check(
                    WARN, "Tailscale firewall", "Windows may treat Tailscale as a Public network and block homie on it",
                    "Re-run install.ps1 as administrator, or in an admin PowerShell:\n"
                    "New-NetFirewallRule -DisplayName 'Homie discovery Tailscale' -Direction Inbound -Protocol UDP -LocalPort 5555 -Action Allow -Profile Any -RemoteAddress 100.64.0.0/10\n"
                    "New-NetFirewallRule -DisplayName 'Homie worker Tailscale' -Direction Inbound -Protocol TCP -LocalPort 5556 -Action Allow -Profile Any -RemoteAddress 100.64.0.0/10",
                ))
    elif direct:
        checks.append(Check(OK, "Direct peers", ", ".join(direct)))
    return checks


def check_network() -> list[Check]:
    ip = get_local_ip()
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        addr = None
    if addr is None or addr.is_loopback:
        return [Check(WARN, "Network", "no network address found",
                      "Connect to the same wifi as your friends. If that network has no internet, add friends by IP: homie add <ip>")]
    return [Check(OK, "Network", f"{ip}")]


def check_firewall(cfg) -> list[Check]:
    if IS_MAC:
        return _mac_firewall()
    if IS_WINDOWS:
        return _windows_firewall(cfg)
    r = _run(["ufw", "status"])
    if r and r.returncode == 0 and "Status: active" in r.stdout:
        return [Check(INFO, "Firewall", "ufw is active",
                      f"Allow homie: sudo ufw allow {cfg.discovery_port}/udp && sudo ufw allow {cfg.worker_port}/tcp")]
    return []


def _mac_firewall() -> list[Check]:
    checks = []
    fw = "/usr/libexec/ApplicationFirewall/socketfilterfw"
    python = os.path.realpath(sys.executable)
    r = _run([fw, "--getglobalstate"])
    if r and "enabled" in r.stdout.lower():
        blocked = _run([fw, "--getappblocked", python])
        if blocked and "is blocked" in blocked.stdout.lower():
            checks.append(Check(FAIL, "Firewall", "macOS firewall blocks Python's incoming connections",
                                f"sudo {fw} --unblockapp '{python}'"))
        else:
            checks.append(Check(INFO, "Firewall", "macOS firewall is on",
                                "When 'homie up' first runs, click Allow on the 'accept incoming connections' prompt. "
                                f"If you missed it: sudo {fw} --add '{python}' --unblockapp '{python}'"))
    try:
        major = int(platform.mac_ver()[0].split(".")[0])
    except (ValueError, IndexError):
        major = 0
    if major >= 15:
        checks.append(Check(INFO, "Local Network access",
                            "macOS asks before apps talk to devices on your wifi",
                            "Allow it for your terminal app when asked, or in System Settings > Privacy & Security > Local Network. "
                            "If peers never show up, check this first."))
    return checks


def _windows_firewall(cfg) -> list[Check]:
    checks = []
    profiles = _powershell("(Get-NetConnectionProfile | ForEach-Object { $_.InterfaceAlias + '=' + $_.NetworkCategory }) -join ';'")
    if profiles:
        public = [p.split("=")[0] for p in profiles.split(";") if p.endswith("=Public")]
        if public:
            alias = public[0]
            checks.append(Check(
                WARN, "Network profile", f"'{alias}' is set to Public, which blocks homie by default",
                "In Settings > Network & internet > your wifi, choose 'Private network'. Or, in an admin PowerShell: "
                f"Set-NetConnectionProfile -InterfaceAlias '{alias}' -NetworkCategory Private",
            ))
        else:
            checks.append(Check(OK, "Network profile", profiles.replace(";", ", ")))
    rules = _powershell("(Get-NetFirewallRule -DisplayName 'Homie*' -ErrorAction SilentlyContinue | Measure-Object).Count")
    if rules is not None:
        if rules.strip() not in ("", "0"):
            checks.append(Check(OK, "Firewall", f"{rules.strip()} homie rule(s) present"))
        else:
            checks.append(Check(
                WARN, "Firewall", "no homie firewall rules; friends may not reach this machine",
                "Re-run install.ps1 as administrator, or in an admin PowerShell:\n"
                f"New-NetFirewallRule -DisplayName 'Homie discovery' -Direction Inbound -Protocol UDP -LocalPort {cfg.discovery_port} -Action Allow -Profile Private,Domain\n"
                f"New-NetFirewallRule -DisplayName 'Homie worker' -Direction Inbound -Protocol TCP -LocalPort {cfg.worker_port} -Action Allow -Profile Private,Domain",
            ))
    return checks


def run_checks() -> list[Check]:
    cfg = load_config()
    checks = [check_python(), check_on_path(), check_config()]
    docker_checks, client = check_docker(cfg)
    checks += docker_checks
    checks += check_gpu(cfg, client)
    checks += check_ports(cfg)
    checks += check_network()
    checks += check_remote()
    checks += check_firewall(cfg)
    return checks
