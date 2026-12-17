"""Mutation check for the audit safeguards.

Each mutation deliberately breaks one safeguard in a throwaway copy of the repo, then runs the
offline test suite. A mutation is "killed" if the suite fails (or hangs past the timeout), and
"SURVIVED" if every test still passes, which would mean no test guards that safeguard.

    python3 scripts/mutation_check.py              # prints a table, exit 1 if any survived
    python3 scripts/mutation_check.py > audit/mutation-log.txt

Standard library only. The repo itself is never modified.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TIMEOUT = 180

# (audit ids, file, exact text to replace, replacement, what the mutation breaks)
MUTATIONS = [
    ("AUD-014", "settlebot/http.py", 'if p.scheme != "https" or not p.hostname:', "if not p.hostname:",
     "allow plain http URLs"),
    ("AUD-021", "settlebot/http.py", "        require_https(newurl)\n", "",
     "follow redirects to http"),
    ("AUD-017", "settlebot/http.py", 'new.remove_header("Authorization")', "pass",
     "keep the auth header on a cross-host redirect"),
    ("AUD-047", "settlebot/http.py", 'urllib.parse.urlunsplit((p.scheme, host, p.path, "", ""))', "url",
     "show full URLs (with query strings) in errors"),
    ("AUD-005", "settlebot/http.py", "    if len(body) > limit:", "    if False:",
     "remove the response size cap"),
    ("AUD-053", "settlebot/http.py", 'raise HttpError(f"GET {redact(url)}: invalid JSON', 'raise ValueError(f"GET {redact(url)}: invalid JSON',
     "let bad JSON escape as a raw exception"),
    ("AUD-016", "settlebot/polymarket.py", "math.isfinite", "bool",
     "accept NaN / Infinity prices"),
    ("AUD-030", "settlebot/polymarket.py", "                    self.malformed += 1\n", "",
     "skip malformed markets silently"),
    ("AUD-015", "settlebot/checkers/news.py", 'd == a or d.endswith("." + a)', "d.endswith(a)",
     "accept look-alike news domains"),
    ("AUD-020", "settlebot/checkers/__init__.py", "name not in EXPERIMENTAL", "True",
     "turn experimental checkers on by default"),
    ("AUD-018", "settlebot/checkers/crypto.py", "            if nxt <= cursor:\n                break", "            pass",
     "loop forever on a stuck kline page"),
    ("AUD-018", "settlebot/checkers/crypto.py", "        for _ in range(50):", "        for _ in range(10**9):",
     "remove the 50-page kline cap"),
    ("AUD-003", "settlebot/config.py", '    _num(raw, "risk.bankroll_usd", lo=0, lo_open=True)', "    pass",
     "skip bankroll validation"),
    ("AUD-003", "settlebot/config.py", "    if not math.isfinite(v):", "    if False:",
     "accept NaN / Infinity in the config"),
    ("AUD-017", "settlebot/config.py", 'if host != "api.pandascore.co":', "if False:",
     "send the PandaScore token to any host"),
    ("AUD-004", "settlebot/exchange.py",
     '            self._log_cash(starting_cash, "deposit (paper bankroll)")\n            self.db.commit()',
     '            self._log_cash(starting_cash, "deposit (paper bankroll)")',
     "don't commit the initial deposit"),
    ("AUD-009", "settlebot/exchange.py", '            self.db.execute("PRAGMA journal_mode=WAL")', "            pass",
     "no WAL journal"),
    ("AUD-010", "settlebot/exchange.py", '        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")', "        pass",
     "don't record the schema version"),
    ("AUD-034", "settlebot/exchange.py", "if abs(log_sum - self.cash) > 1e-6:", "if False:",
     "skip the cash reconciliation"),
    ("AUD-054", "settlebot/exchange.py", 'if ok != "ok":', "if False:",
     "skip the backup integrity check"),
    ("AUD-006", "settlebot/exchange.py", 'n = self.db.execute("DELETE FROM observations WHERE ts < ?", (cutoff,)).rowcount',
     "n = 0", "never prune observations"),
    ("AUD-022", "settlebot/exchange.py", '        val += r["shares"] * r["mark"]', '        val += r["cost"]',
     "value open positions at cost"),
    ("AUD-055", "settlebot/exchange.py", "                del self._used[tok]", "                pass",
     "never free order-book bookkeeping"),
    ("AUD-008", "settlebot/engine.py", "                self._manage_one(market_id, toks, res, now)",
     "                self._manage_one(market_id, toks, res, now); continue", "(control: harmless edit)"),
    ("AUD-051", "settlebot/engine.py", "                self.ex.rollback()  # never commit", "                pass  # never commit",
     "keep half-written changes after a manage error"),
    ("AUD-051", "settlebot/engine.py", "                self.ex.rollback()\n                res.errors += 1\n                log.exception(\"scan failed",
     "                res.errors += 1\n                log.exception(\"scan failed", "keep half-written changes after a scan error"),
    ("AUD-055", "settlebot/engine.py", "                del self._verdicts[k]", "                pass",
     "never prune the verdict cache"),
    ("AUD-019", "settlebot/engine.py", '            v = Verdict.unknown(f"checker error: {type(e).__name__}: {e}")',
     "            raise", "let a checker bug abort the scan"),
    ("AUD-023", "settlebot/report.py", 'wins = sum(1 for p in done if p["realized"] > 1e-9)', "wins = len(done)",
     "count every finished trade as a win"),
    ("AUD-007", "settlebot/report.py", 'if start > 0 else "n/a"', 'if True else "n/a"',
     "divide by a zero starting balance"),
    ("AUD-026", "settlebot/report.py", '"HYPOTHETICAL RESULTS.', '"RESULTS.',
     "drop the hypothetical label"),
    ("AUD-050", "settlebot/__main__.py", "fcntl.LOCK_EX | fcntl.LOCK_NB", "fcntl.LOCK_SH | fcntl.LOCK_NB",
     "allow two runs on one database"),
    ("AUD-057", "settlebot/__main__.py", "    clock = time.monotonic", "    clock = time.time",
     "schedule with the wall clock"),
    ("AUD-052", "settlebot/__main__.py", "        if fail_streak and fail_streak % 5 == 0:", "        if False:",
     "never flag repeated failures"),
    ("AUD-002", ".github/workflows/live-paper-test.yml", "    shell: bash   # bash -eo pipefail: `cmd | tee`",
     "    shell: sh   # `cmd | tee`", "let `cmd | tee` hide failures"),
]
# The AUD-008 entry is a control: `; continue` at the end of the loop body changes nothing, so it
# must SURVIVE. It shows the harness reports survivors instead of killing everything.
CONTROLS = {"(control: harmless edit)"}


def run_suite(cwd: str) -> tuple[str, float]:
    t0 = time.monotonic()
    try:
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=cwd,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=TIMEOUT)
        return ("killed" if r.returncode else "SURVIVED"), time.monotonic() - t0
    except subprocess.TimeoutExpired:
        return "killed (timeout)", time.monotonic() - t0


def main() -> int:
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    print(f"mutation check  commit {head or '?'}  python {platform.python_version()}  "
          f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())}")
    base, secs = run_suite(ROOT)
    print(f"baseline (no mutation): {'tests pass' if base == 'SURVIVED' else 'TESTS FAIL'}  {secs:.1f}s")
    if base != "SURVIVED":
        return 2
    bad = 0
    for ids, path, old, new, what in MUTATIONS:
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "repo")
            shutil.copytree(ROOT, work, ignore=shutil.ignore_patterns(".git", "data", "__pycache__"))
            fp = os.path.join(work, path)
            with open(fp) as f:
                src = f.read()
            if src.count(old) != 1:
                print(f"ERROR     {ids:<8} {path}: mutation text not found exactly once ({what})")
                bad += 1
                continue
            with open(fp, "w") as f:
                f.write(src.replace(old, new))
            if path.endswith(".yml"):
                result, secs = ("killed" if run_suite(work)[0] != "SURVIVED" else "SURVIVED"), 0.0
            else:
                result, secs = run_suite(work)
        expected = "SURVIVED" if what in CONTROLS else "killed"
        ok = result.startswith(expected)
        bad += 0 if ok else 1
        print(f"{result:<17} {ids:<8} {path:<38} {what}" + ("" if ok else "   <-- UNEXPECTED"))
    real = len(MUTATIONS) - len(CONTROLS)
    print(f"\n{real} mutations of safeguards, {len(CONTROLS)} control; unexpected results: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
