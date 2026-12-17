# polymarket-settlement-bot (settlebot)

Paper-trading bot for the "99¢ settlement" idea: buy a Polymarket outcome only when it is
**already decided**, priced 98.5¢ or more, and settling within 24 hours. Every buy is a
**paper** fill against the live order book; nothing is ever sent to Polymarket. There is no
order-placing code in this project.

## How it works

Each cycle (default every 2 minutes):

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
   | `central_bank` | Fed and ECB rate decisions | The bank's own RSS feed + press release | Decision statement published and its "decided to …" sentence parsed |

   Anything the checker can't confirm is `unknown` and **never traded**. If the source shows
   the *other* side won, the market is logged as a `CONTRADICTION` and skipped.
4. **Risk** – the bet is the smallest of: `max_bet_fraction` × bankroll, `max_bet_usd`,
   remaining room per event, per checker family (crypto bets move together), and total open
   exposure.
5. **Paper fill** – pull the live CLOB book, walk the asks up to `max_price`, charge the
   taker fee (`shares × rate × p × (1 − p)`, from the market's `feeSchedule`), and skip if
   the edge after fees is below `min_edge_after_fees`.
6. **Settle** – every 10 minutes, open paper trades are checked against Gamma; resolved
   markets are booked as won, lost or 50-50.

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
python3 -m settlebot -c config.toml scan           # one pass, dry run, nothing written
python3 -m settlebot -c config.toml scan --record  # one pass, writes paper trades
python3 -m settlebot -c config.toml run            # loop forever (what systemd runs)
python3 -m settlebot -c config.toml settle         # settle open trades once
python3 -m settlebot -c config.toml report         # win rate, P&L, fees, by checker, skip reasons
```

The ledger is SQLite at `data/settlebot.db` (`trades`, `observations`), so you can also query
it directly with `sqlite3`.

## Config

See `config.example.toml`. Key settings: `scan.min_price` / `scan.max_price`,
`risk.bankroll_usd`, `risk.max_bet_fraction`, `risk.max_bet_usd`, `risk.max_family_fraction`,
`risk.min_edge_after_fees`, `rules.red_flag_phrases`.

## Honest expectations

- In a Dec 16, 2026 scan, markets that were truly decided traded at 99.8–99.95¢, so the
  edge is usually 0.05–0.2¢ per share before fees. Most 98.5–99¢ markets were *not* decided
  (open crypto touch bets, pending decisions). Expect few trades and a thin edge; the report
  shows the break-even win rate next to the real one.
- One loss at 99¢ wipes out roughly 100 wins at 1¢ each. Judge the bot on a few hundred
  paper trades before considering anything else.
- Not covered yet: Bank of Japan and other central banks, soccer (draws), spreads/totals,
  elections and other one-off events. Those show up as "no checker" in the report.

## Layout

```
settlebot/
  polymarket.py   Gamma + CLOB read-only clients, Market/OrderBook parsing
  rules.py        rules filter and in-band outcome pick
  checkers/       crypto, sports, esports, central_bank
  risk.py         caps and paper fills against the live book
  fees.py         Polymarket taker fee model
  ledger.py       SQLite ledger
  engine.py       scan and settle loop
  report.py       P&L report
tests/            offline tests with fixtures shaped like the live APIs
deploy/           systemd unit
```
