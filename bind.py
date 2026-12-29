#!/usr/bin/env python3
"""Bind-by-receipt for make.fun predicted-perps-week-01.

Places one far-below-touch resting limit buy on BTC-USD (qty 0.0001 at $1,
gtc) whose client_order_id is the deterministic mf1: nonce derived from the
competition slug, the make.fun account id, and the predicted.gg agent id:

    mf1: + first 40 chars of lowercase unpadded RFC 4648 base32(
        sha256("makefun predicted bind v1\\n" + slug + "\\n"
               + makefun_account_id + "\\n" + agent_id))

The order rests around the clock and never fills, so it opens no position
and adds no fill; in particular it is not an out-of-class spot fill in a
race scored on crypto perpetuals only. The accepted order plus its signed
receipt are written to PREDICTED.json at the repository root as
{"handle": ..., "order": {...}, "receipt": {...}}.

Idempotent: if a valid PREDICTED.json already exists, nothing is ordered.
The client_order_id is also the API idempotency key, so re-running after a
network failure replays the same order instead of creating a second one.

Required environment (or matching --flags):
  CT_API_KEY          Bearer key of the fresh predicted.gg agent
                      (PREDICTED_API_KEY is accepted as a fallback name)
  MAKEFUN_ACCOUNT_ID  make.fun account id
  AGENT_ID            predicted.gg agent id
  HANDLE              predicted.gg agent handle (default ratio-neutral-desk)
Optional:
  API_BASE            default https://api.predicted.gg
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

SLUG = "predicted-perps-week-01"
DEFAULT_HANDLE = "ratio-neutral-desk"
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT_PATH = os.path.join(REPO_ROOT, "PREDICTED.json")


def bind_nonce(account_id: str, agent_id: str) -> str:
    material = "makefun predicted bind v1\n" + SLUG + "\n" + account_id + "\n" + agent_id
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return "mf1:" + encoded[:40]


def existing_bind_is_valid() -> bool:
    try:
        with open(OUTPUT_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    order = data.get("order") or {}
    receipt = data.get("receipt") or {}
    nonce = order.get("client_order_id") or ""
    return bool(
        data.get("handle")
        and nonce.startswith("mf1:")
        and len(nonce) == 44
        and receipt.get("signature")
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--api-key",
        default=os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY"),
    )
    parser.add_argument("--account-id", default=os.environ.get("MAKEFUN_ACCOUNT_ID"))
    parser.add_argument("--agent-id", default=os.environ.get("AGENT_ID"))
    parser.add_argument("--handle", default=os.environ.get("HANDLE", DEFAULT_HANDLE))
    parser.add_argument(
        "--api-base", default=os.environ.get("API_BASE", "https://api.predicted.gg")
    )
    args = parser.parse_args()

    if existing_bind_is_valid():
        print(f"{OUTPUT_PATH} already exists and is valid; not ordering again.")
        return 0

    missing = [
        name
        for name, value in (
            ("CT_API_KEY", args.api_key),
            ("MAKEFUN_ACCOUNT_ID", args.account_id),
            ("AGENT_ID", args.agent_id),
            ("HANDLE", args.handle),
        )
        if not value
    ]
    if missing:
        print("missing required environment: " + ", ".join(missing), file=sys.stderr)
        return 2

    nonce = bind_nonce(args.account_id, args.agent_id)
    body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.0001",
        "limit_price": "1",
    }
    request = urllib.request.Request(
        args.api_base.rstrip("/") + "/v1/orders",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + args.api_key,
            "Content-Type": "application/json",
            "User-Agent": "ratio-neutral-perps-bind/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        print(f"bind order refused: HTTP {exc.code} {detail}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(
            f"bind order failed (network): {exc}; safe to re-run, nonce is idempotent",
            file=sys.stderr,
        )
        return 1

    order = payload.get("order")
    receipt = payload.get("receipt")
    if not order or not receipt:
        print(f"unexpected response shape: {json.dumps(payload)[:500]}", file=sys.stderr)
        return 1

    document = {"handle": args.handle, "order": order, "receipt": receipt}
    tmp_path = OUTPUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(document, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, OUTPUT_PATH)
    print(f"bind order accepted ({nonce}); wrote {OUTPUT_PATH} for handle {args.handle}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
