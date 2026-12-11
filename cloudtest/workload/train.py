"""Configurable training job for homie's stress tests.

Deterministic: the batch for step i depends only on (seed, i), so a run that
was interrupted and resumed should end where an uninterrupted one does.
Checkpoints go to $HOMIE_CHECKPOINT_DIR (written to a temp name, then
renamed), and SIGTERM saves one before exiting.
"""

import argparse
import json
import os
import signal
import sys
import time

import numpy as np
import torch
import torch.nn as nn

p = argparse.ArgumentParser()
p.add_argument("--steps", type=int, default=200)
p.add_argument("--width", type=int, default=512)
p.add_argument("--depth", type=int, default=4)
p.add_argument("--batch", type=int, default=256)
p.add_argument("--lr", type=float, default=1e-3)
p.add_argument("--in-dim", type=int, default=512)
p.add_argument("--classes", type=int, default=10)
p.add_argument("--rows", type=int, default=16384, help="synthetic rows when no --data is given")
p.add_argument("--ckpt-every", type=int, default=25)
p.add_argument("--log-every", type=int, default=5)
p.add_argument("--seed", type=int, default=0)
p.add_argument("--fail-at", type=int, default=-1, help="exit with code 3 at this step")
p.add_argument("--step-sleep", type=float, default=0.0, help="pad each step (to stretch CPU runs)")
p.add_argument("--tag", default="")
args = p.parse_args()

t0 = time.time()
if torch.cuda.is_available():
    device = torch.device("cuda")
    gpu = torch.cuda.get_device_name(0)
elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
    device, gpu = torch.device("mps"), "Apple MPS"
else:
    device, gpu = torch.device("cpu"), None
torch.manual_seed(args.seed)

# ---- data -------------------------------------------------------------------
data_dir = os.environ.get("HOMIE_DATA_DIR")
if data_dir and os.path.exists(os.path.join(data_dir, "data.npz")):
    d = np.load(os.path.join(data_dir, "data.npz"))
    X, y = torch.from_numpy(d["X"]), torch.from_numpy(d["y"]).long()
    source = f"data.npz ({X.shape[0]} rows)"
else:
    g = torch.Generator().manual_seed(1234)
    X = torch.randn(args.rows, args.in_dim, generator=g)
    W = torch.randn(args.in_dim, args.classes, generator=g)
    y = (X @ W).argmax(1)
    source = f"synthetic ({args.rows} rows)"
X, y = X.to(device), y.to(device)
in_dim = X.shape[1]

# ---- model ------------------------------------------------------------------
layers, d_in = [], in_dim
for _ in range(args.depth):
    layers += [nn.Linear(d_in, args.width), nn.GELU()]
    d_in = args.width
layers.append(nn.Linear(d_in, args.classes))
model = nn.Sequential(*layers).to(device)
opt = torch.optim.AdamW(model.parameters(), lr=args.lr)
params = sum(p.numel() for p in model.parameters())

# ---- resume -----------------------------------------------------------------
ck_dir = os.environ.get("HOMIE_CHECKPOINT_DIR", "checkpoints")
os.makedirs(ck_dir, exist_ok=True)
ck_path = os.path.join(ck_dir, "ckpt.pt")
start = 0
if os.path.exists(ck_path):
    state = torch.load(ck_path, map_location=device)
    model.load_state_dict(state["model"])
    opt.load_state_dict(state["opt"])
    start = state["step"]
    print(f"resumed from step {start}", flush=True)
print(f"device {device} gpu {gpu} params {params} data {source} attempt {os.environ.get('HOMIE_ATTEMPT', '1')}", flush=True)


def save(step: int) -> None:
    tmp = ck_path + ".tmp"
    torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "step": step}, tmp)
    os.replace(tmp, ck_path)


stop = {"flag": False}
signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))

loss_fn = nn.CrossEntropyLoss()
loss_val = float("nan")
t_loop = time.time()
step = start
for step in range(start, args.steps):
    g = torch.Generator().manual_seed(args.seed * 1_000_003 + step)
    idx = torch.randint(0, X.shape[0], (args.batch,), generator=g).to(device)
    loss = loss_fn(model(X[idx]), y[idx])
    opt.zero_grad(set_to_none=True)
    loss.backward()
    opt.step()
    done = step + 1
    if done % args.log_every == 0 or done == args.steps:
        loss_val = loss.item()
        rate = (done - start) / max(time.time() - t_loop, 1e-6)
        print(f"step {done} loss {loss_val:.4f} sps {rate:.1f}", flush=True)
    if done == args.fail_at:
        print("failing on purpose", flush=True)
        sys.exit(3)
    if done % args.ckpt_every == 0:
        save(done)
    if stop["flag"]:
        save(done)
        print(f"SIGTERM: saved step {done}, exiting", flush=True)
        sys.exit(143)
    if args.step_sleep:
        time.sleep(args.step_sleep)
else:
    step = args.steps - 1

final = args.steps
save(final)
if device.type == "cuda":
    torch.cuda.synchronize()
elapsed = time.time() - t_loop
metrics = {
    "tag": args.tag,
    "steps": final,
    "resumed_from": start,
    "final_loss": loss_val if loss_val == loss_val else loss.item(),
    "attempt": int(os.environ.get("HOMIE_ATTEMPT", "1")),
    "device": str(device),
    "gpu": gpu,
    "params": params,
    "steps_per_s": (final - start) / max(elapsed, 1e-6),
    "loop_s": elapsed,
    "total_s": time.time() - t0,
}
os.makedirs("results", exist_ok=True)
name = f"results/metrics{('-' + args.tag) if args.tag else ''}.json"
with open(name, "w") as f:
    json.dump(metrics, f, indent=1)
print("done", json.dumps(metrics), flush=True)
