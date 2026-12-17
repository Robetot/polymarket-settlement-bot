"""Offline scan benchmark and completeness check on synthetic data with known answers.

Compares three market scanners on the same synthetic Gamma server (tests/synth_gamma.py):

  old      settlebot/polymarket.py as merged on main (one cursor walk, 100-page cap = 10,000 markets)
  branch   this commit's Gamma (one cursor walk, 300-page cap = 30,000 markets)
  sliced   this commit's SlicedGamma (3-hour end-date slices nearest now first, 330-page budget)

For each it reports, against the generated ground truth: markets missing, extra (outside the
window or closed) and duplicated; whether the scanner said it was cut short; pages requested;
CPU seconds, wall seconds and memory of the scan plus the bot's per-market rules filter;
and a modelled network time of pages x 0.38 s (live run #3 read 100 pages in about 38 s).
Each measurement runs in its own Python process so memory figures are not shared.

No network: http.get_json is replaced by the synthetic server.

    python3 scripts/verify_scan.py            # prints the table
    python3 scripts/verify_scan.py > audit/scan-verification-log.txt
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import statistics
import subprocess
import sys
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
SEC_PER_PAGE = 0.38
UTC = timezone.utc
NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)
START, END = NOW - timedelta(hours=48), NOW + timedelta(hours=24)
DATASETS = {  # name: (open in window, open outside, closed inside)
    "9.9k": (9_900, 2_000, 300),
    "30k": (29_990, 4_000, 500),
    "45k": (45_000, 4_000, 500),
}
REPEATS = 3


def old_module(ref: str):
    src = subprocess.run(["git", "show", f"{ref}:settlebot/polymarket.py"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    spec = importlib.util.spec_from_loader("settlebot._polymarket_main", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "settlebot"
    import settlebot  # noqa: F401  (the old file imports its sibling `http` relatively)
    sys.modules[spec.name] = mod
    exec(compile(src, f"{ref}:settlebot/polymarket.py", "exec"), mod.__dict__)
    return mod


def _vm(key: str) -> float:
    """MB from /proc/self/status (Linux); 0 elsewhere."""
    try:
        for line in open("/proc/self/status"):
            if line.startswith(key + ":"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def _reset_hwm() -> None:
    try:
        with open("/proc/self/clear_refs", "w") as f:
            f.write("5")  # reset the peak-RSS mark, so it measures the scan, not building the test data
    except OSError:
        pass


def one(scanner: str, dsname: str, ref: str) -> dict:
    import logging
    logging.disable(logging.CRITICAL)
    from settlebot import http
    from settlebot.config import DEFAULTS
    from settlebot.polymarket import Gamma
    from settlebot.rules import candidate_outcome, check_rules
    from settlebot.scan_slices import SlicedGamma
    from tests.synth_gamma import Dataset, Server

    n_in, n_out, n_closed = DATASETS[dsname]
    ds = Dataset(START, END, n_in=n_in, n_out=n_out, n_closed=n_closed, seed=31)
    old = old_module(ref) if scanner == "old" else None

    def make():
        if scanner == "old":
            return old.Gamma("https://g", page_size=100, max_pages=100)
        if scanner == "branch":
            return Gamma("https://g", page_size=100, max_pages=300)
        return SlicedGamma("https://g", page_size=100, max_pages=330)
    srv = Server(ds)  # accepts volumeNum, refuses volume_num, like live run #3
    for order in ("volumeNum", None):  # warm the server's own sort cache so its work is not timed as the bot's
        srv._list({"end_date_min": START.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "end_date_max": END.strftime("%Y-%m-%dT%H:%M:%SZ"), "order": order, "closed": "false"})
    rules, scan = DEFAULTS["rules"], DEFAULTS["scan"]

    def scan_once(g):
        with mock.patch.object(http, "get_json", side_effect=srv):
            got = g.markets_ending_between(START, END, center=NOW) if scanner == "sliced" else \
                g.markets_ending_between(START, END)
        for m in got:  # the per-market filter the engine runs before any outside call
            if candidate_outcome(m, scan["min_price"], scan["max_price"]) is not None:
                check_rules(m, NOW, rules, scan)
        return got

    g = make()
    srv.pages, srv.cpu, srv.wall = 0, 0.0, 0.0
    rss0 = _vm("VmRSS")
    _reset_hwm()
    c0, w0 = time.process_time(), time.perf_counter()
    got = scan_once(g)                       # timed pass, no memory tracing
    cpu, wall = time.process_time() - c0 - srv.cpu, time.perf_counter() - w0 - srv.wall  # bot only
    pages = srv.pages
    rss_grow = max(0.0, _vm("VmHWM") - rss0)   # peak process growth during the timed scan
    tracemalloc.start()
    scan_once(make())                        # memory pass (tracing slows it, so it is not timed)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    ids = [m.id for m in got]
    near = ds.expected(NOW - timedelta(hours=12), NOW + timedelta(hours=12))
    return {"near_missing": len(near - set(ids)), "near": len(near),"cpu": cpu, "wall": wall, "peak_py_mb": peak / 2**20,
            "maxrss_mb": rss_grow,
            "pages": pages, "read": len(ids), "dupes": len(ids) - len(set(ids)),
            "missing": len(ds.ids_in - set(ids)), "extra": len(set(ids) - ds.ids_in),
            "truncated": bool(g.truncated), "expected": len(ds.ids_in)}


def main() -> int:
    if len(sys.argv) == 5 and sys.argv[1] == "--one":
        print(json.dumps(one(sys.argv[2], sys.argv[3], sys.argv[4])))
        return 0
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    base = subprocess.run(["git", "rev-parse", "main"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                           capture_output=True, text=True).stdout.strip()
    print(f"scan verification  commit {head[:12]}{' (uncommitted changes)' if dirty else ''}  "
          f"old = main {base[:12]}  python {platform.python_version()}  {platform.machine()}  "
          f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())}")
    print(f"window {START:%Y-%m-%d %H:%M}Z .. {END:%Y-%m-%d %H:%M}Z (48h back, 24h ahead); synthetic server, "
          f"no network; median of {REPEATS} runs, each in a fresh process")
    print(f"modelled network = pages x {SEC_PER_PAGE}s (live run #3: 100 pages in about 38s)\n")
    hdr = (f"{'data':<6}{'scanner':<8}{'expect':>7}{'read':>7}{'miss':>7}{'extra':>6}{'dupes':>6}{'cut?':>6}{'miss12h':>8}"
           f"{'pages':>6}{'cpu s':>7}{'wall s':>7}{'py MB':>7}{'+rss MB':>8}{'net s':>7}")
    print(hdr)
    print("-" * len(hdr))
    bad = 0
    for dsname in DATASETS:
        for scanner in ("old", "branch", "sliced"):
            runs = []
            for _ in range(REPEATS):
                r = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--one", scanner, dsname, base],
                                   cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=ROOT))
                if r.returncode:
                    print(r.stdout, r.stderr)
                    return 2
                runs.append(json.loads(r.stdout))
            med = {k: statistics.median(x[k] for x in runs) for k in ("cpu", "wall", "peak_py_mb", "maxrss_mb")}
            x = runs[0]
            same = all({k: y[k] for k in ("read", "missing", "extra", "dupes", "pages")} ==
                       {k: x[k] for k in ("read", "missing", "extra", "dupes", "pages")} for y in runs)
            # a scanner may fall short only if it says so; it may never return extra or duplicate markets
            ok = same and x["extra"] == 0 and x["dupes"] == 0 and (x["missing"] == 0 or x["truncated"])
            bad += not ok
            print(f"{dsname:<6}{scanner:<8}{x['expected']:>7}{x['read']:>7}{x['missing']:>7}{x['extra']:>6}"
                  f"{x['dupes']:>6}{'yes' if x['truncated'] else 'no':>6}{x['near_missing']:>8}{x['pages']:>6}{med['cpu']:>7.2f}"
                  f"{med['wall']:>7.2f}{med['peak_py_mb']:>7.1f}{med['maxrss_mb']:>8.1f}"
                  f"{x['pages'] * SEC_PER_PAGE:>7.1f}" + ("" if ok else "   <-- FAIL"))
        print()
    print("cut? = the scanner reported it stopped before the end (a warning in the bot's log).")
    print("miss12h = missed markets that end within 12 hours of now, the ones most likely to be decided.")
    print("cpu s / wall s = the bot's own time: time spent inside the synthetic server is subtracted.")
    print("py MB = peak Python allocations while scanning (tracemalloc, separate untimed pass);")
    print("+rss MB = growth of the process's peak memory during the timed scan (Linux VmHWM, reset first).")
    print(f"result: {'PASS' if not bad else 'FAIL'}: no extra or duplicate markets; every shortfall reported"
          if not bad else f"result: FAIL ({bad} rows)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
