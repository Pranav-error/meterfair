"""Stripe: Meter -> metered Price -> Subscription per client, Credit grants, Checkout top-ups, invoice previews."""
import json
import os
import time
from pathlib import Path

import stripe

ROOT = Path(__file__).parent
STATE = ROOT / "state.json"
EVENT_NAME = "meterfair_compute"
UNIT_USD = 0.0001          # 1 meter unit = 1/100 of a cent


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    missing = [k for k in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "OPENAI_API_KEY", "ADMIN_TOKEN") if not os.environ.get(k)]
    if missing:
        raise SystemExit("Missing in .env: " + ", ".join(missing))
    if not os.environ["STRIPE_SECRET_KEY"].startswith(("sk_test_", "rk_test_")):
        raise SystemExit("Refusing: STRIPE_SECRET_KEY must be a sandbox key")
    stripe.api_key = os.environ["STRIPE_SECRET_KEY"]


def setup():
    """Meter and Price, created once and cached in state.json."""
    s = json.loads(STATE.read_text()) if STATE.exists() else {}
    if "meter" not in s:
        s["meter"] = stripe.billing.Meter.create(
            display_name="AI compute (1/100 cent units)", event_name=EVENT_NAME,
            default_aggregation={"formula": "sum"},
            customer_mapping={"type": "by_id", "event_payload_key": "stripe_customer_id"},
            value_settings={"event_payload_key": "value"}).id
        STATE.write_text(json.dumps(s, indent=2))
    if "price" not in s:
        s["price"] = stripe.Price.create(
            currency="usd", unit_amount_decimal="0.01",
            recurring={"interval": "month", "usage_type": "metered", "meter": s["meter"]},
            product_data={"name": "AI inference, load-priced"}).id
        STATE.write_text(json.dumps(s, indent=2))
    return s


def create_customer(name, email):
    cust = stripe.Customer.create(name=name, email=email, metadata={"app": "meterfair"})
    sub = stripe.Subscription.create(customer=cust.id, items=[{"price": setup()["price"]}],
                                     collection_method="send_invoice", days_until_due=7)
    return cust.id, sub.id


def grant_credit(customer_id, cents, category, key):
    """`key` makes retries (e.g. a webhook delivered twice) return the same grant."""
    return stripe.billing.CreditGrant.create(
        customer=customer_id, name="Top-up" if category == "paid" else "Welcome credit", category=category,
        amount={"type": "monetary", "monetary": {"currency": "usd", "value": cents}},
        applicability_config={"scope": {"price_type": "metered"}}, idempotency_key=key).id


def checkout(customer_id, client_id, usd, base_url):
    return stripe.checkout.Session.create(
        mode="payment", customer=customer_id, metadata={"app": "meterfair", "client_id": client_id},
        line_items=[{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": usd * 100,
                                                   "product_data": {"name": "MeterFair AI credits"}}}],
        success_url=base_url + "/chat?paid=1", cancel_url=base_url + "/chat").url


def send_meter_event(customer_id, units, identifier):
    stripe.billing.MeterEvent.create(event_name=EVENT_NAME, identifier=identifier, timestamp=int(time.time()),
                                     payload={"stripe_customer_id": customer_id, "value": str(int(units))})


def invoice_preview(customer_id, subscription_id):
    inv = stripe.Invoice.create_preview(customer=customer_id, subscription=subscription_id).to_dict()
    credits = sum(x["amount"] for x in (inv.get("total_pretax_credit_amounts") or []))
    return {"usage": inv["subtotal"] / 100, "credits_applied": credits / 100, "due": inv["amount_due"] / 100}
