"""Priced AI gateway: admits requests, calls OpenAI, charges by live load, settles to Stripe.

load       = (running + queued requests) / SLOTS at that moment. SLOTS is enforced, so a slot is
             genuinely scarce. This is the gateway's own load, not OpenAI's GPU load.
multiplier = 1.2 + 2.8 * load^2       idle 1.2x, full 4x
charge     = real OpenAI cost (from the tokens the API reports) * multiplier
"""
import hashlib
import json
import math
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid

import billing
from billing import UNIT_USD

MODEL = "gpt-4o-mini"
USD_IN, USD_CACHED, USD_OUT = 0.15e-6, 0.075e-6, 0.60e-6   # list price per token, checked 2026-12-13
SLOTS = int(os.environ.get("SLOTS", 8))
MAX_TOKENS = 500
QUOTE_TTL = 30
MAX_WAIT = 90
WELCOME_CENTS = 100
TRIALS_PER_HOUR = int(os.environ.get("TRIALS_PER_HOUR", 40))
SETTLE_UNITS = 10                 # settle as soon as $0.001 is owed; the sweeper picks up the rest
PASS_THROUGH = ("messages", "temperature", "top_p", "stop", "response_format", "tools", "tool_choice", "seed")

DB = os.environ.get("METERFAIR_DB", str(billing.ROOT / "ledger.db"))
cond = threading.Condition()      # guards running, queued, quotes
db_lock, settle_lock = threading.Lock(), threading.Lock()
running = queued = 0
quotes = {}


class Refused(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def db(sql, args=()):
    with db_lock:
        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        try:
            with con:
                return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()


def init():
    db("CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, ts REAL, name TEXT, email TEXT, key_hash TEXT UNIQUE, customer TEXT, subscription TEXT)")
    if "max_mult" not in [c["name"] for c in db("PRAGMA table_info(clients)")]:
        db("ALTER TABLE clients ADD COLUMN max_mult REAL")      # NULL = no limit, always run now
    db("CREATE TABLE IF NOT EXISTS credits(id TEXT PRIMARY KEY, ts REAL, client TEXT, cents INT)")
    db("""CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, ts REAL, client TEXT, tokens_in INT, tokens_out INT,
          cost REAL, load REAL, mult REAL, charge REAL, wait REAL, latency REAL)""")
    db("CREATE TABLE IF NOT EXISTS settlements(id TEXT PRIMARY KEY, ts REAL, client TEXT, units INT, sent INT)")


# ---- clients and credit
def hashed(key):
    return hashlib.sha256(key.encode()).hexdigest()


def create_client(name, email):
    if not (isinstance(name, str) and 0 < len(name.strip()) <= 80 and isinstance(email, str) and "@" in email and len(email) <= 200):
        raise Refused(400, "name and a valid email are required")
    customer, sub = billing.create_customer(name.strip(), email.strip())
    cid, key = uuid.uuid4().hex, "mf_" + secrets.token_urlsafe(24)
    db("INSERT INTO clients(id,ts,name,email,key_hash,customer,subscription) VALUES(?,?,?,?,?,?,?)", (cid, time.time(), name.strip(), email.strip(), hashed(key), customer, sub))
    add_credit(cid, WELCOME_CENTS, "promotional", "welcome-" + cid)
    return {"id": cid, "api_key": key}           # shown once; only the hash is stored


def create_trial():
    """Self-serve key for visitors. Capped, since each one creates Stripe sandbox objects; OpenAI spend has its own cap."""
    if db("SELECT COUNT(*) n FROM clients WHERE email LIKE 'trial-%' AND ts>?", (time.time() - 3600,))[0]["n"] >= TRIALS_PER_HOUR:
        raise Refused(429, "too many trials this hour, please try again later")
    tag = secrets.token_hex(3)
    return create_client("Trial " + tag, f"trial-{tag}@example.com")


def client_for(key):
    rows = db("SELECT * FROM clients WHERE key_hash=?", (hashed(key),))
    if not rows:
        raise Refused(401, "unknown API key")
    return rows[0]


def add_credit(client_id, cents, category, key):
    c = db("SELECT customer FROM clients WHERE id=?", (client_id,))
    if not c:
        raise Refused(400, "unknown client")
    if db("SELECT 1 FROM credits WHERE id=?", (key,)):
        return                                   # redelivered webhook; Stripe's own idempotency keys expire
    billing.grant_credit(c[0]["customer"], cents, category, key)
    db("INSERT OR IGNORE INTO credits VALUES(?,?,?,?)", (key, time.time(), client_id, cents))


def price_limit(value):
    """A maximum multiplier, or None for no limit. Below 1.2 nothing could ever run."""
    if value is None:
        return None
    value = float(value)
    if not 1.2 <= value <= 4:
        raise Refused(400, "maximum price must be between 1.2 and 4")
    return value


def set_limit(client_id, value):
    db("UPDATE clients SET max_mult=? WHERE id=?", (price_limit(value), client_id))


def spent(client_id):
    return db("SELECT COALESCE(SUM(charge),0) x FROM requests WHERE client=?", (client_id,))[0]["x"]


def balance(client_id):
    return db("SELECT COALESCE(SUM(cents),0) x FROM credits WHERE client=?", (client_id,))[0]["x"] / 100 - spent(client_id)


# ---- price
def multiplier(u):
    return 1.2 + 2.8 * u * u


def load():
    return min(1.0, (running + queued) / SLOTS)


def status():
    with cond:
        m = multiplier(load())
        return {"load": load(), "running": running, "queued": queued, "slots": SLOTS, "multiplier": round(m, 4),
                "usd_per_m_in": m * USD_IN * 1e6, "usd_per_m_out": m * USD_OUT * 1e6, "model": MODEL}


def quote(client_id):
    s, now, qid = status(), time.time(), uuid.uuid4().hex
    with cond:
        for k in [k for k, v in quotes.items() if v["exp"] < now]:
            del quotes[k]
        quotes[qid] = {"client": client_id, "load": s["load"], "exp": now + QUOTE_TTL}
    return {**s, "quote_id": qid, "expires_in_s": QUOTE_TTL}


# ---- one request
def openai(body):
    req = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 400:
            raise Refused(400, "OpenAI rejected the request: " + json.load(e)["error"]["message"]) from None
        raise Refused(502, f"upstream error {e.code}; not charged") from None
    except OSError:
        raise Refused(502, "upstream unreachable; not charged") from None


def complete(client, body, quote_id=None, max_multiplier=None):
    """OpenAI-style request in, OpenAI-style response out, plus a `meterfair` receipt."""
    global running, queued
    if body.get("stream"):
        raise Refused(400, "streaming is not supported")
    if body.get("model", MODEL) != MODEL:
        raise Refused(400, f"only {MODEL} is available")
    asked = body.get("max_completion_tokens") or body.get("max_tokens") or MAX_TOKENS
    if not isinstance(asked, int) or asked < 1 or not isinstance(body.get("messages"), list):
        raise Refused(400, "messages must be a list and max_tokens a positive integer")
    upstream = {k: body[k] for k in PASS_THROUGH if k in body}
    upstream.update(model=MODEL, max_completion_tokens=min(asked, MAX_TOKENS))
    if balance(client["id"]) <= 0:
        raise Refused(402, "out of credit, top up to continue")
    if db("SELECT COALESCE(SUM(cost),0) x FROM requests")[0]["x"] >= float(os.environ.get("OPENAI_SPEND_CAP_USD", 1)):
        raise Refused(503, "gateway spend cap reached")

    t0 = time.time()
    with cond:
        u = load()                                   # priced on arrival, never after queueing
        if quote_id:
            q = quotes.get(quote_id)
            if not q or q["exp"] < t0 or q["client"] != client["id"]:
                raise Refused(409, "quote expired or already used, get a new one")
            del quotes[quote_id]
            u = q["load"]
        if max_multiplier is not None and not quote_id:
            if not cond.wait_for(lambda: running < SLOTS and multiplier(load()) <= max_multiplier, MAX_WAIT):
                raise Refused(503, "price did not fall to your limit in time; not run, not charged")
            u = load()
        else:
            queued += 1
            try:
                if not cond.wait_for(lambda: running < SLOTS, MAX_WAIT):
                    raise Refused(503, "queue timeout; not run, not charged")
            finally:
                queued -= 1
        running += 1
    t1 = time.time()
    try:
        out = openai(upstream)
    finally:
        with cond:
            running -= 1
            cond.notify_all()
    t2 = time.time()
    use = out["usage"]
    cached = (use.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    cost = (use["prompt_tokens"] - cached) * USD_IN + cached * USD_CACHED + use["completion_tokens"] * USD_OUT
    m = multiplier(u)
    db("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
       (uuid.uuid4().hex, t2, client["id"], use["prompt_tokens"], use["completion_tokens"], cost, u, m, cost * m, t1 - t0, t2 - t1))
    threading.Thread(target=settle, args=(client, SETTLE_UNITS)).start()
    out["meterfair"] = {"load": u, "multiplier": round(m, 4), "openai_cost_usd": cost, "charged_usd": cost * m,
                        "waited_s": round(t1 - t0, 2), "balance_usd": balance(client["id"])}
    return out


# ---- settlement
def settle(client, min_units=1):
    """Record first, then send. A failed send is retried with the same identifier, which Stripe dedupes for 24 h."""
    with settle_lock:
        done = db("SELECT COALESCE(SUM(units),0) x FROM settlements WHERE client=?", (client["id"],))[0]["x"]
        units = math.floor(spent(client["id"]) / UNIT_USD + 1e-9) - done
        if units >= min_units:
            db("INSERT INTO settlements VALUES(?,?,?,?,0)", (str(uuid.uuid4()), time.time(), client["id"], units))
        for s in db("SELECT * FROM settlements WHERE client=? AND sent=0", (client["id"],)):
            try:
                billing.send_meter_event(client["customer"], s["units"], s["id"])
            except Exception as e:
                print("settlement pending, will retry:", type(e).__name__, e, flush=True)
                return
            db("UPDATE settlements SET sent=1 WHERE id=?", (s["id"],))


def settle_all():
    for c in db("SELECT * FROM clients"):
        settle(c)


def sweeper():
    while True:
        time.sleep(60)
        try:
            settle_all()
        except Exception as e:
            print("sweep failed, will retry:", type(e).__name__, e, flush=True)


def overview():
    rows = db("""SELECT c.id, c.name, c.customer, COUNT(r.id) requests, COALESCE(SUM(r.tokens_in+r.tokens_out),0) tokens,
                 COALESCE(SUM(r.cost),0) cost, COALESCE(SUM(r.charge),0) charge, AVG(r.wait) wait
                 FROM clients c LEFT JOIN requests r ON r.client=c.id GROUP BY c.id ORDER BY c.ts""")
    sent = {r["client"]: r for r in db("SELECT client, SUM(units) u, COUNT(*) n FROM settlements WHERE sent=1 GROUP BY client")}
    for r in rows:
        s = sent.get(r["id"], {"u": 0, "n": 0})
        r.update(billed=s["u"] * UNIT_USD, meter_events=s["n"], balance=balance(r["id"]))
    return {**status(), "clients": rows, "recent": db("""SELECT r.ts, c.name, r.tokens_in+r.tokens_out tokens, r.load, r.mult, r.charge, r.wait, r.latency
            FROM requests r JOIN clients c ON c.id=r.client ORDER BY r.ts DESC LIMIT 40""")}
