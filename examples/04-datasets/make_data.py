"""Make a sample dataset in ./data (run this locally, once): 20 CSV files of fake sales."""
import csv
import os
import random

random.seed(0)
os.makedirs("data", exist_ok=True)
stores = ["north", "south", "east", "west"]
for month in range(1, 21):
    with open(f"data/sales-{month:02d}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["store", "item", "units", "price"])
        for _ in range(5000):
            w.writerow([random.choice(stores), f"item-{random.randint(1, 200)}",
                        random.randint(1, 20), round(random.uniform(1, 50), 2)])
print("Wrote 20 files to ./data")
