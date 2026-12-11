"""Split one big job into pieces: `homie map --shards N shard.py` runs N copies.

Each copy gets HOMIE_SHARD_INDEX (0..N-1) and HOMIE_SHARD_COUNT (N) and
takes its own slice of the work.
"""
import json
import os

index = int(os.environ.get("HOMIE_SHARD_INDEX", 0))
count = int(os.environ.get("HOMIE_SHARD_COUNT", 1))

# The work: count primes below 2 million. Each copy takes one contiguous slice.
LIMIT = 2_000_000
start, end = LIMIT * index // count, LIMIT * (index + 1) // count


def is_prime(n: int) -> bool:
    if n < 2:
        return False
    if n % 2 == 0:
        return n == 2
    f = 3
    while f * f <= n:
        if n % f == 0:
            return False
        f += 2
    return True


found = sum(1 for n in range(start, end) if is_prime(n))
print(f"shard {index + 1}/{count} ({start:,}-{end:,}): {found} primes")
os.makedirs("results", exist_ok=True)
with open(f"results/shard-{index}.json", "w") as f:
    json.dump({"shard": index, "count": count, "primes": found}, f)
