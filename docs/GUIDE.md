# Homie guide

How homie works, what jobs can rely on, security, and every setting. For setup see the [README](../README.md); for worked examples see [examples/](../examples/).

## How it works

1. **Discovery**: Peers send signed heartbeats over UDP every 2 seconds, saying what they offer (GPU, Docker, cached environments and datasets, whether they're busy). On a home network they're broadcast; to addresses added with `homie add` (Tailscale, VPNs) they're sent directly. Each heartbeat also lists the addresses its sender knows, so a group connects itself ([examples/08-mesh](../examples/08-mesh/)).
2. **Packaging**: `homie run` collects the script's project (the nearest folder with `.git`, `pyproject.toml` or `requirements.txt`), skipping anything in `.gitignore` / `.homieignore`, and stores every file by its SHA-256.
3. **Scheduling**: The best idle peer that can run the job is picked, preferring ones that already have its environment and data. If none is free, the run waits in line.
4. **Transfer**: The peer says which files it's missing, and only those are sent. Every request is signed with the group secret.
5. **Environment**: `requirements.txt` (or `pyproject.toml` dependencies) is installed into an image built once per peer and reused.
6. **Sandboxed execution**: Code runs in a Docker container with no network access, limited CPU/RAM/processes, a read-only system, and a non-root user.
7. **Results**: Output streams back live; checkpoints are copied back as they're saved; files the script creates or changes are saved into your project when it ends.

Every run has a small background process on your machine (its *supervisor*) that does the waiting, uploading, following and rescheduling. `homie run` just shows what it's doing, so Ctrl+C only stops the display.

## Writing a job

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

## Files, data and dependencies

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
- Results coming back are not signed, and traffic isn't encrypted. Use Tailscale or WireGuard between houses (see [examples/07-tailscale](../examples/07-tailscale/)).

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

### What your machine shares

```bash
homie config                          # show settings
homie config --cpu 4 --memory 8g      # per job
homie config --max-jobs 2             # jobs at once
homie config --timeout 1800           # seconds per job (0 = no limit)
```

After changing settings, restart `homie up` for them to take effect.
