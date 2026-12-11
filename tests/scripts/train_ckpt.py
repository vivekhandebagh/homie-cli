import json, os, sys, time
ck = os.environ["HOMIE_CHECKPOINT_DIR"]
path = os.path.join(ck, "state.json")
step = 0
if os.path.exists(path):
    step = json.load(open(path))["step"]
    print(f"resumed from step {step}", flush=True)
total, delay = int(sys.argv[1]), float(sys.argv[2])
while step < total:
    time.sleep(delay)
    step += 1
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"step": step}, f)
    os.replace(tmp, path)
    print(f"step {step}", flush=True)
open("final.txt", "w").write(str(step))
