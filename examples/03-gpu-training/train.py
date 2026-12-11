"""PyTorch training on whatever GPU the peer has: NVIDIA (CUDA), Apple (MPS), or CPU.

Jobs run without internet, so this makes its own data instead of
downloading a dataset (for real data, see ../datasets and --data).
Checkpoints work the same way as in ../training-run.
"""
import argparse
import json
import os
import time

import torch
from torch import nn

parser = argparse.ArgumentParser()
parser.add_argument("--epochs", type=int, default=5)
parser.add_argument("--batch-size", type=int, default=256)
args = parser.parse_args()

# One line that works on every peer type
device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
name = torch.cuda.get_device_name(0) if device == "cuda" else {"mps": "Apple GPU", "cpu": "CPU"}[device]
print(f"Training on {device} ({name})", flush=True)

torch.manual_seed(0)
X = torch.randn(20_000, 3, 32, 32)
y = (X.mean(dim=(1, 2, 3)) > 0).long()  # a learnable toy label

model = nn.Sequential(
    nn.Conv2d(3, 32, 3, padding=1), nn.ReLU(), nn.MaxPool2d(2),
    nn.Conv2d(32, 64, 3, padding=1), nn.ReLU(), nn.AdaptiveAvgPool2d(1),
    nn.Flatten(), nn.Linear(64, 2),
).to(device)
opt = torch.optim.Adam(model.parameters(), lr=1e-3)

ckpt_dir = os.environ.get("HOMIE_CHECKPOINT_DIR", "checkpoints")
os.makedirs(ckpt_dir, exist_ok=True)
ckpt = os.path.join(ckpt_dir, "ckpt.pt")
start = 0
if os.path.exists(ckpt):
    state = torch.load(ckpt, map_location=device)
    model.load_state_dict(state["model"])
    opt.load_state_dict(state["opt"])
    start = state["epoch"] + 1
    print(f"Resumed at epoch {start + 1}", flush=True)

for epoch in range(start, args.epochs):
    t0 = time.time()
    perm = torch.randperm(len(X))
    total = 0.0
    for i in range(0, len(X), args.batch_size):
        idx = perm[i:i + args.batch_size]
        xb, yb = X[idx].to(device), y[idx].to(device)
        loss = nn.functional.cross_entropy(model(xb), yb)
        opt.zero_grad()
        loss.backward()
        opt.step()
        total += loss.item() * len(idx)
    print(f"epoch {epoch + 1}/{args.epochs}  loss {total / len(X):.4f}  ({time.time() - t0:.1f}s)", flush=True)
    torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "epoch": epoch}, ckpt + ".tmp")
    os.replace(ckpt + ".tmp", ckpt)

torch.save(model.state_dict(), "model.pt")
with open("metrics.json", "w") as f:
    json.dump({"device": device, "gpu": name, "final_loss": total / len(X)}, f, indent=2)
print("Saved model.pt")
