"""A small, patient dip hunter for pump.fun paper sprints.

Written for a six-hour final window with 10 SOL of paper money.  The
house rules that shape everything here: at least twenty different coins
must complete a round trip of 0.01 SOL or more, the drawdown must stay
under half the bankroll, and only a finish above zero pays.  So the bot
spreads many small bets instead of swinging once: it prefers coins that
have already fallen well below their recent high while buyers are still
showing up, takes a smaller momentum bet when fresh money is clearly
rushing in, and sprinkles tiny "probe" round trips whenever the count
of finished coins falls behind the pace needed to qualify.

Everything is deterministic: no clock, no randomness, no network, no
files.  The only inputs are the batches the harness sends.
"""

import os
import sys
from collections import deque

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# ---------------------------------------------------------------------------
# Tuning table.  Stakes are in SOL; ratios are fractions of entry price.
# ---------------------------------------------------------------------------
DIP_STAKE = 0.06
MOM_STAKE = 0.04
PROBE_STAKE = 0.011

FLOW_WINDOW = 40          # slots of tape used to judge buying pressure
HIGH_WINDOW = 2500        # slots of price history for the "recent high"
MIN_AGE = 300             # a dip candidate must be at least this old

MAX_MAIN_ENTRIES = 18
ENTRY_GAP = 1750          # minimum slots between two main entries
MAX_MAIN_OPEN = 4
MAX_PROBE_OPEN = 1
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 1000
MAX_RETRIES = 6

QUALIFY_TARGET = 24       # distinct finished coins we aim for
QUALIFY_HORIZON = 45000   # slots over which that pace is measured
PROBE_GAP = 600           # minimum slots between two probes

# Exit rules per flavour of position:
#   take    -- bank the win at this gain
#   arm     -- trailing stop wakes up once the peak gain reaches this
#   trail   -- sell if price falls this far below the peak
#   stop    -- cut the loss at this drawdown from entry
#   hold    -- longest we are willing to sit in the coin, in slots
EXIT_RULES = {
    "dip":   {"take": 0.35, "arm": 0.20, "trail": 0.08,
              "stop": 0.09, "hold": 400},
    "mom":   {"take": 0.55, "arm": 0.15, "trail": 0.10,
              "stop": 0.06, "hold": 400},
    "probe": {"take": 0.10, "arm": 0.06, "trail": 0.04,
              "stop": 0.05, "hold": 90},
}
STALE_SLOTS = 160         # no trades for this long -> the tape is dead


def sol(lamports):
    return lamports / LAMPORTS


class Tape:
    """Rolling memory of one coin: recent flow plus a price trail."""

    __slots__ = ("born", "creator", "flow", "trail", "last_trade",
                 "creator_sold_at")

    def __init__(self, slot):
        self.born = slot
        self.creator = None
        self.flow = deque()       # (slot, is_buy, sol_amount, user)
        self.trail = deque()      # (slot, price)
        self.last_trade = slot
        self.creator_sold_at = -1

    def note_create(self, event):
        self.born = event["slot"]
        self.creator = event.get("creator") or event.get("user")

    def note_trade(self, event, price):
        slot = event["slot"]
        self.last_trade = slot
        if self.creator is None:
            self.creator = event.get("creator")
        amount = sol(int(event["sol_amount"]))
        self.flow.append((slot, bool(event["is_buy"]), amount,
                          event.get("user")))
        if price > 0:
            self.trail.append((slot, price))
        if not event["is_buy"] and event.get("user") == self.creator:
            self.creator_sold_at = slot
        self._trim(slot)

    def _trim(self, slot):
        while self.flow and self.flow[0][0] < slot - FLOW_WINDOW:
            self.flow.popleft()
        while self.trail and self.trail[0][0] < slot - HIGH_WINDOW:
            self.trail.popleft()

    def pressure(self, slot):
        """Summarise the last FLOW_WINDOW slots of trading."""
        self._trim(slot)
        buys = sells = 0
        buyers = set()
        buy_sol = sell_sol = 0.0
        creator_selling = False
        for _, is_buy, amount, user in self.flow:
            if is_buy:
                buys += 1
                buyers.add(user)
                buy_sol += amount
            else:
                sells += 1
                sell_sol += amount
                if user is not None and user == self.creator:
                    creator_selling = True
        return {
            "buys": buys,
            "sells": sells,
            "buyers": len(buyers),
            "inflow": buy_sol - sell_sol,
            "gross": buy_sol + sell_sol,
            "sell_share": (sell_sol / (buy_sol + sell_sol)
                           if buy_sol + sell_sol > 0 else 1.0),
            "creator_selling": creator_selling,
        }

    def recent_high(self):
        high = 0.0
        for _, price in self.trail:
            if price > high:
                high = price
        return high

    def reference_price(self, slot, lookback=600):
        """Price roughly `lookback` slots ago (oldest sample if younger)."""
        chosen = None
        for when, price in self.trail:
            if when <= slot - lookback:
                chosen = price
            else:
                break
        if chosen is None and self.trail:
            chosen = self.trail[0][1]
        return chosen


def curve_price(curve):
    """Spot price in lamports per token unit, or 0 when unknown."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def event_price(event):
    tokens = int(event.get("virtual_token_reserves") or 0)
    quote = int(event.get("virtual_quote_reserves")
                or event.get("virtual_sol_reserves") or 0)
    return quote / tokens if tokens > 0 else 0.0


class Governor:
    """Decides every order.  One instance lives for the whole run."""

    def __init__(self):
        self.tapes = {}
        self.touched = set()        # coins we have ever bought
        self.finished = set()       # coins with a completed round trip
        self.book = {}              # mint -> position notes
        self.intents = {}           # client_id -> what we meant to do
        self.retry = {}             # mint -> (kind, attempts left)
        self.main_entries = 0
        self.probe_entries = 0
        self.last_main_at = -10 ** 9
        self.last_probe_at = -10 ** 9
        self.first_slot = None
        self.serial = 0

    # -- bookkeeping -----------------------------------------------------

    def _cid(self, tag):
        self.serial += 1
        return "%s%d" % (tag, self.serial)

    def _tape(self, mint, slot):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape(slot)
            self.tapes[mint] = tape
        return tape

    def absorb(self, batch):
        """Fold one batch's events and fills into our own memory."""
        active = []
        for event in batch["events"]:
            mint = event["mint"]
            tape = self._tape(mint, event["slot"])
            if event["event"] == "CreateEvent":
                tape.note_create(event)
            elif event["event"] == "TradeEvent":
                tape.note_trade(event, event_price(event))
                active.append(mint)
        for fill in batch["fills"]:
            self._absorb_fill(fill)
        return active

    def _absorb_fill(self, fill):
        intent = self.intents.pop(fill["client_id"], None)
        mint = fill["mint"]
        if fill["status"] != "filled":
            # A refused buy may be retried while its signal still holds.
            if intent and intent["side"] == "buy" \
                    and intent["attempts"] < MAX_RETRIES:
                self.retry[mint] = (intent["kind"], intent["attempts"] + 1)
            elif intent and intent["side"] == "sell":
                note = self.book.get(mint)
                if note is not None:
                    note["selling"] = False
            return
        if fill["side"] == "buy":
            kind = intent["kind"] if intent else "dip"
            self.book[mint] = {
                "kind": kind,
                "entered": fill["slot"],
                "peak": 1.0,
                "selling": False,
            }
            self.retry.pop(mint, None)
        else:
            self.book.pop(mint, None)
            self.finished.add(mint)

    def open_counts(self, state):
        main = probe = 0
        for mint in state.positions:
            note = self.book.get(mint)
            if note and note["kind"] == "probe":
                probe += 1
            else:
                main += 1
        for intent in self.intents.values():
            if intent["side"] == "buy":
                if intent["kind"] == "probe":
                    probe += 1
                else:
                    main += 1
        return main, probe

    # -- entry signals ----------------------------------------------------

    def dip_signal(self, state, mint, slot):
        """Fallen 20-55% from its high, yet buyers still outnumber sellers."""
        curve = state.curves.get(mint)
        tape = self.tapes.get(mint)
        if curve is None or tape is None or curve.complete:
            return None
        if slot - tape.born < MIN_AGE:
            return None
        reserve = sol(curve.real_quote_reserves)
        if not 10.0 <= reserve <= 70.0:
            return None
        price = curve_price(curve)
        high = tape.recent_high()
        if price <= 0 or high <= 0:
            return None
        below = 1.0 - price / high
        if not 0.20 <= below <= 0.55:
            return None
        flow = tape.pressure(slot)
        if flow["buys"] < 3 or flow["buyers"] < 3:
            return None
        if flow["inflow"] < 0 or flow["creator_selling"]:
            return None
        # Rank: deeper discount and stronger inflow first.
        return below + min(flow["inflow"], 3.0) * 0.05

    def momentum_signal(self, state, mint, slot):
        """Fresh money rushing in, price climbing but not yet vertical."""
        curve = state.curves.get(mint)
        tape = self.tapes.get(mint)
        if curve is None or tape is None or curve.complete:
            return None
        reserve = sol(curve.real_quote_reserves)
        if not 5.0 <= reserve <= 50.0:
            return None
        flow = tape.pressure(slot)
        if flow["buys"] < 6 or flow["buyers"] < 6:
            return None
        if flow["inflow"] < 1.5 or flow["sell_share"] >= 0.30:
            return None
        if flow["creator_selling"]:
            return None
        price = curve_price(curve)
        high = tape.recent_high()
        reference = tape.reference_price(slot)
        if price <= 0 or high <= 0 or not reference:
            return None
        if price < 0.90 * high:            # must sit near its high
            return None
        climb = price / reference - 1.0
        if not 0.03 <= climb <= 0.80:
            return None
        return flow["inflow"] + climb


    def probe_signal(self, state, mint, slot):
        """Any liquid coin with money coming in; probes only need a pulse."""
        curve = state.curves.get(mint)
        tape = self.tapes.get(mint)
        if curve is None or tape is None or curve.complete:
            return None
        if slot - tape.born < 100:
            return None
        reserve = sol(curve.real_quote_reserves)
        if reserve < 8.0:
            return None
        flow = tape.pressure(slot)
        if flow["buys"] < 3 or flow["inflow"] <= 0:
            return None
        if flow["creator_selling"]:
            return None
        return reserve + flow["inflow"] * 10.0

    def behind_pace(self, state, slot):
        """True when finished coins lag the qualifying schedule."""
        if self.first_slot is None:
            return False
        elapsed = slot - self.first_slot
        expected = min(QUALIFY_TARGET,
                       QUALIFY_TARGET * elapsed / QUALIFY_HORIZON)
        main_open, probe_open = self.open_counts(state)
        in_hand = len(self.finished) + main_open + probe_open
        if in_hand >= QUALIFY_TARGET:
            return False
        if elapsed > 30000 and len(self.finished) < 20:
            return True
        return in_hand < expected - 1.0

    # -- exits -------------------------------------------------------------

    def exit_orders(self, state, slot):
        orders = []
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            note = self.book.get(mint)
            if note is None:
                note = {"kind": "dip", "entered": slot,
                        "peak": 1.0, "selling": False}
                self.book[mint] = note
            if note["selling"]:
                continue
            curve = state.curves.get(mint)
            price = curve_price(curve)
            entry = (holding.cost_lamports / holding.token_amount
                     if holding.token_amount > 0 else 0.0)
            ratio = price / entry if price > 0 and entry > 0 else 1.0
            if ratio > note["peak"]:
                note["peak"] = ratio
            rules = EXIT_RULES[note["kind"]]
            tape = self.tapes.get(mint)
            held = slot - note["entered"]
            reason = None
            if tape is not None and tape.creator_sold_at > note["entered"]:
                reason = "creator"
            elif ratio >= 1.0 + rules["take"]:
                reason = "take"
            elif ratio <= 1.0 - rules["stop"]:
                reason = "stop"
            elif note["peak"] >= 1.0 + rules["arm"] and \
                    ratio <= note["peak"] * (1.0 - rules["trail"]):
                reason = "trail"
            elif held >= rules["hold"]:
                reason = "time"
            elif tape is not None and held >= 60 and \
                    slot - tape.last_trade >= STALE_SLOTS:
                reason = "stale"
            if reason is None:
                continue
            cid = self._cid("s")
            self.intents[cid] = {"side": "sell", "kind": note["kind"],
                                 "attempts": 0}
            note["selling"] = True
            orders.append({
                "side": "sell",
                "client_id": cid,
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
        return orders

    # -- entries -------------------------------------------------------------

    def _buy(self, state, mint, kind, stake, attempts, slot, orders):
        lamports = int(stake * LAMPORTS)
        if lamports > state.max_buy_lamports(mint):
            return False
        if lamports + state.tx_fee_lamports() > state.free_cash_lamports():
            return False
        cid = self._cid("b")
        self.intents[cid] = {"side": "buy", "kind": kind,
                             "attempts": attempts}
        self.touched.add(mint)
        orders.append({
            "side": "buy",
            "client_id": cid,
            "mint": mint,
            "quote_lamports": lamports,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        if kind == "probe":
            self.last_probe_at = slot
            if attempts == 0:
                self.probe_entries += 1
        return True

    def entry_orders(self, state, slot, active):
        orders = []
        main_open, probe_open = self.open_counts(state)

        # Retries first: a refused buy whose signal still holds goes again.
        for mint in sorted(list(self.retry)):
            kind, attempts = self.retry[mint]
            if mint in state.positions:
                self.retry.pop(mint, None)
                continue
            checker = {"dip": self.dip_signal,
                       "mom": self.momentum_signal,
                       "probe": self.probe_signal}[kind]
            if checker(state, mint, slot) is None:
                self.retry.pop(mint, None)
                continue
            stake = {"dip": DIP_STAKE, "mom": MOM_STAKE,
                     "probe": PROBE_STAKE}[kind]
            if self._buy(state, mint, kind, stake, attempts, slot, orders):
                self.retry.pop(mint, None)
                if kind == "probe":
                    probe_open += 1
                else:
                    main_open += 1
            return orders

        fresh = [m for m in dict.fromkeys(active)
                 if m not in self.touched and m not in state.positions]

        # One main entry at a time, spaced out, dips before momentum.
        if self.main_entries < MAX_MAIN_ENTRIES \
                and main_open < MAX_MAIN_OPEN \
                and slot - self.last_main_at >= ENTRY_GAP:
            for kind, checker, stake in (
                    ("dip", self.dip_signal, DIP_STAKE),
                    ("mom", self.momentum_signal, MOM_STAKE)):
                scored = []
                for mint in fresh:
                    score = checker(state, mint, slot)
                    if score is not None:
                        scored.append((-score, mint))
                if not scored:
                    continue
                scored.sort()
                mint = scored[0][1]
                if self._buy(state, mint, kind, stake, 0, slot, orders):
                    self.main_entries += 1
                    self.last_main_at = slot
                    return orders

        # Qualification probes fill the gaps between main entries.
        if probe_open < MAX_PROBE_OPEN \
                and self.probe_entries < 12 \
                and slot - self.last_probe_at >= PROBE_GAP \
                and self.behind_pace(state, slot):
            scored = []
            for mint in fresh:
                score = self.probe_signal(state, mint, slot)
                if score is not None:
                    scored.append((-score, mint))
            if scored:
                scored.sort()
                self._buy(state, scored[0][1], "probe", PROBE_STAKE,
                          0, slot, orders)
        return orders

    # -- the batch callback --------------------------------------------------

    def decide(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        active = self.absorb(batch)
        orders = self.exit_orders(state, slot)
        orders.extend(self.entry_orders(state, slot, active))
        cap = state.hello["caps"]["max_orders_per_batch"]
        return orders[:cap]


GOVERNOR = Governor()


def on_batch(state, batch):
    return GOVERNOR.decide(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
