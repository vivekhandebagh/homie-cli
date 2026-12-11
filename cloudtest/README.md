# cloudtest: stress-testing homie on real GPUs

This test starts a small homie network made of rented GPU machines (or local
workers, which is free). It runs a set of training jobs on that network and
causes failures on purpose. It checks that every run still finishes and records
how well the network coped.

```bash
# Free, on this machine: 3 local Docker workers on CPU (about 30-45 minutes)
python -m cloudtest run --provider local

# Lambda Cloud: 3 single-GPU instances, hard cap of $10
export LAMBDA_API_KEY=...            # https://cloud.lambda.ai/api-keys
python -m cloudtest run --provider lambda --gpus 3 --budget 10

# Only some scenarios (cold_start always runs: it measures speed for the rest)
python -m cloudtest run --provider lambda --only preempt,crash,partition

# If anything was left running (e.g. the test process itself was killed)
python -m cloudtest cleanup
```

Results go to `cloudtest-results/<time>-<provider>/`, which holds:

- `report.md`: the readable report;
- `results.json`: every check and metric;
- `log.txt`: the run log;
- `cluster/`: per-worker logs and each run's events.

## What it does

The test machine acts as the **sender**. It runs the real `homie` CLI, with its
own `HOMIE_HOME`. The workers are `homie serve` processes:

- **Local workers** run on this machine behind TCP proxies.
- **Lambda workers** run on GPU instances, reached through SSH tunnels. Only
  port 22 is open, so tunnels are needed.

Each proxy or tunnel can be cut to simulate a network partition.

The workload is `workload/train.py`, a deterministic PyTorch MLP. It saves
`ckpt.pt` atomically to `$HOMIE_CHECKPOINT_DIR` and resumes from it. On SIGTERM
it saves a checkpoint and exits. It can read a generated dataset from
`$HOMIE_DATA_DIR`.

| Scenario | What happens | What must hold |
|---|---|---|
| cold_start | One run per worker on fresh machines | All succeed, every worker is used, environment is built. Also measures steps/s |
| warm_start | The same again | No rebuild, median time to start under 45s (GPU) |
| sweep | 2× as many runs as workers | All succeed, spread over every worker, utilization above 50% |
| data_cache | Two runs with a dataset on the same peer | The first uploads it, the second uploads under 1 MB |
| preempt | SIGTERM the worker mid-training (the owner pressed Ctrl+C) | Moves to another peer, resumes with **0 steps lost**, finishes |
| crash | SIGKILL the worker and remove its containers (power cut) | Detected, resumes from the last synced checkpoint, finishes |
| partition | The link freezes while the job keeps training | Run moves on; once the link is back, the stray copy is stopped |
| churn | Random preempt/crash/restart while N+1 runs go | Every run finishes every step |
| infeasible | Ask for 100 TB of GPU memory | Fails clearly within the queue timeout |
| script_failure | The script exits 3 at step 7 | Fails once with exit code 3 and is not retried |

The report also records these metrics:

- time to start;
- build time;
- MB uploaded;
- recovery time after a failure;
- detection time;
- steps redone;
- makespan and utilization;
- extra attempts under churn;
- loss for each sweep config;
- cost.

## Money safety (Lambda)

- Instances are written to `~/.homie-cloudtest/ledger.json` as soon as they are
  launched, before anything else can fail.
- A watchdog stops the test when the money spent plus about 10 minutes of
  running costs reaches `--budget`.
- Teardown runs on success, on failure, on Ctrl+C and on SIGTERM.
- `python -m cloudtest cleanup` terminates everything in the ledger and every
  instance named `homie-ct-*`, and deletes the temporary SSH key.
- Instances are the cheapest available 1-GPU type at or below `--max-price`
  (default $1.50/h). Choose a type with `--instance-type gpu_1x_a10`.

A full run on 3 A10-class GPUs takes about 1.5 to 2 hours, which costs about
$5 to $8.

## Setting up a remote worker

`homie-ctl.sh` is copied to each instance and does the following:

- installs uv;
- installs this checkout of homie into a venv;
- makes sure Docker can see the GPUs;
- writes a worker config, using all but 2 cores and 80% of memory;
- runs `homie serve --no-discovery` with setsid and nohup.

The same script handles `stop` (graceful), `crash` and `status`.
