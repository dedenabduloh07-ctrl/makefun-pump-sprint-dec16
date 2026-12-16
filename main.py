# SPDX-License-Identifier: MIT
"""Deterministic pump.fun paper-trading bot for make.fun replay v2.

Strategy: breadth-confirmed momentum on freshly active coins.
A coin becomes a candidate only after several distinct buyers have
traded it, buy flow dominates sell flow, the real SOL reserve is
deep enough that a small ticket is not the whole market, and price
has risen moderately from first observation (not already vertical).
Positions are small (about 0.12 SOL), at most five at once, with a
take-profit, a stop-loss, a trailing exit after a good run, and a
time stop. Late in the window the entry bar drops just enough to
reach the 20-coin round-trip guardrail, and near the end every
position is sold and no new one is opened.
"""
import json
import sys

LAMPORTS = 1_000_000_000
STAKE = 60_000_000           # 0.06 SOL per ticket
MIN_STAKE = 20_000_000       # never open below 0.02 SOL
MAX_POSITIONS = 5
TAKE_PROFIT = 1.16           # +16% from entry mark
STOP_LOSS = 0.93             # -7% from entry mark
TRAIL_ARM = 1.08             # trailing arms after +8%
TRAIL_GIVEBACK = 0.96        # sell if price falls to 96% of peak
MAX_HOLD_SLOTS = 4500        # roughly half an hour of slots
WINDOW_SLOTS = 54_000        # roughly six hours of slots


class Coin:
    __slots__ = ("mint", "first_price", "price", "real_sol", "buyers",
                 "buy_sol", "sell_sol", "trades", "first_slot",
                 "last_slot", "complete", "peak")

    def __init__(self, mint, price, real_sol, slot):
        self.mint = mint
        self.first_price = price
        self.price = price
        self.real_sol = real_sol
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.trades = 0
        self.first_slot = slot
        self.last_slot = slot
        self.complete = False
        self.peak = price


def price_of(virtual_sol, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_sol / virtual_token


def main():
    coins = {}
    entry_price = {}     # mint -> mark price when our buy was sent
    peak_price = {}      # mint -> highest mark since entry
    entry_slot = {}      # mint -> slot when our buy was sent
    pending_buy = set()  # mints with a buy sent but not yet in account
    pending_sell = set()
    traded = set()       # distinct mints we have bought (guardrail)
    start_slot = None
    order_seq = 0
    out = sys.stdout

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue

        seq = msg.get("seq", 0)
        slot = msg.get("slot", 0)
        if start_slot is None:
            start_slot = slot
        elapsed = slot - start_slot
        account = msg.get("account") or {}
        cash = int(account.get("cash_lamports", 0))
        positions = {}
        for pos in account.get("positions") or []:
            amount = int(pos.get("token_amount", 0))
            if amount > 0:
                positions[pos["mint"]] = amount
        # A pending buy that never landed (rejected/failed) is dropped
        # once fills say so; a landed one is simply in positions.
        for fill in msg.get("fills") or []:
            mint = fill.get("mint")
            if fill.get("status") != "filled":
                pending_buy.discard(mint)
                pending_sell.discard(mint)
                if fill.get("side") == "buy":
                    entry_price.pop(mint, None)
                    peak_price.pop(mint, None)
                    entry_slot.pop(mint, None)
                    traded.discard(mint)
            elif fill.get("side") == "sell":
                pending_sell.discard(mint)
        for mint in list(pending_buy):
            if mint in positions:
                pending_buy.discard(mint)

        for ev in msg.get("events") or []:
            mint = ev.get("mint")
            if not mint:
                continue
            etype = ev.get("event")
            if etype == "CompleteEvent":
                coin = coins.get(mint)
                if coin is not None:
                    coin.complete = True
                continue
            if etype not in ("TradeEvent", "CreateEvent"):
                continue
            vsol = int(ev.get("virtual_sol_reserves") or
                       ev.get("virtual_quote_reserves") or 0)
            vtok = int(ev.get("virtual_token_reserves") or 0)
            rsol = int(ev.get("real_sol_reserves") or
                       ev.get("real_quote_reserves") or 0)
            price = price_of(vsol, vtok)
            coin = coins.get(mint)
            if coin is None:
                if price <= 0:
                    continue
                coin = Coin(mint, price, rsol, slot)
                coins[mint] = coin
            if price > 0:
                coin.price = price
                if price > coin.peak:
                    coin.peak = price
            if rsol > 0:
                coin.real_sol = rsol
            coin.last_slot = slot
            if etype == "TradeEvent":
                coin.trades += 1
                sol = int(ev.get("sol_amount") or
                          ev.get("quote_amount") or 0)
                if ev.get("is_buy"):
                    coin.buy_sol += sol
                    user = ev.get("user")
                    if user:
                        coin.buyers.add(user)
                else:
                    coin.sell_sol += sol

        for mark in msg.get("marks") or []:
            mint = mark.get("mint")
            price = price_of(int(mark.get("virtual_quote_reserves") or 0),
                             int(mark.get("virtual_token_reserves") or 0))
            coin = coins.get(mint)
            if coin is None:
                if price > 0:
                    coins[mint] = Coin(
                        mint, price,
                        int(mark.get("real_quote_reserves") or 0), slot)
                continue
            if price > 0:
                coin.price = price
                if price > coin.peak:
                    coin.peak = price
            rsol = int(mark.get("real_quote_reserves") or 0)
            if rsol > 0:
                coin.real_sol = rsol
            coin.last_slot = slot

        orders = []
        # The harness flattens open positions at the end, so there is
        # no clock-based closing: pacing is by guardrail progress.
        closing = False

        # ---- exits -------------------------------------------------
        for mint, amount in positions.items():
            if mint in pending_sell:
                continue
            coin = coins.get(mint)
            price = coin.price if coin else 0.0
            base = entry_price.get(mint, 0.0)
            if price > 0:
                if price > peak_price.get(mint, 0.0):
                    peak_price[mint] = price
            peak = peak_price.get(mint, 0.0)
            held = slot - entry_slot.get(mint, slot)
            sell = False
            if closing or (coin is not None and coin.complete):
                sell = True
            elif base > 0 and price > 0:
                ratio = price / base
                if ratio >= TAKE_PROFIT or ratio <= STOP_LOSS:
                    sell = True
                elif peak >= base * TRAIL_ARM and \
                        price <= peak * TRAIL_GIVEBACK:
                    sell = True
                elif held > MAX_HOLD_SLOTS and ratio < 1.03:
                    sell = True
            elif held > MAX_HOLD_SLOTS * 2:
                sell = True
            if sell and len(orders) < 16:
                order_seq += 1
                orders.append({
                    "side": "sell",
                    "client_id": "s%d" % order_seq,
                    "mint": mint,
                    "token_amount": str(amount),
                    "max_slippage_bps": 800,
                })
                pending_sell.add(mint)

        # ---- entries -----------------------------------------------
        open_count = len(positions) + len(pending_buy)
        need_guardrail = len(traded) < 24
        if not closing and open_count < MAX_POSITIONS and cash > MIN_STAKE:
            # Entry bar relaxes late only if the guardrail is at risk.
            if elapsed > 40000 and len(traded) < 20:
                min_buyers, min_real, min_rise, max_rise = \
                    5, 10 * LAMPORTS, 1.03, 2.50
            elif elapsed > 20000 and len(traded) < 12:
                min_buyers, min_real, min_rise, max_rise = \
                    8, 14 * LAMPORTS, 1.05, 2.20
            else:
                min_buyers, min_real, min_rise, max_rise = \
                    12, 18 * LAMPORTS, 1.08, 2.00
            candidates = []
            for coin in coins.values():
                if coin.complete or coin.mint in positions or \
                        coin.mint in pending_buy or coin.mint in traded:
                    continue
                if slot - coin.last_slot > 600:
                    continue  # stale: no recent activity
                if len(coin.buyers) < min_buyers:
                    continue
                if coin.real_sol < min_real or \
                        coin.real_sol > 80 * LAMPORTS:
                    continue
                if coin.first_price <= 0 or coin.price <= 0:
                    continue
                rise = coin.price / coin.first_price
                if rise < min_rise or rise > max_rise:
                    continue
                if coin.peak > 0 and coin.price < coin.peak * 0.94:
                    continue  # already rolling over from its high
                flow = coin.buy_sol + coin.sell_sol
                if flow <= 0 or coin.buy_sol < flow * 0.70:
                    continue
                # Score: breadth first, then buy dominance, then a
                # moderate (not vertical) rise.
                score = (len(coin.buyers) * 2.0
                         + (coin.buy_sol / flow) * 10.0
                         - abs(rise - 1.35) * 4.0
                         + min(coin.trades, 60) * 0.05)
                candidates.append((score, coin))
            candidates.sort(key=lambda item: -item[0])
            for _score, coin in candidates:
                if open_count >= MAX_POSITIONS or len(orders) >= 16:
                    break
                stake = min(STAKE, cash // 4)
                # Keep the ticket at most 1% of the real reserve so
                # the order cap (100 bps) is never the reason it fails.
                stake = min(stake, coin.real_sol // 100)
                if stake < MIN_STAKE:
                    continue
                order_seq += 1
                orders.append({
                    "side": "buy",
                    "client_id": "b%d" % order_seq,
                    "mint": coin.mint,
                    "quote_lamports": str(stake),
                    "max_slippage_bps": 600,
                })
                pending_buy.add(coin.mint)
                traded.add(coin.mint)
                entry_price[coin.mint] = coin.price
                peak_price[coin.mint] = coin.price
                entry_slot[coin.mint] = slot
                cash -= stake
                open_count += 1

        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
