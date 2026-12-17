# polymarket-settlement-bot (settlebot)

Paper-trading bot for the "99¢ settlement" idea: buy a Polymarket outcome only when it is
**already decided**, priced 98.5¢ or more, and settling within 24 hours. It trades like a real
account on a **simulated exchange**: it places limit orders, gets full or partial fills
against the live order book, rests orders, cancels them, sells positions and gets paid at
settlement. Nothing is ever sent to Polymarket. There is no real-order code in this project,
and `mode` can only be `paper`.

## How it works

Every minute the bot **manages** what it holds (step 6); every 2 minutes it also **scans** for
new entries (steps 1–5).

1. **Scan** – Gamma API: open markets whose end date falls between 48 h ago (ended but not
   yet resolved) and 24 h from now. Keep binary markets where one side's ask is in
   `[min_price, max_price]` (default 0.985–0.998).
2. **Rules filter** – drop markets that are not accepting orders, have low liquidity, show a
   UMA dispute, are stuck past their end date, or use vague wording (configurable phrases
   like "consensus of credible reporting").
3. **"Is it decided" check** – one checker per market type, each reading an outside source:

   | Family | Markets | Source | Decided when |
   |---|---|---|---|
   | `crypto` | "above X on <date>", "between X and Y", "reach X", "dip to X" (Binance-resolved) | Binance 1-minute/1-hour candles (`data-api.binance.vision`) | Observation candle has closed; touch seen; or touch window over with no touch |
   | `sports` | NBA, WNBA, NFL, NHL, MLB, NCAA moneylines | ESPN public scoreboard | ESPN shows the game final with a single winner |
   | `esports` | CS2, LoL, Dota 2, Valorant series winners | PandaScore API (needs a free token) | Match `finished`, no forfeit, winner matches a team |
   | `central_bank` | Fed, ECB, Bank of England and Bank of Japan rate decisions | Fed/ECB/BoE RSS + press release; BoJ "Statement on Monetary Policy" page | Statement published and its decision sentence parsed (BoE falls back to the rate in the headline) |
   | `news` (**experimental, off**) | "<ceasefire> continues through <date>?", "<event> by <date>?" | GDELT news index, allow-listed outlets | Only the status-quo side, only 12 h after the deadline, and only if GDELT finds **no** report matching the names plus "break" terms (any hit = `unknown`) |

   Anything the checker can't confirm is `unknown` and **never traded**. If the source shows
   the *other* side won, the market is logged as a `CONTRADICTION` and skipped.
4. **Risk** – the bet is the smallest of: `max_bet_fraction` × bankroll, `max_bet_usd`,
   remaining room per event, per checker family (crypto bets move together), and total open
   exposure.
5. **Place a paper order** – pull the live CLOB book and place a limit BUY on the paper
   exchange. `entry.mode = "taker"` (default) crosses the spread with a FAK order at the best
   ask (+ `slippage_ticks`), filling level by level and paying the taker fee
   (`shares × rate × p × (1 − p)` from the market's `feeSchedule`); the unfilled rest is
   cancelled. `entry.mode = "maker"` rests a post-only GTD bid one tick above the best bid
   (no fee) for `maker_ttl_min`. Skipped if the edge after fees is below `min_edge_after_fees`.
6. **Manage** – for every market with an open order or position: if Polymarket resolved it,
   cancel open orders and settle (winner 1.00, loser 0, 50-50 0.50 per share); otherwise
   fetch the book, fill resting orders, cancel entry orders whose result is no longer
   confirmed, and **sell** (FAK, down to `exit.emergency_min_price`) if the market is disputed
   or the source now says the other side won. Optional `exit.take_profit_bid` sells early.

### How the paper exchange fills orders

- Prices snap to the market tick (buys round down, sells round up); orders under the
  market's minimum size are rejected. Time in force: GTC, GTD, FOK, FAK; post-only orders
  that would cross are rejected.
- The marketable part fills at the book's prices, level by level. Size used by one order is
  not handed to a second order from the same book snapshot.
- A resting order fills at its own price (maker, no fee) when a later book shows the other
  side through it, or when the size queued ahead of it at its price is used up. Only
  `exchange.queue_credit` (default 50%) of each shrink in that queue counts as trades,
  because a shrink can also be a cancel.
- Cash is reserved for open buys and shares for open sells, so the bot can't overspend or
  sell what it doesn't hold. Positions use average cost; P&L is booked on each sell and at
  settlement.
- Limits of a simulation: your own orders don't move the real book, and queue position is
  estimated from public snapshots, so maker fills are an estimate. Taker fills are close to
  what the live book would have given.

Every in-band market and why it was traded or skipped goes into the `observations` table,
so you can see what the bot sees, not just what it bought.

## Setup on the VPS (Ubuntu, Python 3.11+, no pip packages needed)

```bash
sudo useradd --system --home /opt/settlebot --shell /usr/sbin/nologin settlebot
sudo git clone https://github.com/Robetot/polymarket-settlement-bot /opt/settlebot
cd /opt/settlebot
sudo cp config.example.toml config.toml        # edit bankroll and caps
sudo mkdir -p data && sudo chown -R settlebot: /opt/settlebot
# optional, enables the esports checker:
echo 'PANDASCORE_TOKEN=your_token' | sudo tee /opt/settlebot/.env && sudo chmod 600 /opt/settlebot/.env

python3 -m unittest discover -s tests -t .     # offline tests
python3 -m settlebot -c config.toml scan       # one dry-run pass, prints every in-band market

sudo cp deploy/settlebot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now settlebot
journalctl -u settlebot -f
```

## Commands

```bash
python3 -m settlebot -c config.toml scan           # one pass, dry run, prints "would trade" lines
python3 -m settlebot -c config.toml scan --record  # one pass, places paper orders
python3 -m settlebot -c config.toml run            # loop forever (what systemd runs)
python3 -m settlebot -c config.toml manage         # fill/cancel/exit/settle once
python3 -m settlebot -c config.toml orders [--all] # open (or all) paper orders
python3 -m settlebot -c config.toml positions      # open positions, cash, equity
python3 -m settlebot -c config.toml report         # equity, fill rate, slippage, fees, win rate, skip reasons
python3 -m settlebot -c config.toml backup [FILE]  # safe copy of the database, integrity-checked
```

The paper account is SQLite at `data/settlebot.db` (`orders`, `fills`, `positions`,
`cash_log`, `observations`), so you can also query it directly with `sqlite3`. Delete the
file to reset the account to `risk.bankroll_usd`.

Safety rails:

- `run` takes a lock next to the database (`settlebot.db.lock`); a second `run` on the same
  database exits with code 3 instead of doubling every paper order.
- The config is checked at start (types, finite numbers, ranges, https URLs); a bad value stops
  the bot with the key named. The PandaScore token is only ever sent to `api.pandascore.co`.
- Every request is HTTPS-only (redirects included), bodies are capped at 20 MB, and error
  messages never show query strings or tokens. Prices that are NaN, infinite or outside 0–1 are
  rejected; malformed markets are skipped and counted in the scan line.
- The database uses WAL mode, a schema version with automatic migrations, and scan
  observations older than `observation_retention_days` (default 30) are deleted hourly.
- The report labels results as hypothetical, values open positions at the last best bid, counts
  early sells in the win rate, includes partial-sell P&L, and cross-checks cash and shares
  against the cash log and fills ("books reconcile").

CI: `.github/workflows/tests.yml` runs the offline tests on Python 3.11–3.13 on every push and
pull request. The manual "Live paper test" now fails when tests, the scan, the session or the
books check fail, instead of hiding it.

## Config

See `config.example.toml`. Key settings: `scan.min_price` / `scan.max_price`,
`risk.bankroll_usd`, `risk.max_bet_fraction`, `risk.max_bet_usd`, `risk.max_family_fraction`,
`risk.min_edge_after_fees`, `rules.red_flag_phrases`, `entry.mode`, `exit.emergency_min_price`,
`exit.take_profit_bid`, `exchange.queue_credit`, `checkers.news.enabled`.

The `news` checker is off by default. Ceasefire-style markets resolve on "a consensus of
credible reporting", so "no news found" is weaker proof than a final score; a missed report
or a late UMA dispute can lose the bet. If you turn it on, it gets its own 3% bankroll cap
(`risk.family_fraction_overrides.news`) and should be judged separately in the report.

## Honest expectations

- In a Dec 16, 2026 scan, markets that were truly decided traded at 99.8–99.95¢, so the
  edge is usually 0.05–0.2¢ per share before fees. Most 98.5–99¢ markets were *not* decided
  (open crypto touch bets, pending decisions). Expect few trades and a thin edge; the report
  shows the break-even win rate next to the real one.
- One loss at 99¢ wipes out roughly 100 wins at 1¢ each. Judge the bot on a few hundred
  paper trades before considering anything else.
- Simulation limits: fills ignore latency, our own market impact and real queue position;
  maker fills are an estimate (`exchange.queue_credit`).
- Accounting is exact: money and shares are stored as whole millionths (USDC's precision) and the
  ledger only adds and subtracts integers. Fees keep the venue's 5-decimal rounding, and a partial
  sell's cost basis is rounded half-to-even to the millionth (the last sell takes the rest).
- Upgrading an older database (schema v1/v2, float amounts) converts it in one step on the next
  start, inside one transaction. It stops without changing anything if the old books are off by
  more than a cent. Make a `backup` first anyway.
- Not covered yet: other central banks (SNB, RBA, BoC …), soccer (draws), spreads/totals,
  elections and other one-off events. Those show up as "no checker" in the report.

## Layout

```
settlebot/
  polymarket.py   Gamma + CLOB read-only clients, Market/OrderBook parsing
  rules.py        rules filter and in-band outcome pick
  checkers/       crypto, sports, esports, central_bank, news (experimental)
  exchange.py     simulated exchange: orders, fills, positions, cash, settlement (SQLite)
  risk.py         bet size caps
  fees.py         Polymarket taker fee model
  engine.py       manage (fills, cancels, exits, settlement) and scan (entries)
  report.py       P&L report
tests/            offline tests with fixtures shaped like the live APIs
deploy/           systemd unit
```
