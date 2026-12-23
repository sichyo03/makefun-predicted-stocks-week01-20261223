"""Pure strategy logic for Venka Steady Week.

No network, no I/O, no secrets: every function here takes plain data in
and returns plain data out, so the whole strategy can be unit-tested
offline (see test_strategy.py). The live runner in live_bot.py feeds real
account data into these functions and executes the orders they return.

Design, tuned for MPPM scoring with gamma=10 (steep variance penalty,
steady risk-adjusted returns win, liquidation scores -100):

- Diversified quality basket, broad-market ETFs carrying the largest
  weights so no single name can dominate the week's variance.
- Total target exposure is ~80% of equity. The remaining ~20% sits in
  cash as ballast: it earns nothing, but it cuts portfolio variance
  roughly in proportion, which is exactly what a gamma=10 score
  rewards. Exposure was raised from an initial 60% because only the
  top 25 of 600+ entries are paid and the final cut usually lands far
  above the provisional one -- 60% was too timid to reach it, while
  80% still keeps a meaningful variance buffer.
- No single name may exceed 15% of equity.
- Momentum tilt: weights lean toward the names with the strongest
  5-day momentum. A name with negative 5-day momentum is cut to half
  weight, and one down 2% or more over five days is dropped entirely;
  the freed weight is reallocated to the strongest positive-momentum
  names, subject to the 15% cap. If nothing has positive momentum the
  freed weight stays in cash instead of being forced into weak names.
- Rebalancing is lazy: a name is only traded when its value drifts more
  than 2% of equity away from target, avoiding churn and noise trades.
- Every order is sliced to at most $8,000 notional. Oversized orders
  were rejected by the volume cap in a previous race; slicing also
  spreads fills instead of demanding one large print.
- Position stop-loss at -3% from average cost, staged take-profit at
  +4% (sell half, then trail the rest), and a daily circuit breaker:
  down more than 1.5% on the day halves exposure, down more than 2.5%
  flattens everything for the rest of that day.
"""

# Base target weights as a fraction of total equity, before the
# momentum tilt. They sum to 0.80, so 20% of equity deliberately stays
# in cash. SPY and QQQ anchor the basket; the six large quality names
# add idiosyncratic upside without any one of them being able to sink
# the week.
TARGET_WEIGHTS = {
    "SPY": 0.15,
    "QQQ": 0.13,
    "AAPL": 0.09,
    "MSFT": 0.09,
    "NVDA": 0.09,
    "AMZN": 0.09,
    "GOOGL": 0.08,
    "META": 0.08,
}

TARGET_EXPOSURE = 0.80
MAX_WEIGHT_PER_NAME = 0.15
MOMENTUM_DROP_PCT = -0.02      # 5-day momentum at/below this: drop name
MOMENTUM_BOOST = 2.5           # weight multiplier per unit of momentum
MOMENTUM_BOOST_CAP = 0.08      # momentum counted for boosting, at most
REBALANCE_BAND = 0.02          # trade only if drift > 2% of equity
MAX_ORDER_NOTIONAL = 8000.0    # slice cap per order, in dollars
STOP_LOSS_PCT = 0.03           # sell all at -3% from average cost
TAKE_PROFIT_PCT = 0.04         # sell half at +4% from average cost
TRAIL_PCT = 0.02               # after TP, sell rest on -2% from peak
CIRCUIT_HALVE_PCT = 0.015      # day down >1.5% -> halve exposure
CIRCUIT_FLATTEN_PCT = 0.025    # day down >2.5% -> flatten for the day


def target_weights(momentum=None):
    """Target weight per symbol, as a fraction of equity.

    momentum: optional {symbol: 5-day return as a fraction, e.g. 0.03
    for +3%}. Without it, the base weights are returned unchanged.
    With it, the basket tilts toward strength:

    - momentum <= -2%: the name is dropped (weight 0).
    - momentum < 0:    the name is cut to half its base weight.
    - momentum > 0:    the name is boosted in proportion to its
      momentum, so the strongest name gains the most.

    Freed weight from cut or dropped names is reallocated to the
    positive-momentum names in proportion to their momentum, never
    pushing any name past the 15% cap, and total exposure is held at
    the 80% target whenever positive-momentum names can absorb it. If
    no name has positive momentum, exposure simply falls and the rest
    stays in cash -- weak names are never topped up just to hit a
    number.
    """
    if not momentum:
        return dict(TARGET_WEIGHTS)

    weights = {}
    for symbol, base in TARGET_WEIGHTS.items():
        mom = momentum.get(symbol)
        if mom is None:
            weights[symbol] = base
        elif mom <= MOMENTUM_DROP_PCT:
            weights[symbol] = 0.0
        elif mom < 0:
            weights[symbol] = base * 0.5
        else:
            boost = 1.0 + min(mom, MOMENTUM_BOOST_CAP) * MOMENTUM_BOOST
            weights[symbol] = min(base * boost, MAX_WEIGHT_PER_NAME)

    total = sum(weights.values())
    if total > TARGET_EXPOSURE:
        # Boosts overshot the exposure target: scale everything back
        # proportionally, which also preserves the cap.
        scale = TARGET_EXPOSURE / total
        weights = {symbol: weight * scale for symbol, weight in weights.items()}
    elif total < TARGET_EXPOSURE:
        # Hand the freed weight to positive-momentum names, strongest
        # first in proportion to momentum, respecting the cap. Repeat
        # because capped names leave a remainder for the others.
        remaining = TARGET_EXPOSURE - total
        while remaining > 1e-9:
            eligible = [
                symbol
                for symbol in weights
                if (momentum.get(symbol) or 0) > 0
                and weights[symbol] < MAX_WEIGHT_PER_NAME - 1e-12
            ]
            if not eligible:
                break
            strength = sum(momentum[symbol] for symbol in eligible)
            handed_out = 0.0
            for symbol in eligible:
                share = remaining * momentum[symbol] / strength
                room = MAX_WEIGHT_PER_NAME - weights[symbol]
                add = min(share, room)
                weights[symbol] += add
                handed_out += add
            if handed_out <= 1e-12:
                break
            remaining -= handed_out
    return weights


def _position_qty(position):
    """Accept a bare share count or a dict with qty/quantity keys."""
    if position is None:
        return 0.0
    if isinstance(position, dict):
        for key in ("qty", "quantity", "shares"):
            if key in position and position[key] is not None:
                return float(position[key])
        return 0.0
    return float(position)


def _position_avg_cost(position):
    if isinstance(position, dict):
        for key in ("avg_cost", "average_cost", "avg_price", "cost_basis"):
            if key in position and position[key]:
                return float(position[key])
    return None


def slice_orders(symbol, side, quantity, price, reason):
    """Split a share quantity into orders of at most $8,000 notional.

    Quantity is floored to whole shares. A single share priced above the
    cap still goes out as one share rather than being dropped.
    """
    quantity = int(quantity)
    if quantity <= 0 or price is None or price <= 0:
        return []
    max_shares = max(1, int(MAX_ORDER_NOTIONAL // price))
    orders = []
    remaining = quantity
    while remaining > 0:
        chunk = min(remaining, max_shares)
        orders.append(
            {
                "symbol": symbol,
                "side": side,
                "quantity": chunk,
                "price": float(price),
                "notional": round(chunk * float(price), 2),
                "reason": reason,
            }
        )
        remaining -= chunk
    return orders


def rebalance_orders(positions, prices, equity, momentum=None):
    """Orders that move the basket back toward target weights.

    positions: {symbol: shares} or {symbol: {"qty": ..., ...}}
    prices:    {symbol: last price}
    equity:    total account equity in dollars
    momentum:  optional {symbol: 5-day return} for the momentum tilt
               (see target_weights).

    A symbol is traded only when the gap between its current value and
    its target value exceeds 2% of equity. Symbols held but no longer
    in the basket -- including names the momentum tilt dropped to zero
    weight -- are sold down to zero under the same band rule.
    """
    if equity is None or equity <= 0:
        return []
    weights = target_weights(momentum)
    band = REBALANCE_BAND * equity
    orders = []
    symbols = list(weights) + [s for s in positions if s not in weights]
    for symbol in symbols:
        price = prices.get(symbol)
        if price is None or price <= 0:
            continue
        held = _position_qty(positions.get(symbol))
        current_value = held * price
        target_value = weights.get(symbol, 0.0) * equity
        # Hard cap: never target more than 15% of equity in one name.
        target_value = min(target_value, MAX_WEIGHT_PER_NAME * equity)
        delta = target_value - current_value
        if abs(delta) <= band:
            continue
        if delta > 0:
            shares = int(delta // price)
            orders.extend(slice_orders(symbol, "buy", shares, price, "rebalance"))
        else:
            shares = min(int(held), int(abs(delta) // price))
            # Selling a name that left the basket, or that the momentum
            # tilt dropped to zero: clear the whole line even if
            # flooring would leave a stub share behind.
            if weights.get(symbol, 0.0) <= 0:
                shares = int(held)
            orders.extend(slice_orders(symbol, "sell", shares, price, "rebalance"))
    return orders


def risk_actions(
    positions,
    prices,
    equity,
    day_start_equity=None,
    taken_profit=None,
    peak_prices=None,
):
    """Protective sell orders, in priority order.

    1. Daily circuit breaker (needs day_start_equity): down >2.5% on the
       day flattens every position; down >1.5% sells half of each.
       Either breaker action replaces all other risk orders this tick.
    2. Stop-loss: a position trading 3% or more below its average cost
       is sold in full.
    3. Take-profit: a position up 4% or more from average cost sells
       half, unless taken_profit already contains the symbol. After
       that, the remainder trails: if peak_prices holds a peak for the
       symbol and price has fallen 2% from that peak, sell the rest.

    taken_profit: iterable of symbols that already took partial profit.
    peak_prices:  {symbol: highest price seen since take-profit}.
    """
    if equity is None or equity <= 0:
        return []
    taken_profit = set(taken_profit or ())
    peak_prices = peak_prices or {}

    held_symbols = [s for s in positions if _position_qty(positions[s]) > 0]

    if day_start_equity and day_start_equity > 0:
        day_change = equity / day_start_equity - 1.0
        if day_change <= -CIRCUIT_FLATTEN_PCT:
            orders = []
            for symbol in held_symbols:
                price = prices.get(symbol)
                qty = int(_position_qty(positions[symbol]))
                orders.extend(
                    slice_orders(symbol, "sell", qty, price, "circuit_flatten")
                )
            return orders
        if day_change <= -CIRCUIT_HALVE_PCT:
            orders = []
            for symbol in held_symbols:
                price = prices.get(symbol)
                qty = int(_position_qty(positions[symbol])) // 2
                orders.extend(
                    slice_orders(symbol, "sell", qty, price, "circuit_halve")
                )
            return orders

    orders = []
    for symbol in held_symbols:
        price = prices.get(symbol)
        if price is None or price <= 0:
            continue
        qty = int(_position_qty(positions[symbol]))
        avg_cost = _position_avg_cost(positions[symbol])
        if avg_cost:
            change = price / avg_cost - 1.0
            if change <= -STOP_LOSS_PCT:
                orders.extend(slice_orders(symbol, "sell", qty, price, "stop_loss"))
                continue
            if change >= TAKE_PROFIT_PCT and symbol not in taken_profit:
                half = max(1, qty // 2) if qty > 1 else qty
                orders.extend(
                    slice_orders(symbol, "sell", half, price, "take_profit")
                )
                continue
        if symbol in taken_profit:
            peak = peak_prices.get(symbol)
            if peak and price <= peak * (1.0 - TRAIL_PCT):
                orders.extend(
                    slice_orders(symbol, "sell", qty, price, "trailing_stop")
                )
    return orders
