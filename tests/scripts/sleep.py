import sys
import time
for i in range(int(sys.argv[1]) if len(sys.argv) > 1 else 600):
    print("tick", i, flush=True)
    time.sleep(1)
