#!/usr/bin/env python3
"""Hourly SOL/USDC paper-trading bot for agent-fun/bars-replay/v1.

Strategy summary (deterministic, long-only, no clock / network / randomness):
  * Cross-sectional rotation over the hello universe.  Each bar, every symbol
    is scored on blended momentum (6h / 12h / 24h log returns where available),
    EMA trend, breakout position inside its recent range, and intrabar
    strength, penalised by realised volatility, drawdown from its recent
    peak, and estimated pool-depth price impact.
  * A market-regime filter (median momentum + breadth above the slow EMA)
    scales total exposure between a defensive floor and near-full deployment,
    so a broad hourly downtrend parks most capital in cash / the steadiest
    names instead of riding buy-and-hold down.
  * The top four scoring symbols receive softmax-style target weights, each
    capped below the harness max-weight cap.  Rebalancing only fires when a
    target differs from the held weight by a material band, which keeps
    turnover (and the 10 bps fee + slippage) low over a 72-bar window.
  * Position-level risk rules run every bar: a hard stop versus average cost,
    a trailing stop from the post-entry peak when momentum has rolled over,
    and a partial take-profit trim after a large run with fading momentum.
  * Buys are sized down so estimated constant-product impact stays bounded;
    sells never fund same-reply buys (the harness forbids it), so rotation
    naturally settles over consecutive bars.
  * A trade-count guard guarantees the minimum-trades guardrail is met even
    in a flat window, using small rotations late in the run if needed.

Wire protocol: reads hello / batch / done JSON lines on stdin and writes one
reply line per batch on stdout, echoing seq, with orders decided on a bar
filling at the next bar open.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunables (fixed constants: the run must be byte-for-byte deterministic)
# --------------------------------------------------------------------------
TOP_N = 4                    # symbols held at once
MAX_WEIGHT = 0.235           # per-symbol target cap (harness cap is 25%)
REBALANCE_BAND = 0.04        # ignore target drift smaller than 4% of equity
REBALANCE_EVERY = 2          # scheduled rotation at most every 2 bars
MIN_TRADE_FRAC = 0.015       # ignore orders below 1.5% of equity
EXPOSURE_MIN = 0.10          # defensive floor in a broad downtrend
EXIT_COOLDOWN = 12           # bars before re-buying a risk-exited symbol
EXPOSURE_MAX = 0.96          # near-full deployment in a broad uptrend
HARD_STOP = -0.085           # sell all if down 8.5% from average cost
TRAIL_STOP = 0.075           # sell all if 7.5% below post-entry peak + weak mom
TAKE_PROFIT = 0.18           # trim half after +18% with fading momentum
MAX_IMPACT_BPS = 90.0        # cap buy size by estimated pool impact
SLIPPAGE_BPS = 300           # max_slippage_bps sent with every order
DEFENSIVE = ("JITOSOL", "SOL", "WETH")  # steadiest names, preferred when weak


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def ema_series(values, span):
    if not values:
        return []
    k = 2.0 / (span + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def log_ret(values, lookback):
    """Log return over `lookback` bars, or None if history is too short."""
    if len(values) <= lookback or values[-1 - lookback] <= 0 or values[-1] <= 0:
        return None
    return math.log(values[-1] / values[-1 - lookback])


def realised_vol(values, window=18):
    rets = []
    tail = values[-(window + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.closes = {s: [] for s in self.symbols}    # normalised close prices
        self.ranges = {s: [] for s in self.symbols}    # (high, low) normalised
        self.intrabar = {s: 0.0 for s in self.symbols}  # latest bar c/o - 1
        self.range_pos = {s: 0.5 for s in self.symbols}  # (c-l)/(h-l) latest
        self.depth = {s: None for s in self.symbols}   # latest c_depth (raw)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty:int, cost:int)
        self.peak_since_entry = {}
        self.last_risk_exit = {}  # symbol -> seq of last full risk exit
        self.filled_trades = 0
        self.order_counter = 0
        self.seq = -1

    # -- unit helpers -------------------------------------------------------
    def price_norm(self, symbol, raw):
        return int(raw) / (10 ** int(self.meta[symbol]["price_scale"]))

    def position_value(self, symbol):
        held = self.positions.get(symbol)
        if not held or not self.closes[symbol]:
            return 0
        qty, _cost = held
        price_raw = self.closes[symbol][-1] * (10 ** int(self.meta[symbol]["price_scale"]))
        value = qty * price_raw * (10 ** self.quote_scale)
        value /= 10 ** (int(self.meta[symbol]["qty_scale"]) + int(self.meta[symbol]["price_scale"]))
        return int(value)

    def avg_cost_price(self, symbol):
        held = self.positions.get(symbol)
        if not held or held[0] <= 0:
            return None
        qty, cost = held
        qty_tokens = qty / (10 ** int(self.meta[symbol]["qty_scale"]))
        if qty_tokens <= 0:
            return None
        return (cost / (10 ** self.quote_scale)) / qty_tokens

    def impact_cap_amount(self, symbol):
        """Largest buy (quote units) whose estimated impact stays bounded."""
        depth = self.depth.get(symbol)
        if not depth:
            return None
        inv = 0.0
        for d in depth:
            if d > 0:
                inv += 1.0 / d
        if inv <= 0:
            return None
        # impact fraction ~= amount_raw * sum(1/depth); amount is already in
        # quote units at the same 6-decimal scale as the raw depth figures.
        return int((MAX_IMPACT_BPS / 10000.0) / inv)

    # -- scoring ------------------------------------------------------------
    def score_symbol(self, symbol):
        closes = self.closes[symbol]
        if not closes:
            return None
        score = 0.0
        # Longer-horizon momentum picks the relative winners, while the
        # shortest horizons enter contrarian: hourly crypto bars overshoot,
        # so buying a 3-6h dip inside a steadier 24h trend beats chasing.
        for lookback, weight in ((3, -0.9), (6, -0.45), (12, 0.7), (24, 1.25), (48, 0.7)):
            r = log_ret(closes, lookback)
            if r is not None:
                score += weight * clamp(r, -0.35, 0.35)
        if len(closes) == 1:
            # First bar only: lean on intrabar strength and range position.
            score += 2.0 * clamp(self.intrabar[symbol], -0.1, 0.1)
            score += 0.05 * (self.range_pos[symbol] - 0.5)
        # Trend: fast EMA above slow EMA, scaled by price.
        if len(closes) >= 6:
            fast = ema_series(closes, 5)[-1]
            slow = ema_series(closes, 14)[-1]
            if slow > 0:
                score += 1.8 * clamp(fast / slow - 1.0, -0.12, 0.12)
        # Breakout: close near the top of its recent range is strength.
        window = closes[-18:]
        hi, lo = max(window), min(window)
        if hi > lo:
            score += 0.06 * ((closes[-1] - lo) / (hi - lo) - 0.5)
        # Penalties: volatility, drawdown from peak, thin pools.
        score -= 1.1 * realised_vol(closes)
        peak = max(closes[-36:])
        if peak > 0:
            score -= 0.9 * clamp(1.0 - closes[-1] / peak, 0.0, 0.4)
        cap = self.impact_cap_amount(symbol)
        if cap is not None and self.equity > 0:
            # A pool that cannot absorb ~5% of equity cheaply is penalised.
            thin = clamp(1.0 - cap / (0.05 * self.equity), 0.0, 1.0)
            score -= 0.08 * thin
        if symbol in DEFENSIVE:
            score += 0.012  # small steadiness prior, breaks ties defensively
        return score

    def regime_exposure(self, scores):
        """Total target exposure from breadth and median momentum."""
        moms = []
        above = 0
        counted = 0
        for s in self.symbols:
            closes = self.closes[s]
            r = log_ret(closes, 12)
            if r is None:
                r = log_ret(closes, 6)
            if r is None:
                r = self.intrabar[s]
            moms.append(r)
            if len(closes) >= 8:
                counted += 1
                if closes[-1] > ema_series(closes, 14)[-1]:
                    above += 1
        moms.sort()
        median_mom = moms[len(moms) // 2] if moms else 0.0
        breadth = (above / counted) if counted else 0.5
        strength = clamp(0.5 + 6.0 * median_mom + 0.85 * (breadth - 0.5), 0.0, 1.0)
        return EXPOSURE_MIN + (EXPOSURE_MAX - EXPOSURE_MIN) * strength

    def target_weights(self, scores):
        ranked = sorted(
            (s for s in self.symbols if scores.get(s) is not None),
            key=lambda s: (-scores[s], s),
        )
        if not ranked:
            return {}
        exposure = self.regime_exposure(scores)
        # Only hold names with a non-negative score, unless that leaves the
        # book empty in a weak tape, where the steadiest name keeps a floor.
        cooled = [
            s for s in ranked
            if s in self.positions
            or self.seq - self.last_risk_exit.get(s, -10 ** 9) >= EXIT_COOLDOWN
        ]
        chosen = [s for s in cooled if scores[s] > 0.02][:TOP_N]
        if not chosen:
            chosen = [next((s for s in ranked if s in DEFENSIVE), ranked[0])]
            exposure = min(exposure, 0.30)
        # Softmax over scores with a floor so the 4th name still matters.
        raw = {s: math.exp(clamp(6.0 * scores[s], -2.0, 2.0)) for s in chosen}
        total = sum(raw.values())
        weights = {}
        for s in chosen:
            weights[s] = min(MAX_WEIGHT, exposure * raw[s] / total)
        # Redistribute cap leftovers to uncapped names, once, deterministically.
        leftover = exposure - sum(weights.values())
        if leftover > 0.005:
            room = [s for s in chosen if weights[s] < MAX_WEIGHT - 1e-9]
            for s in room:
                add = min(MAX_WEIGHT - weights[s], leftover / max(1, len(room)))
                weights[s] += add
                leftover -= add
        return weights

    # -- order construction ---------------------------------------------------
    def next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def decide(self):
        if self.seq < self.warmup:
            return []  # warm-up bars: build history, orders would be rejected
        scores = {s: self.score_symbol(s) for s in self.symbols}
        targets = self.target_weights(scores)
        orders = []
        equity = max(1, self.equity)
        min_trade = max(self.min_notional, int(MIN_TRADE_FRAC * equity))

        # 1) Risk exits first: they free the book regardless of targets.
        exited = set()
        for symbol in sorted(self.positions):
            closes = self.closes[symbol]
            if not closes or self.positions[symbol][0] <= 0:
                continue
            price = closes[-1]
            peak = max(self.peak_since_entry.get(symbol, price), price)
            self.peak_since_entry[symbol] = peak
            cost_price = self.avg_cost_price(symbol)
            mom6 = log_ret(closes, 6)
            weak = mom6 is None or mom6 < 0
            sell_frac = 0.0
            if cost_price and price / cost_price - 1.0 <= HARD_STOP:
                sell_frac = 1.0
            elif peak > 0 and price <= peak * (1.0 - TRAIL_STOP) and weak:
                sell_frac = 1.0
            elif cost_price and price / cost_price - 1.0 >= TAKE_PROFIT and weak:
                sell_frac = 0.5
            if sell_frac > 0:
                qty = int(self.positions[symbol][0] * sell_frac)
                if qty > 0:
                    orders.append({
                        "side": "sell", "client_id": self.next_id(),
                        "symbol": symbol, "qty": str(qty),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
                    if sell_frac >= 1.0:
                        exited.add(symbol)
                        self.last_risk_exit[symbol] = self.seq

        # 2) Rebalance toward targets: trim overweight / exited names, then
        #    buy underweight names with cash actually on hand.  Scheduled
        #    rotation runs every few bars (risk exits above run every bar);
        #    an empty book always rebalances immediately.
        if self.positions and (self.seq - self.warmup) % REBALANCE_EVERY != 0:
            return orders[: self.max_orders]
        cash_left = self.cash
        for symbol in sorted(self.positions):
            if symbol in exited:
                continue
            held_value = self.position_value(symbol)
            target_value = targets.get(symbol, 0.0) * equity
            excess = held_value - target_value
            if excess > max(min_trade, REBALANCE_BAND * equity) and held_value > 0:
                qty = int(self.positions[symbol][0] * clamp(excess / held_value, 0.0, 1.0))
                if qty > 0:
                    orders.append({
                        "side": "sell", "client_id": self.next_id(),
                        "symbol": symbol, "qty": str(qty),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
        buys = []
        for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
            if symbol in exited:
                continue
            held_value = self.position_value(symbol)
            target_value = targets[symbol] * equity
            deficit = target_value - held_value
            # Fresh entries fire immediately; top-ups need a material gap.
            threshold = min_trade if held_value == 0 else max(min_trade, REBALANCE_BAND * equity)
            if deficit > threshold:
                buys.append((symbol, int(deficit)))
        for symbol, amount in buys:
            cap = self.impact_cap_amount(symbol)
            if cap is not None:
                amount = min(amount, cap)
            amount = min(amount, cash_left)
            if amount >= min_trade:
                orders.append({
                    "side": "buy", "client_id": self.next_id(),
                    "symbol": symbol, "notional_quote_units": str(amount),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                cash_left -= amount

        # 3) Minimum-trades guard: late in the run, if fills are still short
        #    of the guardrail, rotate a small slice into the best name not
        #    held (or trim the largest holding) to bank qualifying trades.
        if not orders and self.seq >= 40 and self.filled_trades < 10:
            ranked = sorted(
                (s for s in self.symbols if scores.get(s) is not None),
                key=lambda s: (-scores[s], s),
            )
            fresh = [s for s in ranked if s not in self.positions]
            amount = min(int(0.03 * equity), cash_left)
            if fresh and amount >= min_trade:
                orders.append({
                    "side": "buy", "client_id": self.next_id(),
                    "symbol": fresh[0], "notional_quote_units": str(amount),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
            elif self.positions:
                symbol = max(sorted(self.positions), key=lambda s: self.position_value(s))
                qty = int(self.positions[symbol][0] * 0.25)
                if qty > 0:
                    orders.append({
                        "side": "sell", "client_id": self.next_id(),
                        "symbol": symbol, "qty": str(qty),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
        return orders[: self.max_orders]

    # -- batch intake ---------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.meta:
                continue
            close = self.price_norm(symbol, bar["c"])
            open_ = self.price_norm(symbol, bar["o"])
            high = self.price_norm(symbol, bar["h"])
            low = self.price_norm(symbol, bar["l"])
            self.closes[symbol].append(close)
            self.ranges[symbol].append((high, low))
            self.intrabar[symbol] = (close / open_ - 1.0) if open_ > 0 else 0.0
            self.range_pos[symbol] = (
                clamp((close - low) / (high - low), 0.0, 1.0) if high > low else 0.5
            )
            self.depth[symbol] = [int(d) for d in bar.get("c_depth", [])]
            if symbol in self.positions and close > self.peak_since_entry.get(symbol, 0.0):
                self.peak_since_entry[symbol] = close
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account.get("positions", [])
            if int(p["qty"]) > 0
        }
        for symbol in list(self.peak_since_entry):
            if symbol not in self.positions:
                del self.peak_since_entry[symbol]
        for symbol in self.positions:
            if symbol not in self.peak_since_entry and self.closes[symbol]:
                self.peak_since_entry[symbol] = self.closes[symbol][-1]
        return self.decide()


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
    if bot is None:
        raise SystemExit("input ended before hello")


if __name__ == "__main__":
    main()
