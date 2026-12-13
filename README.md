# MeterFair: live load-based pricing for AI usage, settled on Stripe

**Tracks:** Usage-Based · Micro-Transactions · **Stack:** Python stdlib server + Stripe SDK, one HTML page

## Problem
AI inference is priced as if every token cost the same. It doesn't. A GPU at 5% load at night has idle capacity worth almost nothing; at midday peak every batch slot is scarce. Today's options are blunt:
- **Flat per-token** (most APIs): the same price at 3 am and at peak.
- **Fixed tiers / clock windows** (OpenAI Flex/Priority, DeepSeek off-peak): better, but static and coarse, the same for everyone in a window.

As a result, peak traffic underpays for the scarcity it causes, flexible work overpays for capacity nobody else wants, and idle GPUs earn nothing.

## What MeterFair does
1. **Live load-based price per request:** `price(u) = floor + congestion × u²`, where `u` is live GPU load. In the demo that runs from **$0.42/M tokens at night to $9.04/M at peak (21×)**.
2. **Upfront quote:** `GET /api/quote` returns the price before the request runs (valid 30 s). Flexible jobs wait for a cheap quote, which moves load into idle hours.
3. **Statistical settlement on Stripe:** 1,000,000 sub-cent usage events become **21 Stripe Billing Meter events**, and the billed total matches what's owed to within one meter unit ($0.0001) per customer. The **lottery mode** (after Micali–Rivest) is stateless: each event settles a full threshold with probability `value/threshold`, unbiased, with no shared counter, so independent inference nodes can each bill Stripe directly.
4. **Stripe end to end:** a Meter (sum) feeds a metered Price, then a Subscription per customer, prepaid **Credit grants** drawn down by usage, **top-ups** as new credit grants, **invoice previews** showing credits applied, and **signed webhooks**. Each meter event has an `identifier`, so retries never double-bill.

## Results (seeded simulation, 1M tokens, 3 customers; all prices revenue-neutral)
| Customer | Flat | Peak/off-peak window | Live load |
|---|---|---|---|
| Acme Chat (peak hours) | $2.28 | $2.58 | **$3.00** (pays for scarcity) |
| Globex Agents (steady) | $1.77 | $1.58 | $1.32 |
| Initech Batch (flexible) | $1.01 | $0.90 | $0.75 |

When Initech follows the live quotes, its bill drops from **$0.75 to $0.10 (86% cheaper)** because its work moves into idle GPU hours.

## Prior art (and what's new)
Stripe Meters, Stripe token billing and Metronome already meter usage. OpenAI offers Flex and Priority tiers, and DeepSeek has off-peak windows. Concurrency-aware cost estimation is in recent research (arXiv 2606.11690). Probabilistic micropayments come from Micali–Rivest. **MeterFair's contribution is the combination:** per-request prices from live load, quoted upfront, settled statelessly into Stripe Meters and credits.

## Run
```bash
python3 -m venv .venv && .venv/bin/pip install stripe
echo "STRIPE_SECRET_KEY=sk_test_..." > .env          # sandbox key; live keys are refused
.venv/bin/python engine.py                           # self-check: asserts the numbers above
.venv/bin/python server.py                           # http://localhost:8000 → "Set up Stripe objects" → Run
stripe listen --forward-to localhost:8000/webhook    # put its whsec_ in .env as STRIPE_WEBHOOK_SECRET
```
With no key it runs in dry-run mode: same engine, no Stripe calls.

## Honest limits
- The price curve is a two-parameter model (`FLOOR`, `CONGESTION` in `engine.py`), and traffic is simulated. Stripe objects and meter events are real (sandbox). A production system would read load from the inference server's scheduler.
- Lottery mode with ~20 settlements has ~±10% variance per period. Threshold mode is the default; lottery suits stateless edge settlement at higher settlement counts.
- Live prices need a cap or a committed quote for customers who require predictable bills. The quote endpoint is the start of that.
