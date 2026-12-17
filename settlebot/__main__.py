"""CLI: python -m settlebot {scan,run,manage,orders,positions,report} [-c config.toml]"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

from .checkers import build_checkers
from .config import load_config
from .engine import Engine
from .exchange import PaperExchange
from .http import HttpError
from .polymarket import Clob, Gamma
from .report import report


def make_exchange(cfg, memory: bool = False) -> PaperExchange:
    return PaperExchange(":memory:" if memory else cfg["db_path"], cfg["risk"]["bankroll_usd"], cfg["fees"],
                         queue_credit=cfg["exchange"]["queue_credit"])


def make_engine(cfg, dry_run: bool) -> Engine:
    api = cfg["api"]
    gamma = Gamma(api["gamma_url"], api["timeout_sec"], api["page_size"], api["max_pages"])
    clob = Clob(api["clob_url"], api["timeout_sec"])
    return Engine(cfg, make_exchange(cfg, memory=dry_run), gamma, clob, build_checkers(cfg["checkers"]),
                  dry_run=dry_run)


ORDER_FIRST = {"traded": 0, "resting": 1, "would trade": 2, "unfilled": 3, "skipped": 4}


def print_scan(res) -> None:
    print(f"markets in window: {res.seen}   in price band: {res.in_band}   paper orders: {len(res.traded)}")
    for r in sorted(res.rows, key=lambda r: (ORDER_FIRST.get(r["decision"], 9), -(r["ask"] or 0))):
        ask = f"{r['ask']:.4f}" if r["ask"] is not None else "  -   "
        print(f"[{r['decision']:<11}] {ask} {(r['family'] or '-'):<12} {r['outcome'] or '-':<10} "
              f"{r['question'][:70]}\n               {r['reason'][:200]}")


def print_manage(res) -> None:
    print(f"markets managed: {res.markets}  fills: {res.fills}  cancelled: {res.cancelled}  "
          f"exits: {res.exits}  settled positions: {res.settled}")
    for n in res.notes:
        print(f"  {n}")


def print_orders(ex: PaperExchange, show_all: bool) -> None:
    q = "SELECT * FROM orders" + ("" if show_all else " WHERE status IN ('open','partial')") + \
        " ORDER BY id DESC LIMIT 50"
    rows = ex.db.execute(q).fetchall()
    if not rows:
        print("no orders")
    for o in rows:
        print(f"#{o['id']:<5} {o['status']:<9} {o['side']:<4} {o['tif']:<3} {o['filled']:>8.2f}/{o['size']:<8.2f} "
              f"@ {o['price']:.3f} {o['outcome']:<8} {o['question'][:60]}"
              + (f"\n       {o['reason']}" if o["reason"] else ""))


def print_positions(ex: PaperExchange) -> None:
    rows = ex.open_positions()
    if not rows:
        print("no open positions")
    for p in rows:
        avg = p["cost"] / p["shares"] if p["shares"] else 0
        print(f"{p['shares']:>9.2f} {p['outcome']:<8} avg {avg:.4f} cost ${p['cost']:,.2f}  {p['family']:<12} "
              f"{p['question'][:60]}")
    print(f"cash ${ex.cash:,.2f}  available ${ex.available_cash():,.2f}  equity ${ex.equity():,.2f}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="settlebot", description="Polymarket 99c settlement bot (paper trading only)")
    ap.add_argument("-c", "--config", help="path to config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="one scan pass")
    s.add_argument("--record", action="store_true", help="place paper orders in the paper account (default: dry run)")
    r = sub.add_parser("run", help="loop: manage orders/positions, settle, scan, place paper orders")
    r.add_argument("--minutes", type=float, default=0, help="stop after this many minutes (default: run forever)")
    sub.add_parser("manage", help="one pass: match resting orders, run exits, settle resolved markets")
    sub.add_parser("settle", help="same as manage (kept for compatibility)")
    o = sub.add_parser("orders", help="list open paper orders")
    o.add_argument("--all", action="store_true", help="include filled, cancelled and rejected orders")
    sub.add_parser("positions", help="list open paper positions and cash")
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
    if a.cmd in ("manage", "settle"):
        eng = make_engine(cfg, dry_run=False)
        try:
            print_manage(eng.manage())
        except HttpError as e:
            print(f"manage failed: {e}", file=sys.stderr)
            return 2
        return 0
    if a.cmd == "orders":
        print_orders(make_exchange(cfg), a.all)
        return 0
    if a.cmd == "positions":
        print_positions(make_exchange(cfg))
        return 0
    if a.cmd == "report":
        print(report(make_exchange(cfg)))
        return 0

    # run
    eng = make_engine(cfg, dry_run=False)
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    log = logging.getLogger("settlebot")
    last_scan = 0.0
    tick = min(cfg["manage_interval_sec"], cfg["scan_interval_sec"])
    deadline = time.time() + a.minutes * 60 if a.minutes > 0 else None
    while not stop["flag"] and (deadline is None or time.time() < deadline):
        t0 = time.time()
        try:
            m = eng.manage()
            if m.fills or m.cancelled or m.exits or m.settled:
                log.info("manage: %d fills, %d cancelled, %d exits, %d settled", m.fills, m.cancelled, m.exits,
                         m.settled)
        except Exception:
            log.exception("manage pass failed; retrying next cycle")
        if t0 - last_scan >= cfg["scan_interval_sec"]:
            last_scan = t0
            try:
                res = eng.scan()
                log.info("scan: %d markets, %d in band, %d paper orders; equity $%.2f", res.seen, res.in_band,
                         len(res.traded), eng.ex.equity())
            except Exception:
                log.exception("scan failed; retrying next cycle")
        while not stop["flag"] and time.time() - t0 < tick and (deadline is None or time.time() < deadline):
            time.sleep(1)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
