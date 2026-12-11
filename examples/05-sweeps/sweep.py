"""One point of a hyperparameter sweep. `homie map --args-file sweep.txt` runs one copy per line."""
import argparse
import json
import os

import numpy as np

parser = argparse.ArgumentParser()
parser.add_argument("--lr", type=float, required=True)
parser.add_argument("--l2", type=float, default=0.0)
parser.add_argument("--epochs", type=int, default=200)
args = parser.parse_args()

rng = np.random.default_rng(0)
X = rng.normal(size=(4000, 30))
y = (X @ rng.normal(size=30) + rng.normal(scale=2.0, size=4000) > 0).astype(float)
Xtr, Xva, ytr, yva = X[:3000], X[3000:], y[:3000], y[3000:]

w = np.zeros(30)
for _ in range(args.epochs):
    p = 1 / (1 + np.exp(-(Xtr @ w)))
    w -= args.lr * (Xtr.T @ (p - ytr) / len(ytr) + args.l2 * w)
val_acc = float(np.mean(((Xva @ w) > 0) == yva))

print(f"lr={args.lr} l2={args.l2}: validation accuracy {val_acc:.3f}")
os.makedirs("results", exist_ok=True)
with open(f"results/lr{args.lr}_l2{args.l2}.json", "w") as f:  # unique name per run
    json.dump({"lr": args.lr, "l2": args.l2, "val_acc": val_acc}, f)
