"""Previsão probabilística de consumo e custo de energia até o fim do ciclo.

Modelo leve (Python puro, ~15 ms na CubieBoard) que separa:
  1. Casa (fase1): EWMA recente + perfil por dia da semana (seg–dom) com
     shrinkage + bootstrap dos resíduos.
  2. Carro (breaker): processo composto (probabilidade diária de recarga ×
     distribuição empírica do tamanho de recarga em kWh).
  3. Dia atual incompleto: soma o acumulado real de hoje + fração restante
     do dia ponderada pelo perfil do dia da semana.
  4. Monte Carlo (1.500 cenários): produz P10, P50 e P90 em kWh e R$.
"""

from __future__ import annotations

import calendar
import math
import random
from datetime import date, datetime, timedelta


N_SIMULATIONS = 1500
EWMA_HALF_LIFE_DAYS = 7.0
MIN_CAR_CHARGE_KWH = 0.2
WEEKDAY_SHRINKAGE_PRIOR = 3.0  # peso de regularização em direção a 1.0


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _parse_date(s: str) -> date:
    return date.fromisoformat(s[:10])


def _ewma(values: list[float], half_life: float = EWMA_HALF_LIFE_DAYS) -> float:
    if not values:
        return 0.0
    alpha = 1.0 - math.exp(-math.log(2.0) / max(1.0, half_life))
    level = values[0]
    for v in values[1:]:
        level = alpha * v + (1.0 - alpha) * level
    return level


def _weekday_factors(days_data: list[tuple[date, float]], base_level: float) -> dict[int, float]:
    """Fator multiplicativo por dia da semana (0=seg .. 6=dom) com shrinkage."""
    if base_level <= 0.05 or not days_data:
        return {wd: 1.0 for wd in range(7)}
    buckets: dict[int, list[float]] = {wd: [] for wd in range(7)}
    for dt, val in days_data:
        buckets[dt.weekday()].append(val / base_level)
    factors: dict[int, float] = {}
    for wd in range(7):
        ratios = buckets[wd]
        n = len(ratios)
        if n == 0:
            factors[wd] = 1.0
        else:
            raw = sum(ratios) / n
            # Shrinkage bayesiano em direção a 1.0 para evitar ruído com poucos dias
            f = (n * raw + WEEKDAY_SHRINKAGE_PRIOR * 1.0) / (n + WEEKDAY_SHRINKAGE_PRIOR)
            factors[wd] = max(0.5, min(1.8, f))
    return factors


def _cycle_bounds(year: int, month: int, billing_cycle_day: int, today: date) -> tuple[date, date]:
    """Calcula (cycle_start, cycle_end) inclusivos para o ciclo de faturamento.

    - billing_cycle_day <= 1: mês calendário (dia 1 até último dia do mês).
    - billing_cycle_day > 1: ciclo da concessionária (ex: dia 9 → 09/MM até 08/(MM+1)).
      Quando (year, month) é o mês de hoje e today.day < billing_cycle_day,
      o ciclo em curso começou no mês anterior.
    """
    if billing_cycle_day <= 1:
        dim = calendar.monthrange(year, month)[1]
        return date(year, month, 1), date(year, month, dim)

    def _clamp_day(y: int, m: int, d: int) -> date:
        return date(y, m, min(d, calendar.monthrange(y, m)[1]))

    def _prev_ym(y: int, m: int) -> tuple[int, int]:
        return (y - 1, 12) if m == 1 else (y, m - 1)

    def _next_ym(y: int, m: int) -> tuple[int, int]:
        return (y + 1, 1) if m == 12 else (y, m + 1)

    if year == today.year and month == today.month and today.day < billing_cycle_day:
        py, pm = _prev_ym(year, month)
        start = _clamp_day(py, pm, billing_cycle_day)
        end = _clamp_day(year, month, billing_cycle_day) - timedelta(days=1)
    else:
        ny, nm = _next_ym(year, month)
        start = _clamp_day(year, month, billing_cycle_day)
        end = _clamp_day(ny, nm, billing_cycle_day) - timedelta(days=1)
    return start, end


def prever_ciclo(
    history_days: list[dict],
    year: int,
    month: int,
    kwh_cost: float,
    now: datetime | None = None,
    n_sims: int = N_SIMULATIONS,
    billing_cycle_day: int = 1,
    fase2_factor: float = 0.0,
) -> dict:
    """Projeta consumo (kWh) e custo (R$) até o fim do ciclo de faturamento.

    history_days: lista de dicts com chaves:
      - 'date': 'YYYY-MM-DD'
      - 'consumed_kwh': float (casa / fase1)
      - 'breaker_kwh': float (carro / disjuntor)
    billing_cycle_day: dia de leitura da concessionária (1 = mês calendário, 9 = CPFL).
    fase2_factor: multiplicador de consumo não medido sobre fase1 (ex: 1.91 para Fase 2).
    """
    now = now or datetime.now()
    today = now.date()
    fase2_factor = max(0.0, float(fase2_factor or 0.0))
    casa_mult = 1.0 + fase2_factor
    month_start, month_end = _cycle_bounds(year, month, int(billing_cycle_day or 1), today)
    days_in_month = (month_end - month_start).days + 1

    # Normaliza e ordena por data crescente
    by_date: dict[date, tuple[float, float]] = {}
    for row in history_days or []:
        ds = row.get("date")
        if not ds:
            continue
        try:
            dt = _parse_date(ds)
        except ValueError:
            continue
        casa = max(0.0, float(row.get("consumed_kwh") or 0.0))
        carro = max(0.0, float(row.get("breaker_kwh") or 0.0))
        by_date[dt] = (casa, carro)

    # Acumulado já realizado no ciclo alvo
    month_casa_actual = 0.0
    month_carro_actual = 0.0
    month_days_obs = 0
    for dt, (casa, carro) in by_date.items():
        if month_start <= dt <= month_end:
            month_casa_actual += casa
            month_carro_actual += carro
            month_days_obs += 1
    measured_actual_kwh = month_casa_actual + month_carro_actual
    actual_kwh = month_casa_actual * casa_mult + month_carro_actual
    actual_cost = actual_kwh * kwh_cost

    # Ciclo passado (fechado)
    if month_end < today:
        return {
            "year": year,
            "month": month,
            "cycle_start": month_start.isoformat(),
            "cycle_end": month_end.isoformat(),
            "billing_cycle_day": int(billing_cycle_day or 1),
            "fase2_factor": round(fase2_factor, 2),
            "closed": True,
            "days_in_month": days_in_month,
            "days_observed": month_days_obs,
            "days_remaining": 0,
            "measured_actual_kwh": round(measured_actual_kwh, 2),
            "actual_kwh": round(actual_kwh, 2),
            "actual_cost": round(actual_cost, 2),
            "p10_kwh": round(actual_kwh, 2),
            "p50_kwh": round(actual_kwh, 2),
            "p90_kwh": round(actual_kwh, 2),
            "p10_cost": round(actual_cost, 2),
            "p50_cost": round(actual_cost, 2),
            "p90_cost": round(actual_cost, 2),
            "casa_expected_kwh": round(month_casa_actual, 2),
            "fase2_expected_kwh": round(month_casa_actual * fase2_factor, 2),
            "carro_expected_kwh": round(month_carro_actual, 2),
            "method": "closed",
        }

    # Dias completos para calibração (exclui hoje e futuro)
    complete_dates = sorted(dt for dt in by_date if dt < today)
    casa_series = [(dt, by_date[dt][0]) for dt in complete_dates if by_date[dt][0] > 0]
    carro_series = [(dt, by_date[dt][1]) for dt in complete_dates]

    # Sem histórico completo suficiente: fallback usando os próprios dias do ciclo
    if not casa_series:
        if month_days_obs == 0:
            return {
                "year": year,
                "month": month,
                "cycle_start": month_start.isoformat(),
                "cycle_end": month_end.isoformat(),
                "billing_cycle_day": int(billing_cycle_day or 1),
                "fase2_factor": round(fase2_factor, 2),
                "closed": False,
                "days_in_month": days_in_month,
                "days_observed": 0,
                "days_remaining": days_in_month,
                "measured_actual_kwh": 0.0,
                "actual_kwh": 0.0,
                "actual_cost": 0.0,
                "p10_kwh": 0.0,
                "p50_kwh": 0.0,
                "p90_kwh": 0.0,
                "p10_cost": 0.0,
                "p50_cost": 0.0,
                "p90_cost": 0.0,
                "casa_expected_kwh": 0.0,
                "fase2_expected_kwh": 0.0,
                "carro_expected_kwh": 0.0,
                "method": "no_data",
            }
        casa_series = [(dt, by_date[dt][0]) for dt in sorted(by_date) if by_date[dt][0] > 0]

    # 1. Modelo da Casa (fase1): EWMA + fator dia da semana + resíduos
    casa_vals = [v for _, v in casa_series]
    casa_level = _ewma(casa_vals)
    wd_factors = _weekday_factors(casa_series, casa_level)
    residuals = [v - casa_level * wd_factors[dt.weekday()] for dt, v in casa_series]
    if not residuals:
        residuals = [0.0]

    # 2. Modelo do Carro (breaker): frequência de recarga + blocos empíricos
    n_carro_days = len(carro_series)
    charge_blocks = [v for _, v in carro_series if v >= MIN_CAR_CHARGE_KWH]
    p_charge = (len(charge_blocks) / n_carro_days) if n_carro_days > 0 else 0.0

    # 3. Fração restante de hoje (se hoje pertence ao ciclo alvo)
    today_rem_frac = 0.0
    if month_start <= today <= month_end:
        hour_frac = (now.hour + now.minute / 60.0) / 24.0
        today_rem_frac = max(0.0, min(1.0, 1.0 - hour_frac))

    # Dias futuros inteiros dentro do ciclo alvo
    first_future = max(month_start, today + timedelta(days=1))
    future_dates: list[date] = []
    cur = first_future
    while cur <= month_end:
        future_dates.append(cur)
        cur += timedelta(days=1)

    # 4. Simulação de Monte Carlo (seed determinística por data/ciclo)
    rng = random.Random(f"{month_start.isoformat()}-{month_end.isoformat()}-{today.isoformat()}-{len(complete_dates)}")
    sim_totals: list[float] = []
    sim_casa_sum = 0.0
    sim_carro_sum = 0.0

    for _ in range(max(100, n_sims)):
        add_casa = 0.0
        add_carro = 0.0

        # Restante de hoje
        if today_rem_frac > 0.02:
            base_today = casa_level * wd_factors[today.weekday()]
            res_today = rng.choice(residuals)
            add_casa += max(0.0, (base_today + res_today) * today_rem_frac)
            today_carro_actual = by_date.get(today, (0.0, 0.0))[1]
            if today_carro_actual < MIN_CAR_CHARGE_KWH and charge_blocks:
                if rng.random() < p_charge * today_rem_frac:
                    add_carro += rng.choice(charge_blocks)

        # Dias futuros inteiros
        for fdt in future_dates:
            base_d = casa_level * wd_factors[fdt.weekday()]
            res_d = rng.choice(residuals)
            add_casa += max(0.0, base_d + res_d)
            if charge_blocks and rng.random() < p_charge:
                add_carro += rng.choice(charge_blocks)

        total_casa_f1 = month_casa_actual + add_casa
        total_carro = month_carro_actual + add_carro
        sim_casa_sum += total_casa_f1
        sim_carro_sum += total_carro
        sim_totals.append(total_casa_f1 * casa_mult + total_carro)

    sim_totals.sort()
    p10_kwh = _percentile(sim_totals, 0.10)
    p50_kwh = _percentile(sim_totals, 0.50)
    p90_kwh = _percentile(sim_totals, 0.90)

    n_run = len(sim_totals)
    casa_exp = sim_casa_sum / n_run
    return {
        "year": year,
        "month": month,
        "cycle_start": month_start.isoformat(),
        "cycle_end": month_end.isoformat(),
        "billing_cycle_day": int(billing_cycle_day or 1),
        "fase2_factor": round(fase2_factor, 2),
        "closed": False,
        "days_in_month": days_in_month,
        "days_observed": month_days_obs,
        "days_remaining": len(future_dates),
        "measured_actual_kwh": round(measured_actual_kwh, 2),
        "actual_kwh": round(actual_kwh, 2),
        "actual_cost": round(actual_cost, 2),
        "p10_kwh": round(p10_kwh, 2),
        "p50_kwh": round(p50_kwh, 2),
        "p90_kwh": round(p90_kwh, 2),
        "p10_cost": round(p10_kwh * kwh_cost, 2),
        "p50_cost": round(p50_kwh * kwh_cost, 2),
        "p90_cost": round(p90_kwh * kwh_cost, 2),
        "casa_expected_kwh": round(casa_exp, 2),
        "fase2_expected_kwh": round(casa_exp * fase2_factor, 2),
        "carro_expected_kwh": round(sim_carro_sum / n_run, 2),
        "casa_ewma_kwh_day": round(casa_level, 2),
        "carro_charge_prob_day": round(p_charge, 3),
        "method": "ewma_weekday_mc",
    }
