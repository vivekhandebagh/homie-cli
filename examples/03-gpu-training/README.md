# 03 · Training on a friend's GPU

```bash
homie run --gpu train.py --epochs 5                  # an NVIDIA GPU
homie run --gpu --gpu-type mps train.py --epochs 5   # an Apple GPU (M1 and later)
homie run --gpu --gpu-type any train.py --epochs 5   # whichever is free
```

```
▶ Running on mac, attempt 1
[mac] Training on mps (Apple GPU)
[mac] epoch 1/3  loss 0.6326  (2.6s)
[mac] epoch 2/3  loss 0.3457  (0.6s)
[mac] epoch 3/3  loss 0.2369  (0.6s)
[mac] Saved model.pt
✓ Done in 15.9s
Saved: metrics.json, model.pt
```

The first run on each machine installs PyTorch (a few minutes; add `--quiet-build` to hide the pip output). Later runs reuse it.

**Pick the device in your code.** This line works on every kind of machine:

```python
device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
```

**Ask for memory** if the model is big: `--gpu-mem 16` only picks a GPU with 16 GB free.

## Sharing your GPU

| Your GPU | What to do |
|---|---|
| NVIDIA on Windows | Docker Desktop with the WSL 2 backend (the default). `homie doctor` checks GPU access. |
| NVIDIA on Linux | Install the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html). |
| Apple Silicon | `homie config --allow-native`, then restart `homie up`. |

Docker on a Mac can't reach the GPU, so Apple GPU jobs run **outside Docker**, as you, with access to your files and network. Only turn that on for friends whose code you'd run yourself.

`homie peers` shows what each machine offers: `docker+cuda` for NVIDIA, `native+mps` for an Apple GPU.
