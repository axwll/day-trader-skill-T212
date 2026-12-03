# Coding Agent Implementation Plan (v3): Automated Entries for the Trading 212 Bot

Builds on v2 (`trading212-daytrade-bot-plan-v2.md`), which is implemented in `t212-bot/` and runs live on the **demo** account from 2026-11-25. v2 manages exits only. v3 adds **buying** the morning engine's picks, so that a planned trade runs end to end with nobody touching it:

**buy → stop → take profit at target → close out before the bell.**

## 0. Rules that do not change (read first)

1. **The planning engine decides every price.**
   - The entry, stop and target come from `trader_morning.py` (scanner → trader-entry → trader-exit → trader-budget → trader-risk). The bot only carries them out.
   - **No trailing stops. No "letting winners run". No logic that moves a target or stop.** The goal is small, steady daily gains with a safe stop, and live trades must match what the engine simulated and emailed.
   - Improvements may only make the bot carry out those levels more faithfully.
2. **Everything in v2 stays as it is:** the exit state machine, the caps, kill switches, email rules (urgent alerts, errors and the summary, each once per day), hand-over when you cancel a stop, and the 30-day cleanup.
3. **Demo first.** Live account use still needs all of the v2 live latches. The choice to go live is the user's.
4. **Python 3.9, standard library only.** The Pi runs Python 3.9.2. No `match` statements and no `X | Y` type hints.
5. **When uncertain, do nothing and alert.** An entry that cannot be checked is skipped, never guessed.

---

## 1. Scope

**In scope (v3)**
- **Automatic limit buys:** at the engine's entry price, for picks the risk rules passed, from the daily plan.
- **Faster checks near the target:** check every 15 s once a held ticker is within 0.5% of its target, to catch brief touches. The target itself does not change.
- **Separate switches** so that entries can be in log-only mode, live on demo, or off, independently of exits.
- **Costs in the summary:** an estimated currency-conversion cost line.

**Out of scope (v3)**
- Trailing stops or any change to exit prices (rule 0.1).
- Repeated intraday scans: the engine still runs once, at 10:16 NY. More scans are a later idea (section 12).
- Per-trade approval: decision D1 picks fully automatic for demo.
- Shorting, margin, options. Buying anything not in today's plan.

---

## 2. Decisions (set before building)

| # | Decision | Default in this plan | Alternatives |
|---|---|---|---|
| D1 | Fully automatic or approve each trade? | **Fully automatic**, with the caps in section 6 | Approve by email reply (IMAP polling) or a Telegram button. It adds delay, and breakouts move fast. |
| D2 | Order type | **Limit buy** at the entry plus a small buffer, DAY validity | Market buy. Rejected because the API has no price feed, so a limit caps the price paid. |
| D3 | When to buy | **As soon as the plan appears** (about 10:16 NY), inside the 09:45–15:30 entry window | Wait for confirmation from a fresh price. Not possible: no price endpoint. |
| D4 | Position size | **The plan's `qty`** (already sized by trader-budget in USD), checked against `max_order_value` and available cash | Re-size in GBP inside the bot. Rejected: the engine sizes. |
| D5 | How many entries a day | Phase B: **1**. Phase C: up to `max_positions` (3) | |

---

## 3. API facts used by v3 (from the OpenAPI file and `docs/api-notes.md`)

- **Placing the buy:** `POST /api/v0/equity/orders/limit` with body `ticker`, `quantity` (**positive** = buy), `limitPrice`, `timeValidity`. Rate limit 1 per 2 s. **Not idempotent.**
- **Currency:** orders execute only in the account's main currency (**GBP**). Prices are in instrument currency (USD); the user confirmed on demo that stop prices are in USD. **[VERIFY]** `limitPrice` is also in USD: place one tiny limit buy far below the market on demo, check it in the app, then cancel it.
- **No quote or price endpoint.** The only live price is `currentPrice` on positions you already hold. The bot cannot see a price before buying.
- **Cash:** `GET /equity/account/summary` → `cash.availableToTrade` in GBP (1 per 5 s). There is no FX-rate endpoint.
- **Fill status:**
  - `GET /equity/orders/{id}` while the order is pending (404 once it's gone).
  - `filledQuantity` on the order.
  - The position appearing in `GET /equity/positions`.
- **[VERIFY] `createdAt` on positions** means "opened at" (v2's guard against positions opened before today relies on this). A same-day automated buy must pass that guard.

---

## 4. Plan-file contract v2 (morning job → bot)

`trader_morning.py` writes `schema_version: 2`. The bot accepts **1** (exits only, never buys) and **2**.

```json
{
  "schema_version": 2,
  "profile": "default",
  "date": "2026-11-26",
  "generated_at": "2026-11-26T10:16:04-05:00",
  "positions": [
    {
      "symbol": "KR",
      "qty": 4,
      "entry": 70.10,
      "stop": 67.93,
      "target": 70.36,
      "flat_by": "15:55",
      "risk_status": "PASS",
      "level": 70.05,
      "triggered_at": "10:02",
      "minutes_since": 14,
      "vs_level_pct": 0.3,
      "buy": true
    }
  ]
}
```

- `level` is the breakout level (the opening-range high, from trader-entry's `opening_range.high` or `level`).
- `triggered_at`, `minutes_since` and `vs_level_pct` come from the trader-entry result the morning job already reads (`r["trigger"]`, `r["minutes_since"]`, `r["last"]["vs_level_pct"]`).
- `buy` is true only for picks the morning job would email as fresh. The **morning job decides**; the bot never buys a pick marked `buy: false`.
- `--test` runs keep writing to the report folder only (v2 behaviour), so test picks are never bought.

---

## 5. New and changed modules

```
t212-bot/
├── entry_orders.py   # NEW: the only code that can buy. BuyClient + entry state machine
├── bot.py            # CHANGED: calls entries once a plan loads; near-target fast checks
├── plan_loader.py    # CHANGED: accept schema 1 and 2; validate the new fields
├── flatten.py        # CHANGED: cancel pending BUY orders first; summary shows entries + cost line
├── state.py          # CHANGED: entry states (section 7)
└── tests/test_entry.py   # NEW
```

### 5.1 `entry_orders.py`: the buy side, kept apart

- **`T212Client` stays sell-only.** Its "no buy method" test stays, unchanged.
- **`BuyClient(T212Client)`** adds a single method, `place_limit_buy(ticker, qty, limit_price, time_validity="DAY")`.
  - It refuses `qty <= 0`, `limit_price <= 0`, and any ticker not in today's validated plan with `buy: true`.
  - The rate limiter gets a `"limit"` endpoint at 1 per 2 s.
- **A `BuyClient` is only constructed when** `entry_mode` is `"live"` **and** `AUTO_ENTRY=true` in `.env`. Otherwise the bot holds no object that can buy.
- **In `"log"` mode**, entries run the full logic against a dry-run client and write `WOULD buy …` events.

### 5.2 Switches

| Setting | Where | Values |
|---|---|---|
| `entry_mode` | `config.json` | `"off"` (default), `"log"`, `"live"` |
| `AUTO_ENTRY` | `.env` | must be `true` for `"live"` |
| `NO_ENTRIES` file | state dir | stops new buys today, exits keep running |
| `STOP` file | state dir | stops everything (as in v2) |
| Live latches | as v2 | still needed for a live-account buy |

### 5.3 New `config.json` keys

```json
"entry_mode": "off",
"no_entries_before": "09:45",
"no_entries_after": "15:30",
"max_entry_age_minutes": 30,
"entry_limit_buffer_pct": 0.2,
"entry_fill_minutes": 10,
"max_entries_per_day": 1,
"fx_usd_to_gbp_max": 0.85,
"near_target_pct": 0.5,
"near_target_poll_seconds": 15
```

`no_entries_before` and `no_entries_after` should match `trader/config.json`.

---

## 6. Entry rules (all must pass, checked in this order)

1. `entry_mode` is not `"off"`. No `STOP` or `NO_ENTRIES` file. The circuit breaker has not tripped. The bot is not halted. Not flattening.
2. **The market is open** per the T212 schedule (v2 rules: idle if T212 says closed).
3. **Inside the entry window:** `no_entries_before` ≤ now NY < `no_entries_after`, and now < flatten time − 30 min.
4. **The plan entry is eligible:**
   - `risk_status == "PASS"` and `buy: true`;
   - schema 2 fields are valid, and `stop < level ≤ entry < target`;
   - the ticker resolves on T212.
5. **Fresh enough:** `minutes_since` plus the minutes since `generated_at` is at most `max_entry_age_minutes`.
6. **Not already bought or held:** no position in the ticker, no active order of any side for it, and no entry recorded for it today (the idempotency record, section 8).
7. **Caps:**
   - entries today < `max_entries_per_day`;
   - managed positions + pending entries < `max_positions`;
   - `qty × limit_price` ≤ `max_order_value` (USD);
   - `qty` ≤ `max_qty_per_order`.
8. **Cash:** `availableToTrade` (GBP) ≥ `qty × limit_price × fx_usd_to_gbp_max`. The setting is a deliberately high USD→GBP rate, so the check errs on the safe side. Trading 212's own rejection is still handled (section 8).
9. **Limit price:** `limit = round(entry × (1 + entry_limit_buffer_pct/100), 2)`. It must be **below the target** and above the stop, or skip.

If any check fails: record `ENTRY_SKIPPED` with the reason, put it in the summary, and **send no email** (skipping is normal). Only an unexpected failure is an error.

---

## 7. State machine additions

States run in this order, each leading to the next on success:

`PLANNED` → `ENTRY_PENDING` → `ENTRY_FILLED` → v2 `PROTECTED` → (`TAKING_PROFIT` | `FLATTENING`) → `CLOSED`

Other new states:
- `ENTRY_SKIPPED`: a rule in section 6 failed.
- `ENTRY_EXPIRED`: not filled within `entry_fill_minutes`; the bot cancelled it.
- `ENTRY_REJECTED`: Trading 212 rejected the order.
- `ENTRY_UNKNOWN`: the result was unclear and nothing showed up after reconciling (needs you).

**Fills:**
- **Partial fill, then expiry:** cancel the remainder and confirm it is gone. The shares already held go to v2 protection, sized to what is actually held (v2 already handles this).
- **Fill during the cancel:** handled like v2's "stop filled during cancel". Re-read positions and protect what is held.
- **Protection after a fill:** v2 already places the stop on its next check. For an automated entry, also run one check **immediately** on fill, so the time without a stop is seconds, not a whole interval.

**Your actions in the app:**
- **You cancel a pending buy:** the order is missing and the bot did not cancel it. Treat it as declined: `ENTRY_SKIPPED`, reason "cancelled by you". **Never re-buy.**
- **You cancel the stop after an automated fill:** v2's hand-over applies as it is.

---

## 8. Never buy twice

Order requests to the API are not idempotent, so a retry after a timeout could create a second buy.

- **Before** the POST, write `entry_attempt = {at, qty, limit}` to the day's state file with an atomic write and fsync. An entry attempt is made **at most once per ticker per day**, even across restarts.
- **Unclear result** (timeout, 5xx, 408 or 429 on the POST): **never resend.** Instead:
  - wait 30 s;
  - read the orders list and positions;
  - if a buy order for the ticker exists, go to `ENTRY_PENDING`;
  - if a position exists, go to `ENTRY_FILLED`;
  - otherwise re-check twice more, 30 s apart, then go to `ENTRY_UNKNOWN` and send **one URGENT** email: "check KR in the app; the bot will not retry".
- **Clear rejection** (400, or 403 for a missing scope): `ENTRY_REJECTED`, with **one ERROR email per day**. Keep the response body in the log.
- **On restart:** an `entry_attempt` without a known outcome is reconciled from the API before anything else happens.

---

## 9. Close-out and summary changes

- **Close-out cancels pending buys** for planned tickers **first**, confirms them, and only then cancels stops and sells (the v2 steps). A late buy can never fill after the close-out.
- **Entries stop at** `no_entries_after` (15:30) and at least 30 minutes before the flatten.
- **Summary additions:**
  - each ticker card shows the ENTRY row: "Bought 4 @ $70.12 (limit $70.24)", "Would buy…" in log mode, or the skip/expiry reason;
  - an estimated cost line: currency conversion of about **0.15% of each side's value** (buy and sell), in GBP. The rate is a setting (`fx_fee_pct: 0.15`), shown as an estimate.

---

## 10. Faster checks near the target (exits only, no price changes)

- After each check, if any held, managed ticker has `currentPrice ≥ target × (1 − near_target_pct/100)`, the next sleep is `near_target_poll_seconds` (15). Otherwise it is `poll_interval_seconds` (60).
- Rate-limit impact at 15 s: 8 calls/min, about 33% of the order-list limit (`docs/api-notes.md`), and only while near a target.

---

## 11. Tests (mocked API, in `tests/test_entry.py`)

**Switches and the no-buy rule**
- `entry_mode` off and log: no buy request is ever sent. Log mode writes `WOULD buy` events.
- `T212Client` still has no buy method (the v2 test stays). `BuyClient` only exists when `entry_mode == "live"` and `AUTO_ENTRY=true`.

**Each rule in section 6**
- One failing case per rule, in order. Includes `buy: false`, stale picks, outside the window, over a cap, short of cash, and a limit at or above the target.

**Never buying twice**
- A timeout on the buy POST, then "the order exists" → `ENTRY_PENDING`, still exactly one POST.
- A timeout, then nothing shows up after 3 checks → `ENTRY_UNKNOWN`, one URGENT email, no retry.
- A restart mid-attempt reconciles first and never re-sends.

**Fills**
- A fill gets a stop within the same check.
- A partial fill, then expiry: cancel the remainder, protect the held quantity.
- A fill during the expiry cancel.

**Your actions and the close-out**
- You cancel the pending buy → skipped, never retried.
- The close-out cancels a pending buy first, then sells the held position.
- Circuit breaker, `NO_ENTRIES` and `STOP` each block entries but not exits.

**Schema and faster checks**
- A schema 1 plan never buys. Schema 2 is validated.
- Near target, the interval switches to 15 s and back.

---

## 12. Phases and acceptance gates

**Phase 0: verify.**
- Prove `limitPrice` is in USD with one tiny far-from-market limit buy on demo, then cancel it.
- Prove `createdAt` on a same-day position is today.
- Prove a pending sell stop reserves shares, using `discover.py --probe-stop`.
- Record all three in `docs/api-notes.md`.
- *Gate:* all three answered.

**Phase A: log only on demo** (`entry_mode: "log"`).
- You keep buying by hand. The summary shows WOULD-buy lines next to your real trades.
- *Gate:* 5 trading days where every would-buy matches what you'd have bought (ticker, qty, limit) and every skip reason makes sense.

**Phase B: real buys on demo, 1 a day** (`entry_mode: "live"`, `max_entries_per_day: 1`).
- *Gate:* 10 trading days with:
  - no duplicate orders;
  - every fill protected within one check;
  - expiries cancelled cleanly;
  - the close-out flat every day.

**Phase C: up to `max_positions` on demo.**
- *Gate:* 4 weeks of clean logs. Review results after the estimated conversion costs.

**Phase D (optional): live account.**
- Separate live key with an IP restriction, the live latches, and a small test pot. **The user's decision**; nothing here is financial advice.

## 13. Later ideas (not v3)

- **Repeated intraday scans:** run the engine every 15 min until 11:30, so the bot can buy new fresh picks. This needs a scanner runtime check on the Pi and a plan-file append contract.
- **Approval mode (D1 alternative):** "reply YES to buy" via IMAP, or a Telegram button, with a short expiry.
- **End-of-day journal:** compare planned against actual entries and exits, and feed that into the weekly scorecard.

*This software places real orders when live. Not financial advice. Day trading frequently loses money.*
