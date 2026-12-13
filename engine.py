"""Concurrency-aware cost attribution + statistical settlement. Pure Python, no Stripe.

Cost model (decode on one GPU): one forward step serves the whole batch.
  step_cost(b) = ALPHA + BETA*b      ALPHA = weight load (shared), BETA = per-sequence KV work
  token cost at batch b = step_cost(b)/b = ALPHA/b + BETA
So a token's true cost depends on what it is batched with. Flat per-token pricing ignores that.
"""
import math
import random

# $2.50/GPU-hour, 25 ms decode step -> ~$1.74e-5 per step. BETA = 1% of ALPHA per sequence.
ALPHA = 2.50 / 3600 * 0.025
BETA = ALPHA * 0.01
MARKUP = 1.5            # price = marginal cost x markup
UNIT_USD = 0.0001       # 1 Stripe meter unit = 1/100 of a cent
TICKS = 1000
TOKENS = 1_000_000      # nano-usage events (one per generated token)

CUSTOMERS = {
    # name: (share of traffic, when they send: "peak" = with everyone else, "offpeak" = alone)
    "Acme Chat (peak hours)": (0.45, "peak"),
    "Globex Agents (steady)": (0.35, "steady"),
    "Initech Batch (off-peak)": (0.20, "offpeak"),
}


def batch_size(t):
    """Platform-wide concurrent sequences on the GPU at tick t: a daily load wave, 1..64."""
    day = 0.5 - 0.5 * math.cos(2 * math.pi * t / TICKS)   # 0 at night, 1 at midday
    return max(1, round(1 + 63 * day))


def token_price(b):
    return (ALPHA / b + BETA) * MARKUP


def weight(profile, t):
    day = 0.5 - 0.5 * math.cos(2 * math.pi * t / TICKS)
    return {"peak": day ** 2, "steady": 1.0, "offpeak": (1 - day) ** 2}[profile] + 1e-3


def simulate(seed=7):
    """Yield (tick, customer, cost_usd) for every token. Deterministic for a seed."""
    rng = random.Random(seed)
    for name, (share, profile) in CUSTOMERS.items():
        n = round(TOKENS * share)
        w = [weight(profile, t) for t in range(TICKS)]
        ticks = sorted(rng.choices(range(TICKS), weights=w, k=n))
        for t in ticks:
            yield t, name, token_price(batch_size(t))


def flat_rate(events):
    """Revenue-neutral flat per-token price: same total revenue, one price for every token."""
    return sum(c for _, _, c in events) / len(events)


class Settler:
    """Per-customer settlement. Turns millions of sub-cent costs into a few Stripe meter events.

    threshold: keep an exact running balance; emit `threshold` units each time it is crossed.
               Error per customer is always < one threshold; final flush rounds the remainder
               randomly (unbiased).
    lottery:   stateless Micali-Rivest style: each event of value v emits `threshold` units with
               probability v/threshold. Unbiased (E[billed] = actual) with no balance to keep,
               so it works across distributed edge nodes; variance shrinks as settlements grow.
    """

    def __init__(self, mode, threshold_units, seed=11):
        assert mode in ("threshold", "lottery")
        self.mode, self.T, self.rng = mode, threshold_units, random.Random(seed)
        self.balance = {}

    def add(self, customer, cost_usd):
        """Returns units to settle now (0 if nothing)."""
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
        """End of period: randomized rounding of what is left. Unbiased, at most one unit off."""
        out = {}
        for c, bal in self.balance.items():
            whole = math.floor(bal)
            out[c] = whole + (1 if self.rng.random() < bal - whole else 0)
        self.balance = {}
        return out


def run(mode="threshold", target_settlements=20, pricing="concurrency", seed=7):
    """Full simulated billing period. Returns a JSON-able report plus the settlement list."""
    events = list(simulate(seed))
    flat = flat_rate(events)
    actual_total = sum(c for _, _, c in events)
    T = max(1, round(actual_total / UNIT_USD / target_settlements))
    s = Settler(mode, T, seed=seed + 1000)

    per = {c: {"tokens": 0, "actual": 0.0, "flat": 0.0, "billed_units": 0} for c in CUSTOMERS}
    settlements, series = [], []
    cum_actual = cum_flat = 0.0
    cum_billed = 0
    step = max(1, len(events) // 400)
    for i, (t, c, cost) in enumerate(events_by_time(events)):
        charge = cost if pricing == "concurrency" else flat
        p = per[c]
        p["tokens"] += 1
        p["actual"] += cost
        p["flat"] += flat
        cum_actual += cost
        cum_flat += flat
        units = s.add(c, charge)
        if units:
            p["billed_units"] += units
            cum_billed += units
            settlements.append({"i": i, "tick": t, "customer": c, "units": units})
        if i % step == 0:
            series.append([i, round(cum_actual, 6), round(cum_billed * UNIT_USD, 6), round(cum_flat, 6), batch_size(t)])
    if mode == "threshold":
        for c, units in s.flush().items():
            if units:
                per[c]["billed_units"] += units
                cum_billed += units
                settlements.append({"i": len(events), "tick": TICKS, "customer": c, "units": units, "flush": True})
    series.append([len(events), round(cum_actual, 6), round(cum_billed * UNIT_USD, 6), round(cum_flat, 6), batch_size(TICKS - 1)])

    for p in per.values():
        p["billed"] = p["billed_units"] * UNIT_USD
        p["flat_vs_actual"] = p["flat"] / p["actual"]
    return {
        "mode": mode, "pricing": pricing, "events": len(events), "threshold_units": T,
        "threshold_usd": T * UNIT_USD, "settlements": settlements, "series": series,
        "actual_usd": actual_total, "billed_usd": cum_billed * UNIT_USD, "flat_price_per_token": flat,
        "per_customer": per,
        "price_range": [token_price(64), token_price(1)],
    }


def events_by_time(events):
    return sorted(events, key=lambda e: e[0])


if __name__ == "__main__":
    r = run("threshold")
    err = abs(r["billed_usd"] - r["actual_usd"])
    assert len(r["settlements"]) <= 30, len(r["settlements"])
    assert err < len(CUSTOMERS) * 2 * UNIT_USD, err          # threshold: off by < 1 unit per customer
    for c, p in r["per_customer"].items():
        assert abs(p["billed"] - p["actual"]) < 2 * UNIT_USD, (c, p)
    # off-peak customer runs alone on the GPU: true cost much higher than flat says
    assert r["per_customer"]["Initech Batch (off-peak)"]["flat_vs_actual"] < 1
    assert r["per_customer"]["Acme Chat (peak hours)"]["flat_vs_actual"] > 1
    # lottery: unbiased on average across seeds
    tot = [run("lottery", 200, seed=k)["billed_usd"] / r["actual_usd"] for k in range(5)]
    assert 0.85 < sum(tot) / len(tot) < 1.15, tot
    print(f"{r['events']:,} events -> {len(r['settlements'])} settlements; actual ${r['actual_usd']:.4f} billed ${r['billed_usd']:.4f}")
    lo, hi = r["price_range"]
    print(f"per-token true price ranges {hi/lo:.0f}x between batch 1 and 64")
    for c, p in r["per_customer"].items():
        print(f"  {c:28s} actual ${p['actual']:.4f}  flat ${p['flat']:.4f}  flat/actual {p['flat_vs_actual']:.2f}x")
    print("lottery billed/actual over 5 seeds:", [round(x, 3) for x in tot])
