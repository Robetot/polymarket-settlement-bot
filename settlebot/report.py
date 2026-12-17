"""Plain-text performance report from the paper exchange's tables."""
from __future__ import annotations

from collections import defaultdict

from .exchange import PaperExchange


def report(ex: PaperExchange) -> str:
    db = ex.db
    start = ex.starting_cash
    eq = ex.equity()
    lines = ["== settlebot paper report (simulated, no real money) =="]
    lines.append(f"starting cash ${start:,.2f}  cash ${ex.cash:,.2f}  equity at cost ${eq:,.2f}  "
                 f"change {(eq - start) / start:+.3%}")

    orders = db.execute("SELECT * FROM orders").fetchall()
    if orders:
        by_status = defaultdict(int)
        for o in orders:
            by_status[o["status"]] += 1
        entries = [o for o in orders if o["purpose"] == "entry" and o["status"] != "rejected"]
        sized = sum(o["size"] for o in entries)
        got = sum(o["filled"] for o in entries)
        lines.append("orders: " + "  ".join(f"{k} {v}" for k, v in sorted(by_status.items())))
        if sized:
            lines.append(f"entry fill rate {got / sized:.1%} of shares asked")
        slip = [(o["notional"] / o["filled"]) - o["decision_ask"] for o in entries
                if o["filled"] > 0 and o["decision_ask"] is not None]
        if slip:
            lines.append(f"avg entry price vs best ask at decision: {sum(slip) / len(slip) * 100:+.3f}c")

    f = db.execute("SELECT liquidity, COUNT(*) n, SUM(size) sz, SUM(size*price) notional, SUM(fee) fee "
                   "FROM fills GROUP BY liquidity").fetchall()
    for r in f:
        lines.append(f"{r['liquidity']} fills: {r['n']}  shares {r['sz']:,.2f}  notional ${r['notional']:,.2f}  "
                     f"fees ${r['fee']:,.5f}")

    pos = db.execute("SELECT * FROM positions").fetchall()
    settled = [p for p in pos if p["status"] == "settled"]
    closed = [p for p in pos if p["status"] == "closed"]
    open_ = [p for p in pos if p["status"] == "open"]
    if settled:
        won = sum(1 for p in settled if (p["resolved_as"] or "").lower() == p["outcome"].lower())
        split = sum(1 for p in settled if p["resolved_as"] == "50-50")
        lost = len(settled) - won - split
        pnl = sum(p["realized"] for p in settled)
        worst = min(p["realized"] for p in settled)
        lines.append(f"settled positions: {len(settled)}  won {won}  lost {lost}  50-50 {split}  "
                     f"win rate {won / len(settled):.2%}  realized ${pnl:,.2f}  worst ${worst:,.2f}")
    if closed:
        lines.append(f"sold before settlement: {len(closed)}  realized ${sum(p['realized'] for p in closed):,.2f}")
    exits = db.execute("SELECT reason, COUNT(*) n FROM orders WHERE purpose = 'exit' GROUP BY reason").fetchall()
    for r in exits:
        lines.append(f"  exit order ({r['n']}): {r['reason'] or 'filled'}")
    if open_:
        lines.append(f"open positions: {len(open_)}  at cost ${sum(p['cost'] for p in open_):,.2f}")

    fam = defaultdict(lambda: [0, 0.0])
    for p in settled + closed:
        fam[p["family"]][0] += 1
        fam[p["family"]][1] += p["realized"]
    if fam:
        lines.append("by checker:")
        for k, (n, pnl) in sorted(fam.items()):
            lines.append(f"  {k:<13} n={n:<4} realized ${pnl:,.2f}")

    obs = db.execute("SELECT decision, reason FROM observations").fetchall()
    if obs:
        groups = defaultdict(int)
        for r in obs:
            groups[(r["decision"], (r["reason"] or "").split(":")[0][:80])] += 1
        lines.append("scan decisions (all time, top 15):")
        for (d, why), n in sorted(groups.items(), key=lambda kv: -kv[1])[:15]:
            lines.append(f"  {n:>6}  {d:<11} {why}")
    return "\n".join(lines)
