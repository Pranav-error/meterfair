"""Stripe sandbox side: Meter, metered Price, Customers, Subscriptions, Credit grants,
meter events, invoice previews. Ids are cached in state.json so setup runs once."""
import json
import os
import time
import uuid
from pathlib import Path

import stripe

from engine import CUSTOMERS, UNIT_USD

ROOT = Path(__file__).parent
STATE = ROOT / "state.json"
EVENT_NAME = "meterfair_compute"


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if key and not key.startswith(("sk_test_", "rk_test_")):
        raise SystemExit("Refusing: STRIPE_SECRET_KEY must be a sandbox/test key")
    stripe.api_key = key
    return bool(key)


def state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(s):
    STATE.write_text(json.dumps(s, indent=2))


def setup(credit_usd=1.00):
    """Idempotent: creates whatever is missing."""
    s = state()
    if "meter" not in s:
        s["meter"] = stripe.billing.Meter.create(
            display_name="AI compute (1/100 cent units)",
            event_name=EVENT_NAME,
            default_aggregation={"formula": "sum"},
            customer_mapping={"type": "by_id", "event_payload_key": "stripe_customer_id"},
            value_settings={"event_payload_key": "value"},
        ).id
        save(s)
    if "price" not in s:
        s["price"] = stripe.Price.create(
            currency="usd",
            unit_amount_decimal=str(UNIT_USD * 100),  # cents per unit
            recurring={"interval": "month", "usage_type": "metered", "meter": s["meter"]},
            product_data={"name": "AI inference: concurrency-priced compute"},
        ).id
        save(s)
    s.setdefault("customers", {})
    for name in CUSTOMERS:
        c = s["customers"].get(name)
        if c:
            continue
        email = name.split()[0].lower() + "@example.com"   # send_invoice needs an email
        cust = stripe.Customer.create(name=name, email=email, metadata={"app": "meterfair"})
        sub = stripe.Subscription.create(
            customer=cust.id, items=[{"price": s["price"]}],
            collection_method="send_invoice", days_until_due=7,
        )
        grant = stripe.billing.CreditGrant.create(
            customer=cust.id, name="Prepaid inference credits", category="paid",
            amount={"type": "monetary", "monetary": {"currency": "usd", "value": round(credit_usd * 100)}},
            applicability_config={"scope": {"price_type": "metered"}},
        )
        s["customers"][name] = {"id": cust.id, "subscription": sub.id, "grants": [grant.id]}
        save(s)
    return s


def send_meter_event(customer_name, units):
    s = state()
    cid = s["customers"][customer_name]["id"]
    ev = stripe.billing.MeterEvent.create(
        event_name=EVENT_NAME,
        identifier=str(uuid.uuid4()),          # idempotency: retries never double-bill
        timestamp=int(time.time()),
        payload={"stripe_customer_id": cid, "value": str(int(units))},
    )
    return ev.identifier


def top_up(customer_name, usd):
    s = state()
    c = s["customers"][customer_name]
    g = stripe.billing.CreditGrant.create(
        customer=c["id"], name="Top-up", category="paid",
        amount={"type": "monetary", "monetary": {"currency": "usd", "value": round(usd * 100)}},
        applicability_config={"scope": {"price_type": "metered"}},
    )
    c["grants"].append(g.id)
    save(s)
    return g.id


def credit_balance(customer_name):
    cid = state()["customers"][customer_name]["id"]
    b = stripe.billing.CreditBalanceSummary.retrieve(
        customer=cid, filter={"type": "applicability_scope", "applicability_scope": {"price_type": "metered"}},
    )
    return sum(x["available_balance"]["monetary"]["value"] for x in b["balances"]) / 100


def invoice_preview(customer_name):
    c = state()["customers"][customer_name]
    inv = stripe.Invoice.create_preview(customer=c["id"], subscription=c["subscription"]).to_dict()
    credits = sum(x["amount"] for x in (inv.get("total_pretax_credit_amounts") or []))
    return {"subtotal": inv["subtotal"] / 100, "credits_applied": credits / 100,
            "amount_due": inv["amount_due"] / 100, "lines": [
                {"desc": l["description"], "qty": l.get("quantity"), "amount": l["amount"] / 100}
                for l in inv["lines"]["data"]]}


if __name__ == "__main__":
    if not load_env():
        raise SystemExit("Put STRIPE_SECRET_KEY=sk_test_... in .env")
    print(json.dumps(setup(), indent=2))
