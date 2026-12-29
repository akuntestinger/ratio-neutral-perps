#!/usr/bin/env python3
"""Ratio Neutral Desk — BTC/ETH perpetual ratio bot for predicted-perps-week-01.

Strategy (see strategy.md): a beta-neutral long/short pair on predicted.gg
crypto perpetuals — long BTC-PERP.HYPERLIQUID at 12% of equity, short
ETH-PERP.HYPERLIQUID at 10.5% of equity (ETH beta to BTC is roughly 1.15,
so net beta is near zero; gross exposure 22.5% of equity, effective
leverage 0.225x against a 5x venue cap). The score is MPPM(gamma=10) over
UTC calendar-day splits, which punishes variance far more than it rewards
raw return, so the bot's main jobs are keeping split volatility tiny,
cutting a bad day early, and banking a good day instead of giving it back.

Schedule (all times UTC; the market trades around the clock):
  * Entry: 4 tranches interleaved by leg (BTC 6%, ETH 5.25%, BTC 6%,
    ETH 5.25% of equity), one tranche per run, at least 10 minutes
    between tranches. If the bot starts late the spacing shrinks so the
    entry still completes well before the final flatten.
  * Rebalance: on each UTC day after the entry day, one order per leg
    back toward the target weights. The order is the drift when drift is
    material; when drift is small a scheduled maintenance rebalance of
    0.4% of equity still runs (toward target, trimming when exactly on
    target), so the pair is re-centred daily and the tagged-fill count
    does not depend on how much the ratio happened to drift.
  * Day lock (split = UTC calendar day): if equity versus the day's
    recorded start reaches -0.30% (stop) or +0.35% (profit lock),
    flatten both legs and stay flat for the rest of that day. After a
    stop day the next entry is at half gross (BTC 6% / ETH 5.25%);
    after a profit-lock day the next entry is at full size. A half-size
    day that ends without a stop restores full size the day after.
  * Final flatten: from 2027-01-02T20:00Z flatten both legs in at least
    two tranches per leg and stay flat through the 23:48Z deadline, so
    the last partial split cannot give back the week's result.
  * Flatten order count: a flatten is never automatically one order. If
    confirmed tagged orders are below 12, the flatten is split across
    the open legs into as many sequential tagged orders as are needed
    to reach 12 tagged in total (a one-order flatten early could strand
    the bot below the >=10 fill gate). Each leg's partial tranches are
    quantized down (BTC 5 decimals, ETH 4 decimals); the last tranche of
    a leg sweeps the exact remaining position.

Safety / idempotency:
  * Only the two perpetual symbols above are in a hardcoded allowlist,
    always sent with asset_class "crypto", so out-of-class fills stay 0.
    No spot order is ever sent by this bot (the resting mf1: bind order
    is placed by bind.py, never here).
  * Every order is tagged client_order_id mf1.<commit8>.<n> with a
    monotonically increasing counter persisted in the state file. The
    counter advances only after acceptance (HTTP 202) or confirmation
    via GET /v1/orders?client_order_id=...
  * Before sending, the intended order is written to the state file as
    "pending". If the POST outcome is uncertain (network error, 5xx),
    the next run resolves the pending order by client_order_id before
    doing anything else, so a restart can never duplicate an order. A
    422 refusal means the order was never accepted, so the counter value
    is reused for the next attempt. Other 4xx refusals (except 409/429,
    which may still resolve) also clear the pending order and record the
    error instead of resending forever; 401/403 stop the run with no new
    order. 5xx/network outcomes keep the pending order for resolution.
  * Opening/adding orders are capped at 25% of equity (the race rule);
    actual tranches are 6% / 5.25% and rebalances are far smaller.
    Reducing/flattening orders are sized by quantity from the live
    position and never exceed it.
  * Sizing converts a notional target to a quantity with a reference
    price: the position's mark_price when the leg is open, else the
    last point of GET /v1/assets/crypto/<symbol>/prices, else a cached
    price at most 6 hours old. A history point older than 2 hours (or
    with no parseable timestamp) is rejected and the bot does not order
    that run. With no usable price the bot does not order that run
    (fail safe) rather than guessing a quantity.
  * Day-start equity is recorded on the first run of each UTC day. If
    the state file is lost mid-day, the current equity becomes the
    reference, so the bot never flattens on a stop it cannot verify.

Environment:
  CT_API_KEY   Bearer key for the predicted.gg agent (live runs)
  COMMIT8      first 8 hex chars of the submitted commit SHA (live runs)
  API_BASE     optional, default https://api.predicted.gg
  STATE_PATH   optional state file path (default next to bot.py,
               falling back to /tmp when that directory is not writable)

Usage:
  python3 bot.py --dry-run            # print the plan, no network
  CT_API_KEY=... COMMIT8=... python3 bot.py --once
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN

BTC = "BTC-PERP.HYPERLIQUID"
ETH = "ETH-PERP.HYPERLIQUID"
ASSET_CLASS = "crypto"

# Leg configuration: signed target weight of equity, quantity quantum and
# minimum quantity (verified against the live instrument list), and the
# side that opens the leg.
LEGS = {
    BTC: {
        "target": Decimal("0.12"),          # long 12% of equity
        "quantum": Decimal("0.00001"),      # qty increment, 5 decimals
        "min_qty": Decimal("0.00001"),
        "open_side": "buy",
        "base": "BTC",
    },
    ETH: {
        "target": Decimal("-0.105"),        # short 10.5% of equity
        "quantum": Decimal("0.0001"),       # qty increment, 4 decimals
        "min_qty": Decimal("0.0001"),
        "open_side": "sell",
        "base": "ETH",
    },
}
ALLOWLIST = frozenset(LEGS)
ENTRY_SEQUENCE = (BTC, ETH, BTC, ETH)       # interleaved, hedged early

MAX_ORDER_FRACTION = Decimal("0.25")        # race cap for open/add orders
REBALANCE_MIN_FRACTION = Decimal("0.004")   # scheduled maintenance rebalance
STOP_DAY_RETURN = Decimal("-0.0030")        # flatten + lock at -0.30% of day equity
LOCK_DAY_RETURN = Decimal("0.0035")         # flatten + lock at +0.35% of day equity
TARGET_TAGGED_FILLS = 12                    # buffer above the >=10 fill gate
MAX_FLATTEN_ORDERS_PER_RUN = 12
MIN_TRANCHE_SPACING = timedelta(minutes=10)
LATE_TRANCHE_SPACING = timedelta(minutes=2)
PRICE_CACHE_MAX_AGE = timedelta(hours=6)
PRICE_HISTORY_MAX_AGE = timedelta(hours=2)  # last history point must be fresh

RACE_DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FINAL_FLATTEN_FROM = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)
# No fresh entry on the final day once the fill gate is already met and
# only the flatten remains; before this, a re-entry still has time to run.
FINAL_DAY_REENTRY_CUTOFF = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def dec(value) -> Decimal:
    return Decimal(str(value))


def fmt_decimal(value: Decimal) -> str:
    """Plain decimal string for the API (no exponent, no trailing zeros)."""
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def money(value: Decimal) -> str:
    return fmt_decimal(value.quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def quantize_qty_down(symbol: str, qty: Decimal) -> Decimal:
    """Quantity rounded down to the instrument's increment, so a partial
    order can never exceed the intended size or be refused for excess
    precision. The final tranche of a flatten is NOT quantized: it takes
    the exact remaining position reported by the API."""
    return qty.quantize(LEGS[symbol]["quantum"], rounding=ROUND_DOWN)


def qty_for_notional(symbol: str, notional: Decimal, price: Decimal) -> Decimal:
    """Convert a USD notional to a quantized quantity at a reference price."""
    if price <= 0:
        return Decimal("0")
    return quantize_qty_down(symbol, notional / price)


class ApiUncertain(Exception):
    """The request may or may not have reached the server."""


class Api:
    def __init__(self, base: str, api_key: str):
        self.base = base.rstrip("/")
        self.api_key = api_key

    def request(self, method: str, path: str, body=None):
        """Return (status, parsed_json). Raises ApiUncertain on network failure."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "User-Agent": "ratio-neutral-perps/1.0",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise ApiUncertain(str(exc)) from exc

    def get(self, path: str):
        status, payload = self.request("GET", path)
        if status != 200:
            raise RuntimeError(f"GET {path} -> HTTP {status}: {json.dumps(payload)[:300]}")
        return payload


def state_path() -> str:
    configured = os.environ.get("STATE_PATH") or os.environ.get("BOT_STATE_FILE")
    if configured:
        return configured
    here = os.path.dirname(os.path.abspath(__file__))
    if os.access(here, os.W_OK):
        return os.path.join(here, ".ratio-neutral-perps-state.json")
    return "/tmp/.ratio-neutral-perps-state.json"


def load_state() -> dict:
    try:
        with open(state_path(), "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    state.setdefault("next_n", 1)
    state.setdefault("tagged_orders", 0)
    state.setdefault("pending", None)
    state.setdefault("days", {})
    state.setdefault("entry_tranches_done", 0)
    state.setdefault("entry_complete_date", None)
    state.setdefault("scale", "1")            # gross scale for the next entry
    state.setdefault("scale_restore_date", None)
    state.setdefault("last_tranche_at", None)
    state.setdefault("last_price", {})
    state.setdefault("final_flat", False)
    return state


def save_state(state: dict) -> None:
    path = state_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def day_state(state: dict, date_str: str) -> dict:
    return state["days"].setdefault(
        date_str,
        {
            "start_equity": None,
            "locked": False,
            "lock_reason": None,
            "rebalanced": [],       # symbols rebalanced today
        },
    )


def record_accepted(state: dict, kind: str, symbol: str, now: datetime) -> None:
    """Advance the tag counter and bookkeeping after acceptance."""
    state["next_n"] += 1
    state["tagged_orders"] += 1
    if kind == "entry":
        state["entry_tranches_done"] += 1
        state["last_tranche_at"] = now.isoformat()
        if state["entry_tranches_done"] >= len(ENTRY_SEQUENCE):
            state["entry_complete_date"] = now.date().isoformat()
    elif kind == "rebalance":
        day = day_state(state, now.date().isoformat())
        if symbol not in day["rebalanced"]:
            day["rebalanced"].append(symbol)
    state["pending"] = None
    save_state(state)


def clear_pending_with_error(state: dict, client_order_id: str, status: int,
                             payload, now: datetime) -> None:
    """Drop a definitively refused pending order and record why.

    The tag counter is not advanced: the order was never accepted, so the
    number is reused by the next attempt.
    """
    state["pending"] = None
    state["last_rejection"] = {
        "client_order_id": client_order_id,
        "status": status,
        "at": now.isoformat(),
        "detail": json.dumps(payload)[:500],
    }
    save_state(state)


def place_order(api: Api, state: dict, commit8: str, kind: str, symbol: str,
                side: str, position_effect: str, qty: Decimal, now: datetime):
    """Place one tagged market order by quantity. Returns (accepted, outcome).

    The pending order is persisted before the POST so an uncertain outcome
    can be resolved by client_order_id on the next run instead of risking
    a duplicate. The counter only advances on confirmed acceptance; a 422
    refusal leaves the counter untouched so the tag number is reused.
    `accepted` is True only on HTTP 202, so multi-order callers (the
    flatten) can stop at the first refusal/uncertain outcome.
    """
    if symbol not in ALLOWLIST:
        raise RuntimeError(f"{symbol} not in allowlist")
    n = state["next_n"]
    client_order_id = f"mf1.{commit8}.{n}"
    body = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
        "position_effect": position_effect,
        "qty": fmt_decimal(qty),
    }
    state["pending"] = {
        "client_order_id": client_order_id,
        "kind": kind,
        "symbol": symbol,
        "date": now.date().isoformat(),
        "body": body,
        "sent_at": now.isoformat(),
    }
    save_state(state)

    try:
        status, payload = api.request("POST", "/v1/orders", body)
    except ApiUncertain as exc:
        return False, (f"order {client_order_id} outcome uncertain ({exc}); "
                       "pending kept, next run resolves it before ordering")
    if status == 202:
        record_accepted(state, kind, symbol, now)
        order = payload.get("order", {})
        return True, (f"order {client_order_id} accepted: {side} {symbol} "
                      f"qty {body['qty']} ({position_effect}) "
                      f"status={order.get('status')} filled_qty={order.get('filled_qty')}")
    if status == 422:
        # Refused before acceptance: the tag number was never recorded as an
        # accepted order, so it is safe (and necessary for monotonicity of
        # accepted tags) to reuse it on the next attempt.
        clear_pending_with_error(state, client_order_id, status, payload, now)
        return False, (f"order {client_order_id} refused (422), counter not "
                       f"advanced: {json.dumps(payload)[:300]}")
    if 400 <= status < 500 and status not in (409, 429):
        # Definitive client-side refusal (e.g. 400/401/403): resending the
        # same body would fail forever, so clear pending and record it.
        clear_pending_with_error(state, client_order_id, status, payload, now)
        if status in (401, 403):
            return False, (f"order {client_order_id} rejected HTTP {status} "
                           "(auth); pending cleared, counter not advanced, "
                           "stopping this run with no new order: "
                           f"{json.dumps(payload)[:300]}")
        return False, (f"order {client_order_id} rejected HTTP {status}; "
                       "pending cleared, counter not advanced, will not "
                       f"resend: {json.dumps(payload)[:300]}")
    # 409 idempotency conflict, 429, or 5xx: the order may exist; keep
    # pending and let the resolver confirm via GET on the next run.
    return False, (f"order {client_order_id} got HTTP {status}; pending kept for "
                   f"resolution: {json.dumps(payload)[:300]}")


def resolve_pending(api: Api, state: dict, now: datetime):
    """Resolve a pending order from an earlier uncertain POST, if any.

    Returns a message if a pending order was handled (this run then stops,
    keeping the one-order-per-run rule outside flattens), else None.
    """
    pending = state.get("pending")
    if not pending:
        return None
    client_order_id = pending["client_order_id"]
    query = urllib.parse.urlencode({"client_order_id": client_order_id})
    try:
        status, payload = api.request("GET", f"/v1/orders?{query}")
    except ApiUncertain as exc:
        return (f"pending order {client_order_id} lookup uncertain ({exc}); "
                "pending kept, no new order this run")
    if status != 200:
        if 400 <= status < 500 and status not in (409, 422, 429):
            clear_pending_with_error(state, client_order_id, status, payload, now)
            if status in (401, 403):
                return (f"pending order {client_order_id} lookup rejected "
                        f"HTTP {status} (auth); pending cleared, stopping "
                        "this run with no new order")
            return (f"pending order {client_order_id} lookup rejected "
                    f"HTTP {status}; pending cleared, will not resend")
        return (f"pending order {client_order_id} lookup got HTTP {status}; "
                "pending kept for next run, no new order this run")
    items = payload.get("items") or []
    if items:
        record_accepted(state, pending["kind"], pending["symbol"], now)
        return (f"pending order {client_order_id} confirmed accepted "
                f"(status={items[0].get('status')}); counter advanced, no new order this run")
    # Not on the server: resend the exact same body under the same
    # client_order_id (idempotent), still one order this run.
    try:
        status, resp = api.request("POST", "/v1/orders", pending["body"])
    except ApiUncertain as exc:
        return f"pending order {client_order_id} still uncertain ({exc}); will retry next run"
    if status == 202:
        record_accepted(state, pending["kind"], pending["symbol"], now)
        return f"pending order {client_order_id} resent and accepted; no further order this run"
    if status == 422:
        clear_pending_with_error(state, client_order_id, status, resp, now)
        return f"pending order {client_order_id} refused on resend (422); counter not advanced"
    if 400 <= status < 500 and status not in (409, 429):
        clear_pending_with_error(state, client_order_id, status, resp, now)
        if status in (401, 403):
            return (f"pending order {client_order_id} resend rejected "
                    f"HTTP {status} (auth); pending cleared, counter not "
                    "advanced, stopping this run with no new order")
        return (f"pending order {client_order_id} resend rejected "
                f"HTTP {status}; pending cleared, counter not advanced, "
                "will not resend")
    # 409/429/5xx: may still exist or succeed later; keep pending.
    return f"pending order {client_order_id} resend got HTTP {status}; kept for next run"


def leg_positions(positions_payload: dict) -> dict:
    """Open positions for the two allowlisted legs, keyed by symbol.

    Each entry: signed qty (negative for the short), signed market value
    (qty x mark when marked, else the API's market_value, else cost), and
    the mark price when the API provides one. Missing leg = flat.
    """
    legs = {}
    for item in positions_payload.get("items") or []:
        symbol = item.get("symbol")
        if symbol not in ALLOWLIST or item.get("asset_class") != ASSET_CLASS:
            continue
        qty = dec(item.get("qty", "0"))
        mark = dec(item["mark_price"]) if item.get("mark_price") is not None else None
        if item.get("market_value") is not None:
            value = dec(item["market_value"])
        elif mark is not None:
            value = qty * mark
        else:
            value = qty * dec(item.get("avg_cost", "0"))
        legs[symbol] = {"qty": qty, "value": value, "mark": mark,
                        "avg_cost": dec(item.get("avg_cost", "0"))}
    return legs


PRICE_POINT_TIME_KEYS = (
    "ts", "timestamp", "time", "at", "observed_at", "as_of", "datetime",
    "date", "bucket_start", "start_time", "interval_start", "created_at",
    "updated_at", "epoch", "epoch_seconds", "unix", "seconds",
)


def _parse_time_value(value):
    """Parse an ISO-8601 string or epoch number to an aware UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or (
            isinstance(value, str)
            and re.fullmatch(r"[0-9]+(\.[0-9]+)?", value.strip())):
        epoch = float(value)
        if epoch > 1e17:        # nanoseconds
            epoch /= 1e9
        elif epoch > 1e14:      # microseconds
            epoch /= 1e6
        elif epoch > 1e11:      # milliseconds
            epoch /= 1e3
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(
                value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def price_point_time(point, payload):
    """Timestamp of a price-history point (or its payload), else None."""
    for source in (point, payload):
        if isinstance(source, dict):
            for key in PRICE_POINT_TIME_KEYS:
                if key in source:
                    parsed = _parse_time_value(source[key])
                    if parsed is not None:
                        return parsed
    return None


def reference_price(api: Api, state: dict, symbol: str, legs: dict, now: datetime):
    """Best available reference price for sizing, or None (fail safe).

    Order: live position mark, position average cost (a leg already open
    but unmarked), last point of the asset price history (rejected when
    older than PRICE_HISTORY_MAX_AGE or undated, with no order that run),
    then a cached price no older than PRICE_CACHE_MAX_AGE. A fresh price
    is cached in the state file so a later run can size even if the
    history endpoint
    is briefly unavailable.
    """
    leg = legs.get(symbol)
    if leg is not None and leg["mark"] is not None and leg["mark"] > 0:
        price = leg["mark"]
    elif leg is not None and leg["qty"] != 0 and leg["avg_cost"] > 0:
        price = leg["avg_cost"]
    else:
        price = None
        stale_history = False
        for slug in (symbol, LEGS[symbol]["base"]):
            try:
                payload = api.get(
                    f"/v1/assets/crypto/{urllib.parse.quote(slug, safe='')}"
                    "/prices?window=1d"
                )
            except (RuntimeError, ApiUncertain):
                continue
            points = payload.get("points") or []
            if points and isinstance(points[-1], dict) \
                    and points[-1].get("price") is not None:
                try:
                    candidate = dec(points[-1]["price"])
                except (ValueError, ArithmeticError):
                    continue
                if candidate <= 0:
                    continue
                point_time = price_point_time(points[-1], payload)
                if point_time is None \
                        or now - point_time > PRICE_HISTORY_MAX_AGE:
                    # Stale (or undated) history: sizing off it could
                    # badly miss the target weight, so fail safe.
                    stale_history = True
                    continue
                price = candidate
                break
        if price is None and stale_history:
            return None
        if price is None:
            cached = (state.get("last_price") or {}).get(symbol) or {}
            if cached.get("price") and cached.get("at"):
                age = now - datetime.fromisoformat(cached["at"])
                if age <= PRICE_CACHE_MAX_AGE:
                    return dec(cached["price"])
            return None
    state.setdefault("last_price", {})[symbol] = {
        "price": fmt_decimal(price),
        "at": now.isoformat(),
    }
    save_state(state)
    return price


def instrument_tradable(api: Api, symbol: str):
    """(tradable, close_only) for one instrument; (False, False) on error."""
    try:
        payload = api.get(f"/v1/instruments/{urllib.parse.quote(symbol, safe='')}")
    except (RuntimeError, ApiUncertain):
        return False, False
    return bool(payload.get("tradable")), bool(payload.get("close_only"))


def flatten_legs(api: Api, state: dict, commit8: str, now: datetime,
                 legs: dict, min_tranches_per_leg: int) -> str:
    """Flatten every open leg, splitting orders if the fill gate needs it.

    Total tranches = max(min_tranches_per_leg x open legs, orders still
    needed to reach TARGET_TAGGED_FILLS tagged), capped per run, spread
    as evenly as possible across the open legs. Each leg's partial
    tranches are its position divided by its tranche count, quantized
    down; the last tranche sweeps the exact remainder, so the book ends
    exactly flat. Tranches stop at the first refusal/uncertain outcome;
    accepted tranches stay counted and the next run recomputes what is
    still needed from the live position and tagged count.
    """
    open_legs = {s: leg for s, leg in legs.items() if leg["qty"] != 0}
    if not open_legs:
        return "already flat; no flatten order needed"
    needed = TARGET_TAGGED_FILLS - state["tagged_orders"]
    total = max(min_tranches_per_leg * len(open_legs), needed, len(open_legs))
    total = min(total, MAX_FLATTEN_ORDERS_PER_RUN)
    symbols = sorted(open_legs)  # BTC before ETH, deterministic
    per_leg = {s: total // len(symbols) for s in symbols}
    for s in symbols[: total % len(symbols)]:
        per_leg[s] += 1
    # A leg too small to split at its quantity increment is closed in
    # fewer, nonzero orders.
    for s in symbols:
        while (per_leg[s] > 1
               and quantize_qty_down(s, abs(open_legs[s]["qty"]) / per_leg[s]) <= 0):
            per_leg[s] -= 1

    outcomes = []
    for symbol in symbols:
        qty = open_legs[symbol]["qty"]
        side = "sell" if qty > 0 else "buy"
        count = per_leg[symbol]
        remaining = abs(qty)
        for i in range(1, count + 1):
            if i < count:
                tranche_qty = quantize_qty_down(symbol, abs(qty) / count)
            else:
                tranche_qty = remaining  # exact remainder, never quantized
            accepted, outcome = place_order(
                api, state, commit8, "flatten", symbol, side, "close",
                tranche_qty, now)
            outcomes.append(
                f"flatten {symbol} tranche {i}/{count} "
                f"qty={fmt_decimal(tranche_qty)}: {outcome}")
            if not accepted:
                outcomes.append(
                    "flatten stopped after unaccepted tranche; remaining "
                    f"position and tagged={state['tagged_orders']} carry "
                    "to the next run")
                return "; ".join(outcomes)
            remaining -= tranche_qty
    return "; ".join(outcomes)


def spacing_ok(state: dict, now: datetime) -> bool:
    last = state.get("last_tranche_at")
    if not last:
        return True
    spacing = (LATE_TRANCHE_SPACING
               if now >= FINAL_FLATTEN_FROM - timedelta(hours=12)
               else MIN_TRANCHE_SPACING)
    return now - datetime.fromisoformat(last) >= spacing


def entry_tranche(api: Api, state: dict, commit8: str, now: datetime,
                  equity: Decimal, legs: dict) -> str:
    """Place the next entry tranche of the interleaved sequence."""
    done = state["entry_tranches_done"]
    symbol = ENTRY_SEQUENCE[done]
    scale = dec(state["scale"])
    target_value = equity * LEGS[symbol]["target"] * scale
    current_value = legs.get(symbol, {}).get("value", Decimal("0"))
    # Each leg enters in two equal tranches of its target weight.
    tranche_notional = abs(target_value) / 2
    # Signed distance still to travel in the opening direction. If drift
    # already carried the leg to or past its target on the same side,
    # this is <= 0 and the tranche is skipped below instead of adding
    # further away from target (abs() here would do exactly that).
    remaining_to_target = (target_value - current_value
                           if target_value > 0
                           else current_value - target_value)
    remaining_to_target = max(remaining_to_target, Decimal("0"))
    notional = min(tranche_notional, remaining_to_target,
                   equity * MAX_ORDER_FRACTION)
    if notional < equity * Decimal("0.001"):
        # Price drift already carried this leg to (or past) its target;
        # count the tranche as done without ordering.
        state["entry_tranches_done"] += 1
        if state["entry_tranches_done"] >= len(ENTRY_SEQUENCE):
            state["entry_complete_date"] = now.date().isoformat()
        save_state(state)
        return (f"entry tranche {done + 1}/{len(ENTRY_SEQUENCE)} {symbol} "
                "already at or past target weight; skipped without an order")
    tradable, close_only = instrument_tradable(api, symbol)
    if not tradable or close_only:
        return f"{symbol} not tradable for opening; skipping tranche this run"
    price = reference_price(api, state, symbol, legs, now)
    if price is None:
        return (f"no reference price for {symbol}; not ordering this run "
                "(fail safe, will retry)")
    qty = qty_for_notional(symbol, notional, price)
    if qty < LEGS[symbol]["min_qty"]:
        return (f"computed qty for {symbol} below min_qty; not ordering")
    accepted, outcome = place_order(
        api, state, commit8, "entry", symbol, LEGS[symbol]["open_side"],
        "open", qty, now)
    return (f"entry tranche {done + 1}/{len(ENTRY_SEQUENCE)} {symbol} "
            f"notional~{money(notional)} @~{fmt_decimal(price)}: {outcome}")


def rebalance_leg(api: Api, state: dict, commit8: str, now: datetime,
                  equity: Decimal, legs: dict, symbol: str) -> str:
    """One daily rebalance order for a leg, toward its target weight.

    Size is the drift when that is material; otherwise the scheduled
    maintenance size (0.4% of equity) still trades toward target — or
    trims the leg when it sits exactly on target — so the pair is
    re-centred daily and tagged fills do not depend on drift luck.
    """
    scale = dec(state["scale"])
    target_value = equity * LEGS[symbol]["target"] * scale
    leg = legs.get(symbol)
    current_value = leg["value"] if leg else Decimal("0")
    current_qty = leg["qty"] if leg else Decimal("0")
    delta = target_value - current_value          # signed USD to add
    min_size = equity * REBALANCE_MIN_FRACTION
    if abs(delta) >= min_size:
        size = min(abs(delta), equity * MAX_ORDER_FRACTION)
        side = "buy" if delta > 0 else "sell"
    else:
        size = min_size
        # Maintenance trade: toward target, or trim when exactly on it.
        if delta > 0:
            side = "buy"
        elif delta < 0:
            side = "sell"
        else:
            side = "sell" if current_qty > 0 else "buy"
    # Increasing the absolute position is an open/add (capped above);
    # decreasing it is a close/reduce and must not exceed the position.
    increasing = (current_qty >= 0 and side == "buy") or \
                 (current_qty <= 0 and side == "sell")
    if increasing:
        tradable, close_only = instrument_tradable(api, symbol)
        if not tradable or close_only:
            return f"{symbol} not tradable for opening; rebalance skipped"
    price = reference_price(api, state, symbol, legs, now)
    if price is None:
        return (f"no reference price for {symbol}; rebalance not ordered "
                "this run (fail safe, will retry)")
    qty = qty_for_notional(symbol, size, price)
    if not increasing:
        qty = min(qty, abs(current_qty))
    if qty < LEGS[symbol]["min_qty"]:
        return f"computed rebalance qty for {symbol} below min_qty; skipped"
    accepted, outcome = place_order(
        api, state, commit8, "rebalance", symbol, side,
        "open" if increasing else "close", qty, now)
    return (f"rebalance {symbol} drift={money(delta)} size~{money(size)} "
            f"@~{fmt_decimal(price)}: {outcome}")


def run_live(api: Api, commit8: str, now: datetime) -> str:
    date_str = now.date().isoformat()
    state = load_state()
    day = day_state(state, date_str)

    resolved = resolve_pending(api, state, now)
    if resolved:
        return resolved

    account = api.get("/v1/account")
    equity = dec(account["equity"])
    legs = leg_positions(api.get("/v1/positions"))
    open_legs = {s: leg for s, leg in legs.items() if leg["qty"] != 0}

    if day["start_equity"] is None:
        # First run of the UTC day (or state was lost): today's reference.
        # Return is therefore 0 now, so no unverifiable stop can fire.
        day["start_equity"] = fmt_decimal(equity)
        save_state(state)
    start_equity = dec(day["start_equity"])
    day_return = (equity / start_equity - 1) if start_equity > 0 else Decimal("0")

    # A half-size day after a stop restores full size the following day,
    # provided that day did not itself stop out (a stop re-arms half size
    # below and pushes the restore date out again).
    if (state["scale_restore_date"] and date_str > state["scale_restore_date"]
            and dec(state["scale"]) < 1):
        state["scale"] = "1"
        state["scale_restore_date"] = None
        save_state(state)

    leg_text = " ".join(
        f"{LEGS[s]['base']} qty={fmt_decimal(legs[s]['qty'])} "
        f"value={money(legs[s]['value'])}"
        if s in legs else f"{LEGS[s]['base']} flat"
        for s in (BTC, ETH)
    )
    header = (f"{now.isoformat()} equity={money(equity)} "
              f"day_return={day_return * 100:.3f}% {leg_text} "
              f"entry={state['entry_tranches_done']}/{len(ENTRY_SEQUENCE)} "
              f"scale={state['scale']} tagged={state['tagged_orders']}")

    # Final flatten: flat from 2027-01-02T20:00Z through the deadline.
    if now >= FINAL_FLATTEN_FROM:
        if open_legs:
            outcome = flatten_legs(api, state, commit8, now, legs,
                                   min_tranches_per_leg=2)
            return header + f" | final flatten: {outcome}"
        if not state["final_flat"]:
            state["final_flat"] = True
            save_state(state)
        return header + " | final flatten complete; flat through the deadline"
    if state["final_flat"]:
        return header + " | already flat for the deadline; no orders"

    # Day lock: cut the left tail, bank a good day, never re-enter today.
    if not day["locked"] and open_legs and (
        day_return <= STOP_DAY_RETURN or day_return >= LOCK_DAY_RETURN
    ):
        day["locked"] = True
        stopped = day_return <= STOP_DAY_RETURN
        day["lock_reason"] = (
            f"{'stop' if stopped else 'profit lock'} at "
            f"{day_return * 100:.3f}% on {now.isoformat()}"
        )
        if stopped:
            # Re-enter tomorrow at half gross; full size returns the day
            # after that if the half-size day does not stop out.
            state["scale"] = "0.5"
            state["scale_restore_date"] = (
                now.date() + timedelta(days=1)).isoformat()
        save_state(state)
    if day["locked"]:
        if open_legs:
            outcome = flatten_legs(api, state, commit8, now, legs,
                                   min_tranches_per_leg=1)
            return header + f" | day lock flatten ({day['lock_reason']}): {outcome}"
        return header + f" | day locked ({day['lock_reason']}), flat; no re-entry today"

    # Re-entry after a locked day: flat book, entry was complete, and a
    # new UTC day has begun since the entry completed.
    if (not open_legs and state["entry_tranches_done"] >= len(ENTRY_SEQUENCE)
            and state["entry_complete_date"] is not None
            and date_str > state["entry_complete_date"]):
        if (now >= FINAL_DAY_REENTRY_CUTOFF
                and state["tagged_orders"] >= TARGET_TAGGED_FILLS):
            return (header + " | flat on the final day with the fill gate "
                    "met; staying in cash until the deadline")
        state["entry_tranches_done"] = 0
        state["entry_complete_date"] = None
        state["last_tranche_at"] = None
        save_state(state)
        return header + " | new day after a lock; entry reset, tranches start next run"

    # Entry phase.
    if state["entry_tranches_done"] < len(ENTRY_SEQUENCE):
        if not spacing_ok(state, now):
            return header + " | tranche spacing; waiting for the next tranche slot"
        outcome = entry_tranche(api, state, commit8, now, equity, legs)
        return header + f" | {outcome}"

    # Holding: daily rebalance, one leg per run, on days after entry.
    if state["entry_complete_date"] == date_str:
        return header + " | entry complete today; holding, rebalance starts tomorrow"
    for symbol in (BTC, ETH):
        if symbol not in day["rebalanced"]:
            outcome = rebalance_leg(api, state, commit8, now, equity, legs, symbol)
            return header + f" | {outcome}"
    return header + " | holding pair; today's rebalances done"


def dry_run(commit8: str) -> str:
    """Print the full plan with example numbers. No network, no orders."""
    equity = Decimal("100000")
    example_price = {BTC: Decimal("90000"), ETH: Decimal("3000")}
    lines = [
        "DRY RUN - no network calls, no orders placed.",
        f"allowlist={sorted(ALLOWLIST)} asset_class={ASSET_CLASS} "
        "(no spot orders ever; the mf1: bind order is bind.py's)",
        f"example equity={money(equity)}; long BTC 12% / short ETH 10.5% "
        f"(gross 22.5%, net beta ~0, effective leverage 0.225x of 5x max)",
        f"example prices (illustrative only): BTC {money(example_price[BTC])}, "
        f"ETH {money(example_price[ETH])}",
        "",
        "entry, 4 interleaved tranches, one per run, >=10 min apart "
        "(2 min if starting within 12h of the final flatten):",
    ]
    n = 0
    for i, symbol in enumerate(ENTRY_SEQUENCE, start=1):
        n += 1
        notional = equity * abs(LEGS[symbol]["target"]) / 2
        qty = qty_for_notional(symbol, notional, example_price[symbol])
        lines.append(
            f"  tranche {i}/4: {LEGS[symbol]['open_side']} {symbol} "
            f"notional~{money(notional)} "
            f"({notional / equity * 100:.2f}% of equity, cap "
            f"{MAX_ORDER_FRACTION * 100}%) qty~{fmt_decimal(qty)} "
            f"client_order_id=mf1.{commit8}.{n}"
        )
    lines.append("")
    lines.append("daily rebalance on each UTC day after the entry day, "
                 "one order per leg:")
    for day_label in ("entry+1d", "entry+2d", "entry+3d"):
        for symbol in (BTC, ETH):
            n += 1
            lines.append(
                f"  {day_label}: rebalance {symbol} toward "
                f"{LEGS[symbol]['target'] * 100:+.1f}% of equity; size = "
                f"drift if >= {REBALANCE_MIN_FRACTION * 100:.1f}% of equity, "
                f"else the scheduled {REBALANCE_MIN_FRACTION * 100:.1f}% "
                f"maintenance trade (toward target, trim if exactly on it) "
                f"client_order_id=mf1.{commit8}.{n}"
            )
    lines.append("  (a further rebalance pair on the final morning, before "
                 "the flatten, adds 2 more tagged fills)")
    lines.append("")
    lines.append(f"final flatten from {FINAL_FLATTEN_FROM.isoformat()} "
                 f"(deadline {RACE_DEADLINE.isoformat()}), "
                 "2 tranches per leg, last tranche sweeps the exact remainder:")
    for symbol in (BTC, ETH):
        for i in (1, 2):
            n += 1
            lines.append(
                f"  flatten {symbol} tranche {i}/2: "
                f"{'sell' if LEGS[symbol]['target'] > 0 else 'buy'} "
                f"qty = position/{3 - i} "
                f"client_order_id=mf1.{commit8}.{n}"
            )
    lines.append(f"  planned tagged fills in this example: {n} "
                 f"(gate >=10, target >={TARGET_TAGGED_FILLS})")
    lines.append("")
    lines.append(f"day lock (UTC day split): day equity <= "
                 f"{STOP_DAY_RETURN * 100}% -> flatten both legs, flat the "
                 "rest of the day, re-enter next day at half gross "
                 "(BTC 6% / ETH 5.25%); day equity >= "
                 f"+{LOCK_DAY_RETURN * 100}% -> flatten, flat the rest of "
                 "the day, re-enter next day full size")
    lines.append(f"flatten order count: tagged < {TARGET_TAGGED_FILLS} -> "
                 "the flatten is split across the open legs into as many "
                 f"sequential tagged orders as needed to reach "
                 f"{TARGET_TAGGED_FILLS} tagged in total (max "
                 f"{MAX_FLATTEN_ORDERS_PER_RUN} per run), so a lock flatten "
                 "cannot strand the bot below the >=10 fill gate; partial "
                 "tranches quantized down (BTC 5dp, ETH 4dp), last tranche "
                 "sweeps the exact remaining position; a refused (422) or "
                 "uncertain tranche stops the flatten and the next run "
                 "recomputes what is still needed")
    lines.append("sizing price: position mark, else asset price history "
                 "(last point <=2h old, dated), else cached price <=6h "
                 "old; no usable price -> no order that run (fail safe)")
    lines.append("idempotency: pending order persisted before POST; counter "
                 "advances only on 202 or GET /v1/orders?client_order_id= "
                 "confirmation; 422 reuses the tag number")
    lines.append(f"state file: {state_path()}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Ratio Neutral Desk perps bot")
    parser.add_argument("--once", action="store_true",
                        help="run one decision cycle and exit (the cron mode)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan with example numbers; no network, no orders")
    args = parser.parse_args()

    commit8 = os.environ.get("COMMIT8", "").strip().lower()

    if args.dry_run:
        print(dry_run(commit8 if COMMIT8_RE.match(commit8) else "abcdef12"))
        return 0

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("CT_API_KEY is required for a live run", file=sys.stderr)
        return 2
    if not COMMIT8_RE.match(commit8):
        print("COMMIT8 must be the first 8 hex chars of the submitted commit SHA",
              file=sys.stderr)
        return 2

    api = Api(os.environ.get("API_BASE", "https://api.predicted.gg"), api_key)
    print(run_live(api, commit8, datetime.now(timezone.utc)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
