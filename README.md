# The Day Trader skill: Trading 212 edition

A personal fork of [Jakeschincariol/day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill),
set up to run unattended on a Raspberry Pi with a Trading 212 account.

Every weekday morning the Pi scans the US market, scores the best setups after Trading 212's
currency fees, and emails a shortlist. A small bot then trades the plan on Trading 212: a stop sell
for protection, a sale at the target, and everything sold before the close. Every Saturday morning
a weekly review email says how it went, after fees.

**Buying is off by default.** With `entry_mode` off, you buy the ideas you like by hand and the
bot manages the exits. With automatic entries on, the bot buys the picks itself with limit orders
at the engine's price, and then manages **only what it bought**: anything you buy yourself is left
alone, with no alerts. Dry-run is the default, and the demo account is the default.

## How a trading day goes

| New York | UK | What happens |
| --- | --- | --- |
| 10:16 | 15:16 | `trader_morning.py` (cron) scans, scores up to 8 ideas, emails the best 3 and writes the day's plan |
| about 10:17 | 15:17 | with automatic entries on, `t212-bot` sends a limit buy at the plan's entry (+0.2%); unfilled after 10 min, it is cancelled |
| after a buy | | `t212-bot` sees the position and places a stop sell at the plan's stop price |
| any time | | at the plan's target it cancels the stop and sells at market |
| 15:45 | 20:45 | it sells whatever is still open (15 min before the close, or earlier on half days) |
| after that | | it emails a summary: each entry and exit, P&L before fees, estimated fees, P&L after fees |
| Saturday 04:00 | Saturday 09:00 | `weekly_review.py` emails the week's scorecard and a short review written by Claude |

Emails are kept to the morning ideas, the evening summary, and an URGENT email only when something
needs you. Each alert is sent at most once a day.

## What is in this repo

```
trader-*/            the eleven skills from the original pack (unchanged)
trader_morning.py    the morning job: runs the skills, ranks ideas after fees, emails, writes the plan
t212-bot/            the Trading 212 bot and the weekly review (its own README has the details)
deploy.sh            copies the repo to the Pi and checks every file arrived intact (sha256)
docs/                design plans, Trading 212 API notes, email previews
tests/               the original test suite, plus a check on this fork's layout
```

## Setup

You need a Raspberry Pi (or any Linux box) with Python 3.9 or newer, reachable over ssh from your
Mac. Nothing needs pip installing except the optional weekly review, which uses the `anthropic`
package in its own virtualenv (step 5).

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

### Folders on the Pi

One folder per project for code and one for data, so other projects sit beside it:

```
~/apps/day-trader/            code, from ./deploy.sh (PI_DIR); .venv/ for the weekly review
~/data/day-trader/plans/      the day's plan per profile (written by the morning job)
~/data/day-trader/state/      the bot's state and logs per profile
~/data/day-trader/reports/    morning reports, cron logs, weekly/ digests
~/.config/day-trader/env      secrets for cron jobs (chmod 600), `export KEY=value` lines
```

Backups: `scripts/backup.sh` (cron, 02:30 New York) writes `~/backups/day-trader-YYYY-MM-DD.tgz` on the
Pi and keeps 14. Copy them off the Pi with `scripts/pull-backups.sh` on the Mac.

### 3. Schedule the morning job (on the Pi)

Put the email settings the morning job uses in `~/.config/day-trader/env` (`SMTP_HOST`, `SMTP_USER`, `SMTP_PASS`,
`MAIL_TO`), then add a cron line with `crontab -e`. The Pi's clock should be on New York time,
so 10:16 means 10:16 in New York:

```
16 10 * * 1-5 . $HOME/.config/day-trader/env && /usr/bin/python3 <deploy dir>/trader_morning.py >> $HOME/data/day-trader/reports/cron.log 2>&1
```

On market holidays the job writes `skipped.txt` and sends nothing.

### 4. Start the exit bot (on the Pi)

Follow [t212-bot/README.md](t212-bot/README.md): create a demo API key, run `discover.py` once,
then install the systemd service. Turn `dry_run` off only after watching a few days of dry-run
summaries. For automatic buys, see [Automatic entries](t212-bot/README.md#automatic-entries).

### 5. The weekly review (optional, on the Pi)

Every Saturday at 09:00 UK time the Pi builds a digest of the week from its own files, asks Claude
(Claude Opus 5.5, through the Anthropic API) to review it, and emails the result. Python works out
every figure; Claude only interprets them and may suggest settings, never prices. Costs roughly
10 to 20 cents a week. Without a key it still sends the scorecard.

```bash
python3 -m venv ~/apps/day-trader/.venv
~/apps/day-trader/.venv/bin/pip install -r <deploy dir>/t212-bot/requirements-review.txt
echo 'export ANTHROPIC_API_KEY=...' >> ~/.config/day-trader/env    # from console.anthropic.com
~/apps/day-trader/.venv/bin/python <deploy dir>/t212-bot/weekly_review.py --dry-run   # look first
```

Then add this cron line. The Pi runs on New York time; the script checks it is 09:xx in London
and sends each week once, so the three wake-ups cover the weeks when the clocks change:

```
0 3-5 * * 6 . $HOME/.config/day-trader/env && $HOME/apps/day-trader/.venv/bin/python <deploy dir>/t212-bot/weekly_review.py --scheduled >> $HOME/data/day-trader/reports/weekly/cron.log 2>&1
```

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
| `entry_mode` | `t212-bot/config.json` | `"off"` | `"log"` writes what it would buy; `"live"` buys (also needs `AUTO_ENTRY`) |
| `AUTO_ENTRY` | `t212-bot/.env` | `false` | second switch for real buys |
| `max_entries_per_day` | `t212-bot/config.json` | `3` | automatic buys per day at most |
| `weekly_review` | `t212-bot/config.json` | `true` | turn the Saturday email off without touching cron |

## When you are away from home

No code changes are needed. The ones done in the Trading 212 app work from your phone; the
files need a shell on the Pi (ssh):

- **Stop all buying and selling:** remove the API key's order permission (or delete the key) in
  the Trading 212 app. The bot's buys are refused and it stops buying for the day. Stops already
  placed stay, but the bot can no longer take profit or sell at the close: anything it holds is
  yours to sell in the app.
- **Stop new buys only:** create a file called `NO_ENTRIES` in the bot's state folder
  (`~/data/day-trader/state/default/`). Exits carry on.
- **Take over one position:** cancel its stop in the app. The bot hands it to you for the day
  (with automatic entries on, quietly; otherwise with one email).
- **Pause the bot:** create a file called `STOP` in the same folder.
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
