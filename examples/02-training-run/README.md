# 02 · A training run that survives machines leaving

```bash
homie run train.py --epochs 30
```

Friends' computers come and go: someone closes their laptop, or stops `homie up` to play a game. A run that checkpoints keeps going on another machine. [train.py](train.py) does three things for that:

1. Saves a checkpoint to `$HOMIE_CHECKPOINT_DIR` every epoch. Homie copies each one back to you as it's saved.
2. Loads the latest checkpoint when it starts. A restarted run picks up where it was.
3. Saves straight away on `SIGTERM`. A peer shutting down gives the job 30 seconds.

Here alice stopped `homie up` after 6 epochs:

```
▶ Running on alice, attempt 1
[alice] epoch 1/30  loss 0.6931  acc 0.498
...
[alice] epoch 6/30  loss 0.4553  acc 0.955
[alice] Peer is shutting down: saving after epoch 6
⚠ alice is shutting down. Continuing elsewhere from checkpoints (1 file(s), e.g. ckpt.npz)
● Uploading 4 file(s) (3.3 KB) to bob
▶ Running on bob, attempt 2 from checkpoint
[bob] Resumed after epoch 6 (attempt 2)
[bob] epoch 7/30  loss 0.4312  acc 0.955
...
[bob] Saved model.npz and metrics.json
✓ Done in 12.5s (after 2 attempts)
Saved: metrics.json, model.npz
```

If a machine disappears without warning (power cut, Wi-Fi drops), the run continues from the last checkpoint that reached you once it's been unreachable for 90 seconds (`--lost-after` changes that).

## Long runs: start it and walk away

```bash
homie run --detach train.py --epochs 500   # returns right away
homie runs                                 # status, machine, attempt, checkpoints
homie logs <run>                           # follow it (Ctrl+C stops watching, not the run)
homie pull <run>                           # copy the latest checkpoint out
homie kill <run>                           # stop it
```

The run is looked after by a small background process on your computer, so you can close the terminal. If your computer restarts, `homie resume <run>` picks it back up.

## The pattern, for your own code

```python
ckpt_dir = os.environ.get("HOMIE_CHECKPOINT_DIR", "checkpoints")   # also works without homie
path = os.path.join(ckpt_dir, "ckpt.pt")
start = 0
if os.path.exists(path):
    state = torch.load(path)
    model.load_state_dict(state["model"]); opt.load_state_dict(state["opt"])
    start = state["epoch"] + 1

for epoch in range(start, epochs):
    train_one_epoch()
    torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "epoch": epoch}, path + ".tmp")
    os.replace(path + ".tmp", path)   # write, then rename: never a half-written checkpoint
```
