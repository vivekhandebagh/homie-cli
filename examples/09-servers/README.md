# 09 · Always-on machines and cloud GPUs

`homie serve` is `homie up` without the dashboard: for a desktop that stays on, a server in a closet, or a rented cloud GPU.

```bash
homie serve --name lab-4090
```

Stop it with Ctrl+C or `SIGTERM`. Running jobs get 30 seconds to checkpoint and continue on another machine, the same as `homie up`.

## A cloud GPU (RunPod, Lambda, a VM)

The easy way is Tailscale on the server too:

```bash
# on the server
curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up
curl -fsSL https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.sh | bash -s -- --secret YOUR-GROUP-SECRET --name cloud-a100
homie serve

# on your laptop
homie add cloud-a100
homie run --gpu --peer cloud-a100 train.py
```

Rent the GPU, `homie add` it, run your training, delete the server: checkpoints have already been copied back to you.

GPU servers need Docker with the NVIDIA Container Toolkit (most GPU cloud images have both). `homie doctor` on the server checks.

## Start on boot (Linux, systemd)

```ini
# /etc/systemd/system/homie.service
[Unit]
Description=Homie worker
After=network-online.target docker.service
Wants=network-online.target

[Service]
User=YOUR-USER
ExecStart=/home/YOUR-USER/.local/bin/homie serve
Restart=on-failure
KillSignal=SIGTERM
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now homie
journalctl -u homie -f
```

## Without discovery: fixed addresses

Where UDP can't get through at all (some cloud networks), turn discovery off and tell senders where the workers are:

```bash
# on each worker: only TCP 5556 needs to be reachable
homie serve --no-discovery

# on your machine: a JSON file of workers
cat > peers.json <<'JSON'
[
  {"name": "gpu-1", "ip": "203.0.113.10", "port": 5556},
  {"name": "gpu-2", "ip": "203.0.113.11", "port": 5556}
]
JSON
HOMIE_STATIC_PEERS=peers.json homie run --gpu train.py
```

Requests are signed with the group secret, but traffic isn't encrypted: over the open internet, prefer Tailscale or an SSH tunnel.

## Choosing what a machine shares

```bash
homie config --cpu 8 --memory 32g     # per job
homie config --max-jobs 2             # jobs at once
homie config --timeout 0              # no time limit
homie config --cache-gb 200           # room for datasets
homie config --allow-network          # accept --net jobs
```

Restart `homie serve` after changing settings.
