# 04 · Datasets

```bash
python make_data.py               # makes ./data (20 CSV files) on your machine
homie run --data ./data analyze.py
```

```
Run c93b6637  4 file(s), 1.4 KB · data: 20 file(s), 2.2 MB
● Uploading 24 file(s) (2.2 MB) to alice
▶ Running on alice, attempt 1
[alice] {
[alice]   "files": 20,
[alice]   "rows": 100000,
...
✓ Done in 0.5s
Saved: summary.json
```

Run it again and nothing is sent: alice keeps the data in her cache, and homie prefers machines that already have it.

```
● alice already has all 24 file(s)
```

How `--data` works:

- Your script finds it at `$HOMIE_DATA_DIR`. It's **read-only**; write results to the current folder instead.
- Files are sent by content, so after you change one file only that file is sent again.
- `data/` is in [.gitignore](.gitignore) so it isn't also sent as part of the code. Do the same for any big folder.
- Each machine's cache is capped (`homie config --cache-gb`, 30 GB by default); old entries are cleared first.

Jobs have no internet, so they can't download a dataset themselves. Either send it with `--data`, or ask for `--net` (only machines whose owners allow it will take the job: `homie config --allow-network`).
