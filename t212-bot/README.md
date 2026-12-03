# t212-bot: Trading 212 day-trade exit manager

This bot manages the **exits** of day trades you open by hand in the Trading 212 app. For every ticker in today's plan, from `trader_morning.py`:

- It keeps a server-side **stop sell** on the shares you actually hold.
- It **takes profit**: when the price reaches the plan target, it cancels the stop, then market sells.
- It **flattens** planned positions before the close: at `flat_by` or 15 min before the close, whichever is earlier.
- It emails you alerts and a daily summary.

It **never buys**. It never touches a position that is not in today's plan. It never touches a position opened before today. **Dry-run is the default.**

Design: `docs/plans/trading212-daytrade-bot-plan-v2.md`. API findings: `docs/api-notes.md`.

## How it fits together

```
cron 10:16 NY  trader_morning.py  -> email + ~/trader-plans/default/YYYY-MM-DD.json
systemd        t212-bot/bot.py    -> reads that plan, watches positions every 60 s
```

## Setup on the Pi

Python 3.9 standard library only: nothing to pip install.

1. **Create a DEMO API key.** In the Trading 212 app, switch to Practice, then Settings > API. Scopes: `account`, `metadata`, `portfolio`, `orders:read`, `orders:execute`. Restrict it to the Pi's IP if you can.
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
   SMTP_HOST / SMTP_USER / SMTP_PASS / MAIL_TO   (same as ~/.trader_env)
   ```
   Then run `chmod 600 .env`. `deploy.sh` does this for you.
3. **Deploy from the Mac:** `cp deploy.env.example deploy.env` in the repo root and set `PI_HOST` and `PI_DIR` (gitignored). Then `./deploy.sh` (or `./deploy.sh --dry-run` first).
4. **Phase 0, API discovery** (read-only):
   ```
   cd ~/day-trader-skill/t212-bot && python3 discover.py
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

## Kill switches

The kill-switch files live in the state dir, `~/t212-bot-state/default/`:

- `touch STOP`: the bot observes only and never places or cancels anything. Delete the file to resume. Server-side stops stay in place.
- `touch FLATTEN_NOW`: the bot flattens planned positions on its next poll. The file is then renamed to `FLATTEN_NOW.done-<date>` so it cannot fire again.
- `sudo systemctl stop t212-bot`: stops the process. Server-side stops stay in place, which is the point of the design.

## Logs

- `journalctl -u t212-bot -f`: live console output.
- `~/t212-bot-state/default/trades.log`: every decision with the prices used. Times in UK time.
- `~/t212-bot-state/default/requests.log`: every API request and response. No keys.
- `~/t212-bot-state/default/state-YYYY-MM-DD.json`: per-ticker state and the event log.
- **Cleanup:** both logs roll over at midnight to `trades.log.YYYY-MM-DD` and `requests.log.YYYY-MM-DD`. Each morning the bot deletes anything dated more than `log_retention_days` (30) ago: old logs, day state, email memory, discovery dumps and plan files in `~/trader-plans/default`. `~/trader-reports` (the morning email job) is not touched.

## Safety rules in code

- There is no buy method. Any non-negative order quantity raises `BuyOrderRefused`, and a unit test checks this.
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
  - `you removed the stop, the bot has handed it to you`
- **ERROR**, informational: the bot keeps going.
  - API key rejected
  - plan file refused
  - stop result unclear
  - cancel or sell not confirmed
  - no usable price for 20 checks
  - unexpected bot error

## Managing a trade by hand (e.g. away from home)

You can always take over in the app, no code changes needed:

- **Move the stop:** the bot leaves it where you put it.
- **Place your own sell (limit or market):** while it is pending, the bot waits and does nothing.
- **Cancel the stop** (for example, to sell yourself): the bot treats that ticker as **yours for the rest of the day**. It won't put a stop back, take profit, or sell it at the close. You get one URGENT email saying so, because the position is now unprotected unless you set a stop. In dry-run there's no email.
- **Sell it all yourself:** the bot sees the position is gone and records it in the summary.

The next day starts fresh.

## Profiles

`--profile NAME` uses `profiles/NAME/config.json` and `profiles/NAME/.env`. Run one service per profile, each with its own `plan_dir` and `state_dir`. In `trader/config.json`, `"plan_profiles": ["default", "NAME"]` makes the morning job write a plan for each profile.

*Not financial advice. Day trading frequently loses money.*
