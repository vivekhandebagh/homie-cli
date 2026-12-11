# 🏠 Homie Compute

> P2P distributed compute for friends on the same network.

You and your friends are on the same wifi. Each person has a laptop/desktop with varying specs. Someone has a beefy GPU, someone else has tons of RAM. When you need to run something heavy, why not use your homies' idle machines?

**No cloud, no servers, no accounts. Just a CLI tool and your local network.**

```
┌─────────────┐     UDP broadcast      ┌─────────────┐
│   raj's     │ ◄──────────────────►   │   mike's    │
│   machine   │      "i'm alive"       │   machine   │
└─────────────┘                        └─────────────┘
       ▲                                      ▲
       │           UDP broadcast              │
       └──────────────► ◄─────────────────────┘
                        │
                        ▼
                 ┌─────────────┐
                 │   your      │
                 │   machine   │
                 └─────────────┘
```

## Quick Start

**macOS / Linux:**
```bash
curl -fsSL https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.sh | bash -s -- --secret YOUR_GROUP_SECRET
```

**Windows (PowerShell; run it as administrator to also open the firewall ports):**
```powershell
$env:HOMIE_SECRET = "YOUR_GROUP_SECRET"; irm https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.ps1 | iex
```

Leave out the secret if you're the first in your group: setup makes one for you to share. The installer puts `homie` in its own environment, runs `homie setup`, and then `homie doctor`, which checks Docker, GPUs, ports and firewall and says how to fix anything that's off. Full walkthrough: [SETUP_FOR_HOMIES.md](SETUP_FOR_HOMIES.md).

```bash
# Check this machine (any time something seems off)
homie doctor

# Start the daemon
homie up

# See who's online
homie peers

# Run a script on a friend's machine (homie's options before the script, the script's after)
homie run --gpu train.py --epochs 10
```

## Features

- **One command** - `homie run --gpu train.py` ships your project, installs its requirements, and runs it on the best free machine
- **Only sends what changed** - files are cached by content on each peer, so re-runs upload almost nothing and a dataset goes to each peer once
- **Survives machines leaving** - checkpoints stream back to you as they're saved; if a friend shuts their laptop, the run continues on another peer from the latest checkpoint
- **Runs in the background** - Ctrl+C or closing the terminal doesn't stop a run; `homie runs` and `homie logs` pick it back up
- **Sweeps and sharding** - `homie map` runs many copies across the network
- **Sandboxed** - jobs run in locked-down Docker containers with no network and resource limits
- **GPUs** - NVIDIA through Docker; Apple Silicon GPUs through opt-in native runs

## Commands

| Command | Description |
|---------|-------------|
| `homie setup` | Set your name and group secret (keeps other settings) |
| `homie doctor` | Check Docker, GPU, ports, firewall; shows how to fix problems |
| `homie up` | Start daemon (discovery + worker) with live dashboard |
| `homie serve` | Same without the dashboard (servers, cloud GPUs, systemd) |
| `homie peers` | List peers, their GPUs and what they accept |
| `homie run train.py [args...]` | Run on the best free peer and follow it |
| `homie run --gpu train.py --epochs 3` | Needs an NVIDIA GPU (`--gpu-mem 16` for 16 GB free); `--epochs 3` goes to the script |
| `homie run --gpu-type mps train.py` | Needs an Apple GPU (`any` for either) |
| `homie run --data ./data train.py` | Mount a dataset read-only at `$HOMIE_DATA_DIR` |
| `homie run --detach train.py` | Start it and return |
| `homie run -p raj train.py` | Run only on raj's machine |
| `homie map --shards 8 job.py` | Run 8 copies (`$HOMIE_SHARD_INDEX` / `$HOMIE_SHARD_COUNT`) |
| `homie map --args-file sweep.txt train.py` | One run per line of arguments |
| `homie runs` | Your runs: status, peer, attempt, checkpoints |
| `homie logs <run>` | Show / follow a run's output |
| `homie kill <run>` | Stop a run |
| `homie pull <run>` | Copy a run's checkpoints out |
| `homie resume <run>` | Restart a run's background process (after a reboot) |
| `homie ps` | Jobs running on peers |
| `homie config` | Show or change what your machine shares |

Homie's options go before the script; everything after the script name goes to the script, like `python` or `docker run`.

## Example Session

```bash
# Terminal 1 - raj's machine (has the GPU)
$ homie up

# Terminal 2 - your machine
$ homie peers
  NAME   IP            CPU        RAM      GPU                       RUNS              STATUS
  raj    192.168.1.42  23% ░░░░   24.1 GB  RTX 3080 (9.2G free)      docker+cuda       ● idle
  mike   192.168.1.43  12% ░░░░   8.2 GB   Apple M3 Pro              native+mps        ● idle

$ homie run --gpu --data ./data train.py --epochs 10
Run 3f9a1c2e  12 file(s), 48.2 KB · 3 requirement(s) · data: 2 file(s), 1.2 GB
● Uploading 14 file(s) (1.2 GB) to raj
  raj build │ Successfully installed torch-2.3.1 ...
▶ Running on raj, attempt 1
[raj] epoch 1/10 loss 0.452
💾 checkpoint saved locally: ckpt.pt (44.6 MB)
⚠ raj is shutting down. Continuing elsewhere from checkpoints (1 file(s), e.g. ckpt.pt)
● Uploading 1 file(s) (44.6 MB) to sam
▶ Running on sam, attempt 2 from checkpoint
[sam] resumed at epoch 2
...
✓ Done in 41m12s (after 2 attempts)
Saved: model.pt, metrics.json
```

## Requirements

- macOS, Windows 10/11 or Linux
- Python 3.10+ (the installer gets one through [uv](https://docs.astral.sh/uv/) if you don't have it)
- Docker Desktop to share your machine (not needed just to send jobs). On Windows it must be in Linux-container mode, which is the default.
- Same local network as your friends, or a VPN like Tailscale (see REMOTE_SETUP.md)

To develop on homie itself: `git clone`, then `uv venv && uv pip install -e ".[dev]"` (or `python -m venv .venv` and `pip install -e ".[dev]"`).

## How It Works

1. **Discovery**: Peers broadcast signed heartbeats via UDP every 2 seconds, saying what they offer (GPU, Docker, cached environments and datasets, whether they're busy).
2. **Packaging**: `homie run` collects the script's project (the nearest folder with `.git`, `pyproject.toml` or `requirements.txt`), skipping anything in `.gitignore` / `.homieignore`, and stores every file by its SHA-256.
3. **Scheduling**: The best idle peer that can run the job is picked, preferring ones that already have its environment and data. If none is free, the run waits in line.
4. **Transfer**: The peer says which files it's missing, and only those are sent. Every request is signed with the group secret.
5. **Environment**: `requirements.txt` (or `pyproject.toml` dependencies) is installed into an image built once per peer and reused.
6. **Sandboxed execution**: Code runs in a Docker container with no network access, limited CPU/RAM/processes, a read-only system, and a non-root user.
7. **Results**: Output streams back live; checkpoints are copied back as they're saved; files the script creates or changes are saved into your project when it ends.

Every run has a small background process on your machine (its *supervisor*) that does the waiting, uploading, following and rescheduling. `homie run` just shows what it's doing, so Ctrl+C only stops the display.

### Writing a job

Your script runs with the same folder layout as on your machine, from the same working folder. Homie sets:

| Variable | Meaning |
|----------|---------|
| `HOMIE_CHECKPOINT_DIR` | Save checkpoints here; restored when a run continues on another peer |
| `HOMIE_RESUMED` | `1` when this attempt starts from an earlier attempt's checkpoints |
| `HOMIE_DATA_DIR` | The `--data` folder (read-only) |
| `HOMIE_SHARD_INDEX`, `HOMIE_SHARD_COUNT` | Set by `homie map` |
| `HOMIE_RUN_ID`, `HOMIE_ATTEMPT` | Which run and which try this is |

To survive peers leaving, load the latest checkpoint at start and save every so often, writing to a temporary name and renaming so a half-written file is never picked up:

```python
import os, torch
ckpt_dir = os.environ.get("HOMIE_CHECKPOINT_DIR", "checkpoints")
path = os.path.join(ckpt_dir, "ckpt.pt")
start_epoch = 0
if os.path.exists(path):
    state = torch.load(path)
    model.load_state_dict(state["model"]); opt.load_state_dict(state["opt"])
    start_epoch = state["epoch"] + 1

for epoch in range(start_epoch, epochs):
    train_one_epoch()
    torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "epoch": epoch}, path + ".tmp")
    os.replace(path + ".tmp", path)
```

When a peer is shut down with Ctrl+C (`homie up`) or SIGTERM (`homie serve`), the job gets SIGTERM and 30 seconds (`preempt_grace_seconds`) to save before it's stopped. If a peer vanishes without warning, the run continues from the last checkpoint that reached you, once the peer has been unreachable for 90 seconds (`--lost-after`).

Device code is up to you. A peer picked for `--gpu-type mps` runs your script natively on macOS, so use `torch.device("mps")` there (`"cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"` covers every case).

### Files, data and dependencies

- Anything ignored by `.gitignore` or `.homieignore` isn't sent. Use `-f path` to send something anyway.
- Big inputs belong in `--data`: they're sent to each peer once, kept in its cache, and mounted read-only rather than copied per job.
- `requirements.txt` is installed with internet access in a one-time build; the job itself runs offline. `--no-deps` skips it. Ask for `--net` if the job needs the internet while it runs (only peers that allow it will take the job).
- The image is `python:3.11-slim` unless you pick one with `--image` or `--env`. NVIDIA GPU jobs work on it too: PyTorch's pip wheels bring their own CUDA libraries.
- Files the job writes outside `HOMIE_CHECKPOINT_DIR` come back into your project when it ends.

## Security

This is designed for **trusted friends on a trusted network**. The security model:

| What's Protected | How |
|------------------|-----|
| Random devices joining | Group secret (HMAC over every request and heartbeat) |
| Tampered code or files in transit | Requests are signed in full; files are checked against their SHA-256 |
| Malicious code damaging host | Docker container isolation (read-only system, no capabilities, non-root) |
| Resource exhaustion | CPU, RAM, process limits, disk cache limit |
| Network exfiltration | No network in the container, unless the owner allows `--net` jobs |

Things to know:

- Dependency builds run `pip install` with internet access (inside a Docker build, not on your machine). Turn them off with `homie config --no-builds`.
- `homie config --allow-native` lets jobs run **outside Docker**, as your user, with your files and network. It's the only way to share an Apple GPU, and only makes sense with people whose code you'd run yourself.
- Results coming back are not signed, and traffic isn't encrypted. Use Tailscale or WireGuard between houses (see REMOTE_SETUP.md).

**⚠️ Only run this on networks you trust with people you trust.**

## Configuration

Config is stored in `~/.homie/config.yaml`:

```yaml
name: raj
group_secret: your-shared-secret
discovery_port: 5555
worker_port: 5556
container_cpu_limit: 2.0
container_memory_limit: 4g
container_timeout: 86400      # seconds, 0 = no limit
container_pids_limit: 512     # processes + threads per job
max_concurrent_jobs: 1        # extra jobs are refused while busy
result_retention: 3600        # seconds to keep finished results for re-attaching
allow_builds: true            # build dependency environments (pip, with internet)
allow_network_jobs: false     # let --net jobs reach the internet
allow_native_runs: false      # run jobs outside Docker (Apple GPUs); trusted friends only
cache_max_gb: 30              # cached code, data and checkpoints
checkpoint_poll_seconds: 10   # how often checkpoints are synced back
preempt_grace_seconds: 30     # time a job gets to save when you shut down
```

`HOMIE_HOME` moves everything (config, cache, runs) out of `~/.homie`, e.g. to run two peers on one machine.

### Setting Resource Limits

Control how much of your machine friends can use:

```bash
# Set CPU cores (e.g., 2 cores, 4 cores, 0.5 for half a core)
homie config --cpu 4

# Set memory limit (e.g., 4g, 8g, 16g)
homie config --memory 8g

# Set job timeout in seconds (default: 86400 = 1 day, 0 = no limit)
homie config --timeout 1800

# Run more than one job at a time
homie config --max-jobs 2

# View current settings
homie config
```

**Examples:**
- Light usage: `homie config --cpu 1 --memory 2g`
- Medium usage: `homie config --cpu 2 --memory 4g` (default)
- Heavy usage: `homie config --cpu 4 --memory 8g`
- All-in: `homie config --cpu 8 --memory 16g`

After changing settings, restart `homie up` for them to take effect.

### Troubleshooting

Start with `homie doctor`: it checks Python, Docker (including Windows-container mode), GPU access, ports, the macOS and Windows firewalls, and Windows' Public/Private network setting, and prints the command that fixes each problem. Common ones are covered in [SETUP_FOR_HOMIES.md](SETUP_FOR_HOMIES.md#troubleshooting).

### Network Troubleshooting

If peers can't find each other automatically (some routers block UDP broadcast):

```bash
# Manually add a friend by IP address
homie add 192.168.1.42

# Your friend adds you too
homie add 192.168.1.75

# List manually added peers
homie list-direct

# Remove a peer
homie remove 192.168.1.42
```

## License

MIT
