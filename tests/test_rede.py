#!/usr/bin/env python3
"""
Unit tests for the grid analyzer: apagões (boot-gap detection), eventos de
tensão ao vivo, backfill histórico e as APIs /api/outages / /api/power_quality.

Regra central: a placa morre JUNTO com a rede — reboot da placa depois da
última leitura é prova de apagão; lacuna de leitura com a placa de pé é
wifi/medidor e NÃO vira apagão.

Run with:  python3 -m pytest tests/ -v
or:        python3 tests/test_rede.py
"""
import sys
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

_tmpdir = tempfile.mkdtemp(prefix="energia_rede_test_")
os.makedirs(f"{_tmpdir}/data", exist_ok=True)


def _iso(dt):
    return dt.isoformat(timespec="seconds")


class TestVoltageBands(unittest.TestCase):
    """Faixas ANEEL por tensão nominal."""

    def test_aneel_127v(self):
        import dashboard
        self.assertEqual(dashboard._voltage_bands(127), (117, 133, 103, 135))

    def test_aneel_220v(self):
        import dashboard
        self.assertEqual(dashboard._voltage_bands(220), (202, 231, 188, 233))

    def test_fallback_escala_127(self):
        import dashboard
        lo, hi, plo, phi = dashboard._voltage_bands(254)
        self.assertAlmostEqual(lo, 117 * 2, delta=0.6)
        self.assertAlmostEqual(hi, 133 * 2, delta=0.6)

    def test_zones_127v(self):
        import dashboard
        z = dashboard.voltage_zone
        self.assertEqual(z(102.9, 127), "critica")
        self.assertEqual(z(103, 127), "precaria")
        self.assertEqual(z(110, 127), "precaria")
        self.assertEqual(z(116.9, 127), "precaria")
        self.assertEqual(z(117, 127), "adequada")
        self.assertEqual(z(125.7, 127), "adequada")
        self.assertEqual(z(133, 127), "adequada")
        self.assertEqual(z(134, 127), "precaria")
        self.assertEqual(z(135, 127), "precaria")
        self.assertEqual(z(135.1, 127), "critica")


class RedeTestCase(unittest.TestCase):
    """Base: DB e config descartáveis."""

    def setUp(self):
        import dashboard
        self.d = dashboard
        self._orig = (dashboard.DB_FILE, dashboard.CONFIG_FILE)
        dashboard.DB_FILE = Path(_tmpdir) / "data" / f"db_{id(self)}.db"
        dashboard.CONFIG_FILE = Path(_tmpdir) / "data" / f"cfg_{id(self)}.json"
        for p in (dashboard.DB_FILE, dashboard.CONFIG_FILE):
            if p.exists():
                p.unlink()
        dashboard._cfg_cache = None
        dashboard.init_db()
        dashboard._ttl_cache.clear()

    def tearDown(self):
        import dashboard
        dashboard.DB_FILE, dashboard.CONFIG_FILE = self._orig
        dashboard._cfg_cache = None

    def _seed_reading(self, ts):
        conn = self.d.get_db()
        try:
            conn.execute(
                "INSERT INTO readings (timestamp, device, voltage, power) VALUES (?,?,?,?)",
                (_iso(ts), "fase1", 125.0, 100.0),
            )
            conn.commit()
        finally:
            conn.close()


class TestInsertOutage(RedeTestCase):
    def test_insert_e_campos(self):
        start = datetime.now() - timedelta(minutes=10)
        end = start + timedelta(minutes=5)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", start, end, source="boot")
            row = conn.execute(
                "SELECT kind, start_time, end_time, duration_s, source FROM outages"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "apagao")
        self.assertEqual(row[3], 300)
        self.assertEqual(row[4], "boot")

    def test_fusao_eventos_colidados_mesmo_tipo(self):
        t0 = datetime.now() - timedelta(minutes=30)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "subtensao", t0, t0 + timedelta(minutes=5),
                                  min_voltage=110.0)
            # novo evento começa 60s depois do fim do anterior → funde
            self.d._insert_outage(conn, "subtensao",
                                  t0 + timedelta(minutes=6), t0 + timedelta(minutes=9),
                                  min_voltage=108.0)
            rows = conn.execute("SELECT duration_s, min_voltage FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], (9 - 0) * 60)
        self.assertEqual(rows[0][1], 108.0)  # mín das duas

    def test_sem_fusao_tipos_diferentes(self):
        t0 = datetime.now() - timedelta(minutes=30)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t0 + timedelta(minutes=5))
            self.d._insert_outage(conn, "subtensao",
                                  t0 + timedelta(minutes=5, seconds=30),
                                  t0 + timedelta(minutes=8))
            rows = conn.execute("SELECT kind FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)

    def test_sem_fusao_se_gap_grande(self):
        t0 = datetime.now() - timedelta(hours=3)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t0 + timedelta(minutes=5))
            self.d._insert_outage(conn, "apagao",
                                  t0 + timedelta(minutes=30), t0 + timedelta(minutes=40))
            rows = conn.execute("SELECT id FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)


class TestDetectOnStartup(RedeTestCase):
    """Reinício da placa depois da última leitura = apagão."""

    def test_boot_apos_ultima_leitura_registra_apagao(self):
        now = datetime.now()
        self._seed_reading(now - timedelta(minutes=10))
        boot = (now - timedelta(minutes=8)).timestamp()
        with patch.object(self.d, "board_boot_time", return_value=boot):
            self.d.detect_outage_on_startup()
        conn = self.d.get_db()
        try:
            rows = conn.execute(
                "SELECT kind, start_time, end_time, source FROM outages"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "apagao")
        self.assertEqual(rows[0][3], "boot")
        # fim = boot da placa (sem microssegundos), não agora
        self.assertEqual(
            datetime.fromisoformat(rows[0][2]).timestamp(),
            int(boot),
        )

    def test_placa_viva_nao_registra_nada(self):
        now = datetime.now()
        self._seed_reading(now - timedelta(minutes=10))  # gap, placa de pé
        boot = (now - timedelta(days=5)).timestamp()  # uptime velho (deploy/vigia)
        with patch.object(self.d, "board_boot_time", return_value=boot):
            self.d.detect_outage_on_startup()
        conn = self.d.get_db()
        try:
            rows = conn.execute("SELECT id FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [])

    def test_evento_vivo_aberto_vira_apagao_quando_placa_morre(self):
        now = datetime.now()
        ev_start = now - timedelta(minutes=20)
        last = now - timedelta(minutes=8)  # placa morreu ~8min atrás
        boot = (now - timedelta(minutes=7)).timestamp()
        conn = self.d.get_db()
        try:
            conn.execute(
                "INSERT INTO outages (kind, start_time, end_time, source) "
                "VALUES ('subtensao', ?, NULL, 'live')",
                (_iso(ev_start),),
            )
            conn.commit()
        finally:
            conn.close()
        self._seed_reading(last)
        with patch.object(self.d, "board_boot_time", return_value=boot):
            self.d.detect_outage_on_startup()
        conn = self.d.get_db()
        try:
            rows = conn.execute(
                "SELECT kind, start_time, end_time FROM outages"
            ).fetchall()
        finally:
            conn.close()
        # promove a apagão, reancora o início na última leitura, fecha no
        # boot e NÃO cria segundo registro (lacuna já coberta)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "apagao")
        self.assertEqual(_iso(datetime.fromisoformat(rows[0][1])), _iso(last))
        self.assertEqual(
            datetime.fromisoformat(rows[0][2]).timestamp(), int(boot)
        )

    def test_evento_vivo_com_placa_de_pé_fecha_sem_promover(self):
        now = datetime.now()
        ev_start = now - timedelta(minutes=20)
        last = now - timedelta(minutes=1)  # serviço caiu 1min; placa de pé
        boot = (now - timedelta(days=30)).timestamp()
        conn = self.d.get_db()
        try:
            conn.execute(
                "INSERT INTO outages (kind, start_time, end_time, source) "
                "VALUES ('subtensao', ?, NULL, 'live')",
                (_iso(ev_start),),
            )
            conn.commit()
        finally:
            conn.close()
        self._seed_reading(last)
        with patch.object(self.d, "board_boot_time", return_value=boot):
            self.d.detect_outage_on_startup()
        conn = self.d.get_db()
        try:
            rows = conn.execute(
                "SELECT kind, start_time, end_time FROM outages"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "subtensao")  # não promove
        self.assertEqual(_iso(datetime.fromisoformat(rows[0][2])), _iso(last))


class TestBackfill(RedeTestCase):
    def _seed_gap(self, gap_minutes=20, end_offset_minutes=5):
        now = datetime.now()
        before = now - timedelta(minutes=gap_minutes + end_offset_minutes)
        after = now - timedelta(minutes=end_offset_minutes)
        self._seed_reading(before)
        self._seed_reading(after)
        return before, after

    def test_lacuna_com_boot_vira_apagao(self):
        before, after = self._seed_gap(20)
        boot = (before + timedelta(minutes=10)).timestamp()
        with patch.object(self.d, "_reboot_times", return_value=[datetime.fromtimestamp(boot)]):
            self.d.backfill_outages_from_readings()
        conn = self.d.get_db()
        try:
            rows = conn.execute(
                "SELECT kind, source, start_time, end_time FROM outages"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "apagao")
        self.assertEqual(rows[0][1], "backfill")
        self.assertEqual(
            datetime.fromisoformat(rows[0][3]).timestamp(), int(boot)
        )

    def test_lacuna_sem_boot_nao_vira_apagao(self):
        self._seed_gap(20)  # wifi caiu 20min, placa de pé
        with patch.object(self.d, "_reboot_times", return_value=[]):
            self.d.backfill_outages_from_readings()
        conn = self.d.get_db()
        try:
            rows = conn.execute("SELECT id FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [])

    def test_sem_wtmp_vira_lacuna_e_nao_apagao(self):
        """Alpine não tem wtmp de boot: lacuna sem prova de reboot NUNCA é
        apagão (o dono flagrou dois falsos — crash-loop de deploy 24/10 e
        manobra de log 23/10). Fica como 'lacuna' e fora do resumo."""
        before, after = self._seed_gap(20)
        with patch.object(self.d, "_reboot_times", return_value=None):
            self.d.backfill_outages_from_readings()
        conn = self.d.get_db()
        try:
            rows = conn.execute("SELECT kind, end_time FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "lacuna")
        self.assertEqual(_iso(datetime.fromisoformat(rows[0][1])), _iso(after))
        out = self.d._outages_payload(7)
        self.assertEqual(out["apagao_count"], 0)
        self.assertEqual(out["total_without_power_s"], 0)
        self.assertEqual(out["events"][0]["kind"], "lacuna")

    def test_lacuna_grande_demais_ignorada(self):
        self._seed_gap(60 * 24 * 5)  # 5 dias = sistema desligado, não apagão
        with patch.object(self.d, "_reboot_times", return_value=None):
            self.d.backfill_outages_from_readings()
        conn = self.d.get_db()
        try:
            rows = conn.execute("SELECT id FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [])

    def test_gate_rodando_de_novo_nao_duplica(self):
        self._seed_gap(20)
        with patch.object(self.d, "_reboot_times", return_value=None):
            self.d.backfill_outages_from_readings()
            self.d._cfg_cache = None
            self.d.backfill_outages_from_readings()
        conn = self.d.get_db()
        try:
            rows = conn.execute("SELECT id FROM outages").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)


class TestApis(RedeTestCase):
    def test_outages_payload_resumo(self):
        now = datetime.now()
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao",
                                  now - timedelta(hours=5), now - timedelta(hours=4, minutes=50))
            self.d._insert_outage(conn, "apagao",
                                  now - timedelta(hours=2), now - timedelta(hours=1, minutes=40))
            self.d._insert_outage(conn, "subtensao",
                                  now - timedelta(hours=1), now - timedelta(minutes=58),
                                  min_voltage=108.0)
            conn.commit()
        finally:
            conn.close()
        self._seed_reading(now - timedelta(days=3))
        out = self.d._outages_payload(30)
        self.assertEqual(out["apagao_count"], 2)
        self.assertEqual(out["total_without_power_s"], 600 + 1200)
        self.assertEqual(out["longest_apagao_s"], 1200)
        self.assertEqual(out["last_apagao"]["kind"], "apagao")
        self.assertEqual(len(out["events"]), 3)
        self.assertEqual(out["monitoring_since"], _iso(now - timedelta(days=3)))

    def test_evento_em_curto_conta_no_resumo(self):
        now = datetime.now()
        conn = self.d.get_db()
        try:
            conn.execute(
                "INSERT INTO outages (kind, start_time, end_time, duration_s, source) "
                "VALUES ('apagao', ?, NULL, NULL, 'boot')",
                (_iso(now - timedelta(minutes=3)),),
            )
            conn.commit()
        finally:
            conn.close()
        out = self.d._outages_payload(7)
        self.assertEqual(out["apagao_count"], 1)
        self.assertGreater(out["total_without_power_s"], 150)
        self.assertEqual(out["events"][0]["end_time"], None)

    def test_power_quality_faixas(self):
        now = datetime.now()
        conn = self.d.get_db()
        try:
            for v in (125.0, 130.0, 110.0, 100.0, 118.0):
                conn.execute(
                    "INSERT INTO readings (timestamp, device, voltage, power) VALUES (?,?,?,?)",
                    (_iso(now - timedelta(seconds=1)), "fase1", v, 0.0),
                )
            conn.commit()
        finally:
            conn.close()
        out = self.d._power_quality_payload(7)
        self.assertEqual(out["nominal_v"], 127)
        day = out["days"][0]
        self.assertEqual(day["samples"], 5)
        self.assertEqual(day["min_v"], 100.0)
        self.assertEqual(day["max_v"], 130.0)
        # 118, 125, 130 adequadas (3); 110 precária (1); 100 crítica (1)
        self.assertEqual(day["pct_adequada"], 60.0)
        self.assertEqual(day["pct_precaria"], 20.0)
        self.assertEqual(day["pct_critica"], 20.0)

    def test_power_quality_secao_carro_220v(self):
        """Circuito do carro (readings.phase_a): faixas ANEEL de 220 V e o
        piso de 50 V — 0.0 é falha do DPS 6 (~79% das leituras) e NÃO pode
        sujar o mínimo do dia."""
        now = datetime.now()
        conn = self.d.get_db()
        try:
            # (phase_a, phase_b=corrente, phase_c=potência — colunas do breaker)
            for v in (220.0, 210.0, 195.0, 185.0, 235.0):
                conn.execute(
                    "INSERT INTO readings (timestamp, device, phase_a) VALUES (?,?,?)",
                    (_iso(now - timedelta(seconds=1)), "fase1", v),
                )
            # falhas do DPS 6: 0.0 e valor sujo baixo — excluídos pelo piso
            for v in (0.0, 30.0):
                conn.execute(
                    "INSERT INTO readings (timestamp, device, phase_a) VALUES (?,?,?)",
                    (_iso(now - timedelta(seconds=2)), "fase1", v),
                )
            conn.commit()
        finally:
            conn.close()
        out = self.d._power_quality_payload(7)
        self.assertEqual(out["car"]["nominal_v"], 220)
        self.assertEqual(out["car"]["bands"]["adequada"], [202, 231])
        cday = out["car"]["days"][0]
        self.assertEqual(cday["samples"], 5)  # 0.0 e 30.0 fora
        self.assertEqual(cday["min_v"], 185.0)
        self.assertEqual(cday["max_v"], 235.0)
        # 220, 210 adequadas (2); 195 precária (1); 185, 235 críticas (2)
        self.assertEqual(cday["pct_adequada"], 40.0)
        self.assertEqual(cday["pct_precaria"], 20.0)
        self.assertEqual(cday["pct_critica"], 40.0)
        # a seção da casa continua 127 V e intacta
        self.assertEqual(out["nominal_v"], 127)
        self.assertEqual(out["days"], [])


class TestSentinelReconciliation(RedeTestCase):
    """Reconciliação de apagões usando o PC com bateria (guarda_energia.py)."""

    def test_placa_fora_com_pc_em_ac_reclassifica_como_lacuna(self):
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 12, 26, 26)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot", note="boot")
            conn.commit()
        finally:
            conn.close()

        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": "2026-12-20T12:27:00",
            "monitor_since": "2026-12-19T18:03:54",
            "ac_online": True,
            "battery_pct": 97,
            "outages": [],
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["reconciled"]["reclassified_as_lacuna"], 1)

        payload = self.d._outages_payload(30)
        self.assertEqual(payload["apagao_count"], 0)
        self.assertEqual(payload["total_without_power_s"], 0)
        self.assertEqual(len(payload["events"]), 1)
        self.assertEqual(payload["events"][0]["kind"], "lacuna")
        self.assertEqual(payload["events"][0]["source"], "sentinel")
        self.assertEqual(payload["sentinel"]["host"], "bruno-nvme")

    def test_queda_real_curta_com_placa_fora_mais_tempo_ajusta_e_separa_lacuna(self):
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 12, 26, 26)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot")
            conn.commit()
        finally:
            conn.close()

        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": "2026-12-20T12:27:00",
            "monitor_since": "2026-12-19T18:03:54",
            "ac_online": True,
            "battery_pct": 92,
            "outages": [
                {"start_time": "2026-12-20T08:06:10", "end_time": "2026-12-20T08:20:00"}
            ],
        })
        self.assertEqual(res["reconciled"]["adjusted"], 1)
        self.assertEqual(res["reconciled"]["reclassified_as_lacuna"], 0)

        payload = self.d._outages_payload(30)
        self.assertEqual(payload["apagao_count"], 1)
        self.assertEqual(payload["total_without_power_s"], 830)
        kinds = {e["kind"]: e for e in payload["events"]}
        self.assertIn("apagao", kinds)
        self.assertIn("lacuna", kinds)
        self.assertEqual(kinds["apagao"]["source"], "sentinel")
        self.assertEqual(kinds["lacuna"]["start_time"], "2026-12-20T08:20:00")
        self.assertEqual(kinds["lacuna"]["end_time"], "2026-12-20T12:26:26")

    def test_pc_sem_cobertura_continua_nao_apaga_boot_antigo(self):
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 9, 0, 0)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot")
            conn.commit()
        finally:
            conn.close()

        # PC só começou a monitorar depois do início da queda
        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": "2026-12-20T12:00:00",
            "monitor_since": "2026-12-20T08:30:00",
            "ac_online": True,
            "battery_pct": 99,
            "outages": [],
        })
        self.assertEqual(res["reconciled"]["reclassified_as_lacuna"], 0)
        payload = self.d._outages_payload(30)
        self.assertEqual(payload["apagao_count"], 1)
        self.assertEqual(payload["events"][0]["source"], "boot")

    def test_ajuste_manual_nao_e_sobrescrito_pelo_sentinela(self):
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 8, 30, 0)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="manual", note="dono confirmou")
            conn.commit()
        finally:
            conn.close()

        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": "2026-12-20T12:00:00",
            "monitor_since": "2026-12-19T18:00:00",
            "ac_online": True,
            "battery_pct": 99,
            "outages": [],
        })
        self.assertEqual(res["reconciled"]["reclassified_as_lacuna"], 0)
        payload = self.d._outages_payload(30)
        self.assertEqual(payload["apagao_count"], 1)
        self.assertEqual(payload["events"][0]["source"], "manual")

    def test_idempotencia_envio_repetido_nao_duplica(self):
        body = {
            "host": "bruno-nvme",
            "now": "2026-12-20T12:00:00",
            "monitor_since": "2026-12-19T18:00:00",
            "ac_online": True,
            "battery_pct": 99,
            "outages": [
                {"start_time": "2026-12-20T10:00:00", "end_time": "2026-12-20T10:10:00"}
            ],
        }
        r1 = self.d.api_outages_sentinel(body)
        r2 = self.d.api_outages_sentinel(body)
        self.assertEqual(r1["reconciled"]["inserted"], 1)
        self.assertEqual(r2["reconciled"]["inserted"], 0)
        self.assertEqual(self.d._outages_payload(30)["apagao_count"], 1)

    def test_micropiscada_upower_ajusta_boot_e_separa_lacuna(self):
        """Caso real de 20/12: piscada de 2s derrubou a placa por 4h20m."""
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 12, 26, 26)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot")
            conn.commit()
        finally:
            conn.close()

        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": "2026-12-20T12:27:00",
            "monitor_since": "2026-12-19T18:03:54",
            "ac_online": True,
            "battery_pct": 97,
            "outages": [{
                "start_time": "2026-12-20T08:06:02",
                "end_time": "2026-12-20T08:06:04",
                "match_boot_only": True,
            }],
        })
        self.assertEqual(res["reconciled"]["adjusted"], 1)
        self.assertEqual(res["reconciled"]["reclassified_as_lacuna"], 0)
        payload = self.d._outages_payload(30)
        self.assertEqual(payload["apagao_count"], 1)
        self.assertEqual(payload["total_without_power_s"], 2)
        kinds = {e["kind"]: e for e in payload["events"]}
        self.assertIn("piscada", kinds["apagao"]["note"])
        self.assertEqual(kinds["lacuna"]["start_time"], "2026-12-20T08:06:04")
        self.assertEqual(kinds["lacuna"]["end_time"], "2026-12-20T12:26:26")

    def test_micropiscada_sem_boot_na_placa_e_ignorada(self):
        """Notebook desplugado por 10s com a placa de pé NÃO cria apagão falso."""
        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": "2026-12-20T12:00:00",
            "monitor_since": "2026-12-20T08:00:00",
            "ac_online": True,
            "battery_pct": 98,
            "outages": [{
                "start_time": "2026-12-20T10:00:00",
                "end_time": "2026-12-20T10:00:10",
                "match_boot_only": True,
            }],
        })
        self.assertEqual(res["reconciled"]["inserted"], 0)
        self.assertEqual(self.d._outages_payload(30)["apagao_count"], 0)

    def test_autonomia_da_placa_com_pc_desligado(self):
        """PC desligado: placa detecta apagão sozinha no boot e PC ligando depois não apaga."""
        last_reading = datetime.now() - timedelta(minutes=25)
        boot_dt = datetime.now() - timedelta(minutes=10)
        self._seed_reading(last_reading)
        with patch.object(self.d, "board_boot_time", return_value=boot_dt.timestamp()):
            self.d.detect_outage_on_startup()
        payload = self.d._outages_payload(7)
        self.assertEqual(payload["apagao_count"], 1)
        self.assertEqual(payload["events"][0]["source"], "boot")

        # PC liga 5 minutos depois do boot da placa → monitor_since é posterior → preserva apagão
        now = datetime.now()
        res = self.d.api_outages_sentinel({
            "host": "bruno-nvme",
            "now": _iso(now),
            "monitor_since": _iso(now - timedelta(minutes=5)),
            "ac_online": True,
            "battery_pct": 100,
            "outages": [],
        })
        self.assertEqual(res["reconciled"]["reclassified_as_lacuna"], 0)
        self.assertEqual(self.d._outages_payload(7)["apagao_count"], 1)


class TestManualOutageAdjustment(RedeTestCase):
    """PATCH/DELETE /api/outages/{id} para correção manual."""

    def test_patch_ajusta_tipo_e_horarios_e_recalcula_duracao(self):
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 12, 26, 26)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot")
            ev_id = conn.execute("SELECT id FROM outages LIMIT 1").fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        res = self.d.api_update_outage(ev_id, {
            "kind": "apagao",
            "start_time": "2026-12-20T08:06:00",
            "end_time": "2026-12-20T08:16:00",
            "note": "energia voltou em 10 min",
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["event"]["duration_s"], 600)
        self.assertEqual(res["event"]["source"], "manual")
        self.assertEqual(self.d._outages_payload(30)["total_without_power_s"], 600)

    def test_patch_rejeita_fim_antes_do_inicio(self):
        from fastapi import HTTPException
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 9, 0, 0)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot")
            ev_id = conn.execute("SELECT id FROM outages LIMIT 1").fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(HTTPException) as ctx:
            self.d.api_update_outage(ev_id, {
                "start_time": "2026-12-20T10:00:00",
                "end_time": "2026-12-20T09:00:00",
            })
        self.assertEqual(ctx.exception.status_code, 400)

    def test_delete_remove_evento(self):
        from fastapi import HTTPException
        t0 = datetime(2026, 12, 20, 8, 6, 1)
        t1 = datetime(2026, 12, 20, 9, 0, 0)
        conn = self.d.get_db()
        try:
            self.d._insert_outage(conn, "apagao", t0, t1, source="boot")
            ev_id = conn.execute("SELECT id FROM outages LIMIT 1").fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        res = self.d.api_delete_outage(ev_id)
        self.assertTrue(res["ok"])
        self.assertEqual(self.d._outages_payload(30)["events"], [])
        with self.assertRaises(HTTPException) as ctx:
            self.d.api_delete_outage(ev_id)
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
