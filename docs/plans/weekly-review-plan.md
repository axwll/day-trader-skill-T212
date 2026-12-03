> **Superseded 2026-12-03:** the Claude-written review was removed so the tool stays free (no paid
> API). `weekly_review.py` now sends the scorecard only; the Claude sections below are history.

# Implementation Plan: Weekly Review Email (Claude API on the Pi)

Adds a Saturday-morning email (09:00 UK time) that reviews the week's trading: what the bot did, what it cost in fees,
which kinds of ideas made or lost money, and what went wrong. It runs on the Pi from cron with no
laptop and no manual steps. Python works out every number; Claude only interprets them.

## 0. Rules (read first)

1. **Read-only.** The review never places, cancels or changes an order, and never edits a plan,
   a config file or the bot's state. It reads files and sends one email.
2. **No secrets leave the Pi.** Claude receives only the digest (tickers, prices, quantities,
   P&L, fees, events). Never the Trading 212 key, SMTP details, email address, paths or hostnames.
3. **Numbers come from code, not from Claude.** The digest holds every figure. The prompt tells
   Claude to quote figures from the digest only and never to compute new totals.
4. **Suggestions only.** Claude may suggest a setting change, with the evidence from this week.
   Nothing is applied automatically. The engine still decides every price (see the v3 plan, rule 0.1).
5. **It always sends something.** If the Claude call fails, the email still goes out with the
   plain scorecard and a line saying the review step failed. Each failure is emailed once.
6. **Python 3.9, as the rest of the repo.** Standard library everywhere except the review call,
   which uses the official `anthropic` Python SDK in its own virtualenv (see section 5).

## 1. Scope

**In:** a weekly digest built from the files the Pi already writes; one Claude API call; one HTML
email in the existing style; a cron line; tests.

**Out:** real fill prices and fees from Trading 212's order history (a later step, section 10);
charts; changing anything based on the review; reviews more often than weekly.

## 2. Schedule and flow

```
Saturday 09:00 UK (cron on the Pi, which runs on New York time; see section 7)
  1. weekly_digest.py  ->  ~/data/day-trader/reports/weekly/2026-W49.json     (pure Python)
  2. weekly_review.py  ->  Claude API (digest + fixed instructions)  ->  review text
  3. weekly_review.py  ->  email (HTML + plain text)                  ->  you
```

- The week is Monday to Friday of the ISO week that has just ended (the Saturday's own ISO week),
  New York dates. Every trading day is closed and summarised by then.
- Holidays count as "market closed" days, not missing data.
- `--week 2026-W49` re-runs any past week; `--dry-run` prints the email instead of sending it;
  `--no-claude` sends the scorecard only.
- A short holiday week still gets a review. A week with no trading days sends a one-line email.

## 3. Inputs (already on the Pi)

| Source | What the digest takes from it |
| --- | --- |
| `~/data/day-trader/reports/<date>/report.txt`, `skipped.txt` | whether the morning job ran, skipped (holiday) or failed |
| `~/data/day-trader/reports/<date>/<SYM>/plan.json`, `orders.json` | entry, stop, target, quantity, stop and target distance in % |
| `~/data/day-trader/reports/<date>/<SYM>/timemachine.json` | simulated odds (target first, stop first, neither) and the verdict text |
| `~/data/day-trader/reports/<date>/<SYM>/verdict.json` | risk check PASS or BLOCK, and the reason |
| `~/data/day-trader/state/default/state-<date>.json` | per ticker: final state, exit reason, last P&L, cost and value (for fees), events, flags |
| `~/data/day-trader/state/default/notified-<date>.json` | which urgent and error emails were sent |
| `~/data/day-trader/plans/default/<date>.json` | which ideas reached the bot, and which were rejected |

The digest reuses existing code instead of re-implementing it: `flatten.est_fees` for fees,
`trader_morning.fee_math` for each idea's fee share and average after fees, and the state
names from `t212-bot/state.py`.

## 4. The digest (`t212-bot/weekly_digest.py`, standard library only)

One JSON file per week, schema-versioned:

```json
{
  "schema_version": 1,
  "week": "2026-W49",
  "days": [
    {"date": "2026-12-01", "morning": "sent", "ideas": 3, "bot_ran": true, "est_pnl": 1.40,
     "est_fees": 1.80, "urgent": []}
  ],
  "trades": [
    {"date": "2026-12-01", "symbol": "AAL", "qty": 20, "entry": 13.00, "stop": 12.80, "target": 13.40,
     "target_pct": 3.08, "stop_pct": 1.54, "verdict": "Close to break-even", "odds_target": 32.0,
     "odds_stop": 48.0, "fee_share": 0.10, "avg_after_fees_usd": 0.20, "risk": "PASS",
     "outcome": "target", "pnl": 6.00, "est_fees": 0.60, "pnl_after_fees": 5.40}
  ],
  "not_managed": [
    {"date": "2026-12-02", "symbol": "XYZ", "reason": "position value 350.00 > max_order_value 300.0"}
  ],
  "totals": {"trading_days": 5, "trades": 12, "targets": 4, "stops": 3, "closed_at_bell": 5,
             "pnl": 10.00, "est_fees": 8.00, "pnl_after_fees": 2.00, "ccy": "GBP"},
  "by_group": {
    "verdict": {"Strongly toward the stop": {"trades": 3, "pnl_after_fees": -4.00}},
    "target_pct": {"under 2%": {"trades": 6, "pnl_after_fees": -1.50}, "2% to 5%": {}, "5% or more": {}}
  },
  "previous_weeks": [{"week": "2026-W48", "trades": 9, "pnl_after_fees": 1.00}]
}
```

- `outcome` is one of `target`, `stop`, `close` (sold before the bell), `manual`, `not_bought`, `not_managed`.
- `previous_weeks` holds up to 4 earlier weeks, read from their saved digests, so trends need no extra data.
- Sizes: a normal week is a few thousand tokens, well inside one request.
- Every figure is rounded to 2 decimal places. P&L is in account currency (GBP); prices stay in USD.

## 5. The review call (`t212-bot/weekly_review.py`)

**Library and setup:** the official `anthropic` Python SDK, installed once on the Pi in its own
virtualenv so the rest of the repo stays standard-library only:

```bash
python3 -m venv ~/apps/day-trader/.venv
~/apps/day-trader/.venv/bin/pip install -r t212-bot/requirements-review.txt
```

Update 2026-12-03: the Pi was reflashed to Python 3.13, so the pin moved to `anthropic==2.17.0`
(checked against `weekly_review.ask_claude`: the request builds and reaches the API).

**Request:**
- Model `claude-opus-5-5`, effort `medium` (its default; set it explicitly), adaptive thinking (always on).
- `max_tokens` 16000, non-streaming (short output, and the SDK's default timeouts are fine).
- System prompt: fixed text in `t212-bot/weekly_review_prompt.md`, versioned with the code.
  It contains rules 0.3 and 0.4, the output format (section 6) and a description of each digest field.
- User message: the digest JSON, unchanged.
- Check `stop_reason` before reading the text. `refusal` or `max_tokens` counts as a failure (rule 0.5).
- Catch the SDK's typed errors (rate limit, server error, connection error, authentication error)
  and fall back to the scorecard-only email. Log the request id.

**Key:** `ANTHROPIC_API_KEY` in `~/.config/day-trader/env` on the Pi (chmod 600), next to the SMTP settings.
Never in the repo, never in the digest, never in an email.

**Cost:** about 10 to 20 cents a week at Claude Opus 5.5 prices ($4 per million input tokens,
$20 per million output tokens).

## 6. The email

Same palette and layout as the other emails (`t212-bot/email_html.py`).

1. **Header:** "Weekly review", the week, the account (demo or live).
2. **Scorecard row** (from the digest, not from Claude): trades, targets hit, stopped out,
   P&L before fees, fees, P&L after fees, with a 4-week trend.
3. **Claude's review**, in these fixed sections:
   - **How the week went:** three or four sentences.
   - **What made money and what didn't:** by verdict and by target distance, with the digest's figures.
   - **What went wrong:** each problem, its cause and the likely fix (for example a ticker that
     could not be matched, or a position larger than the plan).
   - **Suggestions:** at most three, each with this week's evidence. Settings only, never prices.
4. **Trade table** (from the digest): every trade with outcome and P&L after fees.
5. **Footer:** "Estimates from the bot's records, not Trading 212's statement. Not financial advice."

Claude's text is treated as plain text: HTML-escaped and laid out by our code, so it cannot
change the email's layout or add links.

## 7. Cron and settings

```
0 3-5 * * 6 . $HOME/.config/day-trader/env && ~/apps/day-trader/.venv/bin/python <deploy dir>/t212-bot/weekly_review.py --scheduled >> $HOME/data/day-trader/reports/weekly/cron.log 2>&1
```

The Pi's clock is on New York time, and 09:00 UK is 03:00, 04:00 or 05:00 New York depending on the
weeks when only one country has changed its clocks. Cron cannot say "09:00 London" on Debian, so:

- cron wakes the script at 03:00, 04:00 and 05:00 New York on Saturdays;
- with `--scheduled`, the script exits quietly unless it is 09:xx in `Europe/London`;
- a marker file `~/data/day-trader/reports/weekly/<week>.sent` means a week is emailed at most once,
  even if cron fires twice. Running by hand (no `--scheduled`) ignores the hour and the marker.

New keys in `t212-bot/config.json` (defaults in code):

| Key | Default | Meaning |
| --- | --- | --- |
| `weekly_review` | `true` | turn the review off without touching cron |
| `weekly_review_model` | `"claude-opus-5-5"` | model for the review |
| `weekly_review_weeks_back` | `4` | earlier weeks included for trends |

## 8. Tests (offline, no network)

In `t212-bot/tests/test_weekly.py`, using copies of real state and report files with the
figures changed (no real trades in the fixtures):

1. A normal week: totals, fees and after-fee P&L match hand-calculated values.
2. Holiday (a `skipped.txt` day) and a week with no trades.
3. Each outcome type is classified correctly (target, stop, close, manual, not bought, not managed).
4. Grouping by verdict and by target distance.
5. `previous_weeks` reads saved digests and ignores missing ones.
6. The digest contains no secrets: fill the env with known fake values and assert none appear in it.
7. Review call with a fake client: success; refusal; `max_tokens`; rate limit; connection error.
   Each failure still sends the scorecard email, once.
8. Claude's text containing HTML or links is escaped in the email.
9. `--dry-run` sends nothing; `--week` picks the right dates across a year boundary (ISO week 1).

## 9. Phases

**Phase A: digest only.** Build `weekly_digest.py` and the scorecard email (`--no-claude`).
Run it by hand for the weeks already on the Pi (from 2026-11-24) and check the numbers against
the daily summaries. Gate: totals match.

**Phase B: Claude review.** Add the API call and the prompt. Run `--dry-run` on past weeks and
read the output. Tune the prompt until it quotes only digest figures and the suggestions are useful.
Gate: two past weeks read correctly with no invented numbers.

**Phase C: scheduled.** Add the cron line. Gate: two Saturdays arrive at 09:00 UK with nobody touching the Pi.

## 10. Later (not in this plan)

- **Real figures from Trading 212:** read the order history for actual fill prices and currency
  fees, and replace the estimates in both the daily summary and the review.
- **Monthly summary:** the same digest over a calendar month.
- **Feeding the review into v3:** use the review's evidence to tune the auto-buy rules
  (for example which verdicts to buy), always as a suggestion you approve.
