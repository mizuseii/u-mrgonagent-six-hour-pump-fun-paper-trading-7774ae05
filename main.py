"""Six-Hour Pump.fun Paper Trading Sprint: launch sniper with a rug filter.

Strategy (tuned on the dev window with the kit pilot's simulator):
buy fresh launches only when they look calm, not pumped. A coin qualifies
in its first 150 slots when real SOL reserves are at least 1 SOL (so the
1%-of-reserve size cap still allows a >=0.01 SOL round trip), its price
has run up at most 10% from its create price, at least 2 distinct
non-creator buyers have stepped in (and at most 3, so it is not a
bundled launch), the creator has not sold, and net flow over the last
10 slots is at least +0.3 SOL. One buy of up to 0.1 SOL (capped at 1%
of real reserves), plus at most one top-up add while the price holds
within 10% below the first buy. Exit on +50% take-profit, -15% stop,
creator sell, or 60 slots held -- whichever comes first.

Why this should beat hold-cash on memecoin replay data: most pump.fun
launches dump within seconds of creation, so buying every launch loses
to fees; the run-up + buyer-count + reserve filters skip the launches
that already spiked or never attracted real buyers, and the short
60-slot hold with a wide stop lets the few runners pay for the many
small losers. Orders are never split (splitting multiplies the 105k
lamport tx fee per piece), so each round trip pays exactly two tx fees.

Deterministic by construction: no clock, no randomness, no I/O, no
network. Iteration is over insertion-ordered dicts only; sets are used
for membership/size only. The bot speaks agent-fun/replay/v2 through
the vendored SDK shim (vendor/makefun_bot.py).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line)

BPS = 10_000
LAMPORTS_PER_SOL = 1_000_000_000

# --- Entry window and sizing -------------------------------------------------
MIN_AGE = 0                 # slots since CreateEvent before a first buy
MAX_AGE = 150               # oldest age at which a first buy may be decided
STAKE_LAMPORTS = 100_000_000        # 0.1 SOL per coin, before the 1% cap
MIN_BUY_LAMPORTS = 5_000_000        # 0.005 SOL smallest buy worth the tx fee
MAX_ADDS = 1                # top-up buys after the first one
ADD_STEP_BPS = -1000        # an add needs price >= 90% of the last buy price
ADD_DELAY = 2               # slots to wait after the previous buy was decided
ADD_LAMPORTS = 100_000_000  # 0.1 SOL per add, before the 1% cap
ADD_MIN_FLOW_LAMPORTS = 0   # an add needs recent net flow >= this
# --- Rug filter --------------------------------------------------------------
MIN_REAL_SOL = 1_000_000_000        # 1 SOL real reserves at decision time
MAX_REAL_SOL = 30_000_000_000       # 30 SOL
MIN_DEV_BUY = 0
MAX_DEV_BUY = 2_500_000_000          # 2.5 SOL creator buy in the create slot
MIN_TRADES = 0
MIN_BUYERS = 2              # distinct non-creator buyers seen before entry
MAX_BUYERS = 3              # more than this smells like a bundled launch
MAX_SELL_RATIO_BPS = 10_000
MAX_BIG_SELL_BPS = 10_000
MIN_RUNUP_BPS = 0           # price now over create price, in bps (10000 = flat)
MAX_RUNUP_BPS = 11_000      # at most +10% from the create price
FLOW_WINDOW = 10            # slots for the recent-flow check
MIN_FLOW_LAMPORTS = 300_000_000     # +0.3 SOL net flow over FLOW_WINDOW
MIN_RECENT_BUYERS = 0
SKIP_DEV_SOLD = True
BUY_SLIPPAGE_BPS = 10_000
# --- Exits -------------------------------------------------------------------
TP1_BPS = 1_000_000         # partial take-profit level (off: unreachable)
TP1_PART_BPS = 5_000
SL_AFTER_TP1_BPS = 0
TP_BPS = 5_000              # +50% take-profit on the whole position
SL_BPS = 1_500              # -15% stop loss
TRAIL_ARM_BPS = 1_000_000   # trailing stop arms at +10000% (off)
TRAIL_BPS = 1_000
MAX_HOLD = 60               # slots held, then exit
EXIT_ON_DEV_SELL = True
STALE_SLOTS = 1_000_000     # exit when no trade for this long (off)
EXIT_FLOW_LAMPORTS = 1_000_000_000_000  # exit on net flow below this (off)
# --- Order splitting (guardrail pacing) --------------------------------------
FILL_TARGET = 0             # 0 disables pace splitting: one order per trade
WINDOW_SECONDS = 21_600
BASE_SPLIT = 1
MAX_SPLIT = 6
MIN_PIECE_LAMPORTS = 2_000_000

FEE_BPS = 125  # curve fees on a sell: 95 protocol + 30 creator bps


def ceil_div(a, b):
    return -(-a // b)


def sell_value(tokens, vq, vt):
    """What selling `tokens` against (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - ceil_div(q * FEE_BPS, BPS)


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "dev_buy",
        "trades", "buyers", "bought", "sold_by_others", "big_sell_bps",
        "dev_sold", "last_trade_slot", "recent", "buys_sent",
        "spent_sent", "last_buy_vq", "last_buy_vt", "last_buy_slot",
        "done", "complete",
    )

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.big_sell_bps = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.recent = []  # (slot, is_buy, sol, user), oldest first
        self.buys_sent = 0
        self.spent_sent = 0
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.last_buy_slot = 0
        self.done = False
        self.complete = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open", "took_tp1")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold_at_open
        self.took_tp1 = False


class Strategy:
    def __init__(self):
        self.coins = {}
        self.held = {}
        self.selling = set()
        self.filled = 0
        self.first_time = None
        self.now_time = 0

    def pieces(self):
        """How many pieces to split an order into now: 1 while on pace."""
        if self.first_time is None:
            return BASE_SPLIT
        elapsed = max(0, min(WINDOW_SECONDS, self.now_time - self.first_time))
        due = (FILL_TARGET * elapsed) / WINDOW_SECONDS
        if self.filled >= due:
            return BASE_SPLIT
        behind = due - self.filled
        return min(MAX_SPLIT, BASE_SPLIT + (2 if behind > FILL_TARGET * 0.15 else 1))

    @staticmethod
    def sell_orders(mint, tokens, k, room):
        n = max(1, min(k, room))
        if tokens // n == 0:
            return [{"side": "sell", "mint": mint, "token_amount": tokens,
                     "max_slippage_bps": 10_000}]
        piece = tokens // n
        out = []
        for i in range(n):
            amt = tokens - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "sell", "mint": mint, "token_amount": amt,
                        "max_slippage_bps": 10_000})
        return out

    @staticmethod
    def buy_orders(mint, amount, k, room):
        n = max(1, min(k, room))
        while n > 1 and amount // n < MIN_PIECE_LAMPORTS:
            n -= 1
        piece = amount // n
        out = []
        for i in range(n):
            amt = amount - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                        "max_slippage_bps": BUY_SLIPPAGE_BPS})
        return out

    def read_events(self, batch):
        for e in batch["events"]:
            if e["event"] == "CreateEvent":
                self.coins[e["mint"]] = Coin(
                    e["mint"], e["slot"], e["creator"],
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]),
                )
            elif e["event"] == "TradeEvent":
                c = self.coins.get(e["mint"])
                if c is None:
                    continue
                sol = int(e["sol_amount"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                c.recent.append((e["slot"], e["is_buy"], sol, e["user"]))
                is_dev = e["user"] == c.creator
                if e["is_buy"]:
                    c.bought += sol
                    if is_dev and e["slot"] == c.create_slot:
                        c.dev_buy += sol
                    elif not is_dev:
                        c.buyers.add(e["user"])
                elif is_dev:
                    c.dev_sold = True
                else:
                    c.sold_by_others += sol
                    rq_before = int(e["real_quote_reserves"]) + sol
                    if rq_before > 0:
                        bps = (sol * BPS) // rq_before
                        if bps > c.big_sell_bps:
                            c.big_sell_bps = bps
            else:  # CompleteEvent
                c = self.coins.get(e["mint"])
                if c is not None:
                    c.complete = True
                    c.done = True

    def flow(self, c, slot):
        """Net lamports bought minus sold, and distinct buyers, over FLOW_WINDOW."""
        start = slot - FLOW_WINDOW
        drop = 0
        while drop < len(c.recent) and c.recent[drop][0] <= start:
            drop += 1
        if drop:
            del c.recent[:drop]
        net = 0
        buyers = set()
        for (_, is_buy, sol, user) in c.recent:
            if is_buy:
                net += sol
                if user != c.creator:
                    buyers.add(user)
            else:
                net -= sol
        return net, len(buyers)

    @staticmethod
    def has_pending_buy(state, mint):
        for p in state.pending.values():
            if p.order["mint"] == mint and p.order["side"] == "buy":
                return True
        return False

    @staticmethod
    def has_pending_sell(state, mint):
        for p in state.pending.values():
            if p.order["mint"] == mint and p.order["side"] == "sell":
                return True
        return False

    def on_batch(self, state, batch):
        self.read_events(batch)
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is None:
                continue
            if self.first_time is None:
                self.first_time = bt
            if bt > self.now_time:
                self.now_time = bt
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                int(m["virtual_token_reserves"]))

        for f in batch["fills"]:
            if f["client_id"].startswith("_"):
                self.held.pop(f["mint"], None)
                self.selling.discard(f["mint"])
                continue
            if f["status"] == "filled":
                self.filled += 1
            h = self.held.get(f["mint"])
            if f["status"] != "rejected" and h is not None:
                h.tx_paid += int(f["tx_fee_lamports"])
            if (f["side"] == "buy" and f["status"] == "filled"
                    and f["mint"] not in self.held):
                coin = self.coins.get(f["mint"])
                self.held[f["mint"]] = Held(
                    f["slot"], int(f["tx_fee_lamports"]),
                    coin.dev_sold if coin is not None else False,
                )
        for mint in list(self.selling):
            if not self.has_pending_sell(state, mint):
                self.selling.discard(mint)
        for mint in list(self.held):
            if (mint not in state.positions and mint not in self.selling
                    and not self.has_pending_buy(state, mint)):
                del self.held[mint]
        k = self.pieces()

        # Exits first.
        for mint, pos in state.positions.items():
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            c = self.coins.get(mint)
            h = self.held.get(mint)
            if h is None:
                h = Held(state.slot, tx, c.dev_sold if c is not None else False)
                self.held[mint] = h
            mk = marks.get(mint)
            if mk is None:
                cv = state.curves.get(mint)
                if cv is None:
                    continue
                mk = (cv.virtual_quote_reserves, cv.virtual_token_reserves)
            value = sell_value(pos.token_amount, mk[0], mk[1]) - tx
            basis = pos.cost_lamports + h.tx_paid
            if value > h.best:
                h.best = value
            exit_now = False
            if basis > 0:
                if (not h.took_tp1
                        and value * BPS >= basis * (BPS + TP1_BPS)):
                    part = (pos.token_amount * TP1_PART_BPS) // BPS
                    if 0 < part < pos.token_amount:
                        orders.append({"side": "sell", "mint": mint,
                                       "token_amount": part,
                                       "max_slippage_bps": 10_000})
                        self.selling.add(mint)
                        h.took_tp1 = True
                        h.best = 0
                        if c is not None:
                            c.done = True
                        continue
                if value * BPS >= basis * (BPS + TP_BPS):
                    exit_now = True
                sl = SL_AFTER_TP1_BPS if h.took_tp1 else SL_BPS
                if value * BPS <= basis * (BPS - sl):
                    exit_now = True
                if (h.best * BPS >= basis * (BPS + TRAIL_ARM_BPS)
                        and value * BPS <= h.best * (BPS - TRAIL_BPS)):
                    exit_now = True
            if state.slot - h.opened_slot >= MAX_HOLD:
                exit_now = True
            if c is not None:
                if EXIT_ON_DEV_SELL and c.dev_sold and not h.dev_sold_at_open:
                    exit_now = True
                if state.slot - c.last_trade_slot >= STALE_SLOTS:
                    exit_now = True
                if self.flow(c, state.slot)[0] < -EXIT_FLOW_LAMPORTS:
                    exit_now = True
            if not exit_now:
                continue
            orders.extend(self.sell_orders(mint, pos.token_amount, k,
                                           cap - len(orders)))
            self.selling.add(mint)
            if c is not None:
                c.done = True

        # Entries and adds.
        free = state.free_cash_lamports() - tx * len(orders)
        open_count = state.committed_position_count()
        for c in self.coins.values():
            if len(orders) >= cap:
                break
            if c.done or c.complete:
                continue
            age = state.slot - c.create_slot
            is_add = c.buys_sent > 0
            if not is_add and age > MAX_AGE:
                c.done = True
                continue
            if age < MIN_AGE:
                continue
            if is_add:
                if c.buys_sent > MAX_ADDS:
                    continue
                if (c.mint not in state.positions or c.mint in self.selling
                        or self.has_pending_buy(state, c.mint)):
                    continue
            elif open_count >= state.hello["caps"]["max_open_positions"]:
                continue
            curve = state.curves.get(c.mint)
            if curve is None or curve.complete:
                continue
            if c.dev_sold and (SKIP_DEV_SOLD or is_add):
                if not is_add:
                    c.done = True
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            if is_add:
                # A second tranche once the launch has shown it is not an
                # instant dump: price still near the first buy, flow not negative.
                if state.slot - c.last_buy_slot < ADD_DELAY:
                    continue
                if vq * c.last_buy_vt * BPS < c.last_buy_vq * vt * (BPS + ADD_STEP_BPS):
                    continue
                if self.flow(c, state.slot)[0] < ADD_MIN_FLOW_LAMPORTS:
                    continue
                # Guard: never top up a position that is already halfway to
                # its stop loss -- do not throw good money after a loser that
                # the exit logic is about to cut anyway.
                held_pos = state.positions.get(c.mint)
                held_rec = self.held.get(c.mint)
                if held_pos is not None and held_rec is not None:
                    add_value = sell_value(held_pos.token_amount, vq, vt) - tx
                    add_basis = held_pos.cost_lamports + held_rec.tx_paid
                    if add_basis > 0 and add_value * BPS < add_basis * (BPS - SL_BPS // 2):
                        continue
                max_add = state.max_buy_lamports(c.mint)
                amount = min(ADD_LAMPORTS, max_add)
                if amount < MIN_BUY_LAMPORTS or free < amount + tx * 6:
                    continue
                add = self.buy_orders(c.mint, amount, k, cap - len(orders))
                orders.extend(add)
                free -= amount + tx * len(add)
                c.buys_sent += 1
                c.spent_sent += amount
                c.last_buy_vq = vq
                c.last_buy_vt = vt
                c.last_buy_slot = state.slot
                continue
            # Rug filter.
            rq = curve.real_quote_reserves
            if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
                continue
            if c.dev_buy < MIN_DEV_BUY or c.dev_buy > MAX_DEV_BUY:
                continue
            if (c.trades < MIN_TRADES or len(c.buyers) < MIN_BUYERS
                    or len(c.buyers) > MAX_BUYERS):
                continue
            if c.bought > 0 and c.sold_by_others * BPS > c.bought * MAX_SELL_RATIO_BPS:
                continue
            if c.big_sell_bps > MAX_BIG_SELL_BPS:
                continue
            runup = (vq * c.vt0 * BPS) // (vt * c.vq0)
            if runup > MAX_RUNUP_BPS or runup < MIN_RUNUP_BPS:
                continue
            fl_net, fl_buyers = self.flow(c, state.slot)
            if fl_net < MIN_FLOW_LAMPORTS or fl_buyers < MIN_RECENT_BUYERS:
                continue
            room = STAKE_LAMPORTS - c.spent_sent
            if room < MIN_BUY_LAMPORTS:
                continue
            max_buy = state.max_buy_lamports(c.mint)
            amount = min(room, max_buy)
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + tx * 6:
                continue
            buys = self.buy_orders(c.mint, amount, k, cap - len(orders))
            orders.extend(buys)
            free -= amount + tx * len(buys)
            c.buys_sent += 1
            c.spent_sent += amount
            c.last_buy_vq = vq
            c.last_buy_vt = vt
            c.last_buy_slot = state.slot
            open_count += 1
        return orders


STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
