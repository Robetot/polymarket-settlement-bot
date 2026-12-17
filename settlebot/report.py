"""Plain-text performance report from the paper exchange's tables."""
from __future__ import annotations

from collections import defaultdict

from .exchange import PaperExchange


def report(ex: PaperExchange) -> str:
    db = ex.db
    start = ex.starting_cash
    eq = ex.equity()
    meq, unmarked = ex.marked_equity()
    lines = ["== settlebot paper report (simulated, no real money) =="]
    lines.append("HYPOTHETICAL RESULTS. Fills are simulated against public order books: no queue position, "
                 "no market impact, no latency, no rejected or partial real orders. Real trading would differ.")
    chg = f"{(meq - start) / start:+.3%}" if start > 0 else "n/a"
    lines.append(f"starting cash ${start:,.2f}  cash ${ex.cash:,.2f}  equity at cost ${eq:,.2f}  "
                 f"equity at last best bid ${meq:,.2f} ({chg})"
                 + (f"  [{unmarked} open position(s) not yet marked, counted at cost]" if unmarked else ""))
    bad = ex.reconcile()
    lines.append("books reconcile: OK" if not bad else "BOOKS DO NOT RECONCILE: " + "; ".join(bad[:5]))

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

    # fills store integer millionths; convert in SQL (aliases are not ledger column names)
    f = db.execute("SELECT liquidity, COUNT(*) n, SUM(size) / 1e6 sz, SUM(size * price) / 1e12 notional_usd, "
                   "SUM(fee) / 1e6 fee_usd FROM fills GROUP BY liquidity").fetchall()
    for r in f:
        lines.append(f"{r['liquidity']} fills: {r['n']}  shares {r['sz']:,.2f}  notional ${r['notional_usd']:,.2f}  "
                     f"fees ${r['fee_usd']:,.5f}")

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
        lines.append(f"settled positions: {len(settled)}  outcome right {won}  wrong {lost}  50-50 {split}  "
                     f"realized ${pnl:,.2f}  worst ${worst:,.2f}")
    if closed:
        lines.append(f"sold before settlement: {len(closed)}  realized ${sum(p['realized'] for p in closed):,.2f}")
    done = settled + closed
    if done:
        # A trade "wins" if it made money, however it ended (settled or sold early).
        wins = sum(1 for p in done if p["realized"] > 1e-9)
        lines.append(f"finished trades: {len(done)}  profitable {wins}  win rate {wins / len(done):.2%}  "
                     f"(settled and sold-early together)")
    total_real = float(db.execute("SELECT COALESCE(SUM(realized), 0) / 1e6 FROM positions").fetchone()[0])
    part = float(db.execute("SELECT COALESCE(SUM(realized), 0) / 1e6 FROM positions WHERE status = 'open'").fetchone()[0])
    lines.append(f"realized P&L, all positions: ${total_real:,.2f}"
                 + (f" (includes ${part:,.2f} from partial sells of still-open positions)" if abs(part) > 1e-9 else ""))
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

    # Grouped in SQL so the report stays fast however many observations pile up.
    obs = db.execute(
        "SELECT decision, substr(CASE WHEN instr(COALESCE(reason, ''), ':') > 0 "
        "THEN substr(reason, 1, instr(reason, ':') - 1) ELSE COALESCE(reason, '') END, 1, 80) why, COUNT(*) n "
        "FROM observations GROUP BY decision, why ORDER BY n DESC LIMIT 15").fetchall()
    if obs:
        lines.append("scan decisions (kept history, top 15):")
        for r in obs:
            lines.append(f"  {r['n']:>6}  {r['decision']:<11} {r['why']}")
    return "\n".join(lines)
