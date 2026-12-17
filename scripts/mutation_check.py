"""Mutation check for the audit safeguards.

Each mutation deliberately breaks one safeguard in a throwaway copy of the repo, then runs the
offline test suite. A mutation is "killed" if the suite fails (or hangs past the timeout), and
"SURVIVED" if every test still passes, which would mean no test guards that safeguard. Under each
killed mutation the log names the tests that failed and the error each one raised.

    python3 scripts/mutation_check.py              # prints a table, exit 1 if any survived
    python3 scripts/mutation_check.py > audit/mutation-log.txt

Standard library only. The repo itself is never modified.
"""
from __future__ import annotations

import os
import re
import platform
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TIMEOUT = 180

# (audit ids, file, exact text to replace, replacement, what the mutation breaks)
# GAMMA is the market-list fix after live run #2. DB-FK and DB-MIG are the follow-ups from the database review (foreign keys, v3 migration), not audit IDs.
MUTATIONS = [
    ("AUD-033", "settlebot/exchange.py", "return int((Decimal(str(x)) * U).to_integral_value(rounding=ROUND_HALF_EVEN))",
     "return int(x * U)", "convert money through floats (truncating)"),
    ("AUD-033", "settlebot/exchange.py", "    if twice > d or (twice == d and q % 2):\n        q += 1\n", "",
     "round partial-sell cost basis down instead of half-even"),
    ("AUD-033", "settlebot/exchange.py", "        if cash != log_sum:", "        if abs(cash - log_sum) > 10_000:",
     "let the cash check tolerate a cent of drift"),
    ("DB-FK", "settlebot/exchange.py",
     '        self.db.execute("PRAGMA busy_timeout=30000")     # `report` while `run` writes waits, doesn\'t fail\n'
     '        self.db.execute("PRAGMA foreign_keys=ON")\n',
     '        self.db.execute("PRAGMA busy_timeout=30000")     # `report` while `run` writes waits, doesn\'t fail\n',
     "leave foreign keys unenforced"),
    ("DB-FK", "settlebot/exchange.py", "            orphans = raw.execute(\"PRAGMA foreign_key_check\").fetchall()\n            if orphans:\n                raise",
     "            orphans = []\n            if orphans:\n                raise", "migrate rows that point to missing orders"),
    ("DB-MIG", "settlebot/exchange.py", '            raw.execute("BEGIN IMMEDIATE")\n', "",
     "run the v3 migration outside one transaction"),
    ("DB-MIG", "settlebot/exchange.py", "                if abs(cash[0] - log) > LEGACY_TOLERANCE_U:",
     "                if False:", "migrate books whose cash doesn't match the cash log"),
    ("GAMMA", "settlebot/polymarket.py", "            cursor = nxt\n", "            break\n",
     "read only the first page of markets"),
    ("GAMMA", "settlebot/polymarket.py", '                    d = http.get_json(f"{self.base}/markets/keyset", q, timeout=self.timeout)',
     '                    d = http.get_json(f"{self.base}/markets", dict(q, offset=0), timeout=self.timeout)',
     "go back to the offset-paged market list"),
    ("GAMMA", "settlebot/polymarket.py", "                    refused = self._sorts.pop(0)\n", "                    refused = self._sorts[0]\n",
     "retry a refused sort field forever"),
    ("CRYPTO", "settlebot/checkers/crypto.py",
     'if not re.search(r"\\b(lower|less) than\\b|\\bbelow\\b", m.description, re.I):', "if False:",
     "trade 'less than' questions whose rules say otherwise"),
    # SCAN = offline scan verification (audit/SCAN-VERIFICATION.md); FILTER = filters that must still hold
    ("SCAN", "settlebot/polymarket.py", "                if m.id not in seen:", "                if True:",
     "keep duplicate markets"),
    ("SCAN", "settlebot/polymarket.py", "                if m.end_date is None or not lo <= m.end_date <= hi:",
     "                if m.end_date is None:", "keep markets outside the requested end-date window"),
    ("SCAN", "settlebot/polymarket.py", '        if d.get("id") is None or str(d.get("id")).strip() == "":',
     "        if False:", "accept markets with no id"),
    ("SCAN", "settlebot/polymarket.py",
     'raise http.HttpError(f"Gamma keyset page {page + 1}: next_cursor is not a string")',
     "return out, True, page + 1", "take a non-text cursor as the last page"),
    ("SCAN", "settlebot/polymarket.py", 'raise http.HttpError(f"Gamma keyset page {page + 1}: cursor did not advance")',
     "return out, True, page + 1", "take a repeating cursor as the last page"),
    ("SCAN", "settlebot/polymarket.py", '            if nxt is None or nxt == "":',
     '            if nxt is None or nxt == "" or not d["markets"]:', "stop at an empty page that has a cursor"),
    ("SCAN", "settlebot/polymarket.py", "        self.truncated = not complete", "        self.truncated = False",
     "hide that the page cap cut the scan short"),
    ("SCAN", "settlebot/scan_slices.py", "        return sorted(out, key=lambda s:", "        return out or sorted(out, key=lambda s:",
     "alternative: read slices in time order, not nearest now first"),
    ("SCAN", "settlebot/scan_slices.py", "b if b >= end else b - timedelta(seconds=1)", "b",
     "alternative: overlap slices so edge markets are read twice"),
    ("SCAN", "settlebot/scan_slices.py", "            if self.wrong_window and todo != [(start, end)]:", "            if False:",
     "alternative: keep slicing when the server ignores the date filter"),
    ("CRYPTO", "settlebot/checkers/crypto.py", "        if RE_HEDGE.search(q):", "        if False:",
     "trade negated or inclusive wording ('not above', 'or equal')"),
    ("CRYPTO", "settlebot/checkers/crypto.py", "        if RE_ABOVE.search(q) and RE_BELOW.search(q):", "        if False:",
     "trade questions that say both above and below"),
    ("CRYPTO", "settlebot/checkers/crypto.py",
     'if not re.search(r"\\b(higher|greater) than\\b|\\babove\\b", m.description, re.I):', "if False:",
     "trade 'above' questions whose rules say otherwise"),
    ("CRYPTO", "settlebot/checkers/crypto.py", "        if any(abs(close - e) < 1e-9 for e in edges):", "        if False:",
     "decide a close that sits exactly on the line"),
    ("FILTER", "settlebot/rules.py", '    if m.liquidity < scan_cfg["min_liquidity"]:', "    if False:",
     "trade markets below the liquidity floor"),
    ("FILTER", "settlebot/rules.py", '    if m.liquidity < scan_cfg["min_liquidity"]:', '    if m.liquidity <= scan_cfg["min_liquidity"] - 1:',
     "let the liquidity floor slip by $1"),
    ("FILTER", "settlebot/rules.py", "        if phrase.lower() in text:", "        if False:",
     "trade markets with vague resolution wording"),
    ("FILTER", "settlebot/rules.py", '    text = f"{m.question}\\n{m.description}".lower()', '    text = m.description.lower()',
     "check only the rules, not the question, for vague wording"),
    ("FILTER", "settlebot/engine.py", "        if v.status != Status.DECIDED:", "        if v.status == Status.UNKNOWN:",
     "trade on an undecided verdict"),
    ("FILTER", "settlebot/engine.py", "        if v.status != Status.DECIDED:", "        if False:",
     "trade on any verdict that names a winner"),
    ("AUD-013", ".github/workflows/tests.yml", "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
     "actions/checkout@v4", "use a movable tag instead of a commit"),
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
     '            self._log_cash(start_u, "deposit (paper bankroll)")\n            self.db.commit()',
     '            self._log_cash(start_u, "deposit (paper bankroll)")',
     "don't commit the initial deposit"),
    ("AUD-009", "settlebot/exchange.py", '            self.db.execute("PRAGMA journal_mode=WAL")', "            pass",
     "no WAL journal"),
    ("AUD-010", "settlebot/exchange.py", 'self.db.executescript(SCHEMA + f"PRAGMA user_version = {SCHEMA_VERSION};")',
     "self.db.executescript(SCHEMA)",
     "don't record the schema version"),
    ("AUD-034", "settlebot/exchange.py", 'if status == "open" and net != shares:', "if False:",
     "skip the shares-vs-fills reconciliation"),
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


def run_suite(cwd: str) -> tuple[str, float, list[str]]:
    """Run the suite. Returns (result, seconds, which tests failed and why)."""
    t0 = time.monotonic()
    try:
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=cwd,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=TIMEOUT)
        return ("killed" if r.returncode else "SURVIVED"), time.monotonic() - t0, failures(r.stdout)
    except subprocess.TimeoutExpired:
        return "killed (timeout)", time.monotonic() - t0, [f"suite did not finish within {TIMEOUT}s"]


def failures(out: str) -> list[str]:
    """Pull 'test name: exception line' for each failed test out of unittest's output."""
    found: list[str] = []
    blocks = re.split(r"^={50,}$", out, flags=re.M)
    for b in blocks:
        m = re.search(r"^(FAIL|ERROR): (\S+) \(([\w.]+)\)", b, re.M)
        if not m:
            continue
        parts = b.split("-" * 70)
        lines = [l for l in (parts[1] if len(parts) > 1 else "").strip().splitlines() if l.strip()]
        exc = [l for l in lines if re.match(r"[A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt|Expired)\b", l)]
        why = (exc[-1] if exc else lines[-1] if lines else "").strip()
        if len(why) > 140:
            why = why[:137] + "..."
        dotted = m.group(3)
        if dotted.endswith("." + m.group(2)):  # Python 3.11+ prints module.Class.test, older module.Class
            dotted = dotted[: -len(m.group(2)) - 1]
        cls = dotted.rsplit(".", 1)[-1]
        found.append(f"{m.group(1)} {cls}.{m.group(2)}: {why}")
    return found


def main() -> int:
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    print(f"mutation check  commit {head or '?'}  python {platform.python_version()}  "
          f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())}")
    base, secs, base_fail = run_suite(ROOT)
    print(f"baseline (no mutation): {'tests pass' if base == 'SURVIVED' else 'TESTS FAIL'}  {secs:.1f}s")
    if base != "SURVIVED":
        for f in base_fail:
            print("   ", f)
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
            result, secs, why = run_suite(work)
        expected = "SURVIVED" if what in CONTROLS else "killed"
        ok = result.startswith(expected)
        bad += 0 if ok else 1
        print(f"{result:<17} {ids:<8} {path:<38} {what}" + ("" if ok else "   <-- UNEXPECTED"))
        for f in why[:4]:
            print(f"      caught by  {f}")
        if len(why) > 4:
            print(f"      ... and {len(why) - 4} more failing tests")
    real = len(MUTATIONS) - len(CONTROLS)
    print(f"\n{real} mutations of safeguards, {len(CONTROLS)} control; unexpected results: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
