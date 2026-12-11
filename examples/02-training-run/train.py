"""A training run that survives machines leaving.

Trains a small classifier with plain NumPy (so it runs anywhere, fast) and
shows the three things a long homie run should do:

1. Save a checkpoint to $HOMIE_CHECKPOINT_DIR every so often. Homie copies
   it back to you as it's saved.
2. Load the latest checkpoint at start. If the peer running it shuts down
   or disappears, homie restarts the run on another peer with it.
3. Save right away on SIGTERM: a peer shutting down gives the job 30s.

Files written outside the checkpoint folder (model.npz, metrics.json) come
back into this folder when the run ends.
"""
import argparse
import json
import os
import signal
import time

import numpy as np

parser = argparse.ArgumentParser()
parser.add_argument("--epochs", type=int, default=20)
parser.add_argument("--lr", type=float, default=0.5)
parser.add_argument("--sleep", type=float, default=0.5, help="seconds per epoch, to make the demo slow enough to interrupt")
args = parser.parse_args()

ckpt_dir = os.environ.get("HOMIE_CHECKPOINT_DIR", "checkpoints")  # also works without homie
os.makedirs(ckpt_dir, exist_ok=True)
ckpt_path = os.path.join(ckpt_dir, "ckpt.npz")

# Synthetic data: same seed everywhere, so every peer sees the same dataset
rng = np.random.default_rng(0)
X = rng.normal(size=(5000, 20))
true_w = rng.normal(size=20)
y = (X @ true_w + rng.normal(scale=0.5, size=5000) > 0).astype(float)

w = np.zeros(20)
start_epoch = 0
if os.path.exists(ckpt_path):
    state = np.load(ckpt_path)
    w, start_epoch = state["w"], int(state["epoch"]) + 1
    print(f"Resumed after epoch {start_epoch} (attempt {os.environ.get('HOMIE_ATTEMPT', '?')})", flush=True)


def save(epoch: int) -> None:
    # Write to a temporary name, then rename: a half-written file is never picked up
    tmp = ckpt_path + ".tmp.npz"
    np.savez(tmp, w=w, epoch=epoch)
    os.replace(tmp, ckpt_path)


epoch = start_epoch - 1


def on_sigterm(signum, frame):
    print(f"Peer is shutting down: saving after epoch {epoch + 1}", flush=True)
    if epoch >= 0:
        save(epoch)
    raise SystemExit(143)


signal.signal(signal.SIGTERM, on_sigterm)

for epoch in range(start_epoch, args.epochs):
    p = 1 / (1 + np.exp(-(X @ w)))
    w -= args.lr * X.T @ (p - y) / len(y)
    loss = -np.mean(y * np.log(p + 1e-9) + (1 - y) * np.log(1 - p + 1e-9))
    acc = np.mean((p > 0.5) == y)
    print(f"epoch {epoch + 1}/{args.epochs}  loss {loss:.4f}  acc {acc:.3f}", flush=True)
    save(epoch)
    time.sleep(args.sleep)

np.savez("model.npz", w=w)
with open("metrics.json", "w") as f:
    json.dump({"epochs": args.epochs, "loss": float(loss), "accuracy": float(acc)}, f, indent=2)
print("Saved model.npz and metrics.json")
