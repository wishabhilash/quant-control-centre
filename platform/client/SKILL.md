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

feed = TickFeed(config)                    # finds config["data"]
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

# enter: an exposure-increasing order
res = b.enter(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_BUY,
                           quantity=1, product=PRODUCT_MARGIN))
print(res.order_id, res.status, res.filled_qty, res.traded_price)
print(res.tag_id)   # the attribution id the platform stamped (read-only)

# exit: a closing order — no margin gate
b.exit(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_SELL,
                    quantity=1, product=PRODUCT_MARGIN))
```

- `enter` = exposure-increasing (the allocator gates it on margin).
- `exit` = closing (the reserve is already held; it is released on fill).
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
| `instrument_id`, `exchange_segment` | optional overrides — leave empty |

## 4. Errors — loud by design

| error | meaning | what to do |
|---|---|---|
| `TickStaleError` | the feed died or went quiet | stop; do not trade |
| `InstrumentsError` | unknown symbol / master not staged | fix the symbol; redeploy |
| `BrokerError` | the broker refused (real code + message) | surface it; do not retry blindly |

Never wrap these in a bare `except: pass`. A strategy that cannot see the
market or the broker must fail visibly.

## 5. Scheduling and runs

- Schedules are cron expressions (5- or 6-field, timezone per schedule,
  default `Asia/Kolkata`). The schedule's `command` becomes `main.py` args:
  `--slot 0920` → `config["slot"] == "0920"`.
- A live tick strategy runs all day — raise the run timeout for that shape and
  stop it with **halt** (Logs tab), never by waiting for the session to end.
- The kill switch (`config["kill_switch"]`) blocks new orders; check it before
  entering.

## 6. A complete example (BTST-shaped)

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

## 7. Checklist before deploying

- [ ] `main.py` calls `run(load_config())` under `__main__`.
- [ ] Symbols are Fyers notation; no broker ids anywhere.
- [ ] No tokens, no direct broker calls, no sockets.
- [ ] Stale-feed and broker errors are allowed to surface.
- [ ] The strategy works with `DRY_RUN`-style parameters before real money.
