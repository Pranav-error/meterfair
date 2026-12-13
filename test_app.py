"""End-to-end test against real OpenAI + Stripe sandbox, on a throwaway ledger. Costs about a cent.
python test_app.py"""
import concurrent.futures as cf
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import billing

billing.load_env()
PORT = "18431"
os.environ.update(PORT=PORT, METERFAIR_DB=os.path.join(tempfile.mkdtemp(), "t.db"))
import gateway  # noqa: E402

ADMIN = os.environ["ADMIN_TOKEN"]
MSG = {"messages": [{"role": "user", "content": "Why might a card be declined? One sentence."}], "max_tokens": 80}


def call(path, body=None, key=None, **headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **({"Authorization": "Bearer " + key} if key else {}), **headers}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data, h), timeout=150) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def signed(event):
    raw, t = json.dumps(event).encode(), str(int(time.time()))
    sig = hmac.new(os.environ["STRIPE_WEBHOOK_SECRET"].encode(), t.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return call("/webhook", raw, **{"Stripe-Signature": f"t={t},v1={sig}"})


srv = subprocess.Popen([sys.executable, "server.py"], cwd=billing.ROOT)
try:
    for _ in range(50):
        try:
            call("/v1/me"); break
        except OSError:
            time.sleep(0.2)
    # auth
    assert call("/v1/chat/completions", MSG)[0] == 401 and call("/api/overview", key="x")[0] == 401
    assert call("/api/clients", {"name": "x", "email": "x@example.com"})[0] == 401
    A, B = (call("/api/clients", {"name": n, "email": "test@example.com"}, ADMIN)[1] for n in ("TEST chat", "TEST evals"))
    a, b = A["api_key"], B["api_key"]
    # real completion, quote honoured once, not transferable
    q = call("/v1/quote", key=a)[1]
    assert call("/v1/chat/completions", MSG, b, **{"X-Meterfair-Quote": q["quote_id"]})[0] == 409
    code, r = call("/v1/chat/completions", MSG, a, **{"X-Meterfair-Quote": q["quote_id"]})
    assert code == 200 and r["meterfair"]["multiplier"] == q["multiplier"] == 1.2, (code, r)
    assert r["choices"][0]["message"]["content"] and abs(r["meterfair"]["charged_usd"] - 1.2 * r["meterfair"]["openai_cost_usd"]) < 1e-12
    assert call("/v1/chat/completions", MSG, a, **{"X-Meterfair-Quote": q["quote_id"]})[0] == 409
    for bad in ({**MSG, "stream": True}, {**MSG, "model": "gpt-6"}, {"messages": "hi"}, {**MSG, "max_tokens": -1}, [], b"{"):
        assert call("/v1/chat/completions", bad, a)[0] == 400, bad
    # top-up: forged webhook refused, real signature credited exactly once even if delivered twice
    assert call("/v1/topup", {"usd": 5}, a)[0] == 400
    assert call("/v1/topup", {"usd": 20}, a)[1]["url"].startswith("https://checkout.stripe.com/")
    ev = {"id": "evt_t", "object": "event", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_test_" + A["id"], "object": "checkout.session", "payment_status": "paid", "amount_total": 500, "metadata": {"app": "meterfair", "client_id": A["id"]}}}}
    before = call("/v1/me", key=a)[1]["balance_usd"]
    assert call("/webhook", ev, **{"Stripe-Signature": "t=1,v1=00"})[0] == 400
    assert signed(ev)[0] == 200 and signed(ev)[0] == 200
    assert abs(call("/v1/me", key=a)[1]["balance_usd"] - before - 5) < 1e-9
    # self-serve trial gives a working key, and is capped
    T = call("/v1/trial", {})[1]["api_key"]
    assert call("/v1/chat/completions", MSG, T)[0] == 200 and call("/api/overview", key=T)[0] == 401
    gateway.db("UPDATE clients SET email='trial-x' WHERE email LIKE 'trial-%'")
    for i in range(gateway.TRIALS_PER_HOUR):
        gateway.db("INSERT INTO clients(id,ts,email) VALUES(?,?,'trial-fill')", (f"fill{i}", time.time()))
    assert call("/v1/trial", {})[0] == 429
    gateway.db("DELETE FROM clients WHERE email='trial-fill'")
    # account-wide maximum price: validated, saved, then used by the load test below without any header
    for bad in (1.1, 5, "x", float("nan")):
        assert call("/v1/settings", {"max_multiplier": bad}, b)[0] == 400, bad
    # out of credit
    C = call("/api/clients", {"name": "TEST broke", "email": "test@example.com"}, ADMIN)[1]
    gateway.db("DELETE FROM credits WHERE client=?", (C["id"],))
    assert call("/v1/chat/completions", MSG, C["api_key"])[0] == 402

    # load: 24 chats + 12 eval jobs together; evals run at once, then wait for a low price
    for limit in (None, 1.6):
        assert call("/v1/settings", {"max_multiplier": limit}, b)[0] == 200 and call("/v1/me", key=b)[1]["max_multiplier"] == limit
        t0 = time.time()
        with cf.ThreadPoolExecutor(36) as ex:
            jobs = [ex.submit(call, "/v1/chat/completions", MSG, a if i % 3 else b) for i in range(36)]
            res = [j.result() for j in jobs]
        assert all(c == 200 for c, _ in res), [r for c, r in res if c != 200][:2]
        rec = lambda want: [r["meterfair"] for i, (_, r) in enumerate(res) if (i % 3 == 0) == want]
        for name, rs in (("chat", rec(False)), ("evals", rec(True))):
            print(f"evals {'wait' if limit else 'now ':4s} {name:5s} n={len(rs)} charged ${sum(x['charged_usd'] for x in rs):.6f} "
                  f"avg {sum(x['multiplier'] for x in rs)/len(rs):.2f}x  wait {sum(x['waited_s'] for x in rs)/len(rs):.1f}s  ({time.time()-t0:.0f}s)")
        if limit:
            assert max(x["multiplier"] for x in rec(True)) <= 1.6
    time.sleep(3)
    gateway.settle_all()
    for c in gateway.db("SELECT * FROM clients"):
        s = gateway.db("SELECT COALESCE(SUM(units),0) x, COALESCE(MIN(sent),1) ok FROM settlements WHERE client=?", (c["id"],))[0]
        assert s["ok"] == 1 and 0 <= gateway.spent(c["id"]) / gateway.UNIT_USD - s["x"] < 1
    print("ALL PASSED")
finally:
    srv.terminate()
