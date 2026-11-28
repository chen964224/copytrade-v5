# copytrade-v5

A small, safety-first **copy-trading execution engine** for US equity options.

This repo deliberately contains **no trading strategy**. It gives you:

* a broker boundary (Futu OpenD via a local trade daemon, or a paper broker),
* idempotent order execution (durable claim per order, restart-safe),
* a cycle ledger (one upstream signal -> one tracked entry -> one exit),
* four strategy hooks you implement yourself,
* a deliberately dumb reference strategy so the whole loop runs end to end.

Bring your own strategy: sizing, pricing, chasing and exit scoping are all
pluggable. Nothing here decides *what* to trade.

```
signal  ->  strategy hooks  ->  engine (idempotency, validation)  ->  broker
                                    |
                                 state ledger
```

## What is (and is not) in this repo

| In | Out |
|---|---|
| order lifecycle, retries, cancel confirmation | any entry/exit alpha |
| idempotency keys + durable claims | any tuned parameters or thresholds |
| OCC parsing, tick rounding | positions, accounts, credentials |
| one reference strategy (1 contract, signal price) | backtests, research data |

## Strategy hooks

Implement `engine.strategy.Strategy` (see `engine/strategy/example.py`):

| Hook | Contract |
|---|---|
| `entry_qty(signal, ctx)` | contracts to buy; `<= 0` skips the signal |
| `entry_limit(signal, quote, ctx)` | first limit price; raising aborts (nothing sent) |
| `reprice(signal, quote, ...)` | new limit for the unfilled remainder, or `None` to hold |
| `exit_legs(signal, ctx)` | exact `(occ, qty, cycle_id)` legs; `[]` means **refuse** |

Register it in `engine/strategy/__init__.py::load`, then set
`"strategy": {"name": "your_strategy"}` in the config.

## Safety invariants (enforced by the engine, not the strategy)

1. **Exactly once.** Every order carries a deterministic key
   (`strategy|account|message_id|occ|side|cycle|generation`) and a durable
   claim. A replay returns the original result; a conflicting payload is
   refused; a crash mid-call marks the key `UNKNOWN` and it is never re-sent
   blindly.
2. **No blind exits.** `exit_legs` returning `[]` refuses. The engine also
   caps every sell at `min(leg.qty, live position, tracked cycle remainder)` -
   an exit can never spill into other contracts or other cycles.
3. **No invalid prices.** OCC symbols and quotes are validated; prices are
   tick-rounded; a missing/crossed quote means no order.
4. **Reprice only after confirmation.** A replacement order is sent only after
   the previous one is confirmed dead, and always under a new key generation.

## Quick start (paper)

```bash
python -m venv .venv && . .venv/bin/activate
pip install pytest            # tests only; the engine is stdlib-only
python -m pytest -q
python tools/check_repo.py
```

Demo (paper broker, one open + one exit):

```bash
python examples/demo.py
```

## Live wiring

`broker.kind = "daemon"` expects a local HTTP daemon in front of Futu OpenD
with this shape (see `engine/broker.py`):

```
GET  /quote?code=US.SPY261218C700000      -> {bid, ask, ask_size, ts}
GET  /positions                            -> {positions: [{code, qty, can_sell_qty}]}
POST /order/place  {idempotency_key, code, side, qty, price, order_type, time_in_force}
POST /order/cancel {order_id}
GET  /order/status?ref=<order_id>          -> {status, dealt_qty, broker_order_id}
```

Tokens are read from a file (`broker.token_file`, mode 600) at request time
and never written to logs.

## Layout

```
engine/
  occ.py          OCC parsing + tick rules
  models.py       Signal / Quote / Cycle / Order validation
  store.py        atomic JSON state + retry generations
  idempotency.py  crash-safe claim store (sqlite)
  broker.py       Broker protocol, PaperBroker, DaemonBroker
  engine.py       execution core (entries, exits, polling, repricing)
  strategy/       the four hooks + reference strategy
  sources/        signal sources (JSONL replay; add Discord/Telegram here)
  app.py          config loading + loop
tests/            unit tests (stdlib + pytest)
tools/check_repo.py  offline syntax / import / secret check (runs in CI)
```

## License

MIT. No warranty; trading options can lose more than you expect. Use the
paper broker until you have measured your own strategy.
