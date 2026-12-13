"""Live load-based pricing + statistical settlement. Pure Python, no Stripe.

Price of a token depends on GPU load u (0..1) at the moment it runs:
  price(u) = FLOOR + CONGESTION * u**2
FLOOR      = marginal cost when GPUs are idle anyway (energy + KV memory): near zero.
CONGESTION = opportunity cost of a scarce batch slot: grows as the GPU fills up.
Compared against flat per-token (OpenAI-style) and fixed peak/off-peak windows (DeepSeek-style).
All three are calibrated revenue-neutral on baseline traffic, so differences are pure fairness.
"""
import math
import random

FLOOR = 0.40e-6          # $ per token at idle (~$0.40 / 1M tokens)
CONGESTION = 9.0e-6      # extra $ per token at a full GPU (~$9.40 / 1M at peak)
UNIT_USD = 0.0001        # 1 Stripe meter unit = 1/100 of a cent
TICKS = 1000             # one simulated day
TOKENS = 1_000_000       # nano-usage events (one per generated token)
PEAK_HOURS = (9, 18)     # time-window pricing: 09:00-18:00 is "peak"

CUSTOMERS = {
    # name: (share of tokens, traffic profile)
    "Acme Chat (peak hours)": (0.45, "peak"),
    "Globex Agents (steady)": (0.35, "steady"),
    "Initech Batch (flexible)": (0.20, "flexible"),
}
FLEXIBLE = "Initech Batch (flexible)"


def load(t):
    """Platform-wide GPU utilisation at tick t: daily wave, 0.05 at night to 0.98 at midday."""
    day = 0.5 - 0.5 * math.cos(2 * math.pi * t / TICKS)
    return 0.05 + 0.93 * day


def hour(t):
    return 24 * t / TICKS


def live_price(u):
    return FLOOR + CONGESTION * u * u


def weight(profile, t, shift):
    u = load(t)
    if profile == "peak":
        return u ** 2 + 1e-3
    if profile == "flexible" and shift:
        return (live_price(0.05) / live_price(u)) ** 3   # moves work to where the quote is cheap
    return 1.0


def simulate(seed=7, shift=False):
    """Return [(tick, customer)] for every token, sorted by time."""
    rng = random.Random(seed)
    events = []
    for name, (share, profile) in CUSTOMERS.items():
        w = [weight(profile, t, shift) for t in range(TICKS)]
        events += [(t, name) for t in rng.choices(range(TICKS), weights=w, k=round(TOKENS * share))]
    events.sort()
    return events


def price_table(seed=7):
    """Per-tick price for each pricing model, calibrated revenue-neutral on baseline traffic."""
    base = simulate(seed, shift=False)
    live = [live_price(load(t)) for t in range(TICKS)]
    total = sum(live[t] for t, _ in base)
    flat = total / len(base)
    peak_n = sum(1 for t, _ in base if PEAK_HOURS[0] <= hour(t) < PEAK_HOURS[1])
    # window: peak price = 2x off-peak (DeepSeek's ratio), scaled so revenue matches
    off = total / (2 * peak_n + (len(base) - peak_n))
    window = [2 * off if PEAK_HOURS[0] <= hour(t) < PEAK_HOURS[1] else off for t in range(TICKS)]
    return {"live": live, "flat": [flat] * TICKS, "window": window}


class Settler:
    """Per-customer settlement. Turns millions of sub-cent costs into a few Stripe meter events.

    threshold: exact running balance; emit `threshold` units each time it is crossed, randomized
               rounding of the leftover at period close (unbiased, < 1 unit off per customer).
    lottery:   stateless Micali-Rivest style: an event worth v units emits T units with
               probability v/T. E[billed] = actual with no shared balance, so independent
               inference nodes can settle on their own. Variance falls as settlements grow.
    """

    def __init__(self, mode, threshold_units, seed=11):
        assert mode in ("threshold", "lottery")
        self.mode, self.T, self.rng = mode, threshold_units, random.Random(seed)
        self.balance = {}

    def add(self, customer, cost_usd):
        units = cost_usd / UNIT_USD
        if self.mode == "lottery":
            return self.T if self.rng.random() < units / self.T else 0
        bal = self.balance.get(customer, 0.0) + units
        out = 0
        while bal >= self.T:
            bal -= self.T
            out += self.T
        self.balance[customer] = bal
        return out

    def flush(self):
        out = {}
        for c, bal in self.balance.items():
            whole = math.floor(bal)
            out[c] = whole + (1 if self.rng.random() < bal - whole else 0)
        self.balance = {}
        return out


def run(mode="threshold", pricing="live", shift=False, target_settlements=20, seed=7):
    assert pricing in ("live", "flat", "window")
    prices = price_table(seed)
    events = simulate(seed, shift)
    p = prices[pricing]
    actual_total = sum(p[t] for t, _ in events)
    T = max(1, round(actual_total / UNIT_USD / target_settlements))
    s = Settler(mode, T, seed=seed + 1000)

    per = {c: {"tokens": 0, "live": 0.0, "flat": 0.0, "window": 0.0, "billed_units": 0} for c in CUSTOMERS}
    settlements, series = [], []
    cum = {"live": 0.0, "flat": 0.0, "window": 0.0}
    cum_billed = 0
    step = max(1, len(events) // 400)
    for i, (t, c) in enumerate(events):
        pc = per[c]
        pc["tokens"] += 1
        for k in cum:
            pc[k] += prices[k][t]
            cum[k] += prices[k][t]
        units = s.add(c, p[t])
        if units:
            pc["billed_units"] += units
            cum_billed += units
            settlements.append({"i": i, "tick": t, "customer": c, "units": units, "load": round(load(t), 2)})
        if i % step == 0:
            series.append([i, round(cum["live"], 6), round(cum_billed * UNIT_USD, 6),
                           round(cum["flat"], 6), round(cum["window"], 6), round(load(t), 3)])
    if mode == "threshold":
        for c, units in s.flush().items():
            if units:
                per[c]["billed_units"] += units
                cum_billed += units
                settlements.append({"i": len(events), "tick": TICKS, "customer": c, "units": units, "flush": True})
    series.append([len(events), round(cum["live"], 6), round(cum_billed * UNIT_USD, 6),
                   round(cum["flat"], 6), round(cum["window"], 6), round(load(TICKS - 1), 3)])
    for pc in per.values():
        pc["billed"] = pc["billed_units"] * UNIT_USD
    peak_util = max(load(t) for t in range(TICKS))
    return {
        "mode": mode, "pricing": pricing, "shift": shift, "events": len(events),
        "threshold_units": T, "threshold_usd": T * UNIT_USD, "settlements": settlements,
        "series": series, "actual_usd": actual_total, "billed_usd": cum_billed * UNIT_USD,
        "per_customer": per, "price_range": [live_price(0.05), live_price(peak_util)],
        "flat_price": prices["flat"][0], "window_prices": [min(prices["window"]), max(prices["window"])],
    }


def quote(t):
    """Live price quote at tick t, per 1M tokens."""
    u = load(t)
    return {"load": round(u, 3), "usd_per_m": round(live_price(u) * 1e6, 4), "hour": round(hour(t), 2)}


if __name__ == "__main__":
    r = run()
    err = abs(r["billed_usd"] - r["actual_usd"])
    assert len(r["settlements"]) <= 30, len(r["settlements"])
    for c, pc in r["per_customer"].items():
        assert abs(pc["billed"] - pc["live"]) < 2 * UNIT_USD, (c, pc)
    # revenue-neutral calibration on baseline traffic
    tot = {k: sum(pc[k] for pc in r["per_customer"].values()) for k in ("live", "flat", "window")}
    assert abs(tot["flat"] / tot["live"] - 1) < 1e-9 and abs(tot["window"] / tot["live"] - 1) < 1e-9, tot
    # peak-hour traffic pays more under live pricing than under flat; flexible work saves by shifting
    acme = r["per_customer"]["Acme Chat (peak hours)"]
    assert acme["live"] > acme["flat"]
    sh = run(shift=True)
    ini0, ini1 = r["per_customer"][FLEXIBLE]["live"], sh["per_customer"][FLEXIBLE]["live"]
    assert ini1 < 0.5 * ini0, (ini0, ini1)
    # lottery is unbiased on average
    ratios = [run("lottery", target_settlements=200, seed=k)["billed_usd"] / run("lottery", target_settlements=200, seed=k)["actual_usd"] for k in range(3)]
    assert 0.85 < sum(ratios) / len(ratios) < 1.15, ratios

    print(f"{r['events']:,} events -> {len(r['settlements'])} settlements; actual ${r['actual_usd']:.4f} billed ${r['billed_usd']:.4f}")
    lo, hi = r["price_range"]
    print(f"live price ${lo*1e6:.2f}/M at night .. ${hi*1e6:.2f}/M at peak ({hi/lo:.0f}x); flat ${r['flat_price']*1e6:.2f}/M; "
          f"window ${r['window_prices'][0]*1e6:.2f}/${r['window_prices'][1]*1e6:.2f}")
    for c, pc in r["per_customer"].items():
        print(f"  {c:28s} flat ${pc['flat']:.4f}  window ${pc['window']:.4f}  live ${pc['live']:.4f}")
    print(f"Initech shifting to cheap quotes: live ${ini0:.4f} -> ${ini1:.4f} ({(1-ini1/ini0)*100:.0f}% cheaper)")
    print("lottery billed/actual:", [round(x, 3) for x in ratios])
