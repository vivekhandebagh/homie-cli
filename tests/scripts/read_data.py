import os
root = os.environ["HOMIE_DATA_DIR"]
total = 0
for dirpath, _, files in os.walk(root):
    for name in files:
        with open(os.path.join(dirpath, name), "rb") as f:
            total += len(f.read())
print("data files", sorted(os.listdir(root)), "bytes", total)
try:
    open(os.path.join(root, "new.txt"), "w").write("x")
    print("data writable: yes")
except OSError:
    print("data writable: no")
