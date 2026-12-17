"""AUD-009 / AUD-051 crash test: kill -9 a writer mid-loop, then reopen and check the database."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from settlebot.config import DEFAULTS
from settlebot.exchange import PaperExchange

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

WORKER = textwrap.dedent("""
    import json, sys
    sys.path.insert(0, sys.argv[2])
    from settlebot.config import DEFAULTS
    from settlebot.exchange import PaperExchange
    from settlebot.polymarket import Market
    from tests.test_bot import book, gamma_market
    ex = PaperExchange(sys.argv[1], 1000.0, DEFAULTS["fees"])
    i = start = ex.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    while True:
        i += 1
        mid, tok = f"m{i}", f"t{i}"
        m = Market.from_gamma(gamma_market(id=mid, clobTokenIds=json.dumps([tok, tok + "x"])))
        ex.place_order(m, tok, "Yes", "crypto", "BUY", 0.992, 5, book(asks=[(0.992, 100)]), tif="FAK")
        ex.observe(m, "Yes", 0.992, "crypto", "decided", "synthetic")
        ex.settle(m, "Yes")
        if i == start + 5:   # say so once, then keep writing (a full pipe must not pause it)
            print("progress", i, flush=True)
""")


class TestCrashRecovery(unittest.TestCase):
    def test_aud009_aud051_kill_9_mid_write_leaves_a_consistent_database(self):
        kills, total_orders = 5, 0
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "paper.db")
            for _ in range(kills):
                err = open(os.path.join(d, "worker.err"), "w+")
                p = subprocess.Popen([sys.executable, "-c", WORKER, path, ROOT], cwd=ROOT,
                                     stdout=subprocess.PIPE, stderr=err, text=True)
                line = p.stdout.readline()          # wait until it is writing
                err.seek(0)
                self.assertTrue(line.startswith("progress"), line + err.read()[-2000:])
                time.sleep(0.3)
                p.send_signal(signal.SIGKILL)       # no cleanup, no commit, no close
                p.wait()
                p.stdout.close(), err.close()
                self.assertEqual(p.returncode, -signal.SIGKILL)

                self.assertEqual(PaperExchange._integrity_check(path), "ok")
                ex = PaperExchange(path, 1000.0, DEFAULTS["fees"])
                self.assertEqual(ex.reconcile(), [])
                n = ex.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
                self.assertGreater(n, total_orders)  # every run committed new work
                total_orders = n
                ex.db.close()
            print(f"\n[crash test] {kills} kill -9 restarts, {total_orders} committed orders, "
                  f"integrity ok, books reconcile", file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
