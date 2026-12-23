"""
Saúde da bateria LFP (BYD Blade) e recomendação de carregamento baseada em estudos.

Python puro (stdlib apenas) — roda leve na cubie2 armv7.
Não chama a nuvem BYD: opera exclusivamente sobre os snapshots e sessões
já gravados no SQLite local + estado em memória do carregador.

Referências técnicas incorporadas nas regras:
  - Thompson, Zsoldos, Dahn et al. (Dalhousie University, Journal of The
    Electrochemical Society, 2024): "The Operation Window of Lithium Iron
    Phosphate/Graphite Cells Affects their Lifetime" — operar/permanecer
    constantemente em SOC alto (75–100%) acelera perda de lítio ativo e
    dissolução de ferro mesmo em LFP; SOC médio mais baixo reduz degradação.
  - Manual BYD Blade (LFP): curva de tensão plana exige carga a 100%
    periodicamente (1x/semana) para balanceamento de células e calibração
    do BMS, além de ciclo profundo (<10–15% → 100%) a cada 3–6 meses.
  - Geotab / RWTH Aachen: carga lenta AC residencial (~0,2C) minimiza
    estresse térmico; evitar descarga profunda frequente (<20%).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

_BRT = timezone(timedelta(hours=-3))

# Limiares baseados nos estudos LFP / BYD Blade
SOC_ALTO_LIMIAR = 95.0          # % a partir do qual conta "parado cheio"
SOC_CHEIO_CALIB = 99.0          # % que caracteriza carga completa / balanceamento
SOC_BAIXO_LIMIAR = 20.0         # % abaixo do qual recomenda carregar
SOC_BOM_CARREGAR = 45.0         # % até onde vale recarregar se for sair
SOC_PROFUNDO_LIMIAR = 15.0      # % para ciclo profundo de calibração BMS
HORAS_PARADO_AVISO = 24.0       # h parado >= 95% gera aviso
HORAS_PARADO_ALERTA = 48.0      # h parado >= 95% gera alerta forte
DIAS_CALIB_SEMANAL = 7          # dias sem 100% -> recomenda calibração
DIAS_CALIB_PROFUNDA = 90        # dias sem ciclo profundo (<15% -> 100%)
MAX_GAP_INTEGRACAO_S = 2 * 3600 # teto de intervalo entre snapshots (evita inflar se placa desligou)
SOH_MIN_DELTA_SOC = 25.0        # variação mínima de SOC (%) para estimar capacidade
SOH_MIN_KWH = 2.0               # energia mínima (kWh) na sessão
SOH_MIN_SESSOES_TENDENCIA = 6   # sessões mínimas para comparar início vs recente


def _parse_iso_ts(val) -> float | None:
    """Converte string ISO (com ou sem tz, assumindo BRT se naive) em epoch UTC."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        s = str(val).strip()
        if not s:
            return None
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_BRT)
        return dt.timestamp()
    except ValueError:
        return None


def calcular_tempo_parado_alto(snaps, agora_ts: float, janela_dias: int = 7) -> dict:
    """Calcula horas parado com SOC >= 95% na janela e na sequência atual.

    snaps: iterável de (ts, soc, is_charging, speed) em epoch UTC.
    """
    cutoff = agora_ts - janela_dias * 86400
    ordenado = sorted(
        (s for s in snaps if s[0] is not None and s[1] is not None),
        key=lambda s: s[0],
    )
    if not ordenado:
        return {
            "horas_7d": None,
            "pct_tempo_7d": None,
            "horas_atual": 0.0,
            "parado_cheio_agora": False,
            "amostras_7d": 0,
        }

    total_obs_s = 0.0
    alto_parado_s = 0.0
    amostras_7d = 0

    for i in range(len(ordenado)):
        ts, soc, is_chg, speed = ordenado[i]
        if ts >= cutoff:
            amostras_7d += 1
        if i == 0:
            continue
        prev_ts, prev_soc, prev_chg, prev_speed = ordenado[i - 1]
        if ts < cutoff:
            continue
        dt_s = ts - prev_ts
        if dt_s <= 0 or dt_s > MAX_GAP_INTEGRACAO_S:
            continue
        # Se o segmento cruza o cutoff, usa só a parte dentro da janela
        if prev_ts < cutoff:
            dt_s = ts - cutoff
            if dt_s <= 0:
                continue
        total_obs_s += dt_s
        parado_prev = (not prev_chg) and (prev_speed is None or float(prev_speed) <= 0.5)
        parado_curr = (not is_chg) and (speed is None or float(speed) <= 0.5)
        if float(prev_soc) >= SOC_ALTO_LIMIAR and float(soc) >= SOC_ALTO_LIMIAR and parado_prev and parado_curr:
            alto_parado_s += dt_s

    # Sequência atual parado >= 95% (varrendo de trás para frente)
    ultimo_ts, ultimo_soc, ultimo_chg, ultimo_speed = ordenado[-1]
    parado_ultimo = (
        float(ultimo_soc) >= SOC_ALTO_LIMIAR
        and (not ultimo_chg)
        and (ultimo_speed is None or float(ultimo_speed) <= 0.5)
    )
    horas_atual = 0.0
    if parado_ultimo:
        streak_inicio = ultimo_ts
        for j in range(len(ordenado) - 2, -1, -1):
            ts_j, soc_j, chg_j, spd_j = ordenado[j]
            if (ordenado[j + 1][0] - ts_j) > MAX_GAP_INTEGRACAO_S:
                break
            parado_j = (
                float(soc_j) >= SOC_ALTO_LIMIAR
                and (not chg_j)
                and (spd_j is None or float(spd_j) <= 0.5)
            )
            if parado_j:
                streak_inicio = ts_j
            else:
                break
        # Inclui tempo desde o último snapshot até agora (limitado a MAX_GAP)
        extra_s = max(0.0, min(MAX_GAP_INTEGRACAO_S, agora_ts - ultimo_ts))
        horas_atual = ((ultimo_ts - streak_inicio) + extra_s) / 3600.0

    horas_7d = round(alto_parado_s / 3600.0, 1) if total_obs_s > 0 else 0.0
    pct_7d = round(100.0 * alto_parado_s / total_obs_s, 1) if total_obs_s > 0 else 0.0

    return {
        "horas_7d": horas_7d,
        "pct_tempo_7d": pct_7d,
        "horas_atual": round(horas_atual, 1),
        "parado_cheio_agora": parado_ultimo,
        "amostras_7d": amostras_7d,
    }


def calcular_calibracao_lfp(sessions, snaps, agora_ts: float) -> dict:
    """Rastreia última carga a 100% (calibração semanal) e último ciclo profundo (<15% -> 100%).

    sessions: lista de dicts com start_time, end_time, soc_start, soc_end, status.
    snaps: lista de (ts, soc, is_charging, speed).
    """
    ultimo_100_ts = None
    ultimo_profundo_ts = None

    # 1) Olha sessões de carga finalizadas
    for s in sessions or []:
        if s.get("status") not in ("completed", "auto_stopped", "reconstructed"):
            continue
        soc_end = s.get("soc_end")
        soc_start = s.get("soc_start")
        ts = _parse_iso_ts(s.get("end_time") or s.get("start_time"))
        if ts is None or soc_end is None:
            continue
        if float(soc_end) >= SOC_CHEIO_CALIB:
            if ultimo_100_ts is None or ts > ultimo_100_ts:
                ultimo_100_ts = ts
            if soc_start is not None and float(soc_start) <= SOC_PROFUNDO_LIMIAR:
                if ultimo_profundo_ts is None or ts > ultimo_profundo_ts:
                    ultimo_profundo_ts = ts

    # 2) Complementa com snapshots BYD (captura cargas fora de casa ou antes do histórico)
    ordenado = sorted(
        (x for x in (snaps or []) if x[0] is not None and x[1] is not None),
        key=lambda x: x[0],
    )
    viu_baixo_recente_ts = None
    for ts, soc, is_chg, _spd in ordenado:
        soc_f = float(soc)
        if soc_f <= SOC_PROFUNDO_LIMIAR:
            viu_baixo_recente_ts = ts
        if soc_f >= SOC_CHEIO_CALIB:
            if ultimo_100_ts is None or ts > ultimo_100_ts:
                ultimo_100_ts = ts
            # Ciclo profundo: passou por <=15% e chegou a >=99% em até 48h
            if viu_baixo_recente_ts is not None and (ts - viu_baixo_recente_ts) <= 48 * 3600:
                if ultimo_profundo_ts is None or ts > ultimo_profundo_ts:
                    ultimo_profundo_ts = ts
                viu_baixo_recente_ts = None

    dias_sem_100 = (
        round(max(0.0, (agora_ts - ultimo_100_ts) / 86400.0), 1)
        if ultimo_100_ts is not None
        else None
    )
    dias_sem_profundo = (
        round(max(0.0, (agora_ts - ultimo_profundo_ts) / 86400.0), 1)
        if ultimo_profundo_ts is not None
        else None
    )

    return {
        "ultimo_100_ts": int(ultimo_100_ts) if ultimo_100_ts is not None else None,
        "dias_sem_100": dias_sem_100,
        "calibracao_semanal_ok": (
            dias_sem_100 is not None and dias_sem_100 < DIAS_CALIB_SEMANAL
        ),
        "ultimo_profundo_ts": int(ultimo_profundo_ts) if ultimo_profundo_ts is not None else None,
        "dias_sem_profundo": dias_sem_profundo,
        "ciclo_profundo_ok": (
            dias_sem_profundo is not None and dias_sem_profundo < DIAS_CALIB_PROFUNDA
        ),
    }


def calcular_tendencia_soh(
    sessions, battery_kwh: float = 12.9, efficiency: float = 0.85
) -> dict:
    """Estima capacidade útil e tendência de saúde (SoH) a partir das cargas em casa.

    Usa sessões concluídas com delta de SOC >= 25% e energia >= 2 kWh para
    reduzir ruído de arredondamento do SOC.
    """
    validas = []
    for s in sessions or []:
        if s.get("status") not in ("completed", "auto_stopped", "reconstructed"):
            continue
        if s.get("source") not in (None, "", "home"):
            continue
        soc_i = s.get("soc_start")
        soc_f = s.get("soc_end")
        kwh = s.get("energy_delivered_kwh")
        ts = _parse_iso_ts(s.get("end_time") or s.get("start_time"))
        if soc_i is None or soc_f is None or kwh is None or ts is None:
            continue
        delta = float(soc_f) - float(soc_i)
        kwh_f = float(kwh)
        if delta < SOH_MIN_DELTA_SOC or kwh_f < SOH_MIN_KWH:
            continue
        # Capacidade implícita na bateria = (kWh_tomada * eta) / (delta_soc / 100)
        cap_est = (kwh_f * efficiency) / (delta / 100.0)
        # Descarta outliers absurdos (ex.: SOC inicial manual muito errado)
        if cap_est < battery_kwh * 0.5 or cap_est > battery_kwh * 1.4:
            continue
        validas.append((ts, cap_est, kwh_f / (delta / 100.0)))

    validas.sort(key=lambda x: x[0])
    n = len(validas)
    if n == 0:
        return {
            "sessoes_validas": 0,
            "min_sessoes_tendencia": SOH_MIN_SESSOES_TENDENCIA,
            "capacidade_est_kwh": None,
            "kwh_tomada_100pct": None,
            "variacao_pct": None,
            "status": "insuficiente",
        }

    recentes = validas[-min(5, n):]
    cap_recente = sum(x[1] for x in recentes) / len(recentes)
    tomada_recente = sum(x[2] for x in recentes) / len(recentes)

    variacao_pct = None
    status = "coletando"
    if n >= SOH_MIN_SESSOES_TENDENCIA:
        iniciais = validas[: min(5, n // 2)]
        cap_inicial = sum(x[1] for x in iniciais) / len(iniciais)
        if cap_inicial > 0:
            variacao_pct = round(100.0 * (cap_recente - cap_inicial) / cap_inicial, 1)
            if variacao_pct <= -8.0:
                status = "atencao"
            else:
                status = "estavel"

    return {
        "sessoes_validas": n,
        "min_sessoes_tendencia": SOH_MIN_SESSOES_TENDENCIA,
        "capacidade_est_kwh": round(cap_recente, 2),
        "kwh_tomada_100pct": round(tomada_recente, 2),
        "variacao_pct": variacao_pct,
        "status": status,
    }


def avaliar_recomendacao_carga(
    soc: float | None,
    is_charging: bool,
    calibracao: dict,
    tempo_alto: dict,
) -> dict:
    """Decide se está na hora de carregar o carro, com justificativa baseada em estudos."""
    if is_charging:
        return {
            "deve_carregar": False,
            "nivel": "carregando",
            "titulo": "Carregamento em andamento",
            "motivo": (
                "Carga lenta AC residencial (~0,2C) é o cenário ideal para a bateria LFP. "
                "Deixe concluir o balanceamento automático."
            ),
            "estudo": "Geotab / RWTH Aachen — carga AC lenta minimiza estresse térmico",
        }

    if soc is None:
        return {
            "deve_carregar": False,
            "nivel": "indefinido",
            "titulo": "Aguardando leitura de SOC do carro",
            "motivo": (
                "Sem leitura recente de SOC para avaliar a recomendação de carga."
            ),
            "estudo": "Dalhousie / Jeff Dahn (JES 2024) · Manual BYD Blade LFP",
        }

    soc_r = round(float(soc))
    dias_100 = calibracao.get("dias_sem_100")
    dias_prof = calibracao.get("dias_sem_profundo")
    horas_cheio = tempo_alto.get("horas_atual") or 0.0

    # 1) Ciclo profundo trimestral oportuno (já está <= 15% e faz > 90 dias)
    if (
        soc_r <= SOC_PROFUNDO_LIMIAR
        and dias_prof is not None
        and dias_prof >= DIAS_CALIB_PROFUNDA
    ):
        return {
            "deve_carregar": True,
            "nivel": "carregar",
            "titulo": "Hora de carregar até 100% (ciclo profundo LFP)",
            "motivo": (
                f"Bateria em {soc_r}% e último ciclo completo (<15% → 100%) foi há "
                f"{int(dias_prof)} dias. Carregue sem interrupção até 100% para recalibrar o BMS."
            ),
            "estudo": "Manual BYD Blade LFP — calibração profunda a cada 3–6 meses",
        }

    # 2) SOC baixo (<= 20%)
    if soc_r <= SOC_BAIXO_LIMIAR:
        return {
            "deve_carregar": True,
            "nivel": "carregar",
            "titulo": "Hora de carregar o carro (bateria baixa)",
            "motivo": (
                f"Bateria em {soc_r}% (abaixo de 20%). Evitar descargas profundas frequentes "
                "preserva a vida útil da bateria LFP — vale plugar e carregar."
            ),
            "estudo": "Geotab / consenso LFP — evitar operar abaixo de 20% com frequência",
        }

    # 3) Calibração semanal LFP vencida (>= 7 dias sem ir a 100%)
    if (
        dias_100 is not None
        and dias_100 >= DIAS_CALIB_SEMANAL
        and soc_r < SOC_ALTO_LIMIAR
    ):
        return {
            "deve_carregar": True,
            "nivel": "carregar",
            "titulo": "Hora de carregar até 100% (calibração LFP)",
            "motivo": (
                f"Última carga completa foi há {int(dias_100)} dias (SOC atual {soc_r}%). "
                "A curva plana do LFP exige 100% semanal para balancear células e calibrar o BMS."
            ),
            "estudo": "Manual BYD Blade LFP — balanceamento semanal a 100%",
        }

    # 4) Parado cheio (>= 95%) há >= 24h
    if soc_r >= SOC_ALTO_LIMIAR and horas_cheio >= HORAS_PARADO_AVISO:
        return {
            "deve_carregar": False,
            "nivel": "atencao",
            "titulo": f"Parado em {soc_r}% há {horas_cheio:.0f} h",
            "motivo": (
                "Estudos mostram que deixar LFP estacionado perto de 100% por longos períodos "
                "acelera o envelhecimento de calendário. Prefira carregar perto da hora de sair."
            ),
            "estudo": "Thompson, Zsoldos & Jeff Dahn (Dalhousie Univ., JES 2024)",
        }

    # 5) Faixa 21%–45%: bom momento para carregar (preferencialmente perto da saída)
    if soc_r <= SOC_BOM_CARREGAR:
        return {
            "deve_carregar": True,
            "nivel": "carregar",
            "titulo": "Bom momento para carregar o carro",
            "motivo": (
                f"Bateria em {soc_r}%. Ideal carregar preferencialmente próximo do horário de "
                "sair para reduzir o tempo parado em 100%."
            ),
            "estudo": "Dalhousie / Jeff Dahn (JES 2024) — minimizar tempo parado em SOC alto",
        }

    # 6) Faixa 46%–94%: zona ótima de menor estresse químico
    if soc_r < SOC_ALTO_LIMIAR:
        return {
            "deve_carregar": False,
            "nivel": "ok",
            "titulo": "Não precisa carregar agora",
            "motivo": (
                f"Bateria em {soc_r}% — faixa intermediária de menor estresse químico para LFP. "
                "Carregue quando baixar de ~45% ou perto da próxima saída."
            ),
            "estudo": "Thompson, Zsoldos & Jeff Dahn (Dalhousie Univ., JES 2024)",
        }

    # 7) Cheio recente (< 24h)
    return {
        "deve_carregar": False,
        "nivel": "ok",
        "titulo": f"Bateria cheia ({soc_r}%) — pronta para sair",
        "motivo": (
            "Carga completa recente. Evite deixar estacionado em 100% por mais de 24–48 h, "
            "especialmente em dias quentes."
        ),
        "estudo": "Thompson, Zsoldos & Jeff Dahn (Dalhousie Univ., JES 2024)",
    }


def analisar_saude_bateria(
    snaps,
    sessions,
    soc_atual: float | None,
    is_charging: bool,
    agora_ts: float,
    battery_kwh: float = 12.9,
    efficiency: float = 0.85,
) -> dict:
    """Orquestra todas as métricas de saúde da bateria LFP e a recomendação de carga."""
    tempo_alto = calcular_tempo_parado_alto(snaps, agora_ts, janela_dias=7)
    calibracao = calcular_calibracao_lfp(sessions, snaps, agora_ts)
    soh = calcular_tendencia_soh(sessions, battery_kwh=battery_kwh, efficiency=efficiency)
    recomendacao = avaliar_recomendacao_carga(
        soc=soc_atual,
        is_charging=is_charging,
        calibracao=calibracao,
        tempo_alto=tempo_alto,
    )
    return {
        "soc_atual": round(float(soc_atual), 1) if soc_atual is not None else None,
        "is_charging": bool(is_charging),
        "battery_kwh": battery_kwh,
        "recomendacao": recomendacao,
        "tempo_parado_alto": tempo_alto,
        "calibracao": calibracao,
        "soh": soh,
        "gerado_em": int(agora_ts),
    }
