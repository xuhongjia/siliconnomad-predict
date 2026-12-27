#!/usr/bin/env python3
"""SiliconNomad predicted.gg race bot (stdlib only, Python 3.13).

Modes (env MODE): prediction | perps. Category purity enforced:
  prediction -> asset_class=prediction, instrument_type=binary only,
                2 orders/slot x $100, distinct events, far-dated NO only
  perps      -> asset_class=crypto, instrument_type=perp only (never spot),
                BTC long / ETH short $150 legs, no substitute legs
Every race order: client_order_id mf1.<commit8>.<n>, COMMIT8 = first 8 of
final submitted repo commit; freeze code after that commit.
Order state machine: pending persisted BEFORE POST (atomic state file +
flock); n never reused; uncertain POST outcomes reconcile against
GET /v1/orders by client_order_id, never blindly resent with a new id.
Dry-run by default: DRY_RUN=0 + CT_API_KEY to trade. Key via env only.
Schedule: slots UTC 02:00 & 14:00 (Beijing 10:00 & 22:00),
2026-12-27..2027-01-02. --once runs the current deterministic slot only.
"""
import fcntl, json, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, date, timedelta
from decimal import Decimal, InvalidOperation

API = os.environ.get("PREDICTED_API", "https://predicted.gg")
MODE = os.environ.get("MODE", "perps")
HANDLE = os.environ.get("HANDLE", "")
COMMIT8 = os.environ.get("COMMIT8", "")
DRY = os.environ.get("DRY_RUN", "1") != "0"
STATE = os.environ.get("STATE_PATH") or (
    f"/data/state-{MODE}-{HANDLE or 'default'}{'-dry' if DRY else ''}.json")
NOTIONAL = Decimal(os.environ.get("NOTIONAL_USD", "100" if MODE == "prediction" else "150"))
HALT_EQUITY = Decimal(os.environ.get("HALT_EQUITY", "99500"))
START, END = date(2026, 12, 27), date(2027, 1, 2)
SLOTS = [(d, h) for d in (START + timedelta(i) for i in range((END - START).days + 1))
         for h in (2, 14)]

def call(method, path, body=None):
    req = urllib.request.Request(API + path, method=method,
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {os.environ['CT_API_KEY']}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
    # network errors propagate: outcome unknown, caller keeps pending

def load_state():
    if not os.path.exists(STATE):
        return {"n": 0, "done_slots": [], "symbols_used": [],
                "events_used": [], "pending": {}, "orders": {}}
    with open(STATE) as f:
        s = json.load(f)  # corrupt state raises; never silently reset n
    for k, v in (("pending", {}), ("orders", {}), ("events_used", [])):
        s.setdefault(k, v)
    return s

def save_state(s):
    d = os.path.dirname(STATE) or "."
    os.makedirs(d, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, STATE)  # atomic: crash never truncates state

def instruments():
    want = ("prediction", "binary") if MODE == "prediction" else ("crypto", "perp")
    out, cursor = [], None
    while True:
        q = f"?asset_class={want[0]}&instrument_type={want[1]}&limit=200"
        if cursor: q += f"&cursor={cursor}"
        code, d = call("GET", "/v1/instruments" + q)
        if code != 200: raise RuntimeError(f"instruments {code}: {d}")
        out += [i for i in d["items"] if i.get("asset_class") == want[0]
                and i.get("instrument_type") == want[1] and i.get("tradable")
                and not i.get("close_only")]
        cursor = d.get("next_cursor")
        if not d.get("has_more") or not cursor or len(out) > 800: return out

def pick_predictions(pool, state, count=2):
    """Up to `count` far-dated NO contracts on distinct unused events.
    Unknown event date = reject (never treated as far-dated)."""
    def evdate(i):
        m = re.search(r"(20\d\d-\d\d-\d\d)$", i.get("event_id") or "")
        return m.group(1) if m else None
    cands = [i for i in pool if i.get("resolution_status") in (None, "open")
             and i["symbol"] not in state["symbols_used"]
             and (evdate(i) or "") > "2027-02-01"
             and i.get("outcome_side") == "no"]
    cands.sort(key=lambda i: i["symbol"])
    picked, events = [], set(state["events_used"])
    for i in cands:
        ev = i.get("event_id") or i["symbol"]
        if ev in events: continue
        picked.append(i); events.add(ev)
        if len(picked) == count: break
    return picked

def pick_perps(pool):
    by = {i["symbol"] for i in pool}
    legs = [("BTC-PERP.HYPERLIQUID", "buy"), ("ETH-PERP.HYPERLIQUID", "sell")]
    if any(sym not in by for sym, _ in legs):
        print("ALARM: BTC/ETH perp leg missing, slot skipped (no substitutes)", flush=True)
        return []
    return legs

def reconcile(state):
    """Resolve pending orders against venue before placing new ones."""
    if DRY or not state["pending"]: return
    code, d = call("GET", "/v1/orders?limit=200")
    if code != 200: raise RuntimeError(f"reconcile orders {code}")
    seen = {o["client_order_id"]: o for o in d.get("items", [])}
    for cid, body in list(state["pending"].items()):
        if cid in seen:
            state["orders"][cid] = seen[cid]["status"]
            del state["pending"][cid]
            print("reconciled", cid, seen[cid]["status"], flush=True)
        else:
            # Not at venue: resend identical body (venue idempotency on
            # client_order_id makes this safe if it did land).
            code, d = call("POST", "/v1/orders", body)
            print("resent pending", cid, code, flush=True)
            if code in (200, 201, 202):
                state["orders"][cid] = d.get("order", {}).get("status", "accepted")
                del state["pending"][cid]
            elif 400 <= code < 500:
                state["orders"][cid] = f"rejected-{code}"
                del state["pending"][cid]
    save_state(state)
    if state["pending"]:
        raise RuntimeError(f"unresolved pending orders: {list(state['pending'])}")

def place(state, symbol, side):
    state["n"] += 1
    cid = f"mf1.{COMMIT8}.{state['n']}"
    body = {"client_order_id": cid, "symbol": symbol,
            "asset_class": "prediction" if MODE == "prediction" else "crypto",
            "side": side, "notional": str(NOTIONAL), "type": "market",
            "time_in_force": "gtc"}
    print("ORDER", json.dumps(body), flush=True)
    if DRY:
        state["orders"][cid] = "dry_run"; save_state(state); return {"dry_run": True}
    state["pending"][cid] = body
    save_state(state)  # persist BEFORE POST: crash/timeout keeps the id
    code, d = call("POST", "/v1/orders", body)
    print(" ->", code, json.dumps(d)[:500], flush=True)
    if code in (200, 201, 202):
        state["orders"][cid] = d.get("order", {}).get("status", "accepted")
        del state["pending"][cid]; save_state(state); return d
    if 400 <= code < 500:  # definite refusal; n stays consumed
        state["orders"][cid] = f"rejected-{code}"
        del state["pending"][cid]; save_state(state)
        raise RuntimeError(f"order refused {code}: {d}")
    save_state(state)  # 5xx: outcome unknown, stays pending for reconcile
    raise RuntimeError(f"order outcome unknown {code}, pending {cid}")

def check_equity():
    code, acct = call("GET", "/v1/account")
    if code != 200: raise RuntimeError(f"account {code}: {acct}")
    raw = acct.get("equity", acct.get("equity_usd"))
    try: eq = Decimal(str(raw))
    except (InvalidOperation, TypeError): raise RuntimeError(f"equity unparseable: {raw!r}")
    if not eq.is_finite(): raise RuntimeError(f"equity not finite: {raw!r}")
    print("equity", eq, flush=True)
    return eq >= HALT_EQUITY

def run_slot(state, slot_id):
    reconcile(state)
    if not DRY and not check_equity():
        print("HALT: equity below floor, no new orders", flush=True); return
    pool = instruments() if not DRY else []
    if MODE == "prediction":
        picks = pick_predictions(pool, state) if pool else []
        if not DRY and not picks:
            print("ALARM: no prediction candidates, no POST", flush=True)
        if DRY and not picks:
            picks = [{"symbol": "DRYRUN-A", "event_id": "dry-a"},
                     {"symbol": "DRYRUN-B", "event_id": "dry-b"}]
        for inst in picks:  # 2 orders, distinct events
            place(state, inst["symbol"], "buy")
            state["symbols_used"].append(inst["symbol"])
            state["events_used"].append(inst.get("event_id") or inst["symbol"])
            save_state(state)
    else:
        legs = pick_perps(pool) if pool else (
            [("BTC-PERP.HYPERLIQUID", "buy"), ("ETH-PERP.HYPERLIQUID", "sell")] if DRY else [])
        for sym, side in legs:
            place(state, sym, side)  # leg failure raises: stop, alarm via log
    state["done_slots"].append(slot_id); save_state(state)

def current_slot(now):
    for d, h in SLOTS:
        when = datetime(d.year, d.month, d.day, h, tzinfo=timezone.utc)
        if when <= now < when + timedelta(hours=6):
            return f"{d}T{h:02d}"
    return None

def main():
    assert MODE in ("prediction", "perps"), MODE
    assert len(COMMIT8) == 8, "COMMIT8 must be final repo commit first 8 chars"
    if not DRY: assert os.environ.get("CT_API_KEY"), "CT_API_KEY env required"
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    lock = open(STATE + ".lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # single runner
    state = load_state()
    if "--once" in sys.argv:
        slot = current_slot(datetime.now(timezone.utc))
        if not slot: print("outside slot window, nothing to do"); return
        if slot in state["done_slots"]: print("slot done", slot); return
        run_slot(state, slot); return
    while True:
        now = datetime.now(timezone.utc)
        slot = current_slot(now)
        if slot and slot not in state["done_slots"]:
            try: run_slot(state, slot)
            except Exception as e: print("slot error", slot, e, flush=True)
        if now.date() > END: print("race window over, exiting"); return
        time.sleep(300)

if __name__ == "__main__":
    main()
