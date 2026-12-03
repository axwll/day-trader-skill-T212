# Coding Agent Implementation Plan (v2): Trading 212 Exit-Manager Bot

## 0. Instructions to the agent (read first)

1. **Read the official OpenAPI file before writing code:** `https://docs.trading212.com/_bundle/api.yaml` (and the pages under `https://docs.trading212.com/api/`). Where this plan and the OpenAPI file disagree, **the OpenAPI file wins**. Note every discrepancy in `docs/api-notes.md`.
2. **Do not guess field names, units or currencies.** Items marked **[VERIFY]** must be confirmed against the OpenAPI file and by printing real responses from the **demo** account before logic depends on them.
3. **Python 3.9 compatible** (the target machine is a Raspberry Pi running Python 3.9.2). No `match` statements and no `X | Y` type unions. Use `zoneinfo`, not `pytz`.
4. **Dry-run is the default.** In dry-run the bot performs read-only GET requests and *logs* the orders it would send. Live order sending must require an explicit opt-in (see section 9).
5. **When uncertain, do nothing and alert.** Never place an order based on data you could not validate.
6. Build in the phases listed in section 11 and stop at each acceptance gate.

---

## 1. Objective and scope

A background service that manages the **exits** of day trades on a Trading 212 **Invest** account (demo first, possibly live later with a small test pot).

**In scope (v1)**
- Read today's trade plan (written by an existing morning scanner script, see section 4).
- For each *planned* ticker that has an open position: keep a server-side **Stop sell order** for downside protection.
- Automatically **take profit**: when price reaches the planned target, cancel the stop, then market sell.
- Automatically **flatten** every *planned* position shortly before the market closes.
- Email alerts and a daily summary. Structured logs.

**Out of scope (v1)**
- Placing BUY orders. The user opens positions manually in the Trading 212 app. (Possible later phase, with human approval.)
- Touching any position that is **not** in today's plan. The bot must never sell holdings it was not told to manage.
- Shorting, options, margin.

---

## 2. API facts (verified against Trading 212 docs) and open items

**Verified**
- Environments: demo `https://demo.trading212.com/api/v0`, live `https://live.trading212.com/api/v0`. Beta API, Invest and Stocks ISA accounts only.
- **Authentication:** HTTP Basic. Username = API key, password = API secret. Header: `Authorization: Basic base64("KEY:SECRET")`. (A legacy single-key header exists; do not use it.)
- **Sell orders use a negative `quantity`.**
- Endpoints in use:
  - `GET /api/v0/equity/positions` (limit 1 req / 1 s) , **not** `/equity/portfolio`
  - `GET /api/v0/equity/orders` (active orders) and `GET /api/v0/equity/orders/{id}` (limit 1 req / 1 s)
  - `POST /api/v0/equity/orders/stop` (limit 1 req / 2 s). Body fields: `quantity`, `stopPrice`, `ticker`, `timeValidity`
  - `POST /api/v0/equity/orders/market`
  - `DELETE /api/v0/equity/orders/{id}` (cancellation is not guaranteed if the order is already filling)
  - `GET /api/v0/equity/metadata/instruments` (limit 1 req / 50 s, so **cache to disk**)
  - `GET /api/v0/equity/metadata/exchanges` (limit 1 req / 30 s, working schedules; cache)
  - `GET /api/v0/equity/account/summary` (limit 1 req / 5 s)
- Stop orders trigger on the instrument's **Last Traded Price** and then become a **market order** (no price protection; slippage and gaps are possible).
- `timeValidity` values: `DAY` (expires at **midnight in the exchange's time zone**, *not* at the close) and `GOOD_TILL_CANCEL`.
- **Order POSTs are not idempotent in this beta:** sending the same request twice can create duplicate orders.
- Rate-limit headers on every response: `x-ratelimit-limit`, `-period`, `-remaining`, `-reset` (Unix timestamp), `-used`. Limits are per account across all keys. Max **50 pending orders per ticker**.
- Orders execute in the **primary account currency**; multi-currency accounts are not supported through the API.
- API keys carry scopes (a 403 "Scope(orders:execute) missing" error exists).
- Order status enum: LOCAL, UNCONFIRMED, CONFIRMED, NEW, CANCELLING, CANCELLED, PARTIALLY_FILLED, FILLED, REJECTED, REPLACING, REPLACED.

**[VERIFY] before relying on them**
1. Field names in the `/equity/positions` response (ticker, quantity, average price, current price) and the **currency** of each (account currency vs instrument currency). US stocks are priced in USD; the account is probably GBP. Decide which currency the plan's stop/target prices are in and which `stopPrice` the order endpoint expects. Prove it empirically on demo with one tiny stop order.
2. Which `GET /equity/orders` fields identify a stop sell (`type`, `side`, `stopPrice`, `ticker`, `quantity`, `status`).
3. Whether a pending sell order reserves shares so that a second sell order (e.g. a limit) is rejected. The design below assumes **yes**, which is why take-profit is polled rather than server-side.
4. How `DAY` expiry behaves in practice on demo, and whether `extendedHours` can be set or is only reported.
5. The rate limit on `GET /equity/orders` and on market orders (the docs index truncated it).
6. Ticker format (e.g. `AAL_US_EQ`) and how scanner symbols (e.g. `AAL`) map to it, including instruments Trading 212 does not offer.
7. Fractional quantities: allowed step sizes per instrument.

---

## 3. Configuration

**Secrets in `.env`** (never commit; `chmod 600`)
```
ENV=demo                       # demo | live
T212_API_KEY=
T212_API_SECRET=
SMTP_HOST=smtp.gmail.com
SMTP_USER=
SMTP_PASS=
MAIL_TO=
ALLOW_LIVE=false               # must be true AND --live flag given to send live orders
```

**Behaviour in `config.json`** (per profile)
```json
{
  "profile": "default",
  "dry_run": true,
  "plan_dir": "~/trader-plans/default",
  "state_dir": "~/t212-daytrade-bot/state/default",
  "poll_interval_seconds": 15,
  "stop_time_validity": "DAY",
  "flatten_minutes_before_close": 15,
  "max_daily_loss": 30.0,
  "max_positions": 3,
  "max_order_value": 300.0,
  "heartbeat_email": true,
  "log_timezone": "Europe/London",
  "exchange_timezone": "America/New_York"
}
```
Schedule and market logic use **exchange time (America/New_York)**. Logs and emails show Europe/London time (and may show both).

Multi-profile support: run **one bot instance per profile**, each with its own `config.json`, `.env` (own API keys and recipient), plan directory and state directory (`--profile name`). No shared mutable state between profiles.

---

## 4. Plan-file contract (input from the morning scanner script)

The morning job (`trader_morning.py`) must be extended to write one file per profile per day, **atomically** (write to a temp file, then rename):
`<plan_dir>/YYYY-MM-DD.json`

```json
{
  "schema_version": 1,
  "profile": "default",
  "date": "2026-11-25",
  "generated_at": "2026-11-25T10:16:04-05:00",
  "positions": [
    {
      "symbol": "AAL",
      "qty": 22,
      "entry": 13.28,
      "stop": 13.14,
      "target": 13.56,
      "flat_by": "15:55",
      "risk_status": "PASS"
    }
  ]
}
```
- Prices are in the instrument's currency (USD for US stocks). The bot converts or validates as determined in **[VERIFY] 1**.
- Only picks with `risk_status == "PASS"` are managed.
- The bot ignores a plan whose `date` is not today (New York date) and alerts once.
- `schema_version` mismatch means refuse and alert.
- The plan's `stop`/`target` come from the same values already shown in the email (the exit-planner's stop and 2R target), so what is executed matches what was simulated.

---

## 5. Project structure

```
t212-daytrade-bot/
├── .env.example
├── config.example.json
├── requirements.txt      # requests, python-dotenv  (nothing else unless justified)
├── t212_client.py        # API wrapper: auth, rate limiting, safe retries
├── instruments.py        # cached instrument list, symbol -> T212 ticker mapping
├── exchange_clock.py     # exchange schedule, open/close, holidays, early closes
├── plan_loader.py        # load + validate the daily plan file
├── state.py              # persisted per-ticker state (JSON, atomic writes)
├── notifier.py           # SMTP email, heartbeat, daily summary
├── bot.py                # main loop and per-ticker state machine
├── flatten.py            # pre-close flatten routine
├── deploy/t212-bot.service
├── docs/api-notes.md     # discrepancies found vs this plan
├── tests/                # unit tests with a mocked API
└── README.md
```

---

## 6. Module specifications

### 6.1 `t212_client.py`
- Build the Basic auth header from key and secret. Base URL from `ENV`.
- **Per-endpoint rate limiter** honouring the documented limits (e.g. at least 2 s between stop POSTs, 1 s between positions GETs). Also read `x-ratelimit-*` headers; on `429` or `remaining == 0`, sleep until `x-ratelimit-reset`.
- **Retry policy**
  - GET requests: retry with backoff on 5xx, timeouts and connection errors (max 3).
  - **POST/DELETE order requests: never blind-retry.** On timeout, 5xx or any ambiguous result, raise `AmbiguousOrderResult`. The caller must re-fetch `GET /equity/orders` and positions to learn the true state before sending anything again.
- Typed methods: `get_positions()`, `get_orders()`, `get_order(id)`, `place_stop_sell(ticker, qty, stop_price, time_validity)`, `place_market_sell(ticker, qty)`, `cancel_order(id)`, `get_instruments()`, `get_exchanges()`, `get_account_summary()`.
- Methods that send orders accept the dry-run flag: in dry-run they log the full request body and return a synthetic response, never touching the network.
- Never log the key, secret or Authorization header.

### 6.2 `instruments.py`
- Load instruments at startup; cache to `state_dir/instruments.json`; refresh at most daily (limit is 1 req / 50 s).
- `resolve(symbol) -> ticker or None`. Unresolvable plan entries are skipped, logged, and included in the daily email as "not tradable on Trading 212".
- Expose min quantity / step size if the API provides it **[VERIFY] 7**.

### 6.3 `exchange_clock.py`
- From the exchanges metadata, determine whether the exchange is open today, the actual close time (including early closes) and holidays.
- `flatten_time = min(plan.flat_by, close - flatten_minutes_before_close)` in exchange time.
- If the schedule is unavailable, fall back to 09:30 to 16:00 New York on weekdays, **log a warning**, and never run on a known holiday.

### 6.4 `plan_loader.py` and `state.py`
- Validate every field (types, positive numbers, `stop < entry < target` for longs, `qty > 0`).
- State file per day: for each ticker, current state, stop order id, last-seen quantity, timestamps, flags such as `flatten_done`. Atomic writes. On restart, **reconcile state against the live API**: the API is the source of truth, the state file only remembers intent.

### 6.5 `notifier.py`
- Plain-text emails via `smtplib` (SSL, port 465) using the `SMTP_*` env vars.
- Events: bot started, stop placed, take-profit executed, flatten complete, circuit breaker tripped, any error, unrecoverable state, daily summary. Rate-limit duplicate error emails (max one per distinct error per 30 minutes).
- Heartbeat: one email at start of session; also alert if the bot process restarts mid-session.

---

## 7. Core logic (`bot.py`)

The process runs continuously, idles outside the trading day, and acts only inside the session.

### 7.1 Per-ticker states
`PLANNED` -> `PROTECTED` -> (`TAKING_PROFIT` -> `CLOSED`) or (`FLATTENING` -> `CLOSED`)
Also: `STOPPED_OUT` (stop order filled), `SKIPPED` (not tradable / invalid), `ERROR` (needs human; alert and stop acting on this ticker).

### 7.2 Main loop (every `poll_interval_seconds`, at most one position fetch per second)
1. If the `STOP` kill-switch file exists: do not place or cancel anything, alert once, keep logging. If `FLATTEN_NOW` file exists: run the flatten routine now.
2. If the exchange is closed or the plan is missing/invalid: sleep.
3. Fetch positions and active orders. Build a map of **planned tickers only**. Any other position is logged as "unmanaged, ignored".
4. For each planned ticker **with an open position**, using the quantity **actually held** (handles partial fills):
   - **Protection.** If no active sell stop exists: place one at the plan's `stop` for `-held_qty` with `stop_time_validity`.
     - If current price is already at or below the stop, do **not** place a stop (it may be rejected or fill unpredictably): send a market sell instead and mark `STOPPED_OUT`.
     - If a stop exists but its quantity differs from the held quantity: cancel it, confirm it is gone, then place a correct one.
     - Before any stop POST, check the orders list for an existing matching stop (duplicate protection).
   - **Take profit.** If current price >= plan `target`:
     1. Cancel the stop order. **Confirm** it is gone (poll `GET /equity/orders`, up to ~10 s). If the stop already filled, the position is closed: skip the sell and mark `STOPPED_OUT`.
     2. Re-fetch positions to get the real held quantity.
     3. Send a market sell for `-held_qty`.
     4. Poll until the position is gone. If the market sell is rejected or the result is ambiguous, immediately re-place the stop (protection must never be left off) and alert.
   - Log every decision with the prices used.
5. For planned tickers with **no** position: do nothing (the entry has not happened, or it has already closed).
6. **Daily loss circuit breaker:** if the estimated loss across managed positions (realised plus unrealised) reaches `max_daily_loss`, run flatten, then halt for the day and alert.

### 7.3 Flatten routine (`flatten.py`, runs at `flatten_time`)
1. Set `FLATTENING`; stop placing new stops.
2. Cancel active orders **for planned tickers only**; confirm each is gone (poll).
3. Re-fetch positions; send a market sell `-held_qty` for each planned ticker still held. Respect the per-endpoint rate limits (space the requests).
4. Verify: poll until planned positions are zero. Retry failed sells up to 3 times. If any position remains, send a **high-priority alert email** (subject starts with `URGENT`).
5. Write the end-of-day summary (positions, exits, approximate P&L, anything unmanaged or skipped), email it, and reset state for the next session.

---

## 8. Edge cases the agent must handle

- API down, timeouts, 401/403 (bad key or scope), 429, 5xx. Backoff, alert, and keep protection in mind: a failing bot leaves server-side stops in place, which is the point of the design.
- **Ambiguous order result** after a timeout: reconcile from the API before any retry.
- Partial fills on entry or on the stop; quantity changes between polls.
- A stop that triggers while the bot is mid-cancel (cancel "not guaranteed" if filling).
- Halted stocks, no price available, zero or stale price: skip the ticker for that cycle and alert if persistent.
- Plan arrives late (after entry): protect on the next poll.
- Bot restart mid-session: reconcile from API and state, never assume.
- Market holidays and early closes; clock changes (US and UK switch on different dates, so never hard-code a UK time).
- Price/currency mismatch (see **[VERIFY] 1**): if values look inconsistent (e.g. stop above current price by an implausible factor), refuse to place the order and alert.
- Maximum 50 pending orders per ticker.
- Tickers or quantities the API rejects: log the response, mark `ERROR`, alert.

---

## 9. Safety guardrails

- `dry_run` is true by default. Live orders require **all three**: `ENV=live`, `ALLOW_LIVE=true`, and the `--live` command-line flag.
- Only tickers in today's validated plan may ever be touched.
- Hard caps: `max_positions`, `max_order_value`, maximum quantity per order, no BUY orders anywhere in the code (add a unit test that asserts no positive-quantity order can be sent).
- `STOP` and `FLATTEN_NOW` kill-switch files checked every loop.
- Circuit breaker on daily loss (section 7.2).
- No secrets in logs, emails or the repo. API key scopes limited to what is needed (read account/positions/orders and execute orders). Restrict the key to the Pi's IP address in the Trading 212 settings. Separate demo and live keys; the live key is created only at the live phase.
- Log all requests and responses (without secrets) to a rotating file, with timestamps.

---

## 10. Deployment (Raspberry Pi)

`deploy/t212-bot.service`:
```
[Unit]
Description=Trading 212 day-trade exit manager
After=network-online.target
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=~/t212-daytrade-bot
EnvironmentFile=~/t212-daytrade-bot/.env
ExecStart=~/t212-daytrade-bot/.venv/bin/python bot.py --profile default
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```
- Install with `sudo cp` to `/etc/systemd/system/`, then `systemctl enable --now t212-bot`. Logs via `journalctl -u t212-bot` plus the rotating `trades.log`.
- The README must document setup, key creation and scopes, the dry-run workflow, the kill switches, and how to read the logs.

---

## 11. Phases, tests and acceptance gates

**Phase 0: API discovery (no trading logic).** A script that authenticates against demo and prints account summary, positions, orders, instruments lookup for a few tickers, and the exchange schedule. Resolve every **[VERIFY]** item and record answers in `docs/api-notes.md`. *Gate: all verify items answered, currency handling decided.*

**Phase 1: Unit tests with a mocked API.** Cover: auth header, rate limiting, 429 handling, no-retry on order POST, duplicate-stop prevention, partial fills, take-profit sequencing (including "stop filled during cancel"), flatten verification, plan validation, holiday/early-close handling, and "no BUY orders possible". *Gate: tests pass.*

**Phase 2: Dry-run on demo, read-only.** Run through a full session next to manual trades. Logs must show the orders it *would* send, matching expectations. *Gate: several days of correct decisions.*

**Phase 3: Live orders on the demo account.** Start with one tiny position. Verify stop placement within a poll cycle, take-profit, flatten, emails, restart reconciliation (kill and restart the service mid-trade), and the kill switches. Deliberately test: API unreachable, manual cancel of a stop in the app, partial fill, an unmanaged position present. *Gate: several weeks of clean logs, no unexplained orders.*

**Phase 4 (optional): live account with a small test pot.** Separate live key and IP restriction, one position at a time, entries still placed by hand. Review costs (including any currency conversion fee on non-GBP stocks) against typical gains before deciding it is worthwhile.

---

## 12. Later ideas (not for v1)

- Automated entries with explicit human approval per trade (e.g. an emailed confirmation), consistent with the human-in-the-loop design of the scanner tool.
- End-of-day journal: compare planned vs actual exits and feed the results back into the weekly scorecard.
- Additional profiles (different recipients, limits and API keys), one instance each.

*This software places or cancels real orders when live. It is not financial advice, and day trading frequently loses money.*
