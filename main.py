"""Dip-first, upside-tilted bot for the make.fun Pump.fun Paper Sprint
(Free Entry, Six Hours, Top 10 Paid).

This is a variant of an earlier tiny-stake practice bot, retuned for this
field: only the top 10 of roughly 2,800 entrants are paid, so merely
finishing a hair above holding cash is unlikely to be enough. Stakes are
about 2x the practice bot's and winners are allowed to run further
before the take-profit / trailing stop closes them, while total exposure
stays a small fraction of the 10 SOL paper capital so the 50% drawdown
guardrail is never in doubt.

Protocol: agent-fun/replay/v2. The harness sends a hello message, then one
batch per slot (events, marks, fills, account); this bot answers every batch
with a list of orders. Orders decided on a batch execute after the harness
latency (2 slots), so every signal below is computed only from trades that
have already been reported, and buys carry a tight slippage limit: if the
price jumps during the latency, the order is rejected for free instead of
chasing it, and the bot may retry a few times while the signal still holds.

What local grading on the published dev window taught this design
-----------------------------------------------------------------
Buying momentum breakouts at size lost heavily, and every house pilot
strategy lost on the dev window too: most new pump.fun coins fall, and the
curve fee (about 1.25% each way) plus the per-order transaction fee punish
frequent, large trading. The least-bad entries were small buys into a sharp
dip on a coin that still held real SOL and still had buyers stepping in,
exited quickly. So:

* Dip entries (primary): a coin at least 300 slots old, holding 10-70 SOL
  of real reserve, trading 20-55% below its high of the last 2,500 slots,
  with at least 3 buys and buy flow at least matching sell flow over the
  last 40 slots, and no creator selling. Stake 0.06 SOL.
* Momentum entries (secondary): broad recent buying (at least 6 buys from
  at least 6 wallets, at least 1.5 SOL net inflow over 40 slots, sells
  under 30% of gross flow, price up 3-80% and near its window high, no
  creator selling) on a 5-50 SOL curve. Stake 0.04 SOL. Exits are
  tight, because momentum entries that do not work
  almost immediately tend to keep falling.
* Qualification probes: a paid place needs a round trip of at least
  0.01 SOL on at least 20 different coins. Dip and momentum entries alone
  may not reach 20 distinct coins in a quiet 6-hour window, so if distinct
  round trips fall behind a steady pace, the bot opens one tiny 0.011 SOL
  probe on a liquid, actively traded coin with net inflow, and exits it
  with the same mechanical rules instead of selling instantly (an instant
  sell locks in the round-trip fees with no chance of a gain).

Exits are mechanical for every kind: take-profit, stop loss, a trailing
stop once meaningfully up, an immediate exit if the creator sells, a
stale-tape exit, and a maximum holding time of a few hundred slots. The
harness closes a position itself if the curve completes and flattens
whatever is left at the end of the window.

Sizing is still small in absolute terms: at most 0.06 SOL in one coin and
well under 0.4 SOL across all positions, out of 10 SOL paper capital.
Entries are paced (at most 18 main entries, at least 1,750 slots apart,
which fits the roughly 54,000-slot final window). Even if every position
went to zero at once the drawdown would stay in single digits, far below
the 50% guardrail; the extra size versus the practice bot is spent purely
on upside, because a top-10 finish in a field this large needs a score
well above zero, not just above it.

Determinism: no clock, no network, no randomness, no file access. Iteration
is over insertion-ordered dicts fed by the batch stream, and candidates are
considered in the order their events appear in the batch, so two runs on
the same data produce byte-identical replies.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
CURVE_FEE = 0.0125          # protocol + creator fee, for valuing a position
BUY_SLIPPAGE_BPS = 500      # reject rather than chase a price that jumped
SELL_SLIPPAGE_BPS = 10_000  # exits always go out wide: getting out matters more
MAX_ATTEMPTS = 6            # buy attempts per coin (rejections are free)
RETRY_GAP = 20              # slots before retrying a rejected buy

WINDOW = 40                 # slots of tape the flow signals read
HIGH_WINDOW = 2_500         # slots over which the dip's reference high is taken

# kind -> entry stake and exit rules (fractions of cost)
KINDS = {
    "dip": dict(stake=int(0.060 * SOL),
                take_profit=0.35, stop_loss=0.09, trail_arm=0.20, trail=0.18,
                max_hold=400, stale=400),
    "momentum": dict(stake=int(0.040 * SOL),
                     take_profit=0.55, stop_loss=0.06, trail_arm=0.15, trail=0.18,
                     max_hold=400, stale=300),
    "probe": dict(stake=int(0.011 * SOL),
                  take_profit=0.15, stop_loss=0.06, trail_arm=0.08, trail=0.10,
                  max_hold=300, stale=300),
}
MAX_MAIN_OPEN = 4           # the fifth slot is reserved for probes
MAX_MAIN_ENTRIES = 18
MIN_ENTRY_GAP = 1_750         # slots between new main entries: pace, do not spray
TARGET_DISTINCT = 24        # aim a little above the 20-coin guardrail
PACE_SLOTS = 45_000         # slots over which TARGET_DISTINCT should be reached
MIN_MAIN_BUY = int(0.015 * SOL)
MIN_PROBE_BUY = int(0.0105 * SOL)


class Coin:
    """What the bot remembers about one mint."""

    __slots__ = ("created", "creator", "creator_sold", "tape", "prices",
                 "last_trade_slot")

    def __init__(self, created, creator):
        self.created = created
        self.creator = creator
        self.creator_sold = False
        self.tape = deque()     # (slot, is_buy, sol, user, price), last WINDOW
        self.prices = deque()   # (slot, price), last HIGH_WINDOW
        self.last_trade_slot = created if created is not None else -10**9


class Position:
    """Book-keeping for one open (or opening) position of ours."""

    __slots__ = ("kind", "opened_slot", "invested", "peak_value",
                 "exiting", "filled")

    def __init__(self, kind, slot, invested):
        self.kind = kind
        self.opened_slot = slot
        self.invested = invested
        self.peak_value = 0.0
        self.exiting = False
        self.filled = False


coins = {}
held = {}
attempts = {}       # mint -> buy attempts sent
last_attempt = {}   # mint -> slot of the last buy attempt
filled_buys = set()
round_tripped = set()
first_slot = None
main_entries = 0
last_main_entry_slot = -10**9


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _liquidation_value(state, mint):
    """Estimated SOL received selling the whole position now.

    Selling t tokens into a constant-product curve with virtual reserves
    (vq, vt) returns about t * vq / (vt + t) lamports before the curve fee;
    the per-order transaction fee comes off as well.
    """
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    tokens = pos.token_amount
    gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
    return (gross * (1.0 - CURVE_FEE) - state.tx_fee_lamports()) / SOL


def _ingest(batch):
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(e["slot"], e.get("creator") or e.get("user"))
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(None, e.get("creator"))
            coins[mint] = coin
        if kind != "TradeEvent":
            continue
        sol = int(e["sol_amount"]) / SOL
        vq = int(e["virtual_quote_reserves"])
        vt = int(e["virtual_token_reserves"])
        price = vq / vt if vt > 0 else 0.0
        coin.tape.append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
        coin.prices.append((e["slot"], price))
        coin.last_trade_slot = e["slot"]
        if coin.creator is None:
            coin.creator = e.get("creator")
        if not e["is_buy"] and coin.creator is not None and e["user"] == coin.creator:
            coin.creator_sold = True
        while coin.tape and coin.tape[0][0] <= e["slot"] - WINDOW - 5:
            coin.tape.popleft()
        while coin.prices and coin.prices[0][0] <= e["slot"] - HIGH_WINDOW:
            coin.prices.popleft()


def _ingest_fills(batch):
    for f in batch["fills"]:
        if f["status"] != "filled":
            continue
        mint = f["mint"]
        if f["side"] == "buy":
            filled_buys.add(mint)
            if mint in held:
                held[mint].filled = True
        elif mint in filled_buys:
            round_tripped.add(mint)


def _flow(coin, slot):
    """Buy/sell flow over the last WINDOW slots."""
    buy_sol = sell_sol = 0.0
    buys = 0
    buyers = {}
    start_price = None
    high = 0.0
    last_price = 0.0
    for t_slot, is_buy, sol, user, price in coin.tape:
        if t_slot <= slot - WINDOW:
            start_price = price
            continue
        if start_price is None:
            start_price = price
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last_price = price
    return buy_sol, sell_sol, buys, buyers, start_price, high, last_price


def _is_dip(coin, curve, slot):
    if coin.created is None or coin.creator_sold:
        return False
    if slot - coin.created < 300:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < 10.0 or real_sol > 70.0:
        return False
    price = _price(curve)
    if price <= 0 or not coin.prices:
        return False
    high = max(p for _, p in coin.prices)
    if high <= 0:
        return False
    drawdown = 1.0 - price / high
    if drawdown < 0.20 or drawdown > 0.55:
        return False
    buy_sol, sell_sol, buys, buyers, _, _, _ = _flow(coin, slot)
    return buys >= 3 and len(buyers) >= 3 and buy_sol >= sell_sol


def _is_momentum(coin, curve, slot):
    if coin.created is None or coin.creator_sold:
        return False
    age = slot - coin.created
    if age < 300 or age > 60_000:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < 5.0 or real_sol > 50.0:
        return False
    buy_sol, sell_sol, buys, buyers, start_price, high, last_price = _flow(coin, slot)
    if buys < 6 or len(buyers) < 6 or buy_sol - sell_sol < 1.5:
        return False
    gross = buy_sol + sell_sol
    if gross <= 0 or sell_sol / gross > 0.30:
        return False
    if start_price is None or start_price <= 0 or last_price <= 0:
        return False
    up = last_price / start_price - 1.0
    if up < 0.03 or up > 0.80 or last_price < high * 0.90:
        return False
    if buyers and max(buyers.values()) > 0.50 * buy_sol:
        return False
    return True


def _is_probe_candidate(coin, curve, slot):
    if coin.creator_sold or slot - coin.last_trade_slot > 20:
        return False
    if curve.real_quote_reserves / SOL < 5.0:
        return False
    buy_sol, sell_sol, buys, buyers, _, _, _ = _flow(coin, slot)
    return buys >= 4 and len(buyers) >= 4 and buy_sol - sell_sol >= 0.3


def on_batch(state, batch):
    global first_slot, main_entries, last_main_entry_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    _ingest(batch)
    _ingest_fills(batch)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    def slots_used():
        return state.committed_position_count() + sum(
            1 for o in orders if o["side"] == "buy")

    # --- exits first: freeing a slot matters more than opening a new trade ---
    for mint in list(held):
        pos = held[mint]
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            del held[mint]      # the replay closes it at the final reserves
            continue
        if mint not in state.positions:
            if mint not in pending_mints:
                # Rejected/failed buy, or the sell already filled: forget it.
                # A coin whose buy never filled may be retried (attempts cap).
                del held[mint]
            continue
        if pos.exiting or not room() or mint in pending_buys:
            continue
        rules = KINDS[pos.kind]
        value = _liquidation_value(state, mint)
        if value > pos.peak_value:
            pos.peak_value = value
        cost = max(state.positions[mint].cost_lamports, pos.invested) / SOL
        coin = coins.get(mint)
        should_exit = (
            value <= cost * (1.0 - rules["stop_loss"])
            or value >= cost * (1.0 + rules["take_profit"])
            or (pos.peak_value >= cost * (1.0 + rules["trail_arm"])
                and value <= pos.peak_value * (1.0 - rules["trail"]))
            or (coin is not None and coin.creator_sold)
            or slot - pos.opened_slot >= rules["max_hold"]
            or (coin is not None and slot - coin.last_trade_slot >= rules["stale"])
        )
        if should_exit:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            pos.exiting = True
            free -= tx

    # --- new entries ------------------------------------------------------------
    seen = []
    for e in batch["events"]:
        if e["mint"] not in seen:
            seen.append(e["mint"])

    def try_entry(mint, kind):
        nonlocal free
        global main_entries, last_main_entry_slot
        if not room() or slots_used() >= caps["max_open_positions"]:
            return False
        if mint in held or mint in filled_buys:
            return False        # each coin is traded at most once
        if attempts.get(mint, 0) >= MAX_ATTEMPTS:
            return False
        if slot - last_attempt.get(mint, -10**9) < RETRY_GAP:
            return False
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            return False
        signal = {"dip": _is_dip, "momentum": _is_momentum,
                  "probe": _is_probe_candidate}[kind]
        if not signal(coin, curve, slot):
            return False
        rules = KINDS[kind]
        amount = min(rules["stake"], state.max_buy_lamports(mint))
        minimum = MIN_PROBE_BUY if kind == "probe" else MIN_MAIN_BUY
        if amount < minimum or free < amount + tx:
            return False
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        held[mint] = Position(kind, slot, amount)
        attempts[mint] = attempts.get(mint, 0) + 1
        last_attempt[mint] = slot
        free -= amount + tx
        if kind != "probe":
            main_entries += 1
            last_main_entry_slot = slot
        return True

    main_open = sum(1 for p in held.values() if p.kind != "probe")
    gap_met = slot - last_main_entry_slot >= MIN_ENTRY_GAP
    if main_entries < MAX_MAIN_ENTRIES:
        for kind in ("dip", "momentum"):
            for mint in seen:
                if main_open >= MAX_MAIN_OPEN:
                    break
                if not gap_met and attempts.get(mint, 0) == 0:
                    continue    # pacing applies to new coins, not to retries
                if try_entry(mint, kind):
                    main_open += 1
                    break       # at most one new main entry per batch
            if main_open >= MAX_MAIN_OPEN:
                break

    # --- qualification probe if distinct round trips lag the pace ------------
    elapsed = slot - first_slot
    expected = TARGET_DISTINCT * min(elapsed, PACE_SLOTS) / PACE_SLOTS
    distinct_so_far = len(round_tripped | set(held) | filled_buys)
    if distinct_so_far < expected and not any(
            p.kind == "probe" for p in held.values()):
        for mint in seen:
            if try_entry(mint, "probe"):
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
