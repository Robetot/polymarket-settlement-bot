"""Plain-text performance report from the paper ledger."""
from __future__ import annotations

from collections import defaultdict

from .ledger import Ledger


def report(ledger: Ledger, bankroll: float) -> str:
    trades = ledger.all_trades()
    closed = [t for t in trades if t["status"] != "open"]
    open_ = [t for t in trades if t["status"] == "open"]
    lines = ["== settlebot paper report =="]
    lines.append(f"trades: {len(trades)}  closed: {len(closed)}  open: {len(open_)}")
    if closed:
        won = sum(1 for t in closed if t["status"] == "won")
        lost = sum(1 for t in closed if t["status"] == "lost")
        split = sum(1 for t in closed if t["status"] == "split")
        staked = sum(t["cost"] + t["fee"] for t in closed)
        pnl = sum(t["pnl"] for t in closed)
        fees = sum(t["fee"] for t in closed)
        avg_px = sum(t["avg_price"] * t["shares"] for t in closed) / sum(t["shares"] for t in closed)
        worst = min(t["pnl"] for t in closed)
        lines += [
            f"won {won}  lost {lost}  50-50 {split}  win rate {won / len(closed):.2%}",
            f"staked ${staked:,.2f}  fees ${fees:,.4f}  P&L ${pnl:,.2f}  return on stake {pnl / staked:.3%}",
            f"avg entry {avg_px:.4f}  break-even win rate {avg_px:.2%}  worst trade ${worst:,.2f}",
            f"P&L vs bankroll ${bankroll:,.0f}: {pnl / bankroll:.3%}",
        ]
        by = defaultdict(lambda: [0, 0, 0.0])
        for t in closed:
            b = by[t["family"]]
            b[0] += 1
            b[1] += t["status"] == "won"
            b[2] += t["pnl"]
        lines.append("by checker:")
        for fam, (n, w, p) in sorted(by.items()):
            lines.append(f"  {fam:<13} n={n:<4} won={w:<4} P&L ${p:,.2f}")
    if open_:
        exp = sum(t["cost"] + t["fee"] for t in open_)
        lines.append(f"open exposure ${exp:,.2f}")
    obs = ledger.observation_summary()
    if obs:
        lines.append("scan decisions (all time, top 15):")
        for r in obs[:15]:
            lines.append(f"  {r['n']:>6}  {r['decision']:<8} {r['reason'][:90]}")
    return "\n".join(lines)
