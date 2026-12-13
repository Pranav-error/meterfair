"""python server.py  ->  http://localhost:8000   (stdlib server, Stripe SDK only dependency)"""
import json
import os
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import stripe

import billing
import engine

LIVE = billing.load_env()
WEBHOOK_LOG = []


@lru_cache(maxsize=8)
def report(mode, pricing):
    return json.dumps(engine.run(mode, 20, pricing))


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n)

    def do_GET(self):
        path, _, qs = self.path.partition("?")
        q = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
        try:
            if path == "/":
                return self._send(200, (Path(__file__).parent / "index.html").read_bytes(), "text/html")
            if path == "/api/run":
                mode = q.get("mode", "threshold")
                pricing = q.get("pricing", "concurrency")
                if mode not in ("threshold", "lottery") or pricing not in ("concurrency", "flat"):
                    return self._send(400, {"error": "bad mode/pricing"})
                return self._send(200, report(mode, pricing))
            if path == "/api/status":
                s = billing.state()
                return self._send(200, {"live": LIVE, "setup": bool(s.get("customers")),
                                        "meter": s.get("meter"), "price": s.get("price"),
                                        "customers": {k: v["id"] for k, v in s.get("customers", {}).items()}})
            if path == "/api/invoices":
                if not LIVE:
                    return self._send(200, {"live": False})
                out = {}
                for name in engine.CUSTOMERS:
                    out[name] = billing.invoice_preview(name)
                    out[name]["credit_balance"] = billing.credit_balance(name)
                return self._send(200, out)
            if path == "/api/webhooks":
                return self._send(200, WEBHOOK_LOG[-30:])
            return self._send(404, {"error": "not found"})
        except stripe.StripeError as e:
            return self._send(502, {"error": str(e.user_message or e)})

    def do_POST(self):
        raw = self._body()
        try:
            if self.path == "/webhook":
                secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
                if secret:
                    ev = stripe.Webhook.construct_event(raw, self.headers.get("Stripe-Signature", ""), secret)
                else:
                    ev = json.loads(raw)
                WEBHOOK_LOG.append({"t": time.strftime("%H:%M:%S"), "type": ev["type"], "id": ev["id"]})
                return self._send(200, {"ok": True})
            body = json.loads(raw or b"{}")
            if self.path == "/api/setup":
                if not LIVE:
                    return self._send(400, {"error": "no STRIPE_SECRET_KEY in .env"})
                billing.setup()
                return self._send(200, {"ok": True})
            if self.path == "/api/meter":
                name, units = body["customer"], int(body["units"])
                if name not in engine.CUSTOMERS or not 0 < units < 10_000_000:
                    return self._send(400, {"error": "bad customer/units"})
                if not LIVE:
                    return self._send(200, {"id": "dry-run", "live": False})
                return self._send(200, {"id": billing.send_meter_event(name, units), "live": True})
            if self.path == "/api/topup":
                name, usd = body["customer"], float(body["usd"])
                if name not in engine.CUSTOMERS or not 0 < usd <= 100:
                    return self._send(400, {"error": "bad customer/usd"})
                return self._send(200, {"grant": billing.top_up(name, usd)})
            return self._send(404, {"error": "not found"})
        except stripe.SignatureVerificationError:
            return self._send(400, {"error": "bad signature"})
        except stripe.StripeError as e:
            return self._send(502, {"error": str(e.user_message or e)})
        except (KeyError, ValueError) as e:
            return self._send(400, {"error": f"bad request: {e}"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"meterfair on http://localhost:{port}  (Stripe {'LIVE sandbox' if LIVE else 'DRY-RUN: no key'})")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
