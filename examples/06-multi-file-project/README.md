# 06 · A multi-file project

```bash
homie run train.py
homie run train.py --model rf --epochs 50
```

A normal project layout: a package in `src/`, settings in `configs/`, dependencies in `requirements.txt`. Nothing homie-specific is needed:

```
06-multi-file-project/
├── requirements.txt   # numpy, scikit-learn, pandas, matplotlib: installed once per machine
├── train.py           # imports from src/, reads configs/config.json
├── configs/config.json
└── src/               # model.py, data_loader.py, utils.py
```

```
▶ Running on bob, attempt 1
...
[bob] ✅ Training completed successfully!
✓ Done in 20.5s
Saved: model.pkl, results.json, training.log
```

The whole folder is sent, with the same layout and working folder as on your machine, so imports and relative paths (`configs/config.json`) just work. Outputs come back to the same place.

To leave something out, list it in `.gitignore` or a `.homieignore` (same syntax). To send something that's ignored, add `-f path`.

## Your own Docker image

If `requirements.txt` isn't enough (system packages, a specific CUDA build), use any image that has Python:

```bash
homie run --image pytorch/pytorch:2.3.1-cuda12.1-cudnn8-runtime --gpu train.py
homie env create torch pytorch/pytorch:2.3.1-cuda12.1-cudnn8-runtime   # or save it by name
homie run --env torch train.py
```

Each machine pulls the image the first time.
