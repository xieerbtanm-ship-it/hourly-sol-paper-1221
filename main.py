#!/usr/bin/env python3
"""Hourly SOL/USDC paper-trading bot for make.fun bars-replay/v1.

Deterministic, stdlib-only, no clock/network/random. Reads newline JSON
(hello, batch..., done) on stdin and writes exactly one reply line per
batch on stdout, echoing seq. Malformed lines are ignored (no orders);
a malformed batch that still carries a usable seq gets an empty reply.

Strategy (72 hourly bars, 7 symbols, long-only, 25% weight cap):
  * Cold start: seed ~72% of equity across the six most liquid / calmest
    symbols on the first tradable bar, so upside participation does not
    wait for a lookback window that a 3-day window cannot afford.
  * Every 6 bars thereafter, rebalance toward target weights built from
    volatility-adjusted momentum (3/6/12/24h returns, shorter horizons
    weighted more because fills lag one bar) over the top-4 symbols.
  * Total exposure scales with market breadth (share of symbols with
    positive 6h momentum and price above their mean): near-full when
    breadth is strong (to keep up with / beat buy-and-hold in a rally),
    cut toward ~20% when breadth collapses (drawdown control).
  * Turnover control: only trade weight gaps above 3.5% of equity;
    per-order slippage guard 120 bps; respect cash, weight cap,
    order/position caps and the $1 minimum notional at all times.
Paper trading only; nothing here places real orders.
"""
import json
import math
import sys

DEFENSIVE = ("SOL", "JITOSOL", "WETH", "RAY")


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _f(v, default=0.0):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except Exception:
        return default


class Bot:
    def __init__(self):
        self.symbols = {}          # symbol -> {price_scale, qty_scale}
        self.caps = {"max_open_positions": 10, "max_orders_per_bar": 16,
                     "max_weight_bps": 2500}
        self.min_notional = 1_000_000
        self.quote_scale = 6
        self.warmup = 0
        self.history = {}          # symbol -> [close float, ...]
        self.range_pct = {}        # symbol -> latest (h-l)/c
        self.depth = {}            # symbol -> min c_depth (float, USDC raw)
        self.cash = 0
        self.equity = 0
        self.positions = {}        # symbol -> qty int
        self.counter = 0
        self.seeded = False
        self.last_rebalance = -10

    # ---------- protocol ----------
    def on_hello(self, msg):
        try:
            for s in msg.get("symbols") or []:
                name = s.get("symbol")
                if isinstance(name, str) and name:
                    self.symbols[name] = {
                        "price_scale": _int(s.get("price_scale"), 6),
                        "qty_scale": _int(s.get("qty_scale"), 6),
                    }
            caps = msg.get("caps") or {}
            for k in self.caps:
                if _int(caps.get(k), 0) > 0:
                    self.caps[k] = _int(caps.get(k))
            fees = msg.get("fees") or {}
            if _int(fees.get("min_notional_quote_units"), 0) > 0:
                self.min_notional = _int(fees.get("min_notional_quote_units"))
            cap = msg.get("capital") or {}
            self.quote_scale = _int(cap.get("quote_scale"), 6)
            self.cash = self.equity = _int(cap.get("quote_units"))
            self.warmup = max(0, _int(msg.get("warmup_bars"), 0))
        except Exception:
            pass

    def on_batch(self, msg):
        seq = msg.get("seq")
        try:
            self._ingest(msg)
            orders = self._decide(_int(seq, -1))
        except Exception:
            orders = []
        return {"type": "reply", "seq": seq if isinstance(seq, int) else _int(seq),
                "orders": orders}

    def _ingest(self, msg):
        for bar in msg.get("bars") or []:
            try:
                sym = bar.get("symbol")
                close = _f(bar.get("c"))
                if not isinstance(sym, str) or close <= 0:
                    continue
                if sym not in self.symbols:
                    self.symbols[sym] = {"price_scale": 6, "qty_scale": 6}
                hist = self.history.setdefault(sym, [])
                hist.append(close)
                if len(hist) > 96:
                    del hist[:-96]
                hi, lo = _f(bar.get("h")), _f(bar.get("l"))
                if hi >= lo > 0:
                    self.range_pct[sym] = (hi - lo) / close
                depths = [_f(d) for d in (bar.get("c_depth") or []) if _f(d) > 0]
                if depths:
                    self.depth[sym] = min(depths)
            except Exception:
                continue
        acct = msg.get("account") or {}
        if acct:
            self.cash = _int(acct.get("cash_quote_units"), self.cash)
            self.equity = _int(acct.get("equity_quote_units"), self.equity)
            pos = {}
            for p in acct.get("positions") or []:
                try:
                    q = _int(p.get("qty"))
                    if q > 0 and isinstance(p.get("symbol"), str):
                        pos[p["symbol"]] = q
                except Exception:
                    continue
            self.positions = pos
        if self.equity <= 0:
            self.equity = max(self.cash, 0)

    # ---------- valuation ----------
    def value(self, sym):
        """Current position value in quote units at latest close."""
        qty = self.positions.get(sym, 0)
        hist = self.history.get(sym)
        if qty <= 0 or not hist:
            return 0
        meta = self.symbols.get(sym, {"price_scale": 6, "qty_scale": 6})
        exp = self.quote_scale - meta["qty_scale"] - meta["price_scale"]
        return int(qty * hist[-1] * (10.0 ** exp))

    # ---------- signals ----------
    def _ret(self, hist, n):
        if len(hist) > n and hist[-1 - n] > 0:
            return hist[-1] / hist[-1 - n] - 1.0
        return None

    def _vol(self, hist):
        rets = [hist[i] / hist[i - 1] - 1.0
                for i in range(max(1, len(hist) - 24), len(hist))
                if hist[i - 1] > 0]
        if len(rets) < 3:
            return max(self.range_pct.get("", 0.01), 0.008)
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return min(max(math.sqrt(var), 0.003), 0.08)

    def _score(self, sym):
        hist = self.history.get(sym) or []
        if len(hist) < 2:
            return 0.0, 0.01
        vol = self._vol(hist)
        trend, wsum = 0.0, 0.0
        for n, w in ((3, 0.35), (6, 0.35), (12, 0.20), (24, 0.10)):
            r = self._ret(hist, n)
            if r is not None:
                trend += w * r
                wsum += w
        if wsum == 0:
            r = hist[-1] / hist[0] - 1.0 if hist[0] > 0 else 0.0
            trend, wsum = r, 1.0
        trend /= wsum
        # Volatility-adjusted, squashed so one wild mover cannot dominate.
        return math.tanh(trend / (2.5 * vol)), vol

    def _breadth(self):
        good = total = 0
        for sym, hist in self.history.items():
            if len(hist) < 4:
                continue
            total += 1
            r6 = self._ret(hist, min(6, len(hist) - 1))
            mean = sum(hist[-12:]) / len(hist[-12:])
            if (r6 is not None and r6 > 0) or hist[-1] > mean:
                good += 1
        return good / total if total else 0.5

    # ---------- decisions ----------
    def _decide(self, seq):
        if seq < self.warmup or self.equity <= 0:
            return []
        live = [s for s in self.symbols if self.history.get(s)]
        if not live:
            return []
        if not self.seeded and not self.positions:
            self.seeded = True
            self.last_rebalance = seq
            return self._seed(live)
        # Rebalance every 4 bars; also react sooner if breadth collapses.
        breadth = self._breadth()
        due = seq - self.last_rebalance >= 6
        panic = breadth <= 0.15 and seq - self.last_rebalance >= 2 and self.positions
        if not (due or panic):
            return []
        self.last_rebalance = seq
        return self._rebalance(live, breadth)

    def _seed(self, live):
        # Rank by calmness and depth; defensive majors get a small bonus.
        def rank(sym):
            calm = 1.0 / (0.004 + self.range_pct.get(sym, 0.02))
            depth = math.log10(self.depth.get(sym, 1e6) + 1.0)
            bonus = 1.25 if sym in DEFENSIVE else 1.0
            return calm * depth * bonus
        picks = sorted(live, key=lambda s: (-rank(s), s))[:6]
        cap_w = self.caps["max_weight_bps"] / 10000.0
        weights = {}
        total_rank = sum(rank(s) for s in picks) or 1.0
        for s in picks:
            weights[s] = min(cap_w - 0.01, 0.60 * rank(s) / total_rank + 0.02)  # sums to ~0.72
        return self._orders_for(weights)

    def _rebalance(self, live, breadth):
        scored = []
        for sym in live:
            score, vol = self._score(sym)
            scored.append((sym, score, vol))
        scored.sort(key=lambda x: (-x[1], x[0]))
        # Exposure from breadth: strong tape -> ~0.92, weak tape -> ~0.20.
        exposure = 0.20 + 0.72 * breadth
        median_score = sorted(s for _, s, _ in scored)[len(scored) // 2]
        if median_score < -0.35:
            exposure = min(exposure, 0.30)
        elif median_score > 0.35:
            exposure = max(exposure, 0.85)
        exposure = min(max(exposure, 0.15), 0.92)

        picks = [(s, sc, v) for s, sc, v in scored if sc > 0.05][:4]
        if not picks:
            # No positive trend: keep a small defensive toe-hold only.
            picks = [(s, sc, v) for s, sc, v in scored if s in DEFENSIVE][:2]
            exposure = min(exposure, 0.25)
        cap_w = self.caps["max_weight_bps"] / 10000.0 - 0.01
        raw = {}
        for sym, score, vol in picks:
            raw[sym] = (0.35 + max(score, 0.0)) / (0.5 + 40.0 * vol)
        total = sum(raw.values()) or 1.0
        weights = {s: min(cap_w, exposure * r / total) for s, r in raw.items()}
        # Redistribute any cap-clipped remainder once, respecting the cap.
        leftover = exposure - sum(weights.values())
        for sym in sorted(weights, key=lambda s: -raw[s]):
            if leftover <= 0.005:
                break
            add = min(cap_w - weights[sym], leftover)
            if add > 0:
                weights[sym] += add
                leftover -= add
        return self._orders_for(weights)

    def _orders_for(self, weights):
        equity = float(self.equity)
        max_orders = self.caps["max_orders_per_bar"]
        orders, cash_left = [], self.cash
        open_after = set(self.positions)
        # Sells first (they do not fund same-reply buys, but trim risk).
        for sym in sorted(set(list(self.positions) + list(weights))):
            if len(orders) >= max_orders:
                break
            cur = self.value(sym)
            target = weights.get(sym, 0.0) * equity
            gap = target - cur
            if gap < -0.035 * equity and cur > 0:
                qty_held = self.positions.get(sym, 0)
                frac = min(1.0, -gap / cur)
                qty = int(qty_held * frac)
                if frac > 0.97:
                    qty = qty_held
                # Skip dust sells below the minimum notional unless closing.
                if qty > 0 and (cur * frac >= self.min_notional or qty == qty_held):
                    orders.append(self._order("sell", sym, qty=qty))
                    if qty == qty_held:
                        open_after.discard(sym)
        # Buys, largest gap first, bounded by cash actually on hand.
        gaps = []
        for sym, w in weights.items():
            gap = w * equity - self.value(sym)
            if gap > 0.035 * equity:
                gaps.append((gap, sym))
        for gap, sym in sorted(gaps, key=lambda x: (-x[0], x[1])):
            if len(orders) >= max_orders:
                break
            if sym not in open_after and len(open_after) >= self.caps["max_open_positions"]:
                continue
            spend = int(min(gap, cash_left * 0.995))
            if spend < self.min_notional:
                continue
            orders.append(self._order("buy", sym, notional=spend))
            cash_left -= spend
            open_after.add(sym)
        return orders[:max_orders]

    def _order(self, side, sym, qty=None, notional=None):
        self.counter += 1
        order = {"side": side, "client_id": "o%d" % self.counter,
                 "symbol": sym, "max_slippage_bps": 120}
        if side == "buy":
            order["notional_quote_units"] = str(int(notional))
        else:
            order["qty"] = str(int(qty))
        # Stable key order on the wire.
        keys = (("side", "client_id", "symbol", "notional_quote_units",
                 "max_slippage_bps") if side == "buy" else
                ("side", "client_id", "symbol", "qty", "max_slippage_bps"))
        return {k: order[k] for k in keys}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue  # malformed line: degrade, never crash
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        try:
            if kind == "hello":
                bot.on_hello(msg)
            elif kind == "batch":
                reply = bot.on_batch(msg)
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
            # unknown types are ignored
        except Exception:
            if kind == "batch":
                try:
                    seq = msg.get("seq")
                    out.write(json.dumps(
                        {"type": "reply",
                         "seq": seq if isinstance(seq, int) else 0,
                         "orders": []}, separators=(",", ":")) + "\n")
                    out.flush()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
