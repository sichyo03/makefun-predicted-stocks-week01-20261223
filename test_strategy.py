"""Offline unit tests for the pure strategy logic in strategy.py."""

import unittest

import strategy

EQUITY = 100_000.0
PRICES = {
    "SPY": 600.0,
    "QQQ": 520.0,
    "AAPL": 260.0,
    "MSFT": 480.0,
    "NVDA": 180.0,
    "AMZN": 230.0,
    "GOOGL": 190.0,
    "META": 650.0,
}


class TestWeights(unittest.TestCase):
    def test_weights_sum_to_target_exposure(self):
        weights = strategy.target_weights()
        self.assertAlmostEqual(sum(weights.values()), 0.80, places=9)
        self.assertAlmostEqual(
            sum(weights.values()), strategy.TARGET_EXPOSURE, places=9
        )

    def test_no_name_above_cap(self):
        for symbol, weight in strategy.target_weights().items():
            self.assertLessEqual(weight, 0.15, symbol)
            self.assertLessEqual(weight, strategy.MAX_WEIGHT_PER_NAME, symbol)

    def test_basket_symbols(self):
        self.assertEqual(
            set(strategy.target_weights()),
            {"SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META"},
        )


class TestRebalance(unittest.TestCase):
    def test_buys_from_flat(self):
        orders = strategy.rebalance_orders({}, PRICES, EQUITY)
        self.assertTrue(orders)
        self.assertTrue(all(o["side"] == "buy" for o in orders))
        bought = {}
        for order in orders:
            bought[order["symbol"]] = bought.get(order["symbol"], 0) + order["notional"]
        # Every name ends up near its target value (within one share).
        for symbol, weight in strategy.target_weights().items():
            self.assertAlmostEqual(
                bought[symbol], weight * EQUITY, delta=PRICES[symbol]
            )

    def test_orders_are_sliced(self):
        orders = strategy.rebalance_orders({}, PRICES, EQUITY)
        for order in orders:
            self.assertLessEqual(order["notional"], 8000.0)
        # SPY target is $15,000, so it must arrive as more than one order.
        spy_orders = [o for o in orders if o["symbol"] == "SPY"]
        self.assertGreater(len(spy_orders), 1)

    def test_slice_orders_directly(self):
        orders = strategy.slice_orders("SPY", "buy", 100, 600.0, "rebalance")
        self.assertEqual(sum(o["quantity"] for o in orders), 100)
        self.assertTrue(all(o["notional"] <= 8000.0 for o in orders))

    def test_inside_band_no_trades(self):
        positions = {
            symbol: int(weight * EQUITY // PRICES[symbol])
            for symbol, weight in strategy.target_weights().items()
        }
        self.assertEqual(strategy.rebalance_orders(positions, PRICES, EQUITY), [])

    def test_small_drift_ignored_large_drift_traded(self):
        # AAPL target $9,000; holding $8,000 is 1% of equity of drift,
        # inside the 2% band, so no AAPL trade. Holding nothing is a
        # $9,000 gap and must trade.
        positions = {
            symbol: int(weight * EQUITY // PRICES[symbol])
            for symbol, weight in strategy.target_weights().items()
        }
        positions["AAPL"] = int(8000 // PRICES["AAPL"])
        orders = strategy.rebalance_orders(positions, PRICES, EQUITY)
        self.assertEqual([o for o in orders if o["symbol"] == "AAPL"], [])
        positions["AAPL"] = 0
        orders = strategy.rebalance_orders(positions, PRICES, EQUITY)
        self.assertTrue(any(o["symbol"] == "AAPL" and o["side"] == "buy" for o in orders))

    def test_name_outside_basket_is_sold(self):
        positions = {"TSLA": 10}
        prices = dict(PRICES, TSLA=400.0)
        orders = strategy.rebalance_orders(positions, prices, EQUITY)
        tsla = [o for o in orders if o["symbol"] == "TSLA"]
        self.assertEqual(sum(o["quantity"] for o in tsla), 10)
        self.assertTrue(all(o["side"] == "sell" for o in tsla))

    def test_zero_equity_no_orders(self):
        self.assertEqual(strategy.rebalance_orders({}, PRICES, 0), [])


class TestMomentumTilt(unittest.TestCase):
    def test_strongest_momentum_gains_most(self):
        momentum = {
            "SPY": 0.01, "QQQ": 0.02, "AAPL": 0.01, "MSFT": 0.01,
            "NVDA": 0.06, "AMZN": 0.01, "GOOGL": 0.01, "META": 0.03,
        }
        weights = strategy.target_weights(momentum)
        base = strategy.target_weights()
        # NVDA has the strongest momentum: it gains the most weight.
        gains = {s: weights[s] - base[s] for s in weights}
        self.assertEqual(max(gains, key=gains.get), "NVDA")
        self.assertGreater(weights["NVDA"], base["NVDA"])
        # Exposure target and per-name cap still hold.
        self.assertAlmostEqual(sum(weights.values()), 0.80, places=9)
        self.assertTrue(all(w <= 0.15 + 1e-12 for w in weights.values()))

    def test_negative_momentum_cut_and_dropped(self):
        momentum = {
            "SPY": 0.01, "QQQ": 0.01, "AAPL": -0.01, "MSFT": 0.02,
            "NVDA": -0.04, "AMZN": 0.01, "GOOGL": 0.01, "META": 0.01,
        }
        weights = strategy.target_weights(momentum)
        base = strategy.target_weights()
        self.assertEqual(weights["NVDA"], 0.0)            # dropped
        self.assertLessEqual(weights["AAPL"], base["AAPL"] * 0.5 + 1e-9)
        # Freed weight lands on positive-momentum names, not in cash.
        self.assertAlmostEqual(sum(weights.values()), 0.80, places=9)
        self.assertTrue(all(w <= 0.15 + 1e-12 for w in weights.values()))

    def test_all_negative_momentum_goes_to_cash(self):
        momentum = {symbol: -0.01 for symbol in strategy.target_weights()}
        weights = strategy.target_weights(momentum)
        # Every name halved, nothing topped back up: exposure halves.
        self.assertAlmostEqual(sum(weights.values()), 0.40, places=9)

    def test_dropped_name_is_sold_by_rebalance(self):
        momentum = {symbol: 0.01 for symbol in strategy.target_weights()}
        momentum["NVDA"] = -0.05
        positions = {"NVDA": 50}
        orders = strategy.rebalance_orders(positions, PRICES, EQUITY, momentum)
        nvda_sells = [
            o for o in orders if o["symbol"] == "NVDA" and o["side"] == "sell"
        ]
        self.assertEqual(sum(o["quantity"] for o in nvda_sells), 50)


class TestRiskActions(unittest.TestCase):
    def test_stop_loss_sells_everything(self):
        positions = {"NVDA": {"qty": 30, "avg_cost": 200.0}}
        prices = dict(PRICES, NVDA=193.0)  # -3.5% from cost
        orders = strategy.risk_actions(positions, prices, EQUITY)
        self.assertEqual(sum(o["quantity"] for o in orders), 30)
        self.assertTrue(all(o["reason"] == "stop_loss" for o in orders))
        self.assertTrue(all(o["side"] == "sell" for o in orders))

    def test_no_stop_loss_above_threshold(self):
        positions = {"NVDA": {"qty": 30, "avg_cost": 200.0}}
        prices = dict(PRICES, NVDA=195.0)  # -2.5%, inside tolerance
        self.assertEqual(strategy.risk_actions(positions, prices, EQUITY), [])

    def test_take_profit_sells_half(self):
        positions = {"AAPL": {"qty": 26, "avg_cost": 250.0}}
        prices = dict(PRICES, AAPL=262.0)  # +4.8% from cost
        orders = strategy.risk_actions(positions, prices, EQUITY)
        self.assertEqual(sum(o["quantity"] for o in orders), 13)
        self.assertTrue(all(o["reason"] == "take_profit" for o in orders))

    def test_take_profit_only_once_then_trailing(self):
        positions = {"AAPL": {"qty": 13, "avg_cost": 250.0}}
        prices = dict(PRICES, AAPL=270.0)  # still up, peak 275
        orders = strategy.risk_actions(
            positions,
            prices,
            EQUITY,
            taken_profit={"AAPL"},
            peak_prices={"AAPL": 275.0},
        )
        # 270 is within 2% of the 275 peak: hold the remainder.
        self.assertEqual(orders, [])
        prices["AAPL"] = 268.0  # >2% below peak: trailing stop fires
        orders = strategy.risk_actions(
            positions,
            prices,
            EQUITY,
            taken_profit={"AAPL"},
            peak_prices={"AAPL": 275.0},
        )
        self.assertEqual(sum(o["quantity"] for o in orders), 13)
        self.assertTrue(all(o["reason"] == "trailing_stop" for o in orders))

    def test_circuit_breaker_halves_exposure(self):
        positions = {
            "SPY": {"qty": 20, "avg_cost": 600.0},
            "QQQ": {"qty": 10, "avg_cost": 520.0},
        }
        orders = strategy.risk_actions(
            positions,
            PRICES,
            equity=98_200.0,          # -1.8% on the day
            day_start_equity=100_000.0,
        )
        sold = {}
        for order in orders:
            sold[order["symbol"]] = sold.get(order["symbol"], 0) + order["quantity"]
            self.assertEqual(order["reason"], "circuit_halve")
        self.assertEqual(sold, {"SPY": 10, "QQQ": 5})

    def test_circuit_breaker_flattens(self):
        positions = {
            "SPY": {"qty": 20, "avg_cost": 600.0},
            "QQQ": {"qty": 10, "avg_cost": 520.0},
        }
        orders = strategy.risk_actions(
            positions,
            PRICES,
            equity=97_000.0,          # -3.0% on the day
            day_start_equity=100_000.0,
        )
        sold = {}
        for order in orders:
            sold[order["symbol"]] = sold.get(order["symbol"], 0) + order["quantity"]
            self.assertEqual(order["reason"], "circuit_flatten")
            self.assertLessEqual(order["notional"], 8000.0)
        self.assertEqual(sold, {"SPY": 20, "QQQ": 10})

    def test_circuit_breaker_quiet_on_normal_day(self):
        positions = {"SPY": {"qty": 20, "avg_cost": 600.0}}
        orders = strategy.risk_actions(
            positions,
            PRICES,
            equity=99_500.0,          # -0.5% on the day
            day_start_equity=100_000.0,
        )
        self.assertEqual(orders, [])


if __name__ == "__main__":
    unittest.main()
