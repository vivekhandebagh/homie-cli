import os
import sys

print("hello", sys.argv[1:])
print("job", os.environ.get("HOMIE_JOB_ID"), "shard", os.environ.get("HOMIE_SHARD_INDEX"), os.environ.get("HOMIE_SHARD_COUNT"))
print("ignored-dir-shipped", os.path.exists("ignored"))
print("to stderr", file=sys.stderr)
os.makedirs("out", exist_ok=True)
with open("out/result.txt", "w") as f:
    f.write(" ".join(sys.argv[1:]) or "none")
