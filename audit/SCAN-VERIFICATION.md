# Offline verification of the wider market scan

Branch `claude/scan-coverage`, **not merged**. Paper trading only; nothing here places or can place a real order.

| | Commit |
|---|---|
| Code that was tested (every log below names it) | `5a43857` (`5a438576f30a07796dbdbe9291fda130446476c7`) |
| Evidence commit on top | changes only `audit/` and two pointer lines in `AUDIT.md`, no code (`git diff 5a43857 HEAD --stat`) |
| Branch before this verification | `3c60735` (300-page cap, camelCase sort, greater/less-than parsing) |
| Baseline ("old") | `main` = `00cc310` (100-page cap = 10,000 markets) |

**Method.** Everything runs offline. `settlebot.http.get_json` is replaced by a synthetic Gamma
`/markets/keyset` server (`tests/synth_gamma.py`). The generator fixes each market's end time and
open/closed state as integers *before* any JSON is written, and the server filters and pages from
those integers, never from the bot's parser, so the expected answer is independent of the code
under test. Crypto verdicts are checked against a table of 38 questions whose answers were written
by hand from the question's plain meaning. The whole suite also runs inside an empty network
namespace (`unshare -rn`). The number of simulated trades is not used as a measure anywhere.

**Reproduce.**

```
python3 -m unittest discover -s tests -t .      # 136 tests
python3 scripts/verify_scan.py                   # audit/scan-verification-log.txt
python3 scripts/mutation_check.py                # audit/mutation-log.txt
```

## Register

| # | Check (reviewer's wording) | How it is checked | Tests / evidence | Result at `5a43857` |
|---|---|---|---|---|
| V1 | Completeness: no missing or duplicate synthetic records | 29,990 open markets in the bot's 72 h window (a third ending exactly on the hour, both window edges included), 4,000 outside it, 500 closed inside it; compared id by id with the generated set | `TestCompleteness` (3 tests), `TestPageBudget.test_over_budget_is_reported_not_silent`; `verify_scan.py` rows 9.9k / 30k / 45k | **Pass.** 29,990 of 29,990, 0 duplicates, 0 outside the window, 0 closed. Over the cap (45k) the scan reads 30,000, says it was cut short and logs a warning; it never returns extra or duplicate markets |
| V2 | Parsing: alternative wording, against predetermined expected results | 38 hand-written cases (16 must decide, 2 must wait, 20 must refuse): above / greater than / less than / below / between, `k` suffix, commas, decimals, capitals, ETH, SOL, XRP, before the candle closes, close exactly on the line, rules that contradict the question | `TestCryptoWordingGroundTruth.test_table`, `test_table_size_and_balance` | **Pass, 38 / 38.** The same table on the branch before this work (`3c60735`) got 6 wrong, each a *decided* answer where the right answer is "unknown"; `main` got 4 of those wrong too (see Findings) |
| V3 | Safety: vague or ambiguous wording is still rejected | Each of the 8 vague phrases, in the question and in the rules, in capitals; a vague market whose checker says "decided" must not trade; negated, inclusive and two-sided crypto questions must be "unknown" and never reach an order end to end | `TestSafetyFilters.test_every_vague_phrase_is_rejected_in_question_or_rules` (16 cases), `test_vague_market_is_not_traded_even_when_a_checker_says_decided`, `test_ambiguous_crypto_question_never_trades_end_to_end`, 20 "unknown" rows in the V2 table | **Pass.** 0 orders in every case |
| V4 | Performance: CPU, memory, processing time, old vs new | Same synthetic data for main, branch and the alternative; each run in a fresh process, median of 3; time inside the fake server subtracted; memory by tracemalloc and Linux peak RSS; network time modelled from live run #3 (100 pages in about 38 s) | `scripts/verify_scan.py`, `audit/scan-verification-log.txt` | **Measured** (table below). At 30,000 markets vs the old 10,000 cap: CPU about 0.2 s to 0.6 s, memory about 25 MB to 76 MB, modelled network time about 38 s to 114 s per scan. Network time dominates |
| V5 | Regression: existing safeguards still effective | Full suite on Python 3.11, 3.12, 3.13 and with no network; mutation check: 66 deliberate bugs (46 earlier + 20 new, including liquidity floor, vague wording and the decided-verdict filter) plus a control that must survive | `audit/test-runs.txt`, `audit/mutation-log.txt` | **Pass.** 136 tests on all three versions and offline; 66 of 66 mutations caught, control survived. A first run at `0b7c6e4` had 1 survivor (the above-and-below check); `5a43857` adds the case that catches it (`audit/mutation-log-0b7c6e4.txt`). One mutation (retry a refused sort field forever) is caught by the 180 s timeout because it loops |
| V6 | Failure testing: missing fields, malformed records, duplicates, unexpected formats | Rows with no id, no end date, an unreadable end date, prices out of range or NaN, infinite ask, non-object rows; the same market repeated across pages and a conflicting second copy; a list instead of an object, no `markets`, `markets` an object or null, a numeric or repeating cursor, HTTP 500, an empty page that still has a cursor; a server that ignores the date filter | `TestScanFailures` (5 tests; each runs both scanners), `TestServerIgnoresWindow` | **Pass** after the fixes below: bad rows are skipped and counted, duplicates kept once (first copy wins), every malformed response fails the scan instead of shortening it |
| V7 | The same tests for the alternative (server-side end-date slices) | `SlicedGamma`: the window is asked for in 3-hour end-date slices, nearest now first, with a 330-page budget; it runs through V1, V4 and V6 beside the branch scanner | same tests (each runs both scanners as sub-tests), `TestPageBudget.test_sliced_keeps_every_market_near_now`, `verify_scan.py` "sliced" rows | **Pass.** Complete at 30k (313 requests vs 300). Over budget it keeps every market ending within 12 h of now; the single walk lost 5,040 of those in the 45k case. **Not wired into the bot**: comparison only |
| V8 | Published evidence against the exact commit | This file, the logs and the diff summary below | `audit/SCAN-VERIFICATION.md`, `audit/scan-verification-log.txt`, `audit/mutation-log.txt`, `audit/test-runs.txt` | Done |

## Performance (from `audit/scan-verification-log.txt`)

```
data  scanner  expect   read   miss extra dupes  cut? miss12h pages  cpu s wall s  py MB +rss MB  net s
-------------------------------------------------------------------------------------------------------
9.9k  old        9900   9900      0     0     0    no       0    99   0.20   0.20   24.8    23.4   37.6
9.9k  branch     9900   9900      0     0     0    no       0    99   0.18   0.18   24.8    23.8   37.6
9.9k  sliced     9900   9900      0     0     0    no       0   111   0.24   0.24   24.8    24.4   42.2

30k   old       29990  10000  19990     0     0   yes    6732   100   0.19   0.19   25.1    20.1   38.0
30k   branch    29990  29990      0     0     0    no       0   300   0.60   0.61   75.6    72.9  114.0
30k   sliced    29990  29990      0     0     0    no       0   313   0.53   0.53   75.7    73.6  118.9

45k   old       45000  10000  35000     0     0   yes   11733   100   0.15   0.16   25.1    19.2   38.0
45k   branch    45000  30000  15000     0     0   yes    5040   300   0.87   0.87   75.7    70.8  114.0
45k   sliced    45000  32524  12476     0     0   yes       0   330   0.62   0.63   81.9    81.2  125.4
```

`miss12h` counts missed markets that end within 12 hours of now, the ones most likely to be already
decided. `net s` is modelled, not measured.

## Findings: what the checks caught, and the change for each

| Found by | Problem in `3c60735` | Change in `0b7c6e4` / `5a43857` | Guarded by (test / mutation) |
|---|---|---|---|
| V2/V3 | "Will Bitcoin not be above $100,000?" and "Won't Bitcoin close above...?" were decided as plain "above" (reversed meaning). Also on `main` | Negation or inclusive words in a crypto question make it "unknown" | V2 table; mutation "trade negated or inclusive wording" |
| V2/V3 | "Above $90,000 or below $80,000" and "above $90,000 and below $95,000" were decided on "above" alone. The first also on `main` | Both "above" and "below" in one question make it "unknown" | V2 table; mutation "trade questions that say both above and below" |
| V2/V3 | An "above" or "greater than" question whose rules say "lower than" was decided. Also on `main` for "above" | "Above" now needs the rules to say higher / greater than (as "below" already needed lower / less than) | V2 table; mutation "trade 'above' questions whose rules say otherwise" |
| V6 | A row with no id became a market called "None"; several such rows merged into one | A row with no id is malformed: skipped and counted | `test_missing_fields_and_malformed_rows`; mutation "accept markets with no id" |
| V6 | A numeric or repeating `next_cursor` ended the scan quietly as if complete | Both fail the scan with an error | `test_unexpected_responses_fail_the_scan`; two mutations |
| V6 | An empty page that still had a cursor ended the scan | The cursor is followed; only a page with no cursor ends it | `test_empty_page_with_a_cursor_does_not_end_the_scan`; mutation |
| V6 | A server that ignored the date filter would have let markets outside the window into the scan | Rows with no end date or outside the requested window are dropped, counted and warned about | `TestServerIgnoresWindow`; mutation "keep markets outside the requested end-date window" |

None of these wordings or responses were seen in the live runs; they are failure cases the
synthetic tests were built to try.

## Code diff summary (`main` to `5a43857`; 9 files, +991 / -32)

- `settlebot/polymarket.py`: one cursor walk (`_walk`) used by both scanners; window guard and
  counters (`out_of_window`, `wrong_window`); rows with no id are malformed; cursor errors raise;
  camelCase sort field first (from `3c60735`).
- `settlebot/config.py`: `max_pages` 100 to 300 (from `3c60735`).
- `settlebot/checkers/crypto.py`: greater / less than (from `3c60735`); negation, two-sided and
  rules-mismatch guards.
- `settlebot/scan_slices.py`: the alternative, not used by the bot.
- `tests/synth_gamma.py`, `tests/test_scan_verification.py`: synthetic server and the V1 to V7 tests.
- `tests/test_bot.py`: paging tests moved to a window that contains their market's end date (the
  window guard now drops markets outside it).
- `scripts/verify_scan.py`: benchmark; `scripts/mutation_check.py`: 20 more mutations.

## What this does not prove

- The synthetic server follows Gamma's documented behaviour and what live runs showed. Whether live
  Gamma accepts `volumeNum` as a sort field (it refused `volume_num` in run #3) and exactly how it
  applies `end_date_min/max` are not verified offline. The window guard makes a wrong filter safe
  (dropped and warned), not complete.
- Network time is modelled from one live run, not measured.
- The wording table is 38 cases. Wording outside it is left "unknown" by default, which is safe but
  means no trade.
- A server that ends the list early without a cursor looks the same as a real last page.
- The 300-page cap is still a cap: a window with more than 30,000 open markets is cut short, with a
  warning.
