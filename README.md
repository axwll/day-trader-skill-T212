# The Day Trader skill: Trading 212 edition

A personal fork of [Jakeschincariol/day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill),
set up to run unattended on a Raspberry Pi with a Trading 212 account.

Every weekday morning the Pi scans the US market, scores the best setups after Trading 212's
currency fees, and emails a shortlist. You buy the ideas you like by hand in the Trading 212 app.
From then on a small bot manages the exits for you: a stop sell for protection, a sale at the
target, and everything sold before the close.

**The bot never buys.** It only sells shares you bought today for an idea in today's plan.
Dry-run is the default, and the demo account is the default.

## How a trading day goes

| New York | UK | What happens |
| --- | --- | --- |
| 10:16 | 15:16 | `trader_morning.py` (cron) scans, scores up to 8 ideas, emails the best 3 and writes the day's plan |
| after you buy | | `t212-bot` sees the position and places a stop sell at the plan's stop price |
| any time | | at the plan's target it cancels the stop and sells at market |
| 15:45 | 20:45 | it sells whatever is still open (15 min before the close, or earlier on half days) |
| after that | | it emails a summary: each exit, P&L before fees, estimated fees, P&L after fees |

Emails are kept to the morning ideas, the evening summary, and an URGENT email only when something
needs you. Each alert is sent at most once a day.

## What is in this repo

```
trader-*/            the eleven skills from the original pack (unchanged)
trader_morning.py    the morning job: runs the skills, ranks ideas after fees, emails, writes the plan
t212-bot/            the exit manager for Trading 212 (its own README has the details)
deploy.sh            copies the repo to the Pi and checks every file arrived intact (sha256)
docs/                design plans, Trading 212 API notes, email previews
tests/               the original test suite, plus a check on this fork's layout
```

## Setup

You need a Raspberry Pi (or any Linux box) with Python 3.9 or newer, reachable over ssh from your
Mac. Nothing needs pip installing: everything is standard-library Python.

### 1. Create your private files (all gitignored)

```bash
cp deploy.env.example deploy.env                       # PI_HOST and PI_DIR: where deploy.sh copies to
cp t212-bot/.env.example t212-bot/.env                 # Trading 212 API key and secret, email settings
cp t212-bot/config.example.json t212-bot/config.json   # bot settings: dry_run, limits, fee rate
mkdir -p trader && cp trader-budget/config.example.json trader/config.json   # budget and risk limits
```

In `trader/config.json`, set your budget, `max_order_usd`, and `sec_user_agent` (your name and email:
the SEC asks for it when the news and analyst tools read its filings).

### 2. Deploy

```bash
./deploy.sh              # copy what runs, then verify every file on the Pi
./deploy.sh --dry-run    # list what would be copied
./deploy.sh --restart    # copy, then restart the bot
./deploy.sh --verify     # only check the Pi's files match this folder
./deploy.sh --plugin     # also copy the skill docs (SKILL.md files) and README
```

Tests, docs and your `deploy.env` are never copied. Files the Pi writes itself (plans, state, logs)
are never touched.

### 3. Schedule the morning job (on the Pi)

Put the email settings the morning job uses in `~/.trader_env` (`SMTP_HOST`, `SMTP_USER`, `SMTP_PASS`,
`MAIL_TO`), then add a cron line with `crontab -e`. The Pi's clock should be on New York time,
so 10:16 means 10:16 in New York:

```
16 10 * * 1-5 . $HOME/.trader_env && /usr/bin/python3 <deploy dir>/trader_morning.py >> $HOME/trader-reports/cron.log 2>&1
```

On market holidays the job writes `skipped.txt` and sends nothing.

### 4. Start the exit bot (on the Pi)

Follow [t212-bot/README.md](t212-bot/README.md): create a demo API key, run `discover.py` once,
then install the systemd service. Turn `dry_run` off only after watching a few days of dry-run
summaries.

## Settings worth knowing

| Setting | File | Default | What it does |
| --- | --- | --- | --- |
| `dry_run` | `t212-bot/config.json` | `true` | `true` only logs what it would do; `false` sends sell orders |
| `T212_ENV`, `ALLOW_LIVE` | `t212-bot/.env` | `demo`, `false` | live trading needs both, plus `dry_run: false` and `--live` |
| `max_order_value` | `t212-bot/config.json` | `300` | the bot will not manage a position worth more than this |
| `max_daily_loss` | `t212-bot/config.json` | `30` | sells planned positions and stops for the day past this loss |
| `fx_fee_pct` | both config files | `0.15` | Trading 212's currency fee, charged on the buy and the sell |
| `max_fee_share_of_gain` | `trader/config.json` | `0.25` | skip an idea if fees would eat more than this share of its gain |
| `ideas_to_score` | `trader/config.json` | `8` | ideas scored each morning before the best 3 are kept |

## When you are away from home

No code changes are needed. The first works from the Trading 212 app; the other two need a
shell on the Pi (ssh):

- **Take over one position:** cancel its stop in the app. The bot hands it to you for the day and
  emails once.
- **Pause the bot:** create a file called `STOP` in its state folder (`~/t212-bot-state/default/`).
  It stops placing or cancelling orders; stops already in place stay. Delete the file to resume.
- **Sell everything now:** create a file called `FLATTEN_NOW` in the same folder. It sells the
  planned positions on the next check, once.

Details are in [Kill switches](t212-bot/README.md#kill-switches) and
[Managing a trade by hand](t212-bot/README.md#managing-a-trade-by-hand-eg-away-from-home).

## Tests

```bash
python3 -m unittest discover -s tests                                # the skills
cd t212-bot && python3 -m unittest discover -s tests -t tests        # the bot and the morning job
```

Both run offline against fixtures and a fake Trading 212 API.

## The eleven skills

These come unchanged from the original pack, which documents each one in full. The morning job
uses the scanner, entry timer, exit planner, Time Machine, budget, risk and news skills.

| skill | what it does |
| --- | --- |
| `/trader-scanner` | Scans thousands of charts for setups such as opening-range breakouts. |
| `/trader-news` | Tracks breaking news on every stock you watch. |
| `/trader-entry` | Watches a setup bar by bar and says when it triggers. |
| `/trader-exit` | Sets the stop and the target before you enter. |
| `/trader-timemachine` | Replays the rest of the day 10,000 times to give honest odds. |
| `/trader-risk` | Checks every trade against your limits: PASS or BLOCK. |
| `/trader-budget` | Sizes each position to your budget and max loss per trade. |
| `/trader-broker` | Sends approved orders to a broker (paper by default; not used here). |
| `/trader-alerts` | Rings when a price, a stop or the opening bell hits. |
| `/trader-analyst` | Reads earnings reports and sums up what changed. |
| `/trader-pelosi` | Reads Congress's stock-trade disclosures as they are filed. |

To use them as Claude skills, see the
[original README](https://github.com/Jakeschincariol/day-trader-skill#install).

## Fine print

**Not financial advice.** This is software that reads public data and does arithmetic. It does not
know your situation and it cannot see the future. Most people who day trade lose money.

**Fees add up.** Trading 212 charges a currency fee on every buy and sell of a US stock from a
pound account. On small, tight trades it can take most of the profit, which is why ideas are ranked
after fees. Check your statement for the real figures.

**Demo first.** Run the bot on the demo account, and in dry-run, until you trust it. Live trading
needs four separate switches, and the bot falls back to dry-run if any is missing.

**A stop is a plan, not a guarantee.** In a fast market or across a gap, a stop can fill well past
its price.

**The data is free and unofficial.** Yahoo Finance's chart endpoint can lag, change or rate-limit you.
The Trading 212 API is in beta. Check anything that matters in the app before acting on it.

**The Time Machine is a simulation, not a prediction.** Treat its odds as a reality check.

## Credits

The skills, tests and fixtures are by [Jake Schincariol](https://opusjake.ai), MIT licensed: see
[LICENSE](LICENSE). The Trading 212 add-on is also MIT.
