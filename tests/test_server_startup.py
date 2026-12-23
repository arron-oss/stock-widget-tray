from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


SERVER_PATH = Path(__file__).parents[1] / "src-tauri" / "resources" / "server.py"


def _load_server_module():
    spec = importlib.util.spec_from_file_location("binance_widget_server_test", SERVER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class ServerStartupTests(unittest.TestCase):
    def test_startup_uses_only_stdlib_without_akshare_or_requests(self) -> None:
        sys.modules.pop("akshare", None)
        sys.modules.pop("requests", None)
        mod = _load_server_module()
        self.assertNotIn("akshare", sys.modules)
        self.assertNotIn("requests", sys.modules)
        self.assertEqual(mod.normalize_symbol("btc"), "BTCUSDT")
        self.assertEqual(mod.normalize_symbol("soxlusdt"), "SOXLUSDT")

    def test_ban_timestamp_and_liq_distance_math(self) -> None:
        mod = _load_server_module()
        self.assertEqual(
            mod.parse_ban_until_ms("Way too many requests; IP(1.2.3.4) banned until 1797999059526."),
            1797999059526,
        )
        # LONG at 100 with liq at 90 -> 10% safety buffer
        self.assertAlmostEqual(mod.compute_liq_distance_pct("LONG", 100.0, 90.0), 10.0, places=4)
        # SHORT at 50 with liq at 55 -> 10% safety buffer
        self.assertAlmostEqual(mod.compute_liq_distance_pct("SHORT", 50.0, 55.0), 10.0, places=4)
        self.assertIsNone(mod.compute_liq_distance_pct("LONG", 100.0, 0.0))

    def test_live_pnl_recomputes_from_mark_price(self) -> None:
        mod = _load_server_module()
        st = mod.BridgeState()
        st.positions = {
            "SOXLUSDT:SHORT": {
                "key": "SOXLUSDT:SHORT",
                "symbol": "SOXLUSDT",
                "side": "SHORT",
                "qty": 10.0,
                "entry_price": 35.0,
                "mark_price": 35.0,
                "liquidation_price": 38.5,
                "leverage": 10,
                "margin_type": "isolated",
                "initial_margin": 35.0,
                "unrealized_pnl": 0.0,
                "roe_pct": 0.0,
                "liq_distance_pct": 10.0,
                "funding_rate": 0.0,
                "updated_at": 1,
            }
        }
        st.account["total_wallet_balance"] = 100.0
        st.mark_cache["SOXLUSDT"] = {"mark_price": 32.0, "funding_rate": 0.0001, "next_funding_time": 0}
        snap = st.snapshot()
        pos = snap["positions"][0]
        self.assertAlmostEqual(pos["unrealized_pnl"], 30.0, places=4)
        self.assertAlmostEqual(pos["roe_pct"], (30.0 / 35.0) * 100.0, places=3)
        self.assertAlmostEqual(snap["account"]["total_margin_balance"], 130.0, places=4)


        # Also check that un-synced cached account values survive when positions haven't synced yet
        st2 = mod.BridgeState()
        st2.positions = {}
        st2.last_rest_sync_at = 0.0
        st2.account["total_wallet_balance"] = 42.89
        st2.account["total_unrealized_pnl"] = 31.93
        st2.account["total_margin_balance"] = 74.82
        snap2 = st2.snapshot()
        self.assertAlmostEqual(snap2["account"]["total_unrealized_pnl"], 31.93, places=2)
        self.assertAlmostEqual(snap2["account"]["total_margin_balance"], 74.82, places=2)


if __name__ == "__main__":
    unittest.main()
