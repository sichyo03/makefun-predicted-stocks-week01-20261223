"""Live runner for Venka Steady Week on predicted.gg (paper trading).

Reads the account and positions from the predicted.gg API, takes
reference prices and 5-day momentum (for the strategy's momentum tilt,
cached once per session day) from the free public Stooq CSV feed, asks
strategy.py what to do, and places sliced, tagged stock orders:

    tag / client order id:  mf1.<commit8>.<n>

<n> comes from a counter persisted in a state file, incremented and
saved *before* each POST, so a crash can never reuse a tag. At least 80%
of orders must carry the mf1 tag for the entry to count, so this runner
refuses to trade at all until a valid 8-character commit id is provided
via the PREDICTED_COMMIT8 environment variable.

Safety rules baked in:

- The API key comes only from the PREDICTED_API_KEY environment
  variable. Nothing secret is hardcoded or written to disk.
- GET requests retry with backoff; POST requests never blind-retry. If
  a POST connection drops, the runner checks the orders list for the
  tag first and only treats the order as missing if it truly is not
  there -- and even then it waits for the next tick instead of
  re-firing immediately.
- Every order is sliced to at most $8,000 notional (strategy.py).
- Fills are verified by polling the orders list after placement.
- Trading only happens inside NYSE session hours for the five race
  sessions (23, 24, 28, 29, 30 Dec 2026; 24 Dec closes early at 13:00
  ET). On 30 Dec the book is flattened ahead of the close so no
  overnight gap can hit the final score.
- A heartbeat file is rewritten every loop iteration so an external
  watchdog can tell the bot is alive, and the state file records the
  day-start equity, take-profit flags, and trailing peaks.

Usage:
    PREDICTED_API_KEY=... PREDICTED_COMMIT8=abcd1234 python3 live_bot.py
    PREDICTED_API_KEY=... PREDICTED_COMMIT8=abcd1234 python3 live_bot.py --flatten
    python3 live_bot.py --once --dry-run   # one tick, print orders only
"""

import argparse
import csv
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

import strategy

API_BASE = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg")
ACCOUNT_PATH = os.environ.get("PREDICTED_ACCOUNT_PATH", "/v1/account")
POSITIONS_PATH = os.environ.get("PREDICTED_POSITIONS_PATH", "/v1/positions")
ORDERS_PATH = os.environ.get("PREDICTED_ORDERS_PATH", "/v1/orders")
STOOQ_URL = "https://stooq.com/q/l/?s={symbols}&f=sd2t2ohlcv&h&e=csv"
STOOQ_HISTORY_URL = "https://stooq.com/q/d/l/?s={symbol}.us&i=d"

ET = ZoneInfo("America/New_York")
SESSION_DAYS = {
    date(2026, 12, 23),
    date(2026, 12, 24),   # early close 13:00 ET
    date(2026, 12, 28),
    date(2026, 12, 29),
    date(2026, 12, 30),   # final session: flatten before the close
}
EARLY_CLOSE_DAYS = {date(2026, 12, 24)}
FINAL_DAY = date(2026, 12, 30)
SESSION_OPEN = dtime(9, 30)
SESSION_CLOSE = dtime(16, 0)
EARLY_CLOSE = dtime(13, 0)
FINAL_FLATTEN_AT = dtime(15, 30)
TICK_SECONDS = 300

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get(
    "PREDICTED_STATE_FILE", os.path.join(HERE, "live_state.json")
)
HEARTBEAT_FILE = os.environ.get(
    "PREDICTED_HEARTBEAT_FILE", os.path.join(HERE, "heartbeat.txt")
)


def log(message):
    stamp = datetime.now(ET).isoformat(timespec="seconds")
    print(f"[{stamp}] {message}", flush=True)


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    state.setdefault("counter", 0)
    state.setdefault("day", None)
    state.setdefault("day_start_equity", None)
    state.setdefault("taken_profit", [])
    state.setdefault("peak_prices", {})
    state.setdefault("momentum", {})
    state.setdefault("momentum_day", None)
    state.setdefault("flattened_final", False)
    return state


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def write_heartbeat(note):
    try:
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as fh:
            fh.write(f"{datetime.now(ET).isoformat(timespec='seconds')} {note}\n")
    except OSError as exc:
        log(f"heartbeat write failed: {exc}")


def next_tag(state, commit8):
    """Allocate the next order tag, persisting the counter first."""
    state["counter"] = int(state["counter"]) + 1
    save_state(state)
    return f"mf1.{commit8}.{state['counter']}"


# ------------------------------------------------------------------ API

class Api:
    def __init__(self, api_key):
        self.api_key = api_key

    def _request(self, method, path, payload=None, timeout=20):
        url = API_BASE.rstrip("/") + path
        data = None
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
        return json.loads(body) if body.strip() else {}

    def get(self, path, retries=3):
        """GETs are idempotent, so they may retry with backoff."""
        last_exc = None
        for attempt in range(retries):
            try:
                return self._request("GET", path)
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                last_exc = exc
                log(f"GET {path} failed (attempt {attempt + 1}/{retries}): {exc}")
                time.sleep(2 ** attempt)
        raise RuntimeError(f"GET {path} failed after {retries} attempts: {last_exc}")

    def post_order(self, payload):
        """POST exactly once. Callers handle a dropped connection by
        checking the orders list, never by re-sending blind."""
        return self._request("POST", ORDERS_PATH, payload=payload)


def _as_list(payload, *keys):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def fetch_equity(api):
    account = api.get(ACCOUNT_PATH)
    if isinstance(account, dict):
        domains = account.get("domains")
        if isinstance(domains, list) and domains:
            total = 0.0
            for d in domains:
                if isinstance(d, dict) and d.get("domain") == "equities_options":
                    total += float(d.get("domain_equity") or 0)
            if total > 0:
                return total
        for key in ("equity", "total_equity", "portfolio_value", "balance", "cash"):
            value = account.get(key)
            if value is not None:
                return float(value)
        nested = account.get("account")
        if isinstance(nested, dict):
            return fetch_equity_from(nested)
    raise RuntimeError(f"could not read equity from account response: {account!r}")


def fetch_equity_from(account):
    for key in ("equity", "total_equity", "portfolio_value", "balance", "cash"):
        if account.get(key) is not None:
            return float(account[key])
    raise RuntimeError(f"could not read equity from account response: {account!r}")


def fetch_positions(api):
    """Normalize positions to {symbol: {"qty": float, "avg_cost": float|None}}."""
    payload = api.get(POSITIONS_PATH)
    positions = {}
    if isinstance(payload, dict) and isinstance(payload.get("positions"), dict):
        items = [
            dict(value, symbol=key) if isinstance(value, dict) else {"symbol": key, "qty": value}
            for key, value in payload["positions"].items()
        ]
    else:
        items = _as_list(payload, "positions", "data", "items")
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or item.get("ticker")
        if not symbol:
            continue
        qty = None
        for key in ("qty", "quantity", "shares", "amount"):
            if item.get(key) is not None:
                qty = float(item[key])
                break
        if not qty:
            continue
        avg_cost = None
        for key in ("avg_cost", "average_cost", "avg_price", "entry_price"):
            if item.get(key):
                avg_cost = float(item[key])
                break
        positions[str(symbol).upper()] = {"qty": qty, "avg_cost": avg_cost}
    return positions


def fetch_prices(symbols):
    """Reference prices from the free public Stooq CSV feed."""
    query = ",".join(f"{symbol.lower()}.us" for symbol in symbols)
    request = urllib.request.Request(
        STOOQ_URL.format(symbols=query),
        headers={"User-Agent": "venka-steady-week/1.0"},
    )
    prices = {}
    with urllib.request.urlopen(request, timeout=20) as response:
        text = response.read().decode("utf-8", "replace")
    for row in csv.DictReader(io.StringIO(text)):
        raw_symbol = (row.get("Symbol") or "").upper()
        symbol = raw_symbol[:-3] if raw_symbol.endswith(".US") else raw_symbol
        close = row.get("Close")
        if symbol and close and close != "N/D":
            try:
                prices[symbol] = float(close)
            except ValueError:
                continue
    return prices


def fetch_momentum(symbols):
    """5-day return per symbol from Stooq daily history CSVs.

    A symbol whose history cannot be read is simply left out, which
    the strategy treats as 'no signal' and keeps at base weight.
    """
    momentum = {}
    for symbol in symbols:
        request = urllib.request.Request(
            STOOQ_HISTORY_URL.format(symbol=symbol.lower()),
            headers={"User-Agent": "venka-steady-week/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            log(f"momentum history for {symbol} failed: {exc}")
            continue
        closes = []
        for row in csv.DictReader(io.StringIO(text)):
            close = row.get("Close")
            if close and close != "N/D":
                try:
                    closes.append(float(close))
                except ValueError:
                    continue
        if len(closes) >= 6 and closes[-6] > 0:
            momentum[symbol] = closes[-1] / closes[-6] - 1.0
    return momentum


def find_order_by_tag(api, tag):
    payload = api.get(ORDERS_PATH)
    for order in _as_list(payload, "orders", "data", "items"):
        if not isinstance(order, dict):
            continue
        for key in ("client_order_id", "tag", "clientOrderId"):
            if order.get(key) == tag:
                return order
    return None


def verify_fill(api, tag, attempts=6, pause=5):
    """Poll the orders list until the tagged order shows a fill."""
    for _ in range(attempts):
        order = find_order_by_tag(api, tag)
        if order is not None:
            status = str(order.get("status", "")).lower()
            filled = order.get("filled_qty") or order.get("filled_quantity")
            if status in ("filled", "complete", "completed", "executed") or filled:
                return order
            if status in ("rejected", "cancelled", "canceled", "expired"):
                log(f"order {tag} ended with status {status}")
                return order
        time.sleep(pause)
    log(f"order {tag} not confirmed filled yet; will re-check next tick")
    return None


def place_orders(api, state, commit8, orders, dry_run=False):
    placed = 0
    for order in orders:
        tag = next_tag(state, commit8)
        payload = {
            "symbol": order["symbol"],
            "asset_class": "stock",
            "side": order["side"],
            "type": "market",
            "qty": str(order["quantity"]),
            "time_in_force": "day",
            "client_order_id": tag,
        }
        label = (
            f"{order['side']} {order['quantity']} {order['symbol']} "
            f"(~${order['notional']:,.0f}, {order['reason']}) tag={tag}"
        )
        if dry_run:
            log(f"DRY RUN would place {label}")
            placed += 1
            continue
        try:
            api.post_order(payload)
        except (urllib.error.URLError, TimeoutError) as exc:
            # Connection dropped mid-POST: the order may or may not
            # exist. Check before doing anything else; never re-fire.
            log(f"POST for {label} dropped ({exc}); checking orders list")
            try:
                existing = find_order_by_tag(api, tag)
            except RuntimeError as check_exc:
                log(f"could not verify {tag}: {check_exc}; skipping this tick")
                continue
            if existing is None:
                log(f"{tag} not on the orders list; leaving it to next tick")
                continue
            log(f"{tag} did land despite the dropped connection")
        log(f"placed {label}")
        verify_fill(api, tag)
        placed += 1
    return placed


# -------------------------------------------------------------- sessions

def session_close(day):
    return EARLY_CLOSE if day in EARLY_CLOSE_DAYS else SESSION_CLOSE


def in_session(now):
    return (
        now.date() in SESSION_DAYS
        and SESSION_OPEN <= now.time() < session_close(now.date())
    )


def flatten_orders(positions, prices):
    orders = []
    for symbol, position in sorted(positions.items()):
        qty = int(position["qty"])
        price = prices.get(symbol)
        if qty > 0 and price:
            orders.extend(
                strategy.slice_orders(symbol, "sell", qty, price, "flatten")
            )
    return orders


# ------------------------------------------------------------------ tick

def tick(api, state, commit8, dry_run=False, force_flatten=False):
    now = datetime.now(ET)
    write_heartbeat("tick")
    if not force_flatten and not in_session(now):
        log("outside NYSE session hours; not trading")
        return

    equity = fetch_equity(api)
    positions = fetch_positions(api)
    symbols = sorted(set(strategy.target_weights()) | set(positions))
    prices = fetch_prices(symbols)
    log(f"equity=${equity:,.2f} positions={ {s: p['qty'] for s, p in positions.items()} }")

    today = now.date().isoformat()
    if state.get("day") != today:
        state["day"] = today
        state["day_start_equity"] = equity
        save_state(state)
        log(f"new session day {today}; day-start equity ${equity:,.2f}")

    # Final session: flatten ahead of the close and stay flat.
    if force_flatten or (
        now.date() == FINAL_DAY and now.time() >= FINAL_FLATTEN_AT
    ):
        orders = flatten_orders(positions, prices)
        if orders:
            log(f"flattening {len(orders)} sliced orders")
            place_orders(api, state, commit8, orders, dry_run=dry_run)
        else:
            log("already flat")
        if now.date() == FINAL_DAY:
            state["flattened_final"] = True
            save_state(state)
        return
    if state.get("flattened_final"):
        log("final flatten already done; staying flat")
        return

    # Track trailing peaks for names that already took partial profit.
    for symbol in state["taken_profit"]:
        price = prices.get(symbol)
        if price and price > state["peak_prices"].get(symbol, 0):
            state["peak_prices"][symbol] = price
    save_state(state)

    risk = strategy.risk_actions(
        positions,
        prices,
        equity,
        day_start_equity=state.get("day_start_equity"),
        taken_profit=state["taken_profit"],
        peak_prices=state["peak_prices"],
    )
    if risk:
        log(f"risk actions: {len(risk)} orders")
        place_orders(api, state, commit8, risk, dry_run=dry_run)
        for order in risk:
            if order["reason"] == "take_profit" and order["symbol"] not in state["taken_profit"]:
                state["taken_profit"].append(order["symbol"])
                state["peak_prices"][order["symbol"]] = prices.get(order["symbol"])
        save_state(state)
        # A circuit-breaker tick must not immediately re-buy what it
        # just sold; rebalance resumes on the next tick.
        if any(o["reason"].startswith("circuit") for o in risk):
            log("circuit breaker acted; skipping rebalance this tick")
            return
        positions = fetch_positions(api)
        equity = fetch_equity(api)

    # 5-day momentum for the tilt, refreshed once per session day.
    if state.get("momentum_day") != today:
        fetched = fetch_momentum(sorted(strategy.target_weights()))
        if fetched:
            state["momentum"] = fetched
            state["momentum_day"] = today
            save_state(state)
            log(f"momentum: { {s: round(m, 4) for s, m in fetched.items()} }")
    momentum = state.get("momentum") or None

    orders = strategy.rebalance_orders(positions, prices, equity, momentum)
    if orders:
        log(f"rebalance: {len(orders)} sliced orders")
        place_orders(api, state, commit8, orders, dry_run=dry_run)
    else:
        log("basket inside the 2% band; no trades")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flatten", action="store_true",
                        help="sell every position now, then exit")
    parser.add_argument("--once", action="store_true",
                        help="run a single tick, then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="print orders instead of placing them")
    args = parser.parse_args(argv)

    api_key = os.environ.get("PREDICTED_API_KEY")
    if not api_key:
        print("PREDICTED_API_KEY is not set; refusing to run", file=sys.stderr)
        return 2
    commit8 = os.environ.get("PREDICTED_COMMIT8", "")
    if len(commit8) != 8 or not commit8.isalnum():
        print(
            "PREDICTED_COMMIT8 must be the 8-character commit id used in "
            "order tags (mf1.<commit8>.<n>); refusing to trade untagged",
            file=sys.stderr,
        )
        return 2

    api = Api(api_key)
    state = load_state()

    if args.flatten:
        write_heartbeat("flatten")
        tick(api, state, commit8, dry_run=args.dry_run, force_flatten=True)
        return 0

    while True:
        try:
            tick(api, state, commit8, dry_run=args.dry_run)
        except Exception as exc:  # keep the watchdog alive through errors
            log(f"tick error: {exc}")
            write_heartbeat(f"error: {exc}")
        if args.once:
            return 0
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
