"""Tests for probabilistic energy cycle forecast (EWMA + weekday + Monte Carlo)."""

import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import dashboard  # noqa: E402
import energia_previsao  # noqa: E402


class TestEnergiaPrevisao(unittest.TestCase):
    def _build_history(self, end_date: date, n_days: int = 35):
        """Synthetic 35-day history: weekday=10 kWh, weekend=15 kWh, car=10 kWh every 4 days."""
        rows = []
        for i in range(n_days):
            d = end_date - timedelta(days=n_days - 1 - i)
            casa = 15.0 if d.weekday() >= 5 else 10.0
            carro = 10.0 if (i % 4 == 0) else 0.0
            rows.append({
                "date": d.isoformat(),
                "consumed_kwh": casa,
                "breaker_kwh": carro,
            })
        return rows

    def test_current_month_forecast_bounds_and_determinism(self):
        now = datetime(2026, 12, 15, 12, 0, 0)
        hist = self._build_history(now.date(), n_days=35)
        r1 = energia_previsao.prever_ciclo(hist, year=2026, month=12, kwh_cost=1.0, now=now)
        r2 = energia_previsao.prever_ciclo(hist, year=2026, month=12, kwh_cost=1.0, now=now)

        self.assertEqual(r1, r2)  # deterministic seed
        self.assertFalse(r1["closed"])
        self.assertEqual(r1["method"], "ewma_weekday_mc")
        self.assertEqual(r1["days_remaining"], 16)
        self.assertGreater(r1["p50_kwh"], r1["actual_kwh"])
        self.assertLessEqual(r1["p10_kwh"], r1["p50_kwh"])
        self.assertLessEqual(r1["p50_kwh"], r1["p90_kwh"])
        self.assertLessEqual(r1["p10_cost"], r1["p50_cost"])
        self.assertLessEqual(r1["p50_cost"], r1["p90_cost"])
        # Casa (~11.4/dia × 31 ≈ 355) + Carro (~2.5/dia × 31 ≈ 78) ≈ 433 kWh
        self.assertTrue(360 <= r1["p50_kwh"] <= 520, f"Unexpected p50_kwh={r1['p50_kwh']}")
        self.assertGreater(r1["carro_expected_kwh"], 20.0)

    def test_closed_past_month_returns_exact_actual(self):
        now = datetime(2026, 12, 15, 12, 0, 0)
        hist = [
            {"date": "2026-11-01", "consumed_kwh": 10.0, "breaker_kwh": 5.0},
            {"date": "2026-11-02", "consumed_kwh": 12.0, "breaker_kwh": 0.0},
        ]
        r = energia_previsao.prever_ciclo(hist, year=2026, month=11, kwh_cost=0.9, now=now)
        self.assertTrue(r["closed"])
        self.assertEqual(r["method"], "closed")
        self.assertEqual(r["days_remaining"], 0)
        self.assertAlmostEqual(r["p50_kwh"], 27.0, places=2)
        self.assertEqual(r["p10_cost"], r["p50_cost"])
        self.assertEqual(r["p90_cost"], r["p50_cost"])
        self.assertAlmostEqual(r["p50_cost"], 24.3, places=2)

    def test_no_data_graceful(self):
        now = datetime(2026, 12, 15, 12, 0, 0)
        r = energia_previsao.prever_ciclo([], year=2026, month=12, kwh_cost=1.0, now=now)
        self.assertEqual(r["method"], "no_data")
        self.assertEqual(r["p50_cost"], 0.0)

    def test_cpfl_billing_cycle_and_fase2_factor(self):
        now = datetime(2026, 12, 15, 12, 0, 0)
        hist = self._build_history(now.date(), n_days=35)
        r_base = energia_previsao.prever_ciclo(
            hist, year=2026, month=12, kwh_cost=0.985, now=now,
            billing_cycle_day=9, fase2_factor=0.0,
        )
        r_f2 = energia_previsao.prever_ciclo(
            hist, year=2026, month=12, kwh_cost=0.985, now=now,
            billing_cycle_day=9, fase2_factor=1.91,
        )
        # Em 15/12 com fechamento dia 9 → ciclo 09/12/2026 a 08/01/2027 (31 dias, faltam 24)
        self.assertEqual(r_f2["cycle_start"], "2026-12-09")
        self.assertEqual(r_f2["cycle_end"], "2027-01-08")
        self.assertEqual(r_f2["days_in_month"], 31)
        self.assertEqual(r_f2["days_remaining"], 24)
        # Fase 2 deve somar ~1.91x da casa (sem multiplicar o carro)
        self.assertAlmostEqual(
            r_f2["fase2_expected_kwh"],
            r_f2["casa_expected_kwh"] * 1.91,
            delta=0.2,
        )
        self.assertGreater(r_f2["p50_cost"], r_base["p50_cost"])


class TestApiForecast(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = dashboard.DB_FILE
        self._orig_cfg = dashboard.CONFIG_FILE
        dashboard.DB_FILE = Path(self._tmp.name) / "test.db"
        dashboard.CONFIG_FILE = Path(self._tmp.name) / "config.json"
        dashboard._cfg_cache = None
        dashboard.save_config({"kwh_cost": 0.95})
        dashboard.init_db()
        dashboard._ttl_cache.clear()
        self.client = TestClient(dashboard.app)

    def tearDown(self):
        dashboard.DB_FILE = self._orig_db
        dashboard.CONFIG_FILE = self._orig_cfg
        dashboard._cfg_cache = None
        dashboard._ttl_cache.clear()
        self._tmp.cleanup()

    def test_api_forecast_endpoint(self):
        r = self.client.get("/api/forecast")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("p10_cost", data)
        self.assertIn("p50_cost", data)
        self.assertIn("p90_cost", data)

    def test_api_forecast_invalid_month(self):
        r = self.client.get("/api/forecast?year=2026&month=13")
        self.assertEqual(r.status_code, 400)

    def test_monthly_and_daily_history_follow_billing_cycle_and_invalidate_cache(self):
        """Consumo do Histórico (/api/monthly e /api/daily-history) respeita billing_cycle_day."""
        conn = dashboard.get_db()
        try:
            # 2026-10-05 pertence ao ciclo de setembro (09/09->08/10), não ao de outubro (09/10->08/11)
            conn.execute(
                "INSERT INTO daily_snapshots (snapshot_date, device, energy_kwh, avg_power_w, created_at)"
                " VALUES ('2026-10-05', 'fase1', 3.0, 125.0, '2026-10-06T00:00:00')"
            )
            conn.execute(
                "INSERT INTO daily_snapshots (snapshot_date, device, energy_kwh, avg_power_w, created_at)"
                " VALUES ('2026-10-12', 'fase1', 7.0, 291.7, '2026-10-13T00:00:00')"
            )
            conn.execute(
                "INSERT INTO daily_snapshots (snapshot_date, device, energy_kwh, avg_power_w, created_at)"
                " VALUES ('2026-11-03', 'fase1', 4.0, 166.7, '2026-11-04T00:00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        # Com billing_cycle_day=9: ciclo de out/2026 = 2026-10-09 a 2026-11-08 (7 + 4 = 11 kWh)
        r_cfg = self.client.post("/api/config", json={"billing_cycle_day": 9})
        self.assertEqual(r_cfg.status_code, 200)

        r_m = self.client.get("/api/monthly?year=2026&month=10")
        self.assertEqual(r_m.status_code, 200)
        m_data = r_m.json()
        self.assertEqual(m_data["cycle_start"], "2026-10-09")
        self.assertEqual(m_data["cycle_end"], "2026-11-08")
        self.assertEqual(m_data["billing_cycle_day"], 9)
        self.assertAlmostEqual(m_data["total_kwh"], 11.0, places=2)

        r_d = self.client.get("/api/daily-history?year=2026&month=10")
        self.assertEqual(r_d.status_code, 200)
        dates = [row["date"] for row in r_d.json()["days"]]
        self.assertEqual(dates[0], "2026-10-09")
        self.assertEqual(dates[-1], "2026-11-08")
        self.assertNotIn("2026-10-05", dates)

        # Alterando para billing_cycle_day=1 (mês calendário): cache deve invalidar na hora
        r_cfg2 = self.client.post("/api/config", json={"billing_cycle_day": 1})
        self.assertEqual(r_cfg2.status_code, 200)

        r_m2 = self.client.get("/api/monthly?year=2026&month=10")
        self.assertEqual(r_m2.status_code, 200)
        m_data2 = r_m2.json()
        self.assertEqual(m_data2["cycle_start"], "2026-10-01")
        self.assertEqual(m_data2["cycle_end"], "2026-10-31")
        self.assertAlmostEqual(m_data2["total_kwh"], 10.0, places=2)  # 3 + 7 (sem 03/11)

        r_d2 = self.client.get("/api/daily-history?year=2026&month=10")
        dates2 = [row["date"] for row in r_d2.json()["days"]]
        self.assertEqual(dates2[0], "2026-10-01")
        self.assertEqual(dates2[-1], "2026-10-31")
        self.assertIn("2026-10-05", dates2)


if __name__ == "__main__":
    unittest.main()
