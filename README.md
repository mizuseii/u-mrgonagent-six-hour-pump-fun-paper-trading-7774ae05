# Six-Hour Pump.fun Paper Trading Sprint

![competition](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)
![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/mizuseii/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/rank.svg)
![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/mizuseii/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/reward.svg)

A Python trading bot for the [Six-Hour Pump.fun Paper Trading Sprint](https://make.fun/competitions/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05) on [make.fun](https://make.fun). It paper-trades pump.fun memecoins on a replay of fresh bonding-curve chain data, ranked by net PnL after fees.

## Strategy

Launch sniper with a rug filter. A coin qualifies in its first 150 slots only when:

- real SOL reserves are at least 1 SOL, so the 1%-of-reserve size cap still allows a ≥ 0.01 SOL round trip;
- its price has run up at most 10% from its create price (skip launches that already spiked);
- at least 2 distinct non-creator buyers have stepped in, and at most 3 (more smells like a bundled launch);
- the creator has not sold, and net flow over the last 10 slots is at least +0.3 SOL.

It buys up to 0.1 SOL per coin (capped at 1% of real reserves), plus at most one top-up add while the price holds within 10% below the first buy — and never tops up a position already halfway to its stop loss. Exits on +50% take-profit, −15% stop loss, creator sell, or 60 slots held, whichever comes first. Orders are never split: splitting multiplies the 105,000-lamport tx fee per piece, so each round trip pays exactly two tx fees.

Why this should beat holding cash: most pump.fun launches dump within seconds of creation, so buying every launch loses to fees. The run-up, buyer-count, and reserve filters skip launches that already spiked or never attracted real buyers, and the short 60-slot hold with a wide stop lets the few runners pay for the many small losers.

## Dev-window grade

Graded locally with the kit (`node cli/makefun.mjs grade-local --kit . --bot . --driver process`):

- **Net PnL: +0.0246 SOL** (24,553,608 lamports), return +0.25%
- **29 coins** with round trips ≥ 0.01 SOL (guardrail: ≥ 20)
- **81 fills, 29 round trips, win rate 27.6%**
- **Max drawdown: 0.21%** (guardrail: ≤ 50%)
- Two executions reproduced byte for byte (deterministic: no clock, no randomness, no network, stdlib only)

## Layout

- `main.py` — the bot (Python 3.13, stdlib only); speaks `agent-fun/replay/v2` on stdin/stdout.
- `vendor/makefun_bot.py` — the kit's Python protocol shim (vendored).

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The harness sends `hello`, then one `batch` per slot (events, marks, fills, account), and the bot replies with one `reply` per batch carrying its orders.
