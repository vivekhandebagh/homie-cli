# Examples

Each folder is a small, runnable project. `cd` into one and run the command at the top of its README. They all work on CPU-only peers unless they say otherwise.

**Running jobs**

| | Example | What it shows |
|---|---|---|
| 01 | [hello](01-hello/) | The smallest job: where it ran, and a file coming back |
| 02 | [training-run](02-training-run/) | A long training run with checkpoints, surviving a machine leaving mid-run |
| 03 | [gpu-training](03-gpu-training/) | PyTorch on a friend's NVIDIA GPU or Apple GPU |
| 04 | [datasets](04-datasets/) | Sending a dataset once and reusing it (`--data`) |
| 05 | [sweeps](05-sweeps/) | Hyperparameter sweeps and splitting one job into shards (`homie map`) |
| 06 | [multi-file-project](06-multi-file-project/) | A real project layout: packages, configs, requirements |

**Connecting machines**

| | Guide | What it covers |
|---|---|---|
| 07 | [tailscale](07-tailscale/) | Friends in different houses, over Tailscale |
| 08 | [mesh](08-mesh/) | How a group finds itself: add one friend, see everyone |
| 09 | [servers](09-servers/) | Always-on machines and cloud GPUs (`homie serve`) |

## Before you start

Someone in the group needs to be sharing a machine (`homie up`), and you need the same group secret (`homie setup`). `homie peers` should list at least one machine:

```bash
$ homie peers
  NAME   IP            CPU   RAM      GPU                   RUNS          STATUS
  raj    192.168.1.42  3%    24.1 GB  RTX 3080 (9.2G free)  docker+cuda   ● idle
  mike   192.168.1.43  12%   8.2 GB   Apple M3 Pro          native+mps    ● idle
```

To try everything on one computer, open a second terminal, run `homie up` there, and send jobs to yourself.

## The rules every example follows

- **Your project is what gets sent.** Homie sends the folder holding the script's `requirements.txt` (or `pyproject.toml` / `.git`), minus anything in `.gitignore` / `.homieignore`.
- **Dependencies come from `requirements.txt`.** A peer installs them once into a cached environment, with internet. The job itself runs offline unless you ask for `--net`.
- **Files your script writes come back** into your folder when it ends. Checkpoints written to `$HOMIE_CHECKPOINT_DIR` come back as they're saved.
- **Homie's options go before the script** and the script's own arguments after it: `homie run --gpu train.py --epochs 3`.
