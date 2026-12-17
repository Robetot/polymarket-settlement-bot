# Audit register (AUD-001 … AUD-060)

Source: the outside audit of commit `de2c012` (four reports plus a repair plan, Dec 17, 2026).
Every ID is listed once. Tests are in `tests/test_audit.py` unless a file is named.

**Count: 38 fixed · 4 partly fixed · 2 not an issue · 16 deferred or documented limits = 60.**
PR #1 fixed 36; the follow-up PR #2 fixes 013 (Actions pinned to commits) and 033 (exact accounting),
and adds foreign keys and a migration test from the database review (listed under "Follow-ups").
The first PR description said "45 fixed"; that was wrong. Its own list held 38 IDs, of which
019, 029 and 031 are only partly fixed, and it listed 047 twice (the second entry was the body-size
cap, which is 005). The 36 above come from re-checking each ID against the code and its test.

**Evidence levels used below**
- **Confirmed**: a regression test exists and the mutation check proves that test fails when the
  fix is removed (30 IDs).
- **Confirmed (same fix)**: the ID is a duplicate of a confirmed ID and shares its code and test (4 IDs).
- **Tested**: a regression test or CI run exists, but no mutation was run against it (4 IDs).
- **Partly fixed**, **Not an issue**, **Deferred**: see their tables.

**Out of scope by owner decision:** the repair plan asked for an offline-only educational copy
(synthetic data, no live feeds). On Dec 17, 2026 Raidel chose to keep the live read-only data
feeds. Paper-only enforcement stays as is: `mode` must be `paper`, there is no order-placing
code, and CI fails if such code appears. The feeds are read-only GETs over HTTPS. The offline
unit tests and the mutation check use only mocked data and need no network.

How to check the evidence yourself:

```bash
python3 -m unittest discover -s tests -t . -v      # 111 tests, synthetic data only
python3 scripts/offline_tests.py                    # same suite with every network call blocked; audit/offline-test-log.txt
python3 scripts/mutation_check.py                    # breaks each safeguard on purpose; see audit/mutation-log.txt
```

`mutation_check.py` copies the repo to a temp folder, applies one deliberate bug at a time to a
safeguard below, and runs the suite. "killed" means a test failed, so that safeguard is guarded.
It includes one harmless control edit that must survive, to show the harness can report a
survivor. Under each caught mutation the log names the tests that failed and the error each raised. Last run: 66 of 66 mutations killed, control survived (`audit/mutation-log.txt`, commit `5a43857` on branch `claude/scan-coverage`; the earlier 42-mutation run was at `42de395`).

The wider market scan (branch `claude/scan-coverage`) has its own offline verification register: `audit/SCAN-VERIFICATION.md`.
Writing it found two tests that did not really guard their fix (kline no-progress stop and the
backup integrity check); both tests were strengthened before that run.

## Fixed (38)

| ID | What changed | Source change | Regression test(s) | Evidence |
|---|---|---|---|---|
| 001 | `tests.yml` runs the suite on every push and PR, Python 3.11–3.13 | `.github/workflows/tests.yml` (new) | `test_aud001_tests_run_on_push_and_pull_request` | Tested |
| 002 | `bash -eo pipefail`; no `\|\| true` or `continue-on-error`; live test has a Verdict step | `tests.yml`, `live-paper-test.yml` (`defaults.run.shell`, Verdict step) | `test_aud002_no_masked_failures` | Confirmed |
| 003 | Full config validation: types, finite numbers, ranges, enums, https URLs | `config.py`: `validate`, `_num`, `_https`, `load_config` | `test_aud003_bad_values_rejected`, `test_defaults_and_examples_are_valid` | Confirmed |
| 004 | Initial deposit committed at creation | `exchange.py`: `PaperExchange.__init__` | `test_aud004_starting_cash_is_committed` | Confirmed |
| 005 | 20 MB response cap; bad JSON, malformed market or book become one handled error | `http.py`: `_read_capped`, `get`, `get_json`; `polymarket.py`: `Gamma.market`, `Clob.book` | `test_aud005_body_size_capped`, `test_aud005_invalid_json_is_http_error`, `test_aud005_malformed_single_market_and_book_are_http_errors` | Confirmed |
| 006 | Observations older than 30 days deleted hourly; report groups in SQL | `exchange.py`: `prune_observations`; `__main__.py`: run loop; `report.py` | `test_aud006_old_observations_pruned`, `test_aud006_report_groups_in_sql` | Confirmed |
| 007 | Zero or invalid bankroll refused; report prints "n/a" instead of dividing by zero | `exchange.py`: `__init__`; `report.py` | `test_aud007_zero_bankroll_refused_at_start`, `test_aud007_report_survives_zero_starting_cash` | Confirmed |
| 008 | Each market managed in its own try/except; errors counted and logged | `engine.py`: `manage`, `_manage_one` | `test_aud008_one_bad_market_does_not_stop_manage` | Tested |
| 009 | WAL journal, `synchronous=FULL`, 30 s busy timeout | `exchange.py`: `__init__` | `test_aud009_wal_and_busy_timeout`, `tests/test_crash.py` | Confirmed |
| 010 | `PRAGMA user_version` with migrations; newer schema refused | `exchange.py`: `SCHEMA_VERSION`, `MIGRATIONS`, `_migrate` | `test_aud010_old_database_is_migrated`, `test_aud010_newer_schema_refused` | Confirmed |
| 013 | Every GitHub Action pinned to a full commit SHA (the commit the v4/v5 tag points to on Dec 17, 2026), tag kept as a comment | `tests.yml`, `live-paper-test.yml` | `test_aud013_actions_pinned_to_commit_sha` | Confirmed |
| 014 | Every request must be https | `http.py`: `require_https` | `test_aud014_plain_http_refused` | Confirmed |
| 015 | News allowlist: exact domain or real subdomain only | `checkers/news.py`: `domain_allowed` | `test_aud015_news_domain_allowlist_is_exact`, `test_aud015_news_ignores_lookalike_domains` | Confirmed |
| 016 | NaN, Infinity and prices outside 0–1 rejected; bad book levels dropped | `polymarket.py`: `_f`, `_prices`, `OrderBook.from_clob` | `test_aud016_*` (3) | Confirmed |
| 017 | PandaScore URL must be `api.pandascore.co`; Authorization dropped on cross-host redirect | `config.py`: `validate`; `http.py`: `_HttpsOnlyRedirect` | `test_aud017_pandascore_token_only_to_pandascore`, `test_aud017_authorization_dropped_on_cross_host_redirect` | Confirmed |
| 018 | Binance paging capped at 50 pages; stops if a page doesn't advance | `checkers/crypto.py`: `klines` | `test_aud018_klines_stops_when_a_page_does_not_advance`, `test_aud018_klines_page_count_is_capped` | Confirmed |
| 020 | Experimental checkers (news) off unless `enabled = true` | `checkers/__init__.py`: `EXPERIMENTAL`, `build_checkers` | `test_aud020_experimental_checker_off_unless_enabled` | Confirmed |
| 021 | Redirects re-checked for https | `http.py`: `_HttpsOnlyRedirect` | `test_aud021_redirect_to_http_refused` | Confirmed |
| 022 | Open positions marked at the last best bid; report shows marked equity | `exchange.py`: `mark`, `marked_equity`; `engine.py`; `report.py` | `test_aud022_positions_marked_at_best_bid` | Confirmed |
| 023 | Win rate counts settled and sold-early trades by realized P&L | `report.py` | `test_aud023_aud035_early_exits_and_partial_sells_count` | Confirmed |
| 026 | Every report starts with a HYPOTHETICAL RESULTS line naming the limits | `report.py` | `test_aud026_results_labeled_hypothetical` | Confirmed |
| 027 | Same disclosure covers estimated (maker) fills; README "Simulation limits" | `report.py`, `README.md` (same code as 026) | `test_aud026_results_labeled_hypothetical` | Confirmed (same fix) |
| 030 | Malformed Gamma rows counted and logged; page-cap truncation logged and shown | `polymarket.py`: `Gamma` (`malformed`, `truncated`); `__main__.py`: `print_scan` | `test_aud030_malformed_rows_counted_not_silent`, `test_aud030_page_cap_is_reported` | Confirmed |
| 033 | Money and shares stored as INTEGER millionths; ledger math on integers only; explicit half-even rounding; exact reconcile | `exchange.py`: `to_u`, `div_round`, `LedgerRow`, `_fill`, `settle`, `reconcile`, `_migrate_v3`; `report.py` | `tests/test_ledger.py`: `TestExactAccounting` (3), `TestMigrationV3` (5) | Confirmed |
| 034 | `reconcile()`: cash vs cash log, shares vs fills, overfilled orders; in report and live-test Verdict | `exchange.py`: `reconcile`; `report.py`; `live-paper-test.yml` | `test_aud034_reconcile_catches_tampering`, `tests/test_crash.py` | Confirmed |
| 035 | Report includes realized P&L from partial sells of open positions | `report.py` | `test_aud023_aud035_early_exits_and_partial_sells_count` | Tested |
| 047 | Error messages drop query strings and user:password | `http.py`: `redact` | `test_aud047_secrets_not_in_error_messages` | Confirmed |
| 049 | Restart keeps the committed account; re-entry into a market blocked | Same code as 004 (`exchange.py`: `__init__`, `has_activity`) | `test_aud004_starting_cash_is_committed` | Confirmed (same fix) |
| 050 | `run` takes an exclusive lock; a second copy exits with code 3 | `__main__.py`: `acquire_lock`, `AlreadyRunning` | `test_aud050_second_run_refused` | Confirmed |
| 051 | Any error mid-change rolls back before the next commit | `exchange.py`: `rollback`; `engine.py`: `scan`, `manage`; `__main__.py`: run loop | `test_aud051_error_mid_fill_rolls_back`, `test_aud051_error_mid_settlement_rolls_back`, `tests/test_crash.py` | Confirmed |
| 052 | Per-market error counts; ERROR log after every 5 failed cycles; live test fails on ERROR | `engine.py`: `ScanResult`/`ManageResult.errors`; `__main__.py`: `fail_streak` | `test_aud057_aud052_run_loop_uses_monotonic_clock_and_flags_failure_streaks` | Confirmed |
| 053 | Bad JSON and malformed data no longer raise raw exceptions | Same code as 005 | `test_aud005_*` | Confirmed |
| 054 | `backup` command: SQLite online backup, then integrity check of the copy | `exchange.py`: `backup`, `_integrity_check`; `__main__.py`: `backup` command | `test_aud054_backup_is_checked_copy`, `test_aud054_backup_fails_loudly_if_copy_is_corrupt`, `test_aud054_backup_command` | Confirmed |
| 055 | Verdict cache pruned after a day; book bookkeeping dropped for tokens no longer held | `engine.py`: `_prune_verdicts`; `exchange.py`: `forget_books` | `test_aud055_caches_are_bounded` | Confirmed |
| 056 | Memory and disk bounded (umbrella for 005, 006, 018, 055) | Code of 005, 006, 018, 055 | tests listed there | Confirmed (same fix) |
| 057 | Run loop schedules with `time.monotonic` | `__main__.py`: run loop | `test_aud057_aud052_run_loop_uses_monotonic_clock_and_flags_failure_streaks` | Confirmed |
| 058 | Schema versioning and migrations | Same code as 010 | `test_aud010_*` | Confirmed (same fix) |
| 060 | Full suite on GitHub for every push and PR, 3 Python versions | `.github/workflows/tests.yml` | `tests.yml` runs | Tested |

## Partly fixed (4)

| ID | What's done | Source change | Test | What's left |
|---|---|---|---|---|
| 019 | Gamma, CLOB, GDELT and Binance responses are shape-checked; any checker exception becomes "unknown", never a trade | `polymarket.py`, `checkers/news.py`, `checkers/crypto.py`, `engine.py`: `_verdict` | `test_aud019_checker_exception_becomes_unknown_not_trade` (mutation: caught) | No full schema for ESPN, PandaScore and central-bank pages; they rely on the "unknown" fallback |
| 029 | Same as 019 (duplicate) | Same as 019 | Same as 019 | Same as 019 |
| 031 | Scan output shows malformed rows and markets that errored; report shows the books check | `__main__.py`: `print_scan`; `report.py` | `test_aud030_*`, `test_aud034_reconcile_catches_tampering` | No separate data-quality report |
| 059 | Targeted mutation check of the audit safeguards (42 mutations at the audit; 66 after the scan verification, all caught) | `scripts/mutation_check.py`, `audit/mutation-log.txt` | the script itself | No full-codebase mutation testing tool |

## Not an issue (2)

| ID | Why |
|---|---|
| 046 | Paper-only holds: config refuses any mode but paper, no order endpoints exist; CI greps for order-placing code |
| 048 | SQLite keeps committed rows through a crash; WAL + `synchronous=FULL` added and the init commit fixed (004) |

## Deferred or documented limits (16)

| ID | Reason |
|---|---|
| 011 | Live sources can change; handled as errors, but nothing code can promise |
| 012 | Needs a long paper run, not code |
| 024 | Confidence intervals in the report: later |
| 025 | Correlated bets (same event) in the stats: later |
| 028 | Simulation vs real fills can't be checked without real orders (out of scope) |
| 032 | Archiving the raw evidence behind each decision: later |
| 036 | Fee model vs real fees: needs real fills (out of scope) |
| 037 | Historical replay framework: later |
| 038 | Archive of raw inputs: later |
| 039 | Look-ahead protection for replay: comes with 037 |
| 040 | Not enough trades yet for statistics: needs run time |
| 041 | Drawdown and fuller risk lines in the report: later |
| 042 | Account value over time: later |
| 043 | Live inputs differ between runs: inherent to live paper testing |
| 044 | Record timestamps use the system clock (scheduling no longer does, 057): documented |
| 045 | Experiment manifest (commit, config, inputs): later |

## Duplicate findings, consolidated

Each ID stays in the tables above so nothing from the audit is dropped, but these describe one
root cause and one fix each:

| Root cause | IDs | Status |
|---|---|---|
| Starting cash not committed / lost on restart | 004, 049 | Fixed |
| Bad or oversized responses raised raw exceptions | 005, 053 | Fixed |
| No schema version or migrations | 010, 058 | Fixed |
| Report did not say results are hypothetical | 026, 027 | Fixed |
| Unbounded memory and disk (umbrella) | 056 → 005, 006, 018, 055 | Fixed |
| Responses from some sources not schema-checked | 019, 029 | Partly fixed |
| No archive of raw inputs behind decisions | 032, 038 | Deferred |

Related but kept separate: 037/039 (replay, and look-ahead protection for replay) and 028/036
(fill model and fee model, both need real fills).

**Unique root causes: 53** (60 IDs minus 7 duplicates): 33 fixed · 3 partly fixed · 2 not an issue · 15 deferred.

## Offline isolation with synthetic data

Live read-only feeds stay in the bot by owner decision (above). The test suite itself is offline:
every test uses synthetic markets, books, candles and pages built in `tests/`, with network calls
mocked. This is shown two ways, both logged in `audit/offline-test-log.txt`:

1. **Python-level block** — `scripts/offline_tests.py` replaces `socket.connect`, `connect_ex`,
   `sendto`, `create_connection`, `getaddrinfo` and `gethostbyname` with a function that raises, proves the
   block works by trying a real HTTPS request (refused), runs the whole suite, and fails if any
   test passed only by reaching the network or if any network attempt was made. CI runs it on
   every push and PR.
2. **Kernel-level block** — the same suite run inside `unshare -rn`, a new network namespace
   with only loopback and no route out, so nothing can leave the process even outside Python.

## Security review (final commit)

| Check | Result | Evidence |
|---|---|---|
| Real-money trading code | None. `mode` must be `paper`; no signing, wallet or order endpoints | `config.py` `validate`; CI "Paper-only guard" grep; AUD-046 |
| Third-party packages | None; standard library only | `pyproject.toml` `dependencies = []` |
| Transport | Every request https, including each redirect hop; all 10 hard-coded endpoints are https | `http.py` `require_https`, `_HttpsOnlyRedirect`; AUD-014/021 |
| Secrets | One optional secret (PandaScore token) read from the environment, sent only to `api.pandascore.co`, dropped on a cross-host redirect, never logged; error messages strip query strings and user:password | `checkers/esports.py`, `config.py`, `http.py` `redact`; AUD-017/047 |
| SQL injection | All values bound as `?` parameters. Only one f-string SQL statement, and it uses a code constant (`PRAGMA user_version = {SCHEMA_VERSION}`); dynamic filters join fixed column names only | `exchange.py` (grep `execute(f"`) |
| Dangerous calls | No `eval`, `exec`, `pickle`, `marshal`, `os.system`, `shell=True`, unverified TLS in `settlebot/` | grep, final commit |
| Untrusted input size | Responses capped at 20 MB; Binance paging capped at 50 pages | AUD-005/018 |
| CI permissions | `contents: read`; checkout with `persist-credentials: false`; token only passed to the live paper job | both workflow files |
| Secrets in the repo | No database, `.env` or key files tracked; `data/`, `.env`, `config.toml` ignored | `git ls-files`, `.gitignore` |

Residual risks: live sources can change their formats (AUD-011), handled as "unknown" rather than a trade.

## Database-integrity review (final commit)

| Check | Result | Evidence |
|---|---|---|
| Crash safety | WAL journal, `synchronous=FULL`; each operation commits as one transaction | `exchange.py` `__init__`; AUD-009 |
| Hard kill mid-write | A writer placing, filling and settling orders in a loop was killed with `kill -9` five times; after each restart `PRAGMA integrity_check` = ok, `reconcile()` found no problems, and every run's committed work was kept | `tests/test_crash.py`, logged in `audit/offline-test-log.txt` |
| Errors mid-change | Rolled back before the next commit; a later commit cannot save half a fill or settlement | AUD-051 tests |
| Ledger consistency | `reconcile()` checks cash vs cash log, shares vs fills, negative cash or shares, overfilled orders; shown in every report and required by the live-test Verdict | AUD-034 |
| Two writers | Exclusive run lock; 30 s busy timeout for readers like `report` | AUD-050, AUD-009 |
| Schema changes | `user_version` migrations; v2 checks whether a column already exists, v3 runs in a single transaction, so a crash mid-migration re-runs safely; newer schema refused | AUD-010, `TestMigrationCrash` |
| Backups | Online backup API, then `integrity_check` on the copy; refuses while a write is open | AUD-054 |
| Retention | Observations pruned after 30 days; trades, fills and cash log kept | AUD-006 |
| Exact amounts | Money and shares are INTEGER millionths; `reconcile()` compares exactly and flags any non-integer value | AUD-033, `tests/test_ledger.py` |
| Foreign keys | `fills.order_id` → `orders.id`, `fills.token_id` → `positions.token_id`, enforced on every connection; `CHECK (filled <= size)`, `CHECK (shares >= 0)`; `reconcile()` also runs `PRAGMA foreign_key_check` | `TestForeignKeys` (4) |
| Upgrading old databases | v1/v2 → v3 in one transaction; stops and changes nothing if cash is more than a cent off the cash log, shares are off their fills, or rows are orphaned; killed at each of its ~40 statements, every restart recovers and migrates with exact books | `TestMigrationV3` (5), `TestMigrationCrash` |

Residual risk: no full integrity check at every start-up (it runs on backup, in the crash tests and
after the migration).

## Follow-ups from the database review (PR #2)

| Item | What changed | Source change | Test(s) | Mutation |
|---|---|---|---|---|
| Mutation log detail | Each caught mutation lists the failing tests and their error | `scripts/mutation_check.py`: `run_suite`, `failures` | `test_mutation_log_names_each_failing_test_and_its_error` | – |
| DB-FK | Foreign keys and CHECK constraints, enforced on every connection; orphans refused at migration and reported by `reconcile()` | `exchange.py`: `TABLES`, `__init__`, `_migrate_v3`, `reconcile` | `tests/test_ledger.py`: `TestForeignKeys`, `test_orphan_rows_are_refused` | caught (2) |
| DB-MIG | v3 migration: single transaction, refuses inconsistent old books, crash-safe at every step | `exchange.py`: `_migrate`, `_migrate_v3` | `TestMigrationV3`, `TestMigrationCrash` | caught (2) |

Existing databases: the first start on this code converts them. Amounts are rounded to the
millionth (old float noise like `990.0384000000001` becomes exactly `990.0384`); cash is set to the
exact sum of the cash log and open shares to the exact net of their fills, only when the
difference is under a cent. Otherwise nothing is changed and the bot refuses to start.
