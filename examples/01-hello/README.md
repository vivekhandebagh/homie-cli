# 01 · Hello

```bash
homie run hello.py
```

```
Run 0b0b719e  2 file(s), 668 B
● Uploading 2 file(s) (668 B) to alice
▶ Running on alice, attempt 1
[alice] Hello from 4413c76ef8ba (Linux aarch64, 18 CPUs)
[alice] Job 0b0b719e.1, run 0b0b719e
[alice] Wrote hello.txt
✓ Done in 0.2s
Saved: hello.txt
```

`hello.txt` is now in this folder. It was written on alice's machine, inside a Docker container (that's why the hostname is a container ID) and sent back when the job ended.

Try next:

```bash
homie run --peer alice hello.py   # pick the machine yourself
homie runs                        # everything you've run
homie logs 0b0b719e               # a run's output again
```
