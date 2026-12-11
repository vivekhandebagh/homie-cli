# 🏠 Homie

Run your code on your friends' idle computers. Someone has a big GPU, someone has lots of RAM: `homie run train.py` sends your project to the best free machine, runs it in a sandbox, and brings the results back.

No cloud, no accounts. Works on a home network, or between houses over [Tailscale](examples/07-tailscale/).

## Setup

**macOS / Linux**
```bash
curl -fsSL https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.sh | bash -s -- --secret YOUR_GROUP_SECRET
```

**Windows** (PowerShell; as administrator, it also opens the firewall)
```powershell
$env:HOMIE_SECRET = "YOUR_GROUP_SECRET"; irm https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.ps1 | iex
```

First in your group? Leave out the secret: one is made for you to share. The installer ends with `homie doctor`, which checks Docker, GPUs, ports and firewall and says how to fix anything that's off.

You need Python 3.10+ (installed for you if missing) and, to share your machine, [Docker Desktop](https://www.docker.com/products/docker-desktop/). Sending jobs doesn't need Docker.

## Use

```bash
homie up                               # share this machine (leave it running)
homie peers                            # who's online
homie run train.py                     # run on the best free machine
homie run --gpu train.py --epochs 10   # homie's options before the script, the script's after
```

```
$ homie run --gpu train.py --epochs 10
Run 3f9a1c2e  12 file(s), 48.2 KB · 3 requirement(s)
● Uploading 12 file(s) (48.2 KB) to raj
▶ Running on raj, attempt 1
[raj] epoch 1/10 loss 0.452
...
✓ Done in 41m12s
Saved: model.pt, metrics.json
```

Friends somewhere else? `homie add <their tailscale name>`, once: [examples/07-tailscale](examples/07-tailscale/).

## Commands

```
Usage: homie [OPTIONS] COMMAND [ARGS]...

  🏠 Homie: run your code on your friends' idle machines.

  Start here:
    homie setup      set your name and group secret
    homie up         share this machine (leave it running)
    homie run x.py   run x.py on the best free machine

  Run 'homie COMMAND --help' for a command's options and examples.

Options:
  --version   Show the version and exit.
  -h, --help  Show this message and exit.

Commands:
  add          Reach peers directly: Tailscale/VPN IPs or names, or LAN IPs.
  attach       Follow a run you started (same as 'homie logs').
  config       Show or update configuration.
  doctor       Check that this machine is ready, and show how to fix what isn't.
  down         Stop the Homie daemon.
  env          Manage execution environments (Docker images).
  history      Show job history.
  kill         Stop runs you started (or, with --local, a job running on your...
  list-direct  List addresses added with 'homie add'.
  logs         Show a run's output (and keep following it while it runs).
  map          Run many copies of a script across peers (sweeps, sharded work).
  peers        List all peers on the network.
  ps           List jobs running on peers.
  pull         Copy a run's checkpoints to DEST (default ./checkpoints-<run>).
  remove       Stop reaching a peer directly (undo 'homie add').
  resume       Restart a run's background process (e.g. after a reboot) and...
  run          Run a script on the best free peer.
  runs         List your runs.
  serve        Run the worker without the dashboard (servers, cloud GPUs, systemd).
  setup        Set your name and group secret, then check this machine.
  up           Start the Homie daemon (discovery + worker).
  whoami       Show your identity.
```

`homie run --help`, the one you'll use most:

```
Usage: homie run [OPTIONS] SCRIPT [ARGS]...

  Run a script on the best free peer.

  Ships the script's project (respecting .gitignore / .homieignore), installs its
  requirements.txt in a cached environment, streams output, and saves files the script
  writes back into your project. Anything the script writes to $HOMIE_CHECKPOINT_DIR
  is copied to you as it's saved; if the peer goes away, the run continues elsewhere
  from there.

  Homie's options go before the script; everything after it goes to the script.

  Examples:
      homie run train.py                       # CPU, best free peer
      homie run --gpu train.py --epochs 10     # --epochs 10 goes to train.py
      homie run --gpu --data ./data train.py   # data at $HOMIE_DATA_DIR
      homie run --gpu --detach train.py        # don't wait; see 'homie runs'

Options:
  --gpu                      Needs a GPU (NVIDIA through Docker unless --gpu-type says
                             otherwise)
  --gpu-type [cuda|mps|any]  cuda: NVIDIA in Docker; mps: Apple GPU (native runs);
                             any: either  [default: cuda]
  --gpu-mem FLOAT            GB of free GPU memory needed
  -d, --data PATH            Folder or file mounted read-only at $HOMIE_DATA_DIR (sent
                             once per peer)
  --net                      Needs internet access (only peers that allow it)
  -p, --peer TEXT            Run only on this peer
  -e, --env TEXT             Use named environment
  -i, --image TEXT           Base Docker image (overrides --env)
  -f, --file TEXT            Also send this file/folder (even if ignored)
  --no-deps                  Don't install requirements.txt / pyproject dependencies
  --retries INTEGER          Retry this many times if the script fails
  --queue-timeout INTEGER    Give up if no peer is free for this many seconds (0 =
                             wait)
  --lost-after INTEGER       Seconds a peer may be unreachable before resuming
                             elsewhere
  --quiet-build              Hide dependency install output
  --detach                   Start it and return; follow later with 'homie logs'
  -h, --help                 Show this message and exit.
```

Every command has `--help` with its options and examples.

## Examples

[examples/](examples/) has runnable projects for each way to use it:

| | |
|---|---|
| [Hello](examples/01-hello/) | The smallest job |
| [Training run](examples/02-training-run/) | Checkpoints, and continuing on another machine when one leaves |
| [GPU training](examples/03-gpu-training/) | PyTorch on NVIDIA or Apple GPUs |
| [Datasets](examples/04-datasets/) | Send data once, reuse it |
| [Sweeps and shards](examples/05-sweeps/) | Many runs at once with `homie map` |
| [Multi-file project](examples/06-multi-file-project/) | Packages, configs, custom Docker images |
| [Tailscale](examples/07-tailscale/) | Friends in different houses |
| [Mesh](examples/08-mesh/) | How a group finds itself |
| [Servers](examples/09-servers/) | Always-on machines and cloud GPUs |

## Learn more

- [docs/GUIDE.md](docs/GUIDE.md): how it works, what a job can rely on, security, settings
- [SETUP_FOR_HOMIES.md](SETUP_FOR_HOMIES.md): step-by-step setup and troubleshooting
- [SEND_TO_FRIENDS.md](SEND_TO_FRIENDS.md): a message to send your group

**Trust:** jobs run in locked-down Docker containers (no network, resource limits, non-root), and every request is signed with your group's secret. It's still built for friends you trust: see [Security](docs/GUIDE.md#security).

To work on homie itself: `git clone`, then `uv venv && uv pip install -e ".[dev]"` and `pytest tests`.

## License

MIT
