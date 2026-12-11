"""Write a synthetic dataset (data.npz) of roughly the given size."""

import os
import sys

import numpy as np


def make(path: str, mb: float, in_dim: int = 512, classes: int = 10, seed: int = 7) -> str:
    rows = max(1024, int(mb * 1024 * 1024 / (in_dim * 4)))
    rng = np.random.default_rng(seed)
    X = rng.standard_normal((rows, in_dim), dtype=np.float32)
    W = rng.standard_normal((in_dim, classes), dtype=np.float32)
    y = (X @ W).argmax(1).astype(np.int64)
    os.makedirs(path, exist_ok=True)
    out = os.path.join(path, "data.npz")
    np.savez(out, X=X, y=y)
    return out


if __name__ == "__main__":
    print(make(sys.argv[1], float(sys.argv[2])))
