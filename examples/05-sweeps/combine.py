"""Run locally after the sweep or shards finish: summarise ./results."""
import glob
import json

sweep = [json.load(open(p)) for p in glob.glob("results/lr*.json")]
if sweep:
    best = max(sweep, key=lambda r: r["val_acc"])
    for r in sorted(sweep, key=lambda r: -r["val_acc"]):
        print(f"lr={r['lr']:<5} l2={r['l2']:<5} val_acc={r['val_acc']:.3f}")
    print(f"Best: lr={best['lr']} l2={best['l2']}")

shards = [json.load(open(p)) for p in glob.glob("results/shard-*.json")]
if shards:
    print(f"{len(shards)} shard(s): {sum(s['primes'] for s in shards)} primes in total")
