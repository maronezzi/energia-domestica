"""Testes do módulo bateria_saude (saúde da bateria LFP + recomendação de carga)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bateria_saude as bs


class TestTempoParadoAlto(unittest.TestCase):
    def test_sem_snapshots(self):
        r = bs.calcular_tempo_parado_alto([], agora_ts=1_700_000_000)
        self.assertIsNone(r["horas_7d"])
        self.assertFalse(r["parado_cheio_agora"])
        self.assertEqual(r["horas_atual"], 0.0)

    def test_acumula_apenas_parado_acima_95(self):
        base = 1_700_000_000
        # 3h parado em 100%, 1h carregando em 98%, 2h andando em 96%, 2h parado em 60%
        snaps = [
            (base, 100, 0, 0),
            (base + 3600, 100, 0, 0),
            (base + 7200, 99, 0, 0),
            (base + 10800, 98, 0, 0),       # fim de 3h parado >=95%
            (base + 14400, 98, 1, 0),       # carregando -> não conta
            (base + 18000, 96, 0, 40),      # em movimento -> não conta
            (base + 21600, 60, 0, 0),       # parado mas SOC < 95 -> não conta
            (base + 25200, 60, 0, 0),
        ]
        r = bs.calcular_tempo_parado_alto(snaps, agora_ts=base + 25200)
        self.assertEqual(r["horas_7d"], 3.0)
        self.assertFalse(r["parado_cheio_agora"])
        self.assertEqual(r["horas_atual"], 0.0)

    def test_sequencia_atual_parado_cheio(self):
        base = 1_700_000_000
        # 26h parado em 100% (snapshots de 1h em 1h)
        snaps = [(base + i * 3600, 100, 0, 0) for i in range(27)]
        r = bs.calcular_tempo_parado_alto(snaps, agora_ts=base + 26 * 3600)
        self.assertTrue(r["parado_cheio_agora"])
        self.assertEqual(r["horas_atual"], 26.0)
        self.assertEqual(r["horas_7d"], 26.0)

    def test_ignora_gap_maior_que_limite(self):
        base = 1_700_000_000
        # Gap de 10h (placa desligada) não deve inflar o tempo parado
        snaps = [
            (base, 100, 0, 0),
            (base + 10 * 3600, 100, 0, 0),
        ]
        r = bs.calcular_tempo_parado_alto(snaps, agora_ts=base + 10 * 3600)
        self.assertEqual(r["horas_7d"], 0.0)
        self.assertEqual(r["horas_atual"], 0.0)


class TestCalibracaoLfp(unittest.TestCase):
    def test_detecta_100_e_ciclo_profundo_em_sessoes(self):
        agora = 1_700_500_000
        # Sessão há 3 dias: 12% -> 100%
        sessions = [
            {
                "start_time": agora - 3 * 86400 - 14400,
                "end_time": agora - 3 * 86400,
                "soc_start": 12.0,
                "soc_end": 100.0,
                "status": "auto_stopped",
            }
        ]
        c = bs.calcular_calibracao_lfp(sessions, [], agora_ts=agora)
        self.assertEqual(c["dias_sem_100"], 3.0)
        self.assertTrue(c["calibracao_semanal_ok"])
        self.assertEqual(c["dias_sem_profundo"], 3.0)
        self.assertTrue(c["ciclo_profundo_ok"])

    def test_detecta_calibracao_vencida(self):
        agora = 1_700_900_000
        sessions = [
            {
                "end_time": agora - 10 * 86400,
                "soc_start": 40.0,
                "soc_end": 100.0,
                "status": "completed",
            }
        ]
        c = bs.calcular_calibracao_lfp(sessions, [], agora_ts=agora)
        self.assertEqual(c["dias_sem_100"], 10.0)
        self.assertFalse(c["calibracao_semanal_ok"])
        self.assertIsNone(c["dias_sem_profundo"])


class TestTendenciaSoh(unittest.TestCase):
    def test_calcula_tendencia_com_seis_sessoes(self):
        base = 1_700_000_000
        # 3 sessões antigas ~13.0 kWh úteis, 3 recentes ~12.8 kWh úteis
        sessions = []
        for i in range(6):
            cap = 13.0 if i < 3 else 12.8
            delta = 60.0
            kwh = (cap * (delta / 100.0)) / 0.85
            sessions.append(
                {
                    "end_time": base + i * 86400,
                    "soc_start": 40.0,
                    "soc_end": 100.0,
                    "energy_delivered_kwh": kwh,
                    "status": "auto_stopped",
                    "source": "home",
                }
            )
        soh = bs.calcular_tendencia_soh(sessions, battery_kwh=12.9, efficiency=0.85)
        self.assertEqual(soh["sessoes_validas"], 6)
        self.assertEqual(soh["status"], "estavel")
        self.assertIsNotNone(soh["variacao_pct"])
        self.assertGreater(soh["variacao_pct"], -5.0)

    def test_descarta_sessoes_curtas_e_externas(self):
        base = 1_700_000_000
        sessions = [
            {
                "end_time": base,
                "soc_start": 80.0,
                "soc_end": 90.0,  # delta 10% < 25%
                "energy_delivered_kwh": 1.5,
                "status": "completed",
                "source": "home",
            },
            {
                "end_time": base + 3600,
                "soc_start": 20.0,
                "soc_end": 100.0,
                "energy_delivered_kwh": 12.0,
                "status": "completed",
                "source": "external",
            },
        ]
        soh = bs.calcular_tendencia_soh(sessions)
        self.assertEqual(soh["sessoes_validas"], 0)
        self.assertEqual(soh["status"], "insuficiente")


class TestRecomendacaoCarga(unittest.TestCase):
    def test_carregando_agora(self):
        rec = bs.avaliar_recomendacao_carga(50, True, {}, {})
        self.assertEqual(rec["nivel"], "carregando")
        self.assertFalse(rec["deve_carregar"])

    def test_soc_baixo_recomenda_carregar(self):
        rec = bs.avaliar_recomendacao_carga(18, False, {"dias_sem_100": 2}, {"horas_atual": 0})
        self.assertTrue(rec["deve_carregar"])
        self.assertEqual(rec["nivel"], "carregar")
        self.assertIn("baixa", rec["titulo"].lower())

    def test_calibracao_semanal_vencida_recomenda_carregar(self):
        rec = bs.avaliar_recomendacao_carga(65, False, {"dias_sem_100": 8}, {"horas_atual": 0})
        self.assertTrue(rec["deve_carregar"])
        self.assertEqual(rec["nivel"], "carregar")
        self.assertIn("calibração", rec["titulo"].lower())

    def test_ciclo_profundo_trimestral_oportuno(self):
        rec = bs.avaliar_recomendacao_carga(
            12, False, {"dias_sem_100": 5, "dias_sem_profundo": 95}, {"horas_atual": 0}
        )
        self.assertTrue(rec["deve_carregar"])
        self.assertIn("profundo", rec["titulo"].lower())

    def test_parado_cheio_mais_24h_alerta(self):
        rec = bs.avaliar_recomendacao_carga(100, False, {"dias_sem_100": 1}, {"horas_atual": 30.0})
        self.assertFalse(rec["deve_carregar"])
        self.assertEqual(rec["nivel"], "atencao")
        self.assertIn("Dahn", rec["estudo"])

    def test_faixa_intermediaria_nao_precisa_carregar(self):
        rec = bs.avaliar_recomendacao_carga(68, False, {"dias_sem_100": 2}, {"horas_atual": 0})
        self.assertFalse(rec["deve_carregar"])
        self.assertEqual(rec["nivel"], "ok")

    def test_faixa_21_a_45_bom_momento(self):
        rec = bs.avaliar_recomendacao_carga(35, False, {"dias_sem_100": 2}, {"horas_atual": 0})
        self.assertTrue(rec["deve_carregar"])
        self.assertEqual(rec["nivel"], "carregar")

    def test_orquestrador_completo(self):
        agora = 1_700_500_000
        snaps = [(agora - 3600, 62, 0, 0), (agora, 62, 0, 0)]
        sessions = [
            {
                "end_time": agora - 2 * 86400,
                "soc_start": 30.0,
                "soc_end": 100.0,
                "energy_delivered_kwh": 10.6,
                "status": "auto_stopped",
                "source": "home",
            }
        ]
        out = bs.analisar_saude_bateria(snaps, sessions, 62, False, agora)
        self.assertEqual(out["soc_atual"], 62.0)
        self.assertFalse(out["recomendacao"]["deve_carregar"])
        self.assertEqual(out["soh"]["sessoes_validas"], 1)


if __name__ == "__main__":
    unittest.main()
