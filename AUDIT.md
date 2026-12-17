# Audit register (AUD-001 … AUD-060)

Source: the outside audit of commit `de2c012` (four reports plus a repair plan, Dec 17, 2026).
Every ID is listed once. Tests are in `tests/test_audit.py` unless a file is named.

**Count: 36 fixed · 4 partly fixed · 2 not an issue · 18 deferred or documented limits = 60.**
Some IDs describe the same root cause; they are kept separate as the audit asked
(004/049, 005/053/056, 010/058, 019/029, 006/056, 055/056).

**Out of scope by owner decision:** the repair plan asked for an offline-only educational copy
(synthetic data, no live feeds). On Dec 17, 2026 Raidel chose to keep the live read-only data
feeds. Paper-only enforcement stays as is: `mode` must be `paper`, there is no order-placing
code, and CI fails if such code appears. The feeds are read-only GETs over HTTPS. The offline
unit tests and the mutation check use only mocked data and need no network.

How to check the evidence yourself:

```bash
python3 -m unittest discover -s tests -t . -v      # 95 tests
python3 scripts/mutation_check.py                    # breaks each safeguard on purpose; see audit/mutation-log.txt
```

`mutation_check.py` copies the repo to a temp folder, applies one deliberate bug at a time to a
safeguard below, and runs the suite. "killed" means a test failed, so that safeguard is guarded.
It includes one harmless control edit that must survive, to show the harness can report a
survivor. Last run: 34 of 34 mutations killed, control survived (`audit/mutation-log.txt`).
Writing it found two tests that did not really guard their fix (kline no-progress stop and the
backup integrity check); both tests were strengthened before that run.

## Fixed (36)

| ID | What changed | Test(s) | Mutation |
|---|---|---|---|
| 001 | `.github/workflows/tests.yml` runs the suite on every push and pull request, Python 3.11–3.13 | `test_aud001_tests_run_on_push_and_pull_request` | – |
| 002 | Workflows use `bash -eo pipefail`; no `\|\| true` or `continue-on-error`; live test has a Verdict step | `test_aud002_no_masked_failures` | yes |
| 003 | Full config validation: types, finite numbers, ranges, enums, https URLs | `test_aud003_bad_values_rejected`, `test_defaults_and_examples_are_valid` | yes (2) |
| 004 | Initial deposit committed at creation | `test_aud004_starting_cash_is_committed` | yes |
| 005 | 20 MB response cap; bad JSON, malformed market or book become one handled error type | `test_aud005_body_size_capped`, `test_aud005_invalid_json_is_http_error`, `test_aud005_malformed_single_market_and_book_are_http_errors` | yes |
| 006 | Observations older than `observation_retention_days` (30) deleted hourly; report groups in SQL | `test_aud006_old_observations_pruned`, `test_aud006_report_groups_in_sql` | yes |
| 007 | Zero or invalid bankroll refused at start; report prints "n/a" instead of dividing by zero | `test_aud007_zero_bankroll_refused_at_start`, `test_aud007_report_survives_zero_starting_cash` | yes |
| 008 | Each market managed in its own try/except; errors counted and logged | `test_aud008_one_bad_market_does_not_stop_manage` | – |
| 009 | WAL journal, `synchronous=FULL`, 30 s busy timeout (plus the run lock, 050) | `test_aud009_wal_and_busy_timeout` | yes |
| 010 | `PRAGMA user_version` schema version with migrations; newer schema refused | `test_aud010_old_database_is_migrated`, `test_aud010_newer_schema_refused` | yes |
| 014 | Every request must be https | `test_aud014_plain_http_refused` | yes |
| 015 | News allowlist: exact domain or real subdomain only | `test_aud015_news_domain_allowlist_is_exact`, `test_aud015_news_ignores_lookalike_domains` | yes |
| 016 | NaN, Infinity and prices outside 0–1 rejected; bad book levels dropped | `test_aud016_*` (3) | yes |
| 017 | PandaScore URL must be `api.pandascore.co`; Authorization dropped on cross-host redirect | `test_aud017_pandascore_token_only_to_pandascore`, `test_aud017_authorization_dropped_on_cross_host_redirect` | yes (2) |
| 018 | Binance paging capped at 50 pages and stops if a page doesn't advance | `test_aud018_klines_stops_when_a_page_does_not_advance`, `test_aud018_klines_page_count_is_capped` | yes (2) |
| 020 | Experimental checkers (news) off unless `enabled = true` | `test_aud020_experimental_checker_off_unless_enabled` | yes |
| 021 | Redirects re-checked for https | `test_aud021_redirect_to_http_refused` | yes |
| 022 | Open positions marked at the last best bid; report shows marked equity | `test_aud022_positions_marked_at_best_bid` | yes |
| 023 | Win rate counts settled and sold-early trades by realized P&L | `test_aud023_aud035_early_exits_and_partial_sells_count` | yes |
| 026 | Every report starts with a HYPOTHETICAL RESULTS line naming the simulation's limits | `test_aud026_results_labeled_hypothetical` | yes |
| 027 | Same disclosure covers estimated (maker) fills; README "Simulation limits" | `test_aud026_results_labeled_hypothetical` | yes |
| 030 | Malformed Gamma rows counted and logged; page-cap truncation logged; counts shown in scan output | `test_aud030_malformed_rows_counted_not_silent`, `test_aud030_page_cap_is_reported` | yes |
| 034 | `reconcile()`: cash vs cash log, shares vs fills, overfilled orders; shown in report and checked by the live test | `test_aud034_reconcile_catches_tampering` | yes |
| 035 | Report includes realized P&L from partial sells of open positions | `test_aud023_aud035_early_exits_and_partial_sells_count` | – |
| 047 | Error messages drop query strings and user:password | `test_aud047_secrets_not_in_error_messages` | yes |
| 049 | Restart keeps the committed account (root cause = 004); re-entry into a market is blocked | `test_aud004_starting_cash_is_committed` | yes |
| 050 | `run` takes an exclusive lock next to the database; second copy exits with code 3 | `test_aud050_second_run_refused` | yes |
| 051 | Any error mid-change rolls back before the next commit | `test_aud051_error_mid_fill_rolls_back`, `test_aud051_error_mid_settlement_rolls_back` | yes (2) |
| 052 | Per-market error counts; ERROR log after every 5 failed cycles in a row; live test fails on ERROR | `test_aud057_aud052_run_loop_uses_monotonic_clock_and_flags_failure_streaks` | yes |
| 053 | Bad JSON and malformed data no longer raise raw exceptions (see 005) | `test_aud005_*` | yes |
| 054 | `backup` command: SQLite online backup, then integrity check of the copy | `test_aud054_backup_is_checked_copy`, `test_aud054_backup_fails_loudly_if_copy_is_corrupt`, `test_aud054_backup_command` | yes |
| 055 | Verdict cache pruned after a day; order-book bookkeeping dropped for tokens no longer held | `test_aud055_caches_are_bounded` | yes (2) |
| 056 | Memory/disk bounded by 005, 006, 018, 055 | tests listed there | yes |
| 057 | Run loop schedules with `time.monotonic` | `test_aud057_aud052_run_loop_uses_monotonic_clock_and_flags_failure_streaks` | yes |
| 058 | Schema versioning and migrations (see 010) | `test_aud010_*` | yes |
| 060 | Full suite runs on GitHub for every push and PR (3 Python versions) | `tests.yml` runs | – |

## Partly fixed (4)

| ID | What's done | What's left |
|---|---|---|
| 019 | Gamma, CLOB, GDELT and Binance responses are shape-checked; any checker exception becomes "unknown", never a trade (`test_aud019_checker_exception_becomes_unknown_not_trade`) | No full schema for ESPN, PandaScore and central-bank pages; they rely on the "unknown" fallback |
| 029 | Same as 019 | Same as 019 |
| 031 | Scan output shows malformed rows and markets that errored; report shows the books check | No separate data-quality report |
| 059 | Targeted mutation check of the audit safeguards (34 mutations, all caught) | No full-codebase mutation testing tool |

## Not an issue (2)

| ID | Why |
|---|---|
| 046 | Paper-only holds: config refuses any mode but paper, no order endpoints exist; CI greps for order-placing code |
| 048 | SQLite keeps committed rows through a crash; WAL + `synchronous=FULL` added and the init commit fixed (004) |

## Deferred or documented limits (18)

| ID | Reason |
|---|---|
| 011 | Live sources can change; handled as errors, but nothing code can promise |
| 012 | Needs a long paper run, not code |
| 013 | Pinning Actions to commit SHAs; tags kept for now |
| 024 | Confidence intervals in the report: later |
| 025 | Correlated bets (same event) in the stats: later |
| 028 | Simulation vs real fills can't be checked without real orders (out of scope) |
| 032 | Archiving the raw evidence behind each decision: later |
| 033 | Money uses floats rounded to cents / 5 dp fees: documented in README |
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
