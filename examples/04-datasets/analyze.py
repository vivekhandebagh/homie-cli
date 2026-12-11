"""Summarise every CSV in the dataset homie mounts at $HOMIE_DATA_DIR (read-only)."""
import csv
import glob
import json
import os
from collections import defaultdict

data_dir = os.environ.get("HOMIE_DATA_DIR", "data")  # ./data when run without homie
revenue = defaultdict(float)
rows = 0
files = sorted(glob.glob(os.path.join(data_dir, "*.csv")))
for path in files:
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            revenue[r["store"]] += int(r["units"]) * float(r["price"])
            rows += 1

summary = {"files": len(files), "rows": rows, "revenue_by_store": {k: round(v, 2) for k, v in sorted(revenue.items())}}
print(json.dumps(summary, indent=2))
with open("summary.json", "w") as f:  # comes back to you
    json.dump(summary, f, indent=2)
