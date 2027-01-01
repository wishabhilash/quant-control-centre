# quant-client — strategy skill

How to write a strategy for the Quant Control Centre using the bundled
`quant_client` library. The platform installs it into every strategy venv on
deploy — never list it in your `requirements.txt`, never import a broker SDK.

> **Golden rules**
> - Never hard-code a broker token — the platform injects fresh ones into the
>   runtime config on every launch.
> - Never call a broker REST API or open a broker socket yourself — use
>   `quant_client` (tick feed + broker session). Direct calls bypass
>   attribution, margin checks and the kill switch.
> - Never trade on a stale feed — `TickFeed.stream(max_age=N)` raises
>   `TickStaleError`; let it.

---

## 1. The strategy skeleton

Every strategy is a project with a `main.py` (the fixed entry point) exposing
`run(config)`. The starter template's `load_config()` merges, in order:

1. the Configuration-tab parameters,
2. the platform's runtime config (`QUANT_RUNTIME_CONFIG`): `strategy_id`,
   `brokers` (daily-refreshed access tokens), `data` (tick gateway),
   `notifications` (the owner's saved Telegram settings),
3. the schedule's arguments (`--key value` → `config["key"]`).

```python
def run(config):
    # config["strategy_id"]  -> "STR-005" (injected; used for attribution)
    # config["brokers"]      -> {"dhan": {"client_id": ..., "access_token": ...}}
    # config["data"]         -> tick gateway (Redis channel + url)
    ...

if __name__ == "__main__":
    run(load_config())
```

## 2. Market data — `TickFeed`

One account's live feed. The platform owns the broker socket; you consume a
local Redis channel. `ensure()` is idempotent and claims the symbols under
your strategy id (the dashboard shows the provenance).

```python
from quant_client import TickFeed, TickStaleError

feed = TickFeed(config)                    # finds config["data"] (single gateway)
# several gateways? TickFeed(config, broker="fyers")
feed.ensure(["NSE:SBIN-EQ", "NSE:RELIANCE26DECFUT"])
try:
    for tick in feed.stream(max_age=10):   # raises when the feed dies
        ltp = tick["ltp"]
        ...
finally:
    feed.unsubscribe(["NSE:SBIN-EQ"])      # releases YOUR claims only
```

- `stream(max_age=N)` is staleness-enforced: a tick older than N seconds, or a
  liveness gap, raises `TickStaleError`. Never catch-and-continue.
- Claims are a registry: two strategies can share a symbol; the socket drops it
  only when the last claim goes. Use the context manager or `unsubscribe` so
  your claims die with the run.
- `feed.quote(symbol, timeout=45)` is the one-shot LTP: it ensures the
  symbol, waits for its tick (bounded), then falls back to the broker's REST
  quote API — the whole pattern, once. Loud when both fail.

## 3. Trading — `Broker`

```python
from quant_client import Broker
from quant_client.brokers import (OrderRequest, SIDE_BUY, SIDE_SELL,
                                  PRODUCT_CNC, PRODUCT_INTRADAY,
                                  ORDER_TYPE_MARKET, ORDER_TYPE_LIMIT)

b = Broker("dhan", config)     # loud: unknown broker / not connected
```

### Symbols — one notation

Use **Fyers notation** everywhere: `NSE:SBIN-EQ`, `NSE:RELIANCE26DECFUT`,
`BSE:...`, `MCX:...`. The client translates to the broker's native id from the
platform's staged symbol master — you never supply a `securityId`.

### The three verbs

```python
# price it first (the broker's own margin calculator)
m = b.margin(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_BUY,
                          quantity=1, product=PRODUCT_MARGIN))
print(m["totalMargin"], m["spanMargin"], m["exposureMargin"])

# enter: an exposure-increasing order. By default the session WAITS for the
# terminal state (polling with backoff) and books the actual fill — partial
# fills included. fallback_to_market converts a resting remainder to MARKET.
res = b.enter(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_BUY,
                           quantity=1, product=PRODUCT_MARGIN),
              wait=True, timeout=30, fallback_to_market=True)
print(res.order_id, res.status, res.filled_qty, res.traded_price)
print(res.tag_id)   # the attribution id the platform stamped (read-only)

# exit: a closing order — no margin gate
b.exit(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_SELL,
                    quantity=1, product=PRODUCT_MARGIN))
```

- `enter` = exposure-increasing (the allocator gates it on margin).
- `exit` = closing (the reserve is already held; it is released on fill).
- `wait=True` (default) polls the order to a terminal state — the DFA books
  the real fill, not just an instantly-traded order. `wait=False` returns the
  placement status immediately (fire-and-forget).
- Every order is stamped with a unique `correlationId`
  (`STR-005-20261211-0001`) — the platform's attribution key. You never
  supply or manage it.
- Reads: `b.available_balance()`, `b.get_positions()`, `b.get_order(order_id)`.

### OrderRequest fields

| field | meaning |
|---|---|
| `symbol` | platform notation (required) |
| `side` | `SIDE_BUY` / `SIDE_SELL` |
| `quantity` | int > 0 |
| `order_type` | `ORDER_TYPE_MARKET` (default) / `ORDER_TYPE_LIMIT` |
| `price` | LIMIT price (required for LIMIT) |
| `product` | `PRODUCT_CNC` / `PRODUCT_INTRADAY` / `PRODUCT_MARGIN` |
| `validity` | `DAY` (default) / `IOC` |
| — | (no broker ids: the clients translate `symbol` themselves) |

## 4. The virtual sub-account (DFA)

Every strategy carries an **allocation** (₹) — its own slice of the broker
account, set in the Configuration tab. The platform injects it as
`config["allocation"]`; the broker session enforces it automatically:

- `b.enter(...)` is **gated**: the broker's margin verdict for the order must
  fit `b.available()` (allocation − open reserves). A breach raises
  `AllocationExceeded` — the order never reaches the broker.
- `b.exit(...)` is **not gated**: the reserve is already held; on fill it is
  released and the realized P&L folded into the passbook.
- The passbook (`dfa_state.json`, a runtime file in your strategy directory)
  persists across runs — a later slot sees the earlier slot's positions.
- `b.available()` returns what you may still commit; size your orders with it.

```python
from quant_client import AllocationExceeded

try:
    b.enter(req)
except AllocationExceeded as exc:
    print("not enough allocation:", exc)   # carries the numbers
```

Without an allocation the session is a plain broker client (no gate) — but
the platform refuses to arm schedules for an unallocated strategy, so in
practice every running strategy has one.

## 5. Errors — loud by design

| error | meaning | what to do |
|---|---|---|
| `TickStaleError` | the feed died or went quiet | stop; do not trade |
| `InstrumentsError` | unknown symbol / master not staged | fix the symbol; redeploy |
| `BrokerError` | the broker refused (real code + message) | surface it; do not retry blindly |

Never wrap these in a bare `except: pass`. A strategy that cannot see the
market or the broker must fail visibly.

## 6. Market data — `Data`

History and quotes come from the broker's own data API, behind one interface
(the data broker need not be the order broker — BTST reads Fyers history and
trades on Dhan):

```python
from quant_client import Data

data = Data("fyers", config)          # loud: unknown / not connected
candles = data.history("NSE:SBIN-EQ", "5", "2026-12-01", "2026-12-11")
# -> [[ts_epoch, open, high, low, close, volume], ...]
q = data.quote("NSE:SBIN-EQ")         # -> {"symbol", "ltp", "raw"}
```

- Candles are plain lists (no pandas in the lib — convert in the strategy).
- `history()` paginates internally (brokers cap per-request ranges) — ask for
  the whole range, get the whole range.
- Symbols are platform notation; each client translates (Dhan resolves the
  securityId from the staged master).
- A failed call raises `DataError` with the broker's real message — never an
  empty frame that looks like "no data".
- `instruments.futures_contract("RELIANCE")` resolves a base underlying to
  its nearest active futures contract (rollover-aware) — `futures_contracts([...])`
  for a universe.

## 7. The paper broker

Paper trading is a **real broker on the platform**: the books (cash,
positions, order book, tradebook) live in S3, fills are priced from the
platform's tick snapshot, charges are computed at fill time, and every order
is attributed by the session's tag. The strategy side is identical to live —
`Broker("paper", config)` speaks the platform's paper API (the runner injects
`config["paper"] = {url, token}`).

- Switch venues from the Configuration tab (order broker: paper ↔ dhan).
- The DFA gates and sizes exactly as it does live; the daily reconcile folds
  the paper tradebook's exact charges.
- Paper results are per account (the paper broker's books), not per strategy —
  the per-strategy view comes from the tag attribution.

## 8. Strategy state — `StateStore`

Keep your own logic state (the active trade, today's candidates) in a runtime
file — never in S3, never a database:

```python
from quant_client import StateStore

state = StateStore("trade_state.json")
data = state.load({"active_trade": None})   # default when absent
data["active_trade"] = {...}
state.save(data)                            # atomic (temp + replace)
universe = state.load_json("underlying_universe.json", [])
```

The file lives next to the runtime config (the strategy's own directory); it
survives deploys and is visible in the dashboard's runtime files. The DFA
passbook (`dfa_state.json`) is separate and platform-managed — never write it.

## 9. Telegram notifications — `notify`

One call, styled Markdown to the strategy owner's phone:

```python
from quant_client import notify

notify("*NATURALGAS* gap entry: BUY 5 @ 250.0 (+2.1% gap)")
notify("supertrend flip — exiting at 255.0 (+2.0%)")
```

- Credential resolution, quietest-first: `configure_notify()` → the runtime
  config's `notifications` section (**the owner's saved Telegram settings**,
  injected at launch from Settings → Notifications) → the environment
  (`TELEGRAM_TOKEN` / `TELEGRAM_CHAT_ID`). Nothing anywhere → skipped
  (`False`), quietly.
- Returns `True` when dispatched. Failures (bad token, network down) are
  **silent** — no log lines, never raised — **never gate an order on
  `notify()`'s return**; it is best-effort by design.
- The owner saves their token/chat_id once (dashboard: Settings →
  Notifications), and a test button there proves the wiring.
- A strategy with its own bot can pin credentials explicitly, once at
  startup: `configure_notify(token, chat_id)` — it outranks the injected
  settings.

## 10. Scheduling and runs

- Schedules are cron expressions (5- or 6-field, timezone per schedule,
  default `Asia/Kolkata`). The schedule's `command` becomes `main.py` args:
  `--slot 0920` → `config["slot"] == "0920"`.
- A live tick strategy runs all day — raise the run timeout for that shape and
  stop it with **halt** (Logs tab), never by waiting for the session to end.
- The kill switch (`config["kill_switch"]`) blocks new orders; check it before
  entering.

## 11. A complete example (BTST-shaped)

```python
def run(config):
    from quant_client import Broker, TickFeed
    from quant_client.brokers import (OrderRequest, SIDE_BUY, SIDE_SELL,
                                      PRODUCT_MARGIN)

    b = Broker("dhan", config)
    slot = str(config.get("slot", ""))
    symbol = config.get("SYMBOL", "NSE:RELIANCE26DECFUT")

    if slot == "1515":                       # entry: buy, hold overnight
        if config.get("kill_switch"):
            print("kill switch active — no entry")
            return
        req = OrderRequest(symbol=symbol, side=SIDE_BUY, quantity=1,
                           product=PRODUCT_MARGIN)
        print("margin:", b.margin(req)["totalMargin"])
        res = b.enter(req)
        print("entered:", res.order_id, res.status, res.tag_id)

    elif slot == "0920":                     # exit: sell what is held
        res = b.exit(OrderRequest(symbol=symbol, side=SIDE_SELL, quantity=1,
                                  product=PRODUCT_MARGIN))
        print("exited:", res.order_id, res.status)
```

## 12. Checklist before deploying

- [ ] `main.py` calls `run(load_config())` under `__main__`.
- [ ] Symbols are Fyers notation; no broker ids anywhere.
- [ ] No tokens, no direct broker calls, no sockets.
- [ ] Stale-feed and broker errors are allowed to surface.
- [ ] The strategy works with `DRY_RUN`-style parameters before real money.
- [ ] The allocation is set (Configuration tab) — schedules cannot arm without it.
- [ ] Want Telegram alerts? `from quant_client import notify` — the owner saves their token in Settings → Notifications.
