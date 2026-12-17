"""CLI: python -m settlebot {scan,run,settle,report} [-c config.toml]"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

from .checkers import build_checkers
from .config import load_config
from .engine import Engine
from .http import HttpError
from .ledger import Ledger
from .polymarket import Clob, Gamma
from .report import report


def make_engine(cfg, dry_run: bool) -> Engine:
    api = cfg["api"]
    gamma = Gamma(api["gamma_url"], api["timeout_sec"], api["page_size"], api["max_pages"])
    clob = Clob(api["clob_url"], api["timeout_sec"])
    ledger = Ledger(":memory:" if dry_run else cfg["db_path"])
    return Engine(cfg, ledger, gamma, clob, build_checkers(cfg["checkers"]), dry_run=dry_run)


def print_scan(res) -> None:
    print(f"markets in window: {res.seen}   in price band: {res.in_band}   paper trades: {len(res.traded)}")
    for r in sorted(res.rows, key=lambda r: (r["decision"] != "traded", -(r["ask"] or 0))):
        ask = f"{r['ask']:.4f}" if r["ask"] is not None else "  -   "
        print(f"[{r['decision']:<7}] {ask} {(r['family'] or '-'):<12} {r['outcome'] or '-':<10} "
              f"{r['question'][:70]}\n           {r['reason'][:160]}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="settlebot", description="Polymarket 99c settlement paper bot")
    ap.add_argument("-c", "--config", help="path to config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="one scan pass")
    s.add_argument("--record", action="store_true", help="write paper trades to the ledger (default: dry run)")
    sub.add_parser("run", help="loop: settle + scan forever, writing to the ledger")
    sub.add_parser("settle", help="settle open paper trades once")
    sub.add_parser("report", help="print the P&L report")
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    logging.basicConfig(level=getattr(logging, cfg["log_level"].upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if a.cmd == "scan":
        eng = make_engine(cfg, dry_run=not a.record)
        try:
            print_scan(eng.scan())
        except HttpError as e:
            print(f"scan failed: {e}", file=sys.stderr)
            return 2
        return 0
    if a.cmd == "settle":
        eng = make_engine(cfg, dry_run=False)
        print(f"settled {eng.settle()}")
        return 0
    if a.cmd == "report":
        print(report(Ledger(cfg["db_path"]), cfg["risk"]["bankroll_usd"]))
        return 0

    # run
    eng = make_engine(cfg, dry_run=False)
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    log = logging.getLogger("settlebot")
    last_settle = 0.0
    while not stop["flag"]:
        t0 = time.time()
        try:
            if t0 - last_settle >= cfg["settle_interval_sec"]:
                n = eng.settle()
                last_settle = t0
                if n:
                    log.info("settled %d trades", n)
            res = eng.scan()
            log.info("scan: %d markets, %d in band, %d paper trades", res.seen, res.in_band, len(res.traded))
        except Exception:
            log.exception("scan cycle failed; retrying next cycle")
        while not stop["flag"] and time.time() - t0 < cfg["scan_interval_sec"]:
            time.sleep(1)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
