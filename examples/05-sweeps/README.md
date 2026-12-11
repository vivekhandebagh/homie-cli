# 05 · Sweeps and shards

`homie map` runs many copies of a script at once, spread across every free machine.

## Hyperparameter sweep: one run per line

```bash
homie map --args-file sweep.txt sweep.py
python combine.py
```

[sweep.txt](sweep.txt) has one line of arguments per run:

```
--lr 0.01
--lr 0.1
--lr 0.5 --l2 0.01
...
```

```
[4/6 alice] lr=1.0 l2=0.0: validation accuracy 0.871
[4/6] Saved: results/lr1.0_l20.0.json
[5/6 bob] lr=0.1 l2=0.01: validation accuracy 0.866
...
$ python combine.py
lr=0.5   l2=0.0   val_acc=0.872
...
Best: lr=0.5 l2=0.0
```

## Shards: split one big job into pieces

```bash
homie map --shards 4 shard.py
python combine.py
```

Each copy gets `HOMIE_SHARD_INDEX` (0 to 3) and `HOMIE_SHARD_COUNT` (4) and does its own slice:

```
[1/4 bob] shard 1/4 (0-500,000): 41538 primes
[2/4 bob] shard 2/4 (500,000-1,000,000): 36960 primes
[3/4 alice] shard 3/4 (1,000,000-1,500,000): 35657 primes
[4/4 alice] shard 4/4 (1,500,000-2,000,000): 34778 primes
$ python combine.py
4 shard(s): 148933 primes in total
```

Tips:

- **Give each run's output its own file name** (`results/shard-2.json`), or they'll overwrite each other when they come back.
- Each machine runs one job at a time by default; owners can allow more with `homie config --max-jobs 2`.
- Runs that don't fit wait in line. `--detach` starts them all and returns; `homie runs` shows progress.
- `--gpu`, `--data` and the other `homie run` options work here too.
