"""python -m cloudtest run|cleanup|status

  run --provider local            free; local Docker workers on CPU
  run --provider lambda           rents Lambda GPUs (needs LAMBDA_API_KEY)
      --gpus 3 --budget 10        how many, and the hard spending cap in USD
      --only preempt,crash        just these scenarios (cold_start always runs)
      --keep                      leave the machines up afterwards (you pay for them!)
  cleanup                         terminate anything this tool left running on Lambda
"""

import argparse
import signal
import sys
import time
from pathlib import Path

from . import report
from .clusters import LambdaCluster, LocalCluster, cleanup
from .scenarios import CLOUD, LOCAL, SCENARIOS, Ctx, run_all


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m cloudtest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--provider", choices=["local", "lambda"], default="local")
    r.add_argument("--gpus", type=int, default=3)
    r.add_argument("--budget", type=float, default=10.0, help="USD; the test stops itself before this")
    r.add_argument("--max-price", type=float, default=1.5, help="max $/h per instance")
    r.add_argument("--instance-type", default=None, help="e.g. gpu_1x_a10")
    r.add_argument("--only", default=None, help=f"comma list of: {', '.join(k for k, _, _ in SCENARIOS)}")
    r.add_argument("--out", default=None, help="results folder")
    r.add_argument("--keep", action="store_true", help="don't tear the cluster down (cloud: keeps billing!)")
    sub.add_parser("cleanup")
    args = ap.parse_args()

    if args.cmd == "cleanup":
        cleanup()
        return 0

    started = time.time()
    out = Path(args.out or f"cloudtest-results/{time.strftime('%Y%m%d-%H%M%S')}-{args.provider}").resolve()
    out.mkdir(parents=True, exist_ok=True)
    log_file = open(out / "log.txt", "a")

    def log(msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        log_file.write(line + "\n")
        log_file.flush()

    if args.provider == "local":
        cluster = LocalCluster(out / "cluster", n=args.gpus, log=log)
        profile = LOCAL
    else:
        cluster = LambdaCluster(out / "cluster", n=args.gpus, budget=args.budget, log=log,
                                instance_type=args.instance_type, max_price=args.max_price)
        profile = CLOUD

    # SIGTERM tears down like Ctrl+C does
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    results = []

    def save(_=None):
        report.write(out, results, cluster.describe(), cluster.cost(), started)

    try:
        cluster.start()
        log(f"cluster ready: {cluster.describe()}")
        ctx = Ctx(cluster, profile, log)
        only = args.only.split(",") if args.only else None
        run_all(ctx, only, on_result=lambda res: (results.append(res), save()))
    except KeyboardInterrupt:
        log("interrupted; tearing down")
    except Exception as e:
        log(f"ERROR: {type(e).__name__}: {e}")
    finally:
        if args.keep:
            log("--keep: leaving the cluster up. Run `python -m cloudtest cleanup` when done.")
        else:
            try:
                cluster.close()
            except Exception as e:
                log(f"TEARDOWN FAILED: {e}\nRun `python -m cloudtest cleanup` NOW to stop billing.")
        save()
    path = out / "report.md"
    passed = sum(r.ok for r in results)
    log(f"{passed}/{len(results)} scenarios passed; cost ${cluster.cost():.2f}; report: {path}")
    return 0 if results and passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
