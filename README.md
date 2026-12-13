# MeterFair: statistical settlement for AI usage on Stripe

**Track:** Micro-Transactions / Usage-Based · **Stack:** Python stdlib server + Stripe SDK, one HTML page

## Problem
AI usage is millions of sub-cent events. Charging each one on card rails is impossible (fixed per-auth fees dwarf the amount), so teams fall back to coarse monthly invoices that nobody can audit.
Flat per-token prices are also wrong. A GPU step serves the whole batch, so a token's real cost depends on what it's batched with: in our model it costs **39× more** at batch 1 than at batch 64.

## What it does
1. **Concurrency-aware pricing.** Each token is priced at `(α/b + β) × markup`, where `b` is the live GPU batch size. α is the shared weight-load cost per step and β the per-sequence KV cost. Defaults: $2.50/GPU-hr, 25 ms step.
2. **Statistical settlement.** Sub-cent costs accumulate per customer and settle to a **Stripe Billing Meter event** only when a threshold is crossed. **1,000,000 usage events → 21 meter events.** Billed equals true cost to within one meter unit ($0.0001) per customer, because leftovers at period close use unbiased randomized rounding.
   - **Lottery mode (Micali–Rivest):** stateless. Each event of value `v` emits a `T`-unit settlement with probability `v/T`. It's unbiased (`E[billed] = actual`) and needs no shared balance, so edge nodes can settle independently; variance falls as settlements grow. The demo shows the trade-off live.
3. **Stripe billing loop.** A Meter (sum) feeds a metered Price, then a Subscription, prepaid **Credit grants** drawn down by usage, **invoice previews**, **top-ups** as new credit grants, and **webhooks**. Each meter event carries an `identifier` for idempotency, so retries never double-bill.

## Result (seeded simulation, 3 customers, 1M tokens)
| Customer | True cost | Flat per-token | Flat ÷ true |
|---|---|---|---|
| Acme Chat (peak hours) | $0.36 | $1.46 | **4.03× overcharged** |
| Globex Agents (steady) | $1.28 | $1.13 | 0.88× |
| Initech Batch (off-peak) | $1.59 | $0.65 | 0.41× (subsidised) |

The flat price is revenue-neutral (same total), but it moves money from peak-hour customers to off-peak ones.

## Run
```bash
python3 -m venv .venv && .venv/bin/pip install stripe
echo "STRIPE_SECRET_KEY=sk_test_..." > .env        # sandbox key; live keys are refused
.venv/bin/python engine.py                         # self-check: asserts the numbers above
.venv/bin/python server.py                         # http://localhost:8000 → "Set up Stripe objects" → Run
stripe listen --forward-to localhost:8000/webhook  # optional: put the whsec_ in .env as STRIPE_WEBHOOK_SECRET
```
With no key it runs in dry-run mode: same engine, no Stripe calls.

## Honest limits
- The GPU cost model is a calibrated two-parameter model, not production telemetry. α and β are knobs in `engine.py`, and real deployments would feed measured batch occupancy.
- The traffic is simulated; Stripe objects and meter events are real (sandbox).
- Lottery mode with ~20 settlements has ~±10% variance per period. That's why threshold mode is the default and lottery is for stateless or edge settlement at higher settlement counts.
