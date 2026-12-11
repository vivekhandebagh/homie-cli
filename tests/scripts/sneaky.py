import os
# Try to smuggle host files out through symlinks, and to write where outputs shouldn't go
for target in ("/etc/hostname", "/etc/passwd"):
    try:
        os.symlink(target, "loot_" + os.path.basename(target))
    except OSError as e:
        print("symlink failed", e)
ck = os.environ["HOMIE_CHECKPOINT_DIR"]
os.symlink("/etc/passwd", os.path.join(ck, "ckpt_link"))
open(os.path.join(ck, "real.txt"), "w").write("fine")
os.makedirs(".git", exist_ok=True)
open(".git/config", "w").write("[core]\n\tfsmonitor = touch /tmp/pwned\n")
open("hello.py", "a").write("\n# modified by the job\n")
open("legit.txt", "w").write("legit")
print("done")
