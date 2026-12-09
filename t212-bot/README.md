# t212-bot: Trading 212 day-trade bot

This bot manages the **exits** of today's day trades and, if you turn it on, also makes the **entries**. For every ticker in today's plan, from `trader_morning.py`:

- It keeps a server-side **stop sell** on the shares you actually hold.
- It **takes profit**: when the price reaches the plan target, it cancels the stop, then market sells.
- It **flattens** planned positions before the close: at `flat_by` or 15 min before the close, whichever is earlier.
- It emails you alerts and a daily summary.

It **buys only with automatic entries switched on** (see [Automatic entries](#automatic-entries)), and then manages only what it bought. It never touches a position that is not in today's plan. It never touches a position opened before today. **Dry-run is the default.**

Design: `docs/plans/trading212-daytrade-bot-plan-v2.md` (exits), `docs/plans/trading212-daytrade-bot-plan-v3.md` (entries), `docs/plans/weekly-review-plan.md` (weekly review). API findings: `docs/api-notes.md`.

## How it fits together

```
cron 10:16 NY      trader_morning.py         -> email + ~/data/day-trader/plans/default/YYYY-MM-DD.json
systemd            t212-bot/bot.py           -> reads that plan (checks every 5 s until it lands), buys (if on), watches positions every 60 s
cron Sat 09:00 UK  t212-bot/weekly_review.py -> the week's scorecard, by email
```

## Setup on the Pi

Python 3.9 standard library only: nothing to pip install.

1. **Create a DEMO API key.** In the Trading 212 app, switch to Practice, then Settings > API. Scopes: `account`, `metadata`, `portfolio`, `orders:read`, `orders:execute`. Restrict it to the Pi's IP if you can. Removing `orders:execute` later is your off switch for all trading.
2. **Create your private files from the examples.** Both are gitignored:
   ```
   cp .env.example .env
   cp config.example.json config.json
   ```
   Fill in `t212-bot/.env` on your Mac before deploying, or on the Pi:
   ```
   T212_ENV=demo
   T212_API_KEY=...
   T212_API_SECRET=...
   ALLOW_LIVE=false
   SMTP_HOST / SMTP_USER / SMTP_PASS / MAIL_TO   (same as ~/.config/day-trader/env)
   ```
   Then run `chmod 600 .env`. `deploy.sh` does this for you.
3. **Deploy from the Mac:** `cp deploy.env.example deploy.env` in the repo root and set `PI_HOST` and `PI_DIR` (gitignored). Then `./deploy.sh` (or `./deploy.sh --dry-run` first).
4. **Phase 0, API discovery** (read-only):
   ```
   cd ~/apps/day-trader/t212-bot && python3 discover.py
   ```
   Then buy 1 share of something on demo and run `python3 discover.py --probe-stop AAL_US_EQ`. Write the answers into `docs/api-notes.md`. **[VERIFY] 1 (the currency of the stop price) must be answered before you turn dry-run off.**
5. **Unit tests** (on the Mac; tests are not deployed): `cd t212-bot && python3 -m unittest discover -s tests -t tests`
6. **Install the service:**
   ```
   sed -e "s|@USER@|$USER|g" -e "s|@APP_DIR@|$(cd .. && pwd)|g" deploy/t212-bot.service \
     | sudo tee /etc/systemd/system/t212-bot.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now t212-bot
   ```

## Demo vs live, dry-run vs sending

| Setting | Where | Meaning |
|---|---|---|
| `T212_ENV=demo` / `live` | `.env` | Which Trading 212 server to talk to. |
| `"dry_run": true` | `config.json` | Read-only: logs the orders it *would* send. **Default.** |
| `ALLOW_LIVE=true` | `.env` | Live latch 1. |
| `--live` | command line (`ExecStart`) | Live latch 2. |

- **Demo, dry-run** (Phase 2): the default.
- **Demo, sending orders** (Phase 3): set `"dry_run": false` in `config.json`.
- **Live, sending orders** (Phase 4): `T212_ENV=live` plus a separate live key, `ALLOW_LIVE=true`, `"dry_run": false`, and `--live` added to `ExecStart`. If any one is missing, the bot runs in dry-run and emails you why.

## Automatic entries

Off by default. Three modes, set by `entry_mode` in `config.json`:

| `entry_mode` | What happens |
|---|---|
| `"off"` | Never buys. You buy by hand; the bot manages planned tickers you hold (the original behaviour). |
| `"log"` | As `"off"`, plus every entry rule runs and the log and summary say "Would buy 10 @ limit $13.31" or why not. |
| `"live"` | Buys, **only if** `.env` also has `AUTO_ENTRY=true` and `dry_run` is `false`. Otherwise it falls back to `"log"` and emails you why. |

**How a buy works.** Once the plan appears (about 10:16 New York), for each pick the morning job
marked `buy: true` (risk PASS, fresh breakout, complete plan):

1. Rules, in order: not `NO_ENTRIES`/`STOP`/halted; inside 09:45 to 15:30 and 30 min before the
   close-out; the breakout at most 30 minutes old at the morning scan, and the plan read at most 15 minutes after the scan; not already held and no open order for it;
   `max_entries_per_day` (3) and `max_positions` (3); `max_order_value` and `max_qty_per_order`;
   enough cash (`availableToTrade` in GBP, at a cautious 0.85 USD to GBP); the limit price between
   the stop and the target. A failed rule is a normal skip: a line in the summary, no email.
2. A DAY **limit buy** that pays up to `entry_chase_share_of_gain` (20%) of the way from the plan's
   entry to its target, since the price has usually moved on by the time the bot buys. It is never
   less than the entry + `entry_limit_buffer_pct` (0.2%), never over `max_order_value`, and drops back
   to that if paying more would leave under half of the planned gain after fees. The stop and the
   target stay as planned. If the price has run further than that, it simply does not fill.
3. Not filled within `entry_fill_minutes` (10): cancelled. Partly filled: the rest is cancelled and
   the shares bought are protected.
4. Filled: the stop goes on in the same check (pending buys are checked every 15 s).

**Never twice.** The attempt is saved to disk before the order is sent. An unclear answer from
Trading 212 is never re-sent: the bot looks for the order or the position 3 times, 30 s apart, then
emails you once (URGENT) and leaves it. A rejected buy emails once. A refused key (you removed the
order permission) stops buying for the rest of the day.

**Only what it bought.** In `"live"` mode the bot manages only positions its own orders opened.
If you buy something yourself, even a ticker from today's plan, the bot leaves it alone: no stop,
no sell, no alert. If you add shares to one of the bot's positions, or cancel its stop, the bot
hands that ticker to you for the day, quietly, with a line in the summary.

**Faster near the target.** When a position is within `near_target_pct` (0.5%) of its target, the
bot checks every `near_target_poll_seconds` (15) instead of 60, to catch brief touches. The target
itself never changes.

**Before the first live day:** run `python3 discover.py --probe-limit AAL_US_EQ --price <USD price>`
on demo during market hours. It places a 1-share limit buy at half the price, waits for you to
check the order in the app, then cancels it. It answers whether `limitPrice` is read in USD
(expected) or GBP. Do not switch to `"live"` until it shows USD.

## Weekly review

`weekly_review.py` runs from cron on Saturdays (setup in the main README). It builds a digest of
Monday to Friday from the morning reports and the bot's state files
(`~/data/day-trader/reports/weekly/2026-W49.json`) and emails a scorecard and every idea's result after
fees. Free: no paid API. It is read-only: it never touches orders, plans or settings.

```
python3 weekly_review.py --dry-run              # print it and save weekly/<week>.preview.html
python3 weekly_review.py --week 2026-W48        # any past week
```

Older days, saved before
the bot recorded Trading 212's own cost figures, estimate fees from share prices at
`fx_usd_to_gbp_estimate` (0.78).

## Kill switches

The kill-switch files live in the state dir, `~/data/day-trader/state/default/`:

- `touch NO_ENTRIES`: no new automatic buys today; exits carry on. Delete the file to allow buys again.

- `touch STOP`: the bot observes only and never places or cancels anything. Delete the file to resume. Server-side stops stay in place.
- `touch FLATTEN_NOW`: the bot flattens planned positions on its next poll. The file is then renamed to `FLATTEN_NOW.done-<date>` so it cannot fire again.
- `sudo systemctl stop t212-bot`: stops the process. Server-side stops stay in place, which is the point of the design.

## Logs

- `journalctl -u t212-bot -f`: live console output.
- `~/data/day-trader/state/default/trades.log`: every decision with the prices used. Times in UK time.
- `~/data/day-trader/state/default/requests.log`: every API request and response. No keys.
- `~/data/day-trader/state/default/state-YYYY-MM-DD.json`: per-ticker state and the event log.
- **Cleanup:** both logs roll over at midnight to `trades.log.YYYY-MM-DD` and `requests.log.YYYY-MM-DD`. Each morning the bot deletes anything dated more than `log_retention_days` (30) ago: old logs, day state, email memory, discovery dumps and plan files in `~/data/day-trader/plans/default`. `~/data/day-trader/reports` (the morning email job) is not touched.

## Safety rules in code

- The client the bot uses for exits has no buy method: any non-negative quantity raises `BuyOrderRefused`, and a unit test checks this. Buying lives only in `entry_orders.BuyClient`, which is created only when `entry_mode` is `"live"`, `AUTO_ENTRY=true` and dry-run is off, and which refuses any ticker not in today's buy list.
- Order POSTs and DELETEs are never retried blindly. An unclear result means the bot reconciles from the API first.
- The bot refuses, and emails you `URGENT`, when it sees:
  - a price more than 2x off the plan (likely a currency mismatch),
  - a position worth more than `max_order_value`,
  - a position opened before today.
- Daily loss circuit breaker (`max_daily_loss`, account currency): the bot flattens and halts for the day.
- `max_positions`: planned tickers beyond this number are skipped.

## Emails

The bot sends only urgent alerts, errors and the daily summary. It sends no per-trade emails and no "bot started" email.
Each email goes out **at most once per problem per day**. That memory is kept in `notified-YYYY-MM-DD.json` in the state dir, so restarts and crash loops never resend.

- **Daily summary**, after the close: every ticker's outcome, rough P&L before fees, estimated currency fees and the result after fees, anything skipped, and the day's event log.
  The fee is `fx_fee_pct` in `config.json` (default 0.15, Trading 212's currency conversion fee). It is charged on the buy (`walletImpact.totalCost`) and again on the sell (the last `currentValue`).
- **URGENT**, act in the Trading 212 app:
  - `needs you: the bot is NOT managing it`: the price looks wrong, the position is too big, or it was opened before today.
  - `stop order REJECTED, position unprotected`
  - `market sell failed`
  - `circuit breaker tripped`
  - `flatten INCOMPLETE: positions still open`
  - `STOP kill switch active`
  - `you removed the stop, the bot has handed it to you` (not sent with automatic entries on: then it is your choice)
  - `buy result unclear` (automatic entries: check the app; the bot will not retry)
- **ERROR**, informational: the bot keeps going.
  - API key rejected
  - plan file refused
  - stop result unclear
  - buy rejected, or the key refused a buy (automatic entries)
  - cancel or sell not confirmed
  - no usable price for 20 checks
  - unexpected bot error

## Managing a trade by hand (e.g. away from home)

You can always take over in the app, no code changes needed:

- **Move the stop:** the bot leaves it where you put it.
- **Place your own sell (limit or market):** while it is pending, the bot waits and does nothing.
- **Cancel the stop** (for example, to sell yourself): the bot treats that ticker as **yours for the rest of the day**. It won't put a stop back, take profit, or sell it at the close. You get one URGENT email saying so, because the position is now unprotected unless you set a stop. In dry-run, and with automatic entries on, there's no email.
- **Buy something yourself** with automatic entries on: it is yours. The bot never touches it, even if it is in today's plan.
- **Sell it all yourself:** the bot sees the position is gone and records it in the summary.

The next day starts fresh.

## Profiles

`--profile NAME` uses `profiles/NAME/config.json` and `profiles/NAME/.env`. Run one service per profile, each with its own `plan_dir` and `state_dir`. In `trader/config.json`, `"plan_profiles": ["default", "NAME"]` makes the morning job write a plan for each profile.

*Not financial advice. Day trading frequently loses money.*
