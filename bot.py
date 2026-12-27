#!/usr/bin/env python3
"""SiliconNomad predicted.gg race bot (stdlib only, Python 3.13).

Modes (env MODE): prediction | perps. Category purity is enforced here:
  prediction -> asset_class=prediction, instrument_type=binary only
  perps      -> asset_class=crypto,     instrument_type=perp only (never spot)
Every race order carries client_order_id mf1.<commit8>.<n> (COMMIT8 env,
set to the first 8 chars of the final submitted repo commit; freeze code
after that commit or later orders must use the new commit8).
Dry-run by default: set DRY_RUN=0 and CT_API_KEY to trade. Key via env only.
Schedule: 2 slots/day UTC 02:00 & 14:00, 2026-12-27..2027-01-02 = 14 slots
(>=10 fills even if a few slots are missed/refused). State file makes each
slot idempotent across restarts; venue idempotency on client_order_id is
the second line of defence.
"""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, date, timedelta
from decimal import Decimal

API = os.environ.get("PREDICTED_API", "https://predicted.gg")
MODE = os.environ.get("MODE", "perps")
HANDLE = os.environ.get("HANDLE", "")
COMMIT8 = os.environ.get("COMMIT8", "")
DRY = os.environ.get("DRY_RUN", "1") != "0"
STATE = os.environ.get("STATE_PATH", "/data/state.json")
NOTIONAL = Decimal(os.environ.get("NOTIONAL_USD", "150"))   # per leg, tiny vs $100k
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

def load_state():
    try: return json.load(open(STATE))
    except Exception: return {"n": 0, "done_slots": [], "symbols_used": []}

def save_state(s):
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    json.dump(s, open(STATE, "w"), indent=1)

def instruments():
    """Liquid list, filtered to this mode's pure category."""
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

def pick_prediction(pool, used):
    # Far-dated NO contracts only: no resolution inside race window,
    # low variance for MPPM. Event date is the suffix of event_id.
    import re
    def evdate(i):
        m = re.search(r"(20\d\d-\d\d-\d\d)$", i.get("event_id") or "")
        return m.group(1) if m else "9999-99-99"
    cands = [i for i in pool if i.get("resolution_status") in (None, "open")
             and i["symbol"] not in used and evdate(i) > "2027-02-01"
             and i.get("outcome_side") == "no"]
    cands.sort(key=lambda i: i["symbol"])  # deterministic
    # spread across events: prefer symbols whose event_id is unused
    seen = {s.split("-")[0] for s in used}
    fresh = [i for i in cands if (i.get("event_id") or i["symbol"]) not in seen]
    return (fresh or cands or [None])[0]

def pick_perps(pool):
    by = {i["symbol"]: i for i in pool}
    legs = []
    for sym, side in (("BTC-PERP.HYPERLIQUID", "buy"), ("ETH-PERP.HYPERLIQUID", "sell")):
        if sym in by: legs.append((sym, side))
    if len(legs) < 2:  # fall back to first two liquid perps, long/short pair
        syms = sorted(by)[:2]
        legs = [(syms[0], "buy"), (syms[1], "sell")] if len(syms) == 2 else []
    return legs  # market-neutral pair: low variance suits MPPM(gamma=10)

def place(state, symbol, side):
    state["n"] += 1
    cid = f"mf1.{COMMIT8}.{state['n']}"
    body = {"client_order_id": cid, "symbol": symbol,
            "asset_class": "prediction" if MODE == "prediction" else "crypto",
            "side": side, "notional": str(NOTIONAL), "type": "market",
            "time_in_force": "gtc"}
    if MODE == "perps": body["position_effect"] = "open"
    print("ORDER", json.dumps(body), flush=True)
    if DRY: return {"dry_run": True}
    code, d = call("POST", "/v1/orders", body)
    print(" ->", code, json.dumps(d)[:500], flush=True)
    if code not in (200, 201, 202):
        state["n"] -= 1  # refused orders are not accepted; reuse n next slot
        raise RuntimeError(f"order refused {code}")
    return d

def run_slot(state, slot_id):
    if not DRY:
        code, acct = call("GET", "/v1/account")
        eq = Decimal(str(acct.get("equity", acct.get("equity_usd", "100000"))))
        print("equity", eq, flush=True)
        if eq < HALT_EQUITY:
            print("HALT: equity below floor, no new orders", flush=True); return
    pool = instruments() if not DRY else []
    if MODE == "prediction":
        inst = pick_prediction(pool, state["symbols_used"]) if pool else None
        sym = inst["symbol"] if inst else "DRYRUN-PREDICTION"
        place(state, sym, "buy"); state["symbols_used"].append(sym)
    else:
        legs = pick_perps(pool) if pool else [("BTC-PERP.HYPERLIQUID", "buy"),
                                              ("ETH-PERP.HYPERLIQUID", "sell")]
        for sym, side in legs: place(state, sym, side)
    state["done_slots"].append(slot_id); save_state(state)

def main():
    assert MODE in ("prediction", "perps"), MODE
    assert len(COMMIT8) == 8, "COMMIT8 must be final repo commit first 8 chars"
    if not DRY: assert os.environ.get("CT_API_KEY"), "CT_API_KEY env required"
    state = load_state()
    if "--once" in sys.argv:  # manual single slot (testing / catch-up)
        run_slot(state, "manual-" + datetime.now(timezone.utc).isoformat()); return
    while True:
        now = datetime.now(timezone.utc)
        for d, h in SLOTS:
            slot = f"{d}T{h:02d}"
            when = datetime(d.year, d.month, d.day, h, tzinfo=timezone.utc)
            # fire within 6h after slot time (restart catch-up), once only
            if slot not in state["done_slots"] and when <= now < when + timedelta(hours=6):
                try: run_slot(state, slot)
                except Exception as e: print("slot error", slot, e, flush=True)
        if now.date() > END: print("race window over, exiting"); return
        time.sleep(300)

if __name__ == "__main__":
    main()
