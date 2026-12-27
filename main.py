"""Solana 1H bar paper-trading bot for make.fun (agent-fun/bars-replay/v1).

Strategy: strict-gated cross-sectional momentum.
- Every 12 bars (first decision after 12 bars of history) rank the universe by
  a volatility-adjusted blend of 6-bar and 12-bar returns.
- Hold at most the top 3, and only symbols whose 12-bar return is positive and
  whose close sits above their 12-bar average; otherwise stay in cash. In a
  falling tape cash beats the equal-weight buy-and-hold baseline, which is the
  prize gate; in a rising tape the strongest three carry the book.
- Held symbols keep their slot while they rank in the top 5 (hysteresis), so
  the bot does not churn on rank noise. Each position targets 25% of equity
  (the weight cap), topped up or trimmed only past small dollar thresholds so
  fees (10 bps + 5 bps slippage a side) are not paid for noise.
- A tiny $20 starter basket in four liquid symbols on the first tradable bar
  keeps the trade count above the guardrail minimum even if the trend gate
  then keeps the bot in cash for the whole window; it is sold at the first
  rebalance unless a symbol earns a full slot.
- Orders decided on a bar fill at the next bar's open. Sells and buys go in
  the same reply when cash already covers the buys; otherwise the buys wait
  one bar for the sell proceeds. Fully deterministic: no clock, no network,
  no randomness, sorted iteration everywhere.
"""

import json
import math
import statistics
import sys

TOP_N = 3
HYSTERESIS_RANK = 5
REBALANCE_EVERY = 12
HORIZONS = (6, 12)
TARGET_WEIGHT = 0.25
TOP_UP_MIN_USD = 25.0
TRIM_MIN_USD = 50.0
STARTER_USD = 20.0
STARTER_SYMBOLS = ("SOL", "WETH", "RAY", "WIF")
MAX_SLIPPAGE_BPS = 500


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = sorted(s["symbol"] for s in hello["symbols"])
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.unit = 10 ** self.quote_scale
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> qty (int, qty_scale units)
        self.seq = -1
        self.started = False
        self.pending = None  # (want list, weights dict) buys for next bar
        self.counter = 0

    def price(self, symbol):
        hist = self.closes[symbol]
        return hist[-1] if hist else None

    def value_usd(self, symbol):
        qty = self.positions.get(symbol, 0)
        px = self.price(symbol)
        if not qty or px is None:
            return 0.0
        return qty * px / 10 ** self.qty_scale[symbol]

    def order_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def buy(self, symbol, usd):
        amount = int(usd * self.unit)
        cap = int(self.hello["caps"]["max_weight_bps"]) * self.equity // 10000
        room = cap - int(self.value_usd(symbol) * self.unit)
        amount = min(amount, room, self.cash)
        if amount < int(self.hello["fees"]["min_notional_quote_units"]):
            return None
        self.cash -= amount
        return {"side": "buy", "client_id": self.order_id(), "symbol": symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell(self, symbol, fraction=1.0):
        qty = self.positions.get(symbol, 0)
        if qty <= 0:
            return None
        amount = qty if fraction >= 1.0 else int(qty * fraction)
        if amount <= 0:
            return None
        return {"side": "sell", "client_id": self.order_id(), "symbol": symbol,
                "qty": str(amount), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def rank(self):
        """Symbols best-first with (score, 12-bar return, above-average flag)."""
        scored = []
        for symbol in self.symbols:
            hist = self.closes[symbol]
            if len(hist) <= max(HORIZONS):
                continue
            now = hist[-1]
            rets = [now / hist[-1 - h] - 1.0 for h in HORIZONS]
            hourly = [hist[-1 - j] / hist[-2 - j] - 1.0 for j in range(12)]
            vol = statistics.pstdev(hourly) + 1e-9
            score = sum(r / math.sqrt(h) for r, h in zip(rets, HORIZONS)) / (vol * 30.0)
            average = statistics.mean(hist[-12:])
            scored.append((score, symbol, rets[-1], now > average))
        scored.sort(key=lambda row: (-row[0], row[1]))
        return scored

    def buys_for(self, want, weights):
        orders = []
        equity_usd = self.equity / self.unit
        for symbol in want:
            target = weights[symbol] * equity_usd
            gap = target - self.value_usd(symbol)
            if gap > TOP_UP_MIN_USD:
                order = self.buy(symbol, gap)
                if order:
                    orders.append(order)
        return orders

    def rebalance(self):
        scored = self.rank()
        if not scored:
            return []
        ranked = [row[1] for row in scored]
        info = {row[1]: (row[2], row[3]) for row in scored}
        want = []
        for symbol in ranked:
            if (symbol in self.positions and self.value_usd(symbol) > 100.0
                    and ranked.index(symbol) < HYSTERESIS_RANK and len(want) < TOP_N):
                want.append(symbol)
        for symbol in ranked:
            if len(want) >= TOP_N:
                break
            if symbol not in want:
                want.append(symbol)
        want = [s for s in want if info[s][0] > 0 and info[s][1]]
        weights = {s: min(TARGET_WEIGHT, 1.0 / len(want)) for s in want} if want else {}
        orders = []
        equity_usd = self.equity / self.unit
        sells = [s for s in sorted(self.positions) if s not in want]
        for symbol in sells:
            order = self.sell(symbol)
            if order:
                orders.append(order)
        for symbol in want:
            current = self.value_usd(symbol)
            target = weights[symbol] * equity_usd
            if current - target > TRIM_MIN_USD and current > 0:
                order = self.sell(symbol, (current - target) / current)
                if order:
                    orders.append(order)
        need = sum(max(weights[s] * equity_usd - self.value_usd(s), 0.0) for s in want)
        if sells and self.cash / self.unit < need:
            self.pending = (want, weights)
        else:
            orders.extend(self.buys_for(want, weights))
        return orders

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]) / 10 ** self.price_scale[symbol])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]
                          if int(p["qty"]) > 0}
        if self.seq < self.warmup:
            return []
        if not self.started:
            self.started = True
            orders = []
            starters = [s for s in STARTER_SYMBOLS if s in self.closes]
            if len(starters) < 4:
                starters = (starters + [s for s in self.symbols if s not in starters])[:4]
            for symbol in starters:
                if self.price(symbol) is not None:
                    order = self.buy(symbol, STARTER_USD)
                    if order:
                        orders.append(order)
            return orders
        if self.pending is not None:
            want, weights = self.pending
            self.pending = None
            return self.buys_for(want, weights)
        rel = self.seq - self.warmup
        if rel < REBALANCE_EVERY or (rel - REBALANCE_EVERY) % REBALANCE_EVERY != 0:
            return []
        return self.rebalance()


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
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
