# MeterFair: load-based pricing for AI APIs, settled on Stripe

**Tracks:** Usage-Based · Micro-Transactions. **Stack:** Python standard library + Stripe SDK, SQLite, two HTML pages.

## Problem
AI capacity is scarce at some moments and idle at others, but most APIs charge the same per token either way. Urgent and patient work pay the same price, so nothing encourages patient work to move out of a spike. Off-peak windows and batch tiers help, but they are fixed in advance and don't follow actual load.

## What it does
MeterFair is an OpenAI-compatible gateway. A client changes the base URL and API key, and every request is then:
1. **Priced by live load:** real OpenAI cost × (1.2 + 2.8 × load²), so 1.2× when idle and 4× when full.
2. **Held to the client's limit:** a client saves a maximum price once (on `/chat` or `POST /v1/settings`). Requests above it wait up to 90 seconds for the price to fall. With no limit, requests run as soon as a slot is free. The `X-Meterfair-Max-Multiplier` header overrides it per request (`none` = run now).
3. **Quoted only if wanted:** `GET /v1/quote` holds a price for 30 seconds, useful before one large job.
4. **Charged from actual tokens** reported by OpenAI, against prepaid credit. At zero credit the API returns 402.
5. **Settled to Stripe:** sub-cent charges add up per client and go to a Billing Meter in whole units of $0.0001.

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8000/v1", api_key="mf_...")
client.chat.completions.create(model="gpt-4o-mini", messages=[...])   # your saved maximum price applies
```

## Stripe usage
Billing Meter, metered Price, a Subscription per client, promotional and paid Credit Grants, Checkout for top-ups ($20 minimum, so the fixed card fee does not eat the margin), signed webhooks (a repeated delivery credits once), and invoice previews. Settlements are written to the ledger before sending and retried with the same identifier.

## Measured result
A load test with real OpenAI calls: 24 chat requests and 12 eval jobs arriving together, 8 slots. One run of each (`test_app.py`), so expect variation.

| | Evals run at once | Evals wait for ≤1.6× |
|---|---|---|
| Evals charged | $0.000712 (3.49×) | **$0.000345 (1.58×)** |
| Evals average wait | 1.7 s | 4.5 s |
| Chat average wait | 2.2 s | **1.3 s** |

## Run
Put `STRIPE_SECRET_KEY` (sandbox), `STRIPE_WEBHOOK_SECRET`, `OPENAI_API_KEY` and a long random `ADMIN_TOKEN` in `.env`.
```bash
python3 -m venv .venv && .venv/bin/pip install stripe
.venv/bin/python server.py                            # client page at /, operator dashboard at /admin
stripe listen --forward-to localhost:8000/webhook     # prints the webhook secret
.venv/bin/python test_app.py                          # end-to-end test, costs about a cent
```

## Limits
- Load is this gateway's own running and queued requests over its enforced slots, **not OpenAI's GPU load**, which outsiders can't see. Someone hosting their own model would feed in real batch occupancy.
- One process, one SQLite file, one model (`gpt-4o-mini`), no streaming.
- Stripe sandbox only; live keys are refused. `OPENAI_SPEND_CAP_USD` (default $1) caps upstream spend.
- A request already running when credit hits zero still finishes, so a client can go slightly negative.

## Prior art
Stripe and Metronome meter usage. Amazon Bedrock sells Priority, Standard and Flex tiers, OpenAI sells Batch and discounted completion windows, and DeepSeek has used off-peak prices. OpenRouter already lets a caller set a maximum price, and the request fails if no provider meets it. MeterFair differs in the combination: the price moves with one operator's own live load, requests above the limit wait for it to fall, and the charges settle through Stripe.
