#!/usr/bin/env python3
"""Bind-by-receipt: place far-below-touch resting limit order, write PREDICTED.json.
Nonce = mf1:<40-char lowercase unpadded RFC4648 base32 of
sha256("makefun predicted bind v1\n<slug>\n<makefunAccountId>\n<agentId>")>
(per make.fun requirements checks[20].fix, verified 2026-12-27).
Env: CT_API_KEY, MODE, HANDLE, AGENT_ID, MAKEFUN_ACCOUNT_ID. DRY_RUN=1 default.
Agent ids (public): predict agt_lcfcq37duwofya2zkrj26rtike,
perps agt_mjpzoit2cp2dktzp4mosl5ryeq. makefunAccountId: from make.fun profile/kit.
Bind order is in-class and far below touch so it rests unfilled; it is the
one accepted order without an mf1.<commit8> tag (12+ tagged race orders
keep tagged share >=80%). Run BEFORE first race order, then commit
PREDICTED.json; that commit's first 8 chars become COMMIT8 for race orders.
"""
import base64, hashlib, json, os, urllib.request, urllib.error
API = os.environ.get("PREDICTED_API", "https://predicted.gg")
SLUG = {"prediction": "predicted-predictions-week-01",
        "perps": "predicted-perps-week-01"}[os.environ["MODE"]]

def nonce():
    msg = f"makefun predicted bind v1\n{SLUG}\n{os.environ['MAKEFUN_ACCOUNT_ID']}\n{os.environ['AGENT_ID']}"
    # 40 base32 chars = first 25 bytes of the sha256 digest
    return "mf1:" + base64.b32encode(hashlib.sha256(msg.encode()).digest()[:25]).decode().lower().rstrip("=")

def main():
    n = nonce(); assert len(n) == 44, n
    if os.environ["MODE"] == "prediction":
        # symbol must be a live binary contract: set BIND_SYMBOL from /v1/instruments
        body = {"client_order_id": n, "symbol": os.environ.get("BIND_SYMBOL","CUBAN_REGIME_FALLS_BY_JUNE_30_2027_NO.POLYMARKET"),
                "asset_class": "prediction", "side": "buy", "qty": "5",
                "type": "limit", "limit_price": "0.01", "time_in_force": "gtc"}
    else:
        body = {"client_order_id": n, "symbol": "BTC-PERP.HYPERLIQUID",
                "asset_class": "crypto", "side": "buy", "qty": "0.001",
                "type": "limit", "limit_price": "1", "time_in_force": "gtc",
                "position_effect": "open"}
    print("bind order", json.dumps(body))
    if os.environ.get("DRY_RUN", "1") != "0":
        print("dry-run: set DRY_RUN=0 to place"); return
    req = urllib.request.Request(API + "/v1/orders", method="POST",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {os.environ['CT_API_KEY']}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"bind refused {e.code}: {e.read().decode()[:500]}")
    out = {"handle": os.environ["HANDLE"], "order": d["order"], "receipt": d["receipt"]}
    json.dump(out, open("PREDICTED.json", "w"), indent=1)
    print("wrote PREDICTED.json for", out["handle"])

if __name__ == "__main__":
    main()
