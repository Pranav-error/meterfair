"""python server.py   Client API under /v1 (Bearer mf_...), operator API under /api (Bearer ADMIN_TOKEN)."""
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import stripe

import billing

billing.load_env()
import gateway  # noqa: E402  reads its settings from the environment loaded above

PORT = int(os.environ.get("PORT", 8000))
PUBLIC_URL = os.environ.get("PUBLIC_URL", f"http://localhost:{PORT}").rstrip("/")
PAGES = {"/": "chat.html", "/chat": "chat.html", "/admin": "admin.html"}
WEBHOOKS = []


class H(BaseHTTPRequestHandler):
    timeout = 120

    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def token(self):
        return self.headers.get("Authorization", "").removeprefix("Bearer ").strip()

    def admin(self):
        if not hmac.compare_digest(self.token().encode(), os.environ["ADMIN_TOKEN"].encode()):
            raise gateway.Refused(401, "operator token required")

    def handle_safely(self, fn):
        try:
            code, body = 200, fn(self.path.partition("?")[0])
        except gateway.Refused as e:
            code, body = e.code, {"error": {"message": str(e), "type": "meterfair_error"}}
        except stripe.SignatureVerificationError:
            code, body = 400, {"error": {"message": "bad signature"}}
        except stripe.StripeError as e:
            print("stripe error:", e, flush=True)
            code, body = 502, {"error": {"message": "billing provider error"}}
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            code, body = 400, {"error": {"message": f"bad request: {type(e).__name__}"}}
        self.reply(code, body)

    def do_GET(self):
        page = PAGES.get(self.path.partition("?")[0])
        if page:
            return self.reply(200, (billing.ROOT / page).read_bytes(), "text/html; charset=utf-8")
        self.handle_safely(self.get)

    def do_POST(self):
        self.handle_safely(self.post)

    def get(self, path):
        if path == "/v1/quote":
            return gateway.quote(gateway.client_for(self.token())["id"])
        if path == "/v1/me":
            c = gateway.client_for(self.token())
            return {**gateway.status(), "name": c["name"], "balance_usd": gateway.balance(c["id"]), "max_multiplier": c["max_mult"]}
        if path == "/api/overview":
            self.admin()
            return {**gateway.overview(), "webhooks": WEBHOOKS[-20:]}
        if path == "/api/invoices":
            self.admin()
            return [{"name": c["name"], **billing.invoice_preview(c["customer"], c["subscription"])}
                    for c in gateway.db("SELECT * FROM clients ORDER BY ts")]
        raise gateway.Refused(404, "not found")

    def post(self, path):
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 <= n <= 200_000:
            self.close_connection = True
            raise gateway.Refused(413, "request too large")
        raw = self.rfile.read(n)
        if path == "/webhook":
            return self.webhook(stripe.Webhook.construct_event(
                raw, self.headers.get("Stripe-Signature", ""), os.environ["STRIPE_WEBHOOK_SECRET"]).to_dict())
        body = json.loads(raw or b"{}")
        if path == "/v1/chat/completions":
            client = gateway.client_for(self.token())
            limit = self.headers.get("X-Meterfair-Max-Multiplier")      # per request; "none" = run now
            limit = client["max_mult"] if limit is None else gateway.price_limit(None if limit == "none" else limit)
            return gateway.complete(client, body, self.headers.get("X-Meterfair-Quote"), limit)
        if path == "/v1/trial":
            return {"api_key": gateway.create_trial()["api_key"]}
        if path == "/v1/settings":
            gateway.set_limit(gateway.client_for(self.token())["id"], body["max_multiplier"])
            return {"ok": True}
        if path == "/v1/topup":
            client, usd = gateway.client_for(self.token()), int(body["usd"])
            if not 20 <= usd <= 100:             # below $20 the fixed card fee eats the margin
                raise gateway.Refused(400, "top-up must be $20 to $100")
            return {"url": billing.checkout(client["customer"], client["id"], usd, PUBLIC_URL)}
        if path == "/api/clients":
            self.admin()
            return {**gateway.create_client(body["name"], body["email"]), "base_url": PUBLIC_URL + "/v1", "chat_url": PUBLIC_URL + "/chat"}
        raise gateway.Refused(404, "not found")

    def webhook(self, ev):
        WEBHOOKS.append({"t": time.strftime("%H:%M:%S"), "type": ev["type"]})
        obj = ev["data"]["object"]
        meta = obj.get("metadata") or {}
        if ev["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded") and meta.get("app") == "meterfair" and obj["payment_status"] == "paid":
            gateway.add_credit(meta["client_id"], obj["amount_total"], "paid", "topup-" + obj["id"])
        return {"ok": True}

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    billing.setup()
    gateway.init()
    threading.Thread(target=gateway.sweeper, daemon=True).start()
    print(f"MeterFair on {PUBLIC_URL}  (operator token is ADMIN_TOKEN in .env)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
