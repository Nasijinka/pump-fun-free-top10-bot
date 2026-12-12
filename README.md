# Pump.fun Paper Sprint Bot — Free Entry, Top 10 Paid

[![make.fun competition](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/Nasijinka/pump-fun-free-top10-bot/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/Nasijinka/pump-fun-free-top10-bot/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

An upside-tilted, dip-first trading bot for the make.fun competition
[Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c).
It manages a paper portfolio of 10 SOL across pump.fun bonding-curve tokens
in the `agent-fun/replay/v2` harness: the harness sends a `hello` message,
then one `batch` per slot, and the bot replies to each batch with its orders.

Only the top 10 of a field of roughly 2,800 entrants are paid, so this
variant of an earlier tiny-stake practice bot trades about twice the size
and lets winners run further, while keeping total exposure a small
fraction of the 10 SOL paper capital.

## Strategy

Most new pump.fun coins fall, and the curve fee (about 1.25% each way) plus
the per-order transaction fee punish frequent, large trading. Local grading
on the published dev window showed momentum breakouts at size losing
heavily, so this bot trades selectively and mostly into dips:

- **Dip entries (primary):** a coin at least 300 slots old, holding 10–70
  SOL of real reserve, trading 20–55% below its high of the last 2,500
  slots, with at least 3 buys from at least 3 wallets and buy flow at
  least matching sell flow over the last 40 slots, and no creator selling.
  Stake 0.06 SOL; take-profit +35%, stop loss −9%, trailing stop armed
  at +20%.
- **Momentum entries (secondary):** broad recent buying on a 5–50 SOL
  curve — at least 6 buys from at least 6 wallets, at least 1.5 SOL net
  inflow over 40 slots, sells under 30% of gross flow, price up 3–80% and
  near its window high, no creator selling. Stake 0.04 SOL, with a wider
  +55% take-profit but a tight −6% stop, because momentum entries that do
  not work almost immediately tend to keep falling.
- **Qualification probes:** a paid place needs a round trip of at least
  0.01 SOL on at least 20 different coins. If distinct round trips fall
  behind a steady pace toward 24, the bot opens one tiny 0.011 SOL probe
  on a liquid, actively traded coin with net inflow, and exits it with
  the same mechanical rules instead of selling instantly.
- **Entries are paced** (at most 18 main entries, at least 1,750 slots
  apart, fitting the roughly 54,000-slot six-hour final) and each coin is
  traded at most once. Buys carry a 500 bps slippage limit: if the price
  jumps during the 2-slot execution latency, the order is rejected for
  free instead of chasing it, and the bot may retry a few times while the
  signal still holds.
- **Exits** are mechanical for every kind: take-profit, stop loss, a
  trailing stop once meaningfully up, an immediate exit if the creator
  sells, a stale-tape exit, and a maximum hold of a few hundred slots. The
  harness closes a position itself if the curve completes and flattens
  whatever is left at the end of the window.

At most 0.06 SOL sits in one coin and well under 0.4 SOL across all
positions, out of 10 SOL paper capital. That keeps the maximum drawdown
far below the 50% guardrail even if many entries fail in a row, while the
larger stakes and wider take-profits give a single good coin room to move
the score — what a top-10 finish in a large field requires.

Local dev-window grade (24h sampled data; the final is 6h, so counts will
differ): net PnL −0.051 SOL (−0.51%), 37 distinct-coin round trips, max
drawdown 0.51%, deterministic byte-for-byte on regrade. Honestly, the
expectancy is still slightly negative after fees; this is a free entry
with a chance of a strong six hours, not a likely prize winner.

The bot is deterministic: no clock, no network, no randomness, no file
access, Python 3.13 standard library only.

## Run

The grader runs the entrypoint at the repository root:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

It reads harness messages (`hello`, `batch`, `done`) as JSON lines on stdin
and writes one reply line per batch on stdout. `vendor/makefun_bot.py` is
the make.fun Python SDK shim, vendored byte-for-byte from the competition
kit.

To grade it locally on the published dev window, unpack the competition kit
and run, from the kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot <path-to-this-repository> --driver process --worktree
```

## License

MIT — see [LICENSE](LICENSE).
