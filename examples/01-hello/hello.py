"""The smallest homie job: prints where it ran and sends a file back."""
import os
import platform
import socket

where = f"{socket.gethostname()} ({platform.system()} {platform.machine()}, {os.cpu_count()} CPUs)"
print(f"Hello from {where}")
print(f"Job {os.environ.get('HOMIE_JOB_ID', '?')}, run {os.environ.get('HOMIE_RUN_ID', '?')}")

# Any file the job writes in its folder comes back into yours when it ends
with open("hello.txt", "w") as f:
    f.write(f"This file was written on {where}\n")
print("Wrote hello.txt")
