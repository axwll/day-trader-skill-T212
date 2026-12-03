# Trading 212 API notes (plan v2 vs the OpenAPI file)

Source: `https://docs.trading212.com/_bundle/api.yaml` (OpenAPI 3.0.1, "Trading 212 Public API" v0, status Beta), read 2026-11-24.
The OpenAPI file wins where it disagrees with the plan.

## Discrepancies with the plan

| # | Plan says | OpenAPI says | What the code does |
|---|-----------|--------------|--------------------|
| 1 | `GET /equity/orders` limit 1 req / 1 s | **1 req / 5 s** | Limiter spaces order-list GETs 5 s apart. To confirm a cancel the bot polls `GET /equity/orders/{id}` (1 req / 1 s) instead. |
| 2 | Market order rate limit unknown | **50 req / 1 min** | 1.2 s spacing. |
| 3 | `DELETE /equity/orders/{id}` limit not given | **50 req / 1 min** | 1.2 s spacing. A 404 means the order is already gone. |
| 4 | Position fields to verify | `instrument.ticker` (nested, no top-level `ticker`), `quantity`, `quantityAvailableForTrading`, `quantityInPies`, `averagePricePaid`, `currentPrice`, `createdAt`, `walletImpact{currency, currentValue, totalCost, unrealizedProfitLoss, fxImpact}` | Ticker read from `instrument.ticker`. |
| 5 | Currency of position prices | `averagePricePaid` and `currentPrice` are **in instrument currency** (USD for US stocks). `walletImpact.*` is in account currency. | Plan prices (USD) are compared directly with `currentPrice`. The daily-loss circuit breaker uses `walletImpact.unrealizedProfitLoss` (account currency, probably GBP). |
| 6 | Order fields | `id`, `ticker`, `instrument{ticker,currency,...}`, `type` (LIMIT/STOP/MARKET/STOP_LIMIT), `side` (BUY/SELL), `quantity`, `filledQuantity`, `stopPrice`, `limitPrice`, `status`, **`timeInForce`** (the request field is `timeValidity`), `initiatedFrom`, `extendedHours`, `currency`, `createdAt` | A stop sell = `type == "STOP"` and (`side == "SELL"` or quantity < 0). |
| 7 | `GET /equity/orders` returns active orders | Confirmed: "not yet filled, cancelled, or expired". `GET /orders/{id}` is "a single **pending** order", so a filled or cancelled order probably returns 404. | 404 on the by-id GET is treated as "gone". |
| 8 | `MarketRequest` body | `ticker`, `quantity`, `extendedHours` (default false) | Bot sends `extendedHours: false`. A market order sent while the market is closed is **queued for the next open**, so the bot never sends one outside the session. |
| 9 | `StopRequest` body | `ticker`, `quantity`, `stopPrice`, `timeValidity` | As the plan. |
| 10 | Instruments: step size for fractional quantities | Not in the schema. `TradableInstrument` has `ticker`, `shortName`, `name`, `isin`, `currencyCode`, `type`, `maxOpenQuantity`, `extendedHours`, `workingScheduleId`, `addedOn`. | The bot sells the exact `quantity` the API reports, so it never needs to round. |
| 11 | Exchange schedule | `GET /equity/metadata/exchanges` -> `[{id, name, workingSchedules:[{id, timeEvents:[{date, type}]}]}]`, type is OPEN, CLOSE, BREAK_START, BREAK_END, PRE_MARKET_OPEN, AFTER_HOURS_OPEN, AFTER_HOURS_CLOSE, OVERNIGHT_OPEN. Instruments point at a schedule with `workingScheduleId`. | `exchange_clock.py` takes today's OPEN and CLOSE from the schedule of SPY/AAPL. Falls back to 09:30-16:00 NY plus a hard-coded NYSE holiday list. |
| 11b | (found on demo 2026-11-24) | Schedule id 71 (US stocks) has **no `CLOSE` events**. A trading day is `PRE_MARKET_OPEN` 09:00Z, `OPEN` 14:30Z, `AFTER_HOURS_OPEN` 21:00Z, `OVERNIGHT_OPEN` 01:00Z. Fridays end with `AFTER_HOURS_CLOSE`. Holidays have no `OPEN`. The list includes **past** days (it started 2026-11-09). | The close is the first `AFTER_HOURS_OPEN` (or `CLOSE`) after today's `OPEN`. If T212 shows no session on a day the NYSE calendar says is open, the bot trusts T212, stays idle and emails once. |
| 11c | (found on demo 2026-11-24) | **SPY is not on Trading 212**: no `SPY_US_EQ`. | The schedule is taken from AAPL (`workingScheduleId` 71). |
| 12 | Auth | HTTP Basic (key:secret). The legacy `Authorization: <key>` header also exists. | Basic only. |
| 13 | Scopes | Errors name the scopes `account`, `metadata`, `portfolio` (positions), `orders:read`, `orders:execute`. | Listed in `.env.example` / README. |
| 14 | `requests` + `python-dotenv` | (not an API point) | **Standard library only** (`urllib` and a 20-line `.env` reader), so the Pi needs no venv or pip, like the rest of this repo. The systemd unit uses `/usr/bin/python3`. |
| 15 | `ENV=demo` in `.env` | (not an API point) | Named **`T212_ENV`** (`ENV` is too generic and also accepted as a fallback). |
| 16 | Install dir `~/t212-daytrade-bot` | (not an API point) | The bot lives in `<deploy dir>/t212-bot` (deployed with the rest of this repo). State and logs go to `~/t212-bot-state/<profile>`, outside the deploy folder, so a deploy can never overwrite them. |
| 17 | `.env` example with inline `# comments` | systemd `EnvironmentFile` does not strip inline comments | `.env.example` keeps comments on their own lines. |

## Account facts (demo, 2026-11-24)

- Account currency **GBP**. The account summary has `cash{availableToTrade, inPies, reservedForOrders}`, `investments{currentValue, realizedProfitLoss, totalCost, unrealizedProfitLoss}` and `totalValue`.
- Not yet checked, because there were no open positions when `discover.py` ran: the position fields, `createdAt`, and whether shares are reserved. Run `discover.py --probe-stop <TICKER>` while you hold 1 share.

## [VERIFY] items: status

Items that need the real demo account are still **open**. Run `python3 t212-bot/discover.py` (read-only) and `--probe-stop` on the Pi, then fill in the answers.

1. **Currency of `stopPrice`: ANSWERED, it is USD (instrument currency), confirmed by the user on demo 2026-11-24.** No FX conversion is needed: the bot sends the plan's USD stop price as-is. Original note: The OpenAPI file says orders "can be executed only in the **main account currency**". It does not say which currency `stopPrice` is in. Positions report `currentPrice` in instrument currency (USD). The bot sends the plan's USD stop price. **Prove it on demo:** run `discover.py --probe-stop <TICKER>` and check that the stop shows in the app at the USD price, not at a GBP-converted price. If the API wants GBP, `place_stop_sell` needs an FX conversion and this table must be updated before any live use.
   Answer: **USD.**
2. **Stop sell identification:** from the schema, `type == "STOP"` and `side == "SELL"`. Confirm with the probe output. Answer: _\_\_\_\__
3. **Does a pending sell reserve shares?** The schema has `quantityAvailableForTrading`, which suggests yes. The probe tries a second stop for the same shares. Answer: _\_\_\_\__
4. **`DAY` expiry:** the docs say it expires at midnight in the exchange's time zone. `extendedHours` is a request field for market orders only. The bot flattens before the close, so DAY expiry never matters for it. Answer (demo): _\_\_\_\__
5. **Rate limits:** answered from the OpenAPI file (see table rows 1-3).
6. **Ticker format:** `instruments.resolve()` tries `<SYM>_US_EQ`, then the symbol without `-` or with `.`, then a unique `shortName` match in USD. Answer (demo, 2026-11-24): **confirmed `AAL_US_EQ` and `AAPL_US_EQ`**, with `shortName` equal to the plain symbol and `currencyCode` USD. CVS, F and KR resolved in the live run. **SPY and BRK-B did not resolve**: SPY isn't offered, and BRK-B's T212 ticker is still unknown. Find it with `grep -o '"ticker": "BRK[^"]*"' ~/t212-bot-state/default/instruments.json`. Class-share symbols (with `-`) may be reported as "not tradable" until that's checked.
7. **Fractional step sizes:** not exposed (only `maxOpenQuantity`). The bot sells exactly the quantity held. Answer: _\_\_\_\__
8. **`createdAt` on positions** (bot addition): the bot refuses to manage a position whose `createdAt` is before today, so an old holding in the same stock is never sold by mistake. Confirm the field means "position opened at". Answer: _\_\_\_\__
9. **Currency conversion fee** (added 2026-12-03): the app's order screen shows an "FX Fee" of **0.15% of the order value** on each conversion, charged on the buy and on the sell. The bot estimates fees as 0.15% x (`walletImpact.totalCost` + `currentValue`). Still open: does `unrealizedProfitLoss` already include the buy-side fee? If so, the summary counts that fee twice (it overstates fees by about 0.15% of the buy). Check one closed trade against the Trading 212 statement. Answer: _\_\_\_\__
10. **Currency of `limitPrice`** (added for automatic entries, v3): the bot sends the plan's USD entry plus 0.2% as `limitPrice`, as it does for `stopPrice`. If Trading 212 read it as GBP, the limit would sit about 25% above the market and stop capping the price paid. **Prove it on demo before `entry_mode: "live"`:** `python3 discover.py --probe-limit <TICKER> --price <current USD price>` places a 1-share limit buy at half the price, waits while you look at it in the app, then cancels it. Also note the `side` and `filledQuantity` fields in the printed order. Answer: _\_\_\_\__
11. **Buy order fields** (v3): the bot reads `filledQuantity` on a pending buy and expects `GET /equity/orders/{id}` to return 404 once the order is filled or cancelled. Confirm from the probe output and the first live buy. Answer: _\_\_\_\__
