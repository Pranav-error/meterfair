# MeterFair

**AI requests priced by live load, billed through Stripe. Urgent work runs now. Work that can wait pays less.**

Built in one day for *Make it Count* (Stripe × The Product Folks, Bengaluru, 13 December 2026).

[![MeterFair demo, 65 seconds](docs/demo.gif)](docs/demo.mp4)

**[▶ Watch the full demo with sound (65 s)](docs/demo.mp4)**. The app, the AI requests and the Stripe sandbox payment in it are real. The voiceover is AI-generated.

## Contents
- [The problem](#the-problem)
- [The solution](#the-solution)
- [Measured results](#measured-results)
- [Architecture](#architecture)
- [How a request works](#how-a-request-works)
- [Pricing](#pricing)
- [How Stripe is used](#how-stripe-is-used)
- [Billing correctness](#billing-correctness)
- [Data model](#data-model)
- [API reference](#api-reference)
- [Run it yourself](#run-it-yourself)
- [Tests](#tests)
- [Security](#security)
- [Limits](#limits)
- [Prior art](#prior-art)
- [Next steps](#next-steps)

## The problem

A live customer chat needs an answer now. A report due tomorrow does not. Both usually run on the same AI servers at the same price per token, so nothing encourages the report to get out of the way.

1. **Capacity is limited at busy moments and idle at others.** Cast AI's 2026 report found GPU use averaging [5% across the Kubernetes clusters it studied](https://cast.ai/press-release/2026-state-of-kubernetes-optimization-report/). (Cast AI sells optimisation tools, and the figure covers all GPU work, not only AI inference.)
2. **A flat price hides that.** Urgent and flexible work look identical to the billing system.
3. **Each request is tiny.** A short question costs around $0.00001 to $0.00004 here. That can't be its own card payment, so usage has to be metered, grouped and drawn from prepaid credit.

**Who it is for:** companies that run AI for many customers or teams on capacity they control.

## The solution

MeterFair is a gateway that speaks the OpenAI chat completions format. An app changes its base URL and API key, and then:

| Step | What happens |
|---|---|
| **Price** | Each request is priced from how busy the gateway is at that moment: 1.2× the model's cost when idle, up to 4× when full |
| **Choose** | The client picks once: **Urgent** (run as soon as a slot is free) or **Can wait** (never pay above 1.6×) |
| **Wait** | A "can wait" request is held until the price falls to its limit, for up to 90 seconds. If it doesn't, the request is not run and not charged |
| **Receipt** | Every answer includes the tokens' model cost, the multiplier, the charge, the wait and the remaining credit |
| **Bill** | Charges are grouped per client and sent to a Stripe Billing Meter. Clients top up through Stripe Checkout |

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="mf_...")
reply = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Why was my card declined?"}],
)
```

![Client page with an answer and its receipt](docs/client.png)

## Measured results

Each run sends 24 chat requests and 12 background jobs together to 8 slots, using real OpenAI calls. First the jobs run immediately, then they wait for 1.6× or less.

| Run | Jobs, run now | Jobs, can wait | Saving | Jobs' average wait | Chats' average wait |
|---|---|---|---|---|---|
| 1 | $0.000712 | $0.000345 | **52%** | 1.7 s → 4.5 s | 2.2 s → **1.3 s** |
| 2 | $0.000720 | $0.000326 | **55%** | 1.9 s → 3.9 s | 2.4 s → **1.3 s** |
| 3 | $0.000712 | $0.000306 | **57%** | 2.1 s → 3.9 s | 1.8 s → **1.3 s** |

The jobs cost about half as much, and the chats spent less time queueing. These are small tests on one laptop, not production traffic. Reproduce them with `python test_app.py`.

**During a spike:** load is at 100% and the price is at 4×.

![Dashboard during the spike](docs/dashboard-busy.png)

**Afterwards:** the orange bars paid peak prices. The row of green bars on the right waited and paid less.

![Dashboard after the spike](docs/dashboard-after.png)

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        SDK["Client app<br/>OpenAI SDK"]
        CHAT["Client page<br/>chat.html"]
        OPS["Operator dashboard<br/>admin.html"]
    end

    subgraph Gateway["MeterFair (one Python process)"]
        HTTP["server.py<br/>HTTP, auth, webhook signature"]
        GW["gateway.py<br/>price, queue, charge, settle"]
        BILL["billing.py<br/>all Stripe calls"]
        DB[("SQLite ledger<br/>ledger.db")]
        SWEEP["Sweeper<br/>every 60 s"]
    end

    AI["OpenAI<br/>gpt-4o-mini"]

    subgraph Stripe
        CO["Checkout"]
        METER["Billing Meter"]
        CREDIT["Credit Grants"]
        SUB["Customer, Subscription,<br/>metered Price"]
        INV["Invoice preview"]
    end

    SDK --> HTTP
    CHAT --> HTTP
    OPS --> HTTP
    HTTP --> GW
    GW <--> DB
    GW --> AI
    GW --> BILL
    HTTP --> BILL
    SWEEP --> GW
    BILL --> CO
    BILL --> METER
    BILL --> CREDIT
    BILL --> SUB
    CO -- signed webhook --> HTTP
    METER --> INV
    CREDIT --> INV
    SUB --> INV
```

| File | Responsibility |
|---|---|
| `server.py` | HTTP routes, client and operator authentication, webhook signature check, error responses |
| `gateway.py` | Load measurement, pricing, queueing, quotes, OpenAI calls, ledger, settlement, sweeper |
| `billing.py` | Every Stripe call: meter, price, customers, subscriptions, credits, Checkout, previews |
| `chat.html` | Client page: one-click trial, urgency choice, receipt, top-up |
| `admin.html` | Operator dashboard: load, price history, clients, invoice previews, webhooks |
| `test_app.py` | End-to-end test against real OpenAI and the Stripe sandbox |

**Design choices**
- **Small on purpose.** The server uses Python's standard library and SQLite. The Stripe SDK is the only runtime dependency.
- **One process owns the load count.** Slots and queue length live in memory behind one lock, so a price always reflects the true state of this gateway.
- **The ledger is local, the money is in Stripe.** Credit checks must be instant, and Stripe's meter totals arrive later, so the gateway keeps its own ledger and sends usage to Stripe afterwards.

## How a request works

```mermaid
sequenceDiagram
    participant C as Client
    participant G as MeterFair
    participant O as OpenAI
    participant S as Stripe

    C->>G: POST /v1/chat/completions
    G->>G: Check key, request, credit and spend cap
    alt Urgent
        G->>G: Fix price from load on arrival
        G->>G: Wait for a free slot
    else Can wait
        G->>G: Wait for a free slot and a price within the limit
        G->>G: Fix price from load at that moment
    end
    G->>O: Send request
    O-->>G: Answer and token counts
    G->>G: Charge = token cost x multiplier, save to ledger
    G-->>C: Answer and receipt
    G->>S: Meter event once 10 units are owed
```

An urgent request is priced **when it arrives**, so queueing never raises its price. If OpenAI fails, the client is not charged.

## Pricing

```
load       = min(1, (running + queued requests) / 8 slots)
multiplier = 1.2 + 2.8 × load²
charge     = OpenAI token cost × multiplier
```

The square keeps prices low until the gateway is really busy:

| Load | 0% | 25% | 50% | 75% | 100% |
|---|---|---|---|---|---|
| Multiplier | 1.20× | 1.38× | 1.90× | 2.78× | 4.00× |

| Per 1 million tokens | OpenAI list price | Idle, 1.2× | Full, 4× |
|---|---|---|---|
| Input | $0.15 | $0.18 | $0.60 |
| Output | $0.60 | $0.72 | $2.40 |

Cached input tokens are charged from OpenAI's lower cached rate. List prices were checked on 13 December 2026 and are constants in `gateway.py`.

**Why tokens and not kilobytes?** The same 4 KB of text was 479 tokens in Hindi, 796 in English and 1,883 as JSON on this model, so a price per KB would be unfair.

## How Stripe is used

| Stripe feature | Role in MeterFair |
|---|---|
| **Customers** | One per client |
| **Products and Prices** | A metered price of $0.0001 per unit |
| **Subscriptions** | Monthly metered billing per client |
| **Billing Meter** | Sums each client's usage units |
| **Meter events** | Carry grouped usage, each with a unique identifier |
| **Credit Grants** | $1 welcome credit and paid top-ups, applied to metered usage |
| **Checkout** | Card top-ups of $20 to $100 |
| **Webhooks** | Confirm payment, with the signature verified |
| **Invoice previews** | Show usage, credits applied and amount due |

```mermaid
sequenceDiagram
    participant C as Client
    participant G as MeterFair
    participant S as Stripe

    C->>G: Top up $20
    G->>S: Create Checkout session
    S-->>C: Hosted payment page
    C->>S: Pays by card
    S->>G: checkout.session.completed (signed)
    G->>G: Verify signature, skip if already credited
    G->>S: Create paid Credit Grant
    G->>G: Add credit to ledger
    Note over C,G: The balance updates on the client page
```

The minimum top-up is $20 because card fees often include a fixed part, which would eat most of the margin on small payments.

## Billing correctness

| Risk | How it is handled |
|---|---|
| Charges smaller than one unit | Exact charges stay in the ledger. Only whole units go to Stripe, and the remainder carries forward |
| A meter event fails to send | The settlement is saved **before** sending, then retried with the same identifier, which Stripe uses to drop duplicates |
| Usage too small to trigger a send | Sent once $0.001 is owed. A sweeper sends any remaining whole units every 60 seconds |
| Stripe delivers a webhook twice | The ledger is checked first, and the grant uses an idempotency key, so credit is added once |
| A fake payment webhook | Rejected, because its signature doesn't verify |
| Slower payment methods | `checkout.session.async_payment_succeeded` is also handled (not yet tested) |
| A client runs out of credit | The next request gets HTTP 402 |

The test checks that, for every client, the amount sent to Stripe is within one unit ($0.0001) of what they owe.

## Data model

```mermaid
erDiagram
    clients ||--o{ requests : makes
    clients ||--o{ credits : receives
    clients ||--o{ settlements : "is billed by"
    clients {
        text id PK
        text name
        text key_hash "SHA-256, key is never stored"
        text customer "Stripe customer"
        text subscription "Stripe subscription"
        real max_mult "empty means urgent"
    }
    requests {
        text id PK
        text client
        int tokens_in
        int tokens_out
        real cost
        real load
        real mult
        real charge
        real wait
        real latency
    }
    credits {
        text id PK "also blocks duplicates"
        text client
        int cents
    }
    settlements {
        text id PK "Stripe event identifier"
        text client
        int units
        int sent
    }
```

Balance = credits − charges. It is always calculated from these rows, never stored separately.

## API reference

**Client endpoints** use `Authorization: Bearer mf_...`

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat/completions` | OpenAI-style chat request. The response adds a `meterfair` receipt |
| `GET /v1/me` | Live load, price, balance and saved choice |
| `POST /v1/settings` | Save the choice: `{"max_multiplier": 1.6}` or `null` for urgent. Any value from 1.2 to 4 works |
| `GET /v1/quote` | Optional. Holds the current price for 30 seconds, for one request |
| `POST /v1/topup` | `{"usd": 20}` returns a Stripe Checkout link |
| `POST /v1/trial` | No key needed. Creates a trial client with $1 of credit |

**Optional headers on a chat request**

| Header | Effect |
|---|---|
| `X-Meterfair-Max-Multiplier` | Overrides the saved choice once. `none` means run now |
| `X-Meterfair-Quote` | Uses a price from `/v1/quote` |

**Example receipt**

```json
"meterfair": {
  "load": 0.0,
  "multiplier": 1.2,
  "openai_cost_usd": 0.000009,
  "charged_usd": 0.0000108,
  "waited_s": 0.0,
  "balance_usd": 0.9999892
}
```

**Operator endpoints** use `Authorization: Bearer <ADMIN_TOKEN>`: `GET /api/overview`, `GET /api/invoices`, `POST /api/clients`. Stripe calls `POST /webhook`.

| Status | Meaning |
|---|---|
| 400 | Invalid request, or a feature that isn't supported |
| 401 | Unknown key or operator token |
| 402 | Out of credit |
| 409 | Quote expired or already used |
| 413 | Request over 200 KB |
| 429 | Too many trials this hour |
| 502 | OpenAI or Stripe failed |
| 503 | Price or queue wait timed out, or the spend cap was reached. Not charged |

## Run it yourself

You need Python 3, the [Stripe CLI](https://docs.stripe.com/stripe-cli), a Stripe **sandbox** and an OpenAI API key.

```bash
git clone https://github.com/Pranav-error/meterfair.git
cd meterfair
python3 -m venv .venv && .venv/bin/pip install stripe==17.1.0
```

Create `.env`:

```bash
STRIPE_SECRET_KEY=sk_test_...        # sandbox only, live keys are refused
STRIPE_WEBHOOK_SECRET=whsec_...      # from: stripe listen --print-secret
OPENAI_API_KEY=sk-...
ADMIN_TOKEN=...                      # from: openssl rand -hex 24
```

Run these in two terminals:

```bash
.venv/bin/python server.py
stripe listen --forward-to localhost:8000/webhook
```

1. Open http://localhost:8000 and click **Try it free**.
2. Ask a question and read the receipt.
3. Top up with Stripe's test card `4242 4242 4242 4242`, any future expiry and any CVC.
4. Open http://localhost:8000/admin and enter your `ADMIN_TOKEN` to see the dashboard.

The meter and price are created in Stripe on first start.

| Optional setting | Default | Meaning |
|---|---|---|
| `SLOTS` | 8 | Requests that can run at once |
| `OPENAI_SPEND_CAP_USD` | 1 | Total OpenAI spend recorded in the ledger before the gateway stops |
| `TRIALS_PER_HOUR` | 40 | Limit on new trial clients |
| `PORT` | 8000 | Local port |
| `PUBLIC_URL` | `http://localhost:PORT` | Where Checkout sends people back |
| `METERFAIR_DB` | `ledger.db` | Ledger file |

## Tests

```bash
.venv/bin/python test_app.py
```

This starts the server on a separate port with a temporary ledger, then uses **real OpenAI calls and the Stripe sandbox** (about a cent). It covers:
- wrong keys, malformed requests and unsupported options
- quotes: honoured once, and not usable by another client
- trial keys, and the hourly trial limit
- forged webhooks rejected, and repeated webhooks credited once
- requests refused when credit runs out
- the load test above, including that flexible jobs never pay above their limit
- amounts sent to Stripe matching the ledger

The test signs its own payment event. A complete card payment through Checkout was tested by hand in the sandbox, and the balance went from $1 to $21.

## Security

- API keys are shown once and stored only as SHA-256 hashes.
- The operator token is compared in constant time.
- Webhooks must carry a valid Stripe signature.
- Secrets live in `.env`, which is not in the repository.
- The server listens on `127.0.0.1` only. Put HTTPS in front of it before exposing it.
- Request size, answer length, trial sign-ups and total OpenAI spend are all limited.

## Limits

This is a working prototype, not a production service.

- **Load is this gateway's own load, not GPU load.** It counts running and queued requests. A company hosting its own model would connect its real GPU or batch usage.
- One process, one SQLite file and one model. No streaming.
- Stripe sandbox only. Usage is priced and metered in US dollars.
- Requests already running when credit reaches zero still finish, so a balance can go slightly negative.
- Stripe removes duplicate meter events within a rolling window of at least 24 hours. A settlement that was received but not confirmed, then retried after that, could be counted twice.
- The price curve is a simple formula that hasn't been tuned with real customers.

## Prior art

None of the individual pieces is new:
- **Stripe Billing and Metronome** meter usage.
- **Amazon Bedrock** has [Priority, Standard and Flex tiers](https://aws.amazon.com/bedrock/service-tiers/).
- **OpenAI** discounts [work that can finish in a 2 or 8 hour window](https://developers.openai.com/api/docs/guides/flex-processing).
- **DeepSeek** has [offered off-peak prices](https://www.bloomberg.com/news/articles/2025-02-26/deepseek-slashes-off-peak-prices-to-balance-out-ai-demand).
- **OpenRouter** lets a caller [set a maximum price](https://openrouter.ai/docs/guides/routing/provider-selection). The request doesn't run if no provider meets it.

MeterFair combines them differently: the price follows one operator's live load, requests over the limit **wait** for it to fall, and the result is billed through Stripe.

## Next steps

1. Read real batch usage from a self-hosted model server such as vLLM.
2. Let clients top up in local currencies.
3. Support streaming and more models.
4. Move the ledger and load count to shared storage, so several gateways can run together.
5. Run a pilot with a company that serves its own models.
