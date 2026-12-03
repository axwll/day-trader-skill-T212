# Run sheet: log mode Friday, weekly review Saturday, automatic buys Monday

Dates for the first rollout (December 2026). Times are UK unless marked NY. `<deploy dir>` is your
`PI_DIR` from `deploy.env`.

## Before Friday's morning job (by 15:00 UK Friday 4 Dec)

1. **Deploy and restart** from the Mac. The morning job now writes plan schema 2 and only the new
   bot reads it, so both must go out together:
   ```bash
   ./deploy.sh --restart
   ```
2. **Log mode** is set in `t212-bot/config.json` (`"entry_mode": "log"`). Nothing is bought; the
   bot writes what it would buy. Exits work as before, so you can keep buying by hand.
3. **Weekly review setup on the Pi** (5 minutes):
   ```bash
   python3 -m venv ~/apps/day-trader/.venv
   ~/apps/day-trader/.venv/bin/pip install -r <deploy dir>/t212-bot/requirements-review.txt
   mkdir -p ~/data/day-trader/reports/weekly
   ```
   Add `export ANTHROPIC_API_KEY=...` to `~/.config/day-trader/env` (a key from console.anthropic.com with a
   small spending limit), then `chmod 600 ~/.config/day-trader/env`.

## Friday 4 Dec

- **15:16** the morning email arrives as usual.
- **About 15:17 to 15:22** the bot loads the plan. Check what it would have bought:
  ```bash
  grep "entry:" ~/data/day-trader/state/default/trades.log
  ```
  Each pick should show `WOULD buy <TICKER> x <qty>, limit $<entry + 0.2%>` or a skip reason.
  Compare with the email: same tickers, same quantities.
- **Any time after 14:30, before 21:00: the limit-price probe (demo only).** Pick a cheap ticker,
  read its price in the app, then on the Pi:
  ```bash
  cd <deploy dir>/t212-bot && python3 discover.py --probe-limit F_US_EQ --price 11.00
  ```
  It places a 1-share limit buy at half the price. Look at the pending order in the app: is the
  limit shown in **$** (expected) or in GBP? Press Enter and it cancels the order. Write the answer
  in `docs/api-notes.md` item 10. **If it shows GBP, do not go live on Monday.**
- **After the close** the summary email has an ENTRY line on each card ("Would buy ..." or why not).
- **Friday evening, check the weekly review by hand:**
  ```bash
  ~/apps/day-trader/.venv/bin/python <deploy dir>/t212-bot/weekly_review.py --dry-run
  ```
  It prints the email and saves `~/data/day-trader/reports/weekly/2026-W49.preview.html`. Then add the cron
  line (`crontab -e`):
  ```
  0 3-5 * * 6 . $HOME/.config/day-trader/env && $HOME/apps/day-trader/.venv/bin/python <deploy dir>/t212-bot/weekly_review.py --scheduled >> $HOME/data/day-trader/reports/weekly/cron.log 2>&1
  ```

## Saturday 5 Dec

- **09:00** the weekly review email arrives. If not: `tail ~/data/day-trader/reports/weekly/cron.log`.

## Monday 7 Dec: automatic buys (only if the probe showed $)

Before 15:00 UK, on the Mac:

1. `t212-bot/config.json`: `"entry_mode": "live"` (keep `"dry_run": false`, `"max_entries_per_day": 3`).
2. `t212-bot/.env`: `AUTO_ENTRY=true`.
3. `./deploy.sh --restart`

From then on the bot buys the picks itself, about a minute after the morning email, and manages
only what it bought. If you buy something yourself, the bot leaves it alone.

**Off switches** (no laptop needed for the first):
- Remove the API key's order permission in the Trading 212 app: no more buys, and no more bot
  sells either. Stops already placed stay; sell anything else yourself.
- `touch ~/data/day-trader/state/default/NO_ENTRIES`: no new buys today, exits carry on.
- Back to log mode: `"entry_mode": "log"` and `./deploy.sh --restart`.

**If fees keep eating the gains** (the Saturday review shows it): set `"max_entries_per_day": 1`.

*This software places real orders when live. Not financial advice. Day trading frequently loses money.*
