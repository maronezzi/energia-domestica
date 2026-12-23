"""Tests for external (away-from-home) EV charging sessions via BYD telemetry."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import dashboard  # noqa: E402


class TestExternalCharging(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = dashboard.DB_FILE
        self._orig_cfg = dashboard.CONFIG_FILE
        dashboard.DB_FILE = Path(self._tmp.name) / "test.db"
        dashboard.CONFIG_FILE = Path(self._tmp.name) / "config.json"
        dashboard.save_config({"car_battery_kwh": 20.0, "kwh_cost": 0.95})
        dashboard.init_db()
        self.client = TestClient(dashboard.app)

    def tearDown(self):
        dashboard.DB_FILE = self._orig_db
        dashboard.CONFIG_FILE = self._orig_cfg
        self._tmp.cleanup()

    def test_external_charge_lifecycle_and_cost_zero_default(self):
        # 1. BYD reports charging started at 30% SOC while home breaker is OFF
        with patch.object(
            dashboard.byd_client,
            "status",
            return_value={"soc_fresh": True, "snapshot": {"is_charging": True, "soc": 30.0}},
        ):
            res = dashboard.sync_external_charge_session(
                br_switch_on=False, br_power_w=0.0, charging_idle=True
            )
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "started")
        sess_uuid = res["session_uuid"]

        active = dashboard.get_active_charge_session()
        self.assertIsNotNone(active)
        self.assertEqual(active["source"], "external")
        self.assertEqual(active["soc_start"], 30.0)

        # 2. SOC climbs to 60% (+30% of 20 kWh = 6.0 kWh)
        with patch.object(
            dashboard.byd_client,
            "status",
            return_value={"soc_fresh": True, "snapshot": {"is_charging": True, "soc": 60.0}},
        ):
            res2 = dashboard.sync_external_charge_session(
                br_switch_on=False, br_power_w=0.0, charging_idle=True
            )
        self.assertEqual(res2["action"], "updated")
        active = dashboard.get_active_charge_session()
        self.assertAlmostEqual(active["energy_delivered_kwh"], 6.0, places=3)

        # 3. BYD reports charging stopped at 80% (+50% of 20 kWh = 10.0 kWh)
        with patch.object(
            dashboard.byd_client,
            "status",
            return_value={"soc_fresh": True, "snapshot": {"is_charging": False, "soc": 80.0}},
        ):
            res3 = dashboard.sync_external_charge_session(
                br_switch_on=False, br_power_w=0.0, charging_idle=True
            )
        self.assertEqual(res3["action"], "finalized")
        self.assertEqual(res3["status"], "completed")
        self.assertIsNone(dashboard.get_active_charge_session())

        sessions = dashboard.list_charge_sessions(limit=10)
        self.assertEqual(len(sessions), 1)
        s = sessions[0]
        self.assertEqual(s["session_uuid"], sess_uuid)
        self.assertEqual(s["source"], "external")
        self.assertEqual(s["status"], "completed")
        self.assertEqual(s["end_reason"], "external_byd")
        self.assertAlmostEqual(s["energy_delivered_kwh"], 10.0, places=3)
        self.assertEqual(s["total_cost"], 0.0)

        # 4. Edit cost via PATCH endpoint
        r = self.client.patch(
            f"/api/charge/sessions/{sess_uuid}/cost",
            json={"total_cost": 25.5},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["total_cost"], 25.5)
        self.assertAlmostEqual(body["cost_per_kwh"], 2.55, places=3)

        # Verify persisted in list_charge_sessions
        s_updated = dashboard.list_charge_sessions(limit=10)[0]
        self.assertEqual(s_updated["total_cost"], 25.5)

    def test_ignored_when_home_breaker_is_charging(self):
        with patch.object(
            dashboard.byd_client,
            "status",
            return_value={"soc_fresh": True, "snapshot": {"is_charging": True, "soc": 40.0}},
        ):
            res = dashboard.sync_external_charge_session(
                br_switch_on=True, br_power_w=3200.0, charging_idle=True
            )
        self.assertIsNone(res)
        self.assertIsNone(dashboard.get_active_charge_session())

    def test_cost_endpoint_validation(self):
        r_404 = self.client.patch(
            "/api/charge/sessions/nonexistent-uuid/cost",
            json={"total_cost": 10.0},
        )
        self.assertEqual(r_404.status_code, 404)

        r_neg = self.client.patch(
            "/api/charge/sessions/nonexistent-uuid/cost",
            json={"total_cost": -5.0},
        )
        self.assertEqual(r_neg.status_code, 400)


if __name__ == "__main__":
    unittest.main()
