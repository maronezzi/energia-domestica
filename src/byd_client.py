#!/usr/bin/env python3
"""Poller BYD — telemetria real do carro via pybyd (docs/ESTUDO_ABA_BYD.md).

Thread daemon própria com event loop asyncio próprio, no molde das threads
de leitura Tuya do dashboard. Nunca derruba o serviço: qualquer falha vira
estado + backoff exponencial. Os endpoints do dashboard leem SOMENTE o cache
(status()/history()/fresh_soc()) — nenhuma chamada síncrona à nuvem BYD no
caminho do request.

Cadência adaptativa (cada realtime acorda o T-Box do carro):
    em movimento → 60 s  |  carregando → 60 s  |  parado → 15 min (±2 min)
"""

from __future__ import annotations

import asyncio
import calendar
import json
import random
import sqlite3
import threading
import time
from datetime import datetime, timezone
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = BASE_DIR / "data" / "byd.json"
DB_FILE = BASE_DIR / "data" / "tuya_history.db"
SESSION_FILE = BASE_DIR / "data" / "byd_session.json"  # tokens do login (0600)

POLL_MOVING = 60      # carro em movimento (base do diário de bordo, fase 2)
POLL_CHARGING = 60    # carregando
POLL_IDLE = 900       # parado: 15 min
POLL_JITTER = 120     # ±2 min só no idle (evita padrão mecânico)
GPS_EVERY_MOVING = 1  # gps a cada ciclo em movimento (ponto a cada 60 s)
GPS_EVERY_STILL = 4
POST_MOVE_POLLS = 4        # após dirigir, N polls curtos antes de dormir
POST_MOVE_INTERVAL = 300   # poll pós-movimento: 5 min (pega retomada cedo)
MOVING_STILL_STREAK = 2    # leituras lentas seguidas para declarar parado
TRIP_END_MIN_S = 180       # parado há menos disso não fecha viagem (semáforo)
PHANTOM_RADIUS_M = 400     # início=fim <400 m com km<2 → ruído do odômetro
BACKOFF_MIN = 30
BACKOFF_MAX = 1800
SESSION_COURTESY_S = 600  # token rejeitado: segura o re-login 10 min (o dono usa o app)
ERR_LOG_EVERY = 30    # não inundar o service.log (mesmo molde do err_streak)
SOC_FRESH_MAX_AGE = 1800   # âncora: dado do carro com até 30 min
POLL_FRESH_MAX_AGE = 900   # âncora: coleta nossa com até 15 min
PRUNE_SNAPSHOT_DAYS = 45
PRUNE_POSITION_DAYS = 120

# ── Fase 2: diário de bordo ──
TRIP_MIN_KM = 0.2           # abaixo disso é ruído de GPS/odômetro
TRIP_END_STILL_CYCLES = 2   # ciclos parado para fechar a viagem
HOME_RADIUS_M_DEFAULT = 300 # raio da geocerca (GPS doméstico é ruidoso)
HOME_GRID_DEG = 0.003       # ~330 m: célula do cluster "onde o carro dorme"
HOME_MIN_POINTS = 10        # pontos mínimos na célula para chamar de casa
HOME_REFRESH_DAYS = 7       # reaprende onde o carro dorme a cada 7 dias
HOME_LOOKBACK_DAYS = 7
ENERGY_POLL_MAX_AGE = 20 * 3600  # gráfico BYD 7 dias: 1x ao dia
BRT_OFFSET_S = -3 * 3600    # Brasil sem horário de verão (placa sem tzdata)
FUEL_EVENT_DELTA_PP = 8.0   # salto de nível (%) que caracteriza abastecimento

# Chaves do byd.json que viram campos de BydConfig (o modelo rejeita extras).
CFG_KEYS = (
    "username", "password", "base_url", "country_code", "language",
    "time_zone", "control_pin", "identifier_type",
)

_lock = threading.Lock()
_st: dict = {
    "enabled": False,        # byd.json existe e está habilitado
    "configured": False,     # credenciais preenchidas
    "running": False,        # thread viva e logada
    "vin": None,
    "model": None,
    "last_error": None,      # último erro (string) — some quando loga OK
    "last_ok_ts": None,      # epoch da última coleta bem-sucedida
    "soc": None,             # atalho: SOC da última coleta
    "snapshot": {},          # última leitura realtime (campos reduzidos)
    "gps": {},               # última posição
}

# "Atualizar" sob demanda: Event criado no loop do poller (_run_loop);
# request_poll_now() o liga de outra thread via call_soon_threadsafe.
_force_poll = None       # asyncio.Event | None (até o poller subir)
_byd_loop = None         # loop onde o poller roda (p/ call_soon_threadsafe)


async def _sleep_or_force(seconds: float) -> bool:
    """Espera `seconds` OU um pedido de coleta imediata (botão Atualizar).

    True = pedido chegou — o loop coleta de novo sem esperar o intervalo.
    Usado nos sleeps do _run_loop (normal e erro de coleta); o backoff de
    auth NÃO é interruptível de propósito (não martelar o endpoint BYD).
    """
    if _force_poll is None:
        await asyncio.sleep(max(0.5, seconds))
        return False
    try:
        await asyncio.wait_for(_force_poll.wait(), timeout=max(0.5, seconds))
        # consome o pedido: um clique = UMA coleta imediata. Sem o clear o
        # Event fica setado para sempre e todo sleep passa a devolver True na
        # hora — o poller vira um loop de ~10 s 24 h/dia (8.044 polls em
        # 05/11), a nuvem BYD acorda o T-Box a cada ciclo, o carro nunca entra
        # em sleep e a bateria cai 1 %/4 h (dreno visto a partir de 03/11).
        _force_poll.clear()
        return True
    except asyncio.TimeoutError:
        return False


def _load_cfg() -> dict | None:
    """data/byd.json como dict, ou None se ausente/desabilitado/placeholder."""
    if not CONFIG_FILE.exists():
        return None
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"BYD: config ilegível ({e})")
        return None
    if not cfg.get("enabled", True):
        return None
    user = cfg.get("username") or ""
    pwd = cfg.get("password") or ""
    if not user or not pwd or "exemplo" in user or "senha-do-app" in pwd:
        return None
    return cfg


def _dt_epoch(dt) -> float | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return float(dt)


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _i(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def init_db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS byd_snapshots (
                ts INTEGER PRIMARY KEY,      -- epoch UTC da coleta
                data_ts INTEGER,             -- epoch UTC do timestamp do carro
                soc REAL, range_ev REAL, range_total REAL,
                range_oil REAL, oil_percent REAL,
                odo_km REAL, speed REAL,
                charge_state INTEGER, is_charging INTEGER, is_connected INTEGER,
                time_to_full_min INTEGER,
                temp_in_car REAL, locked INTEGER,
                doors_open INTEGER, windows_open INTEGER, online INTEGER,
                cons_ev_recent REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS byd_positions (
                ts INTEGER PRIMARY KEY,      -- epoch UTC da coleta
                gps_ts INTEGER,              -- epoch UTC do fix de GPS
                lat REAL, lon REAL, speed REAL, heading REAL, odo_km REAL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_byd_pos_ts ON byd_positions(ts)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS byd_trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start_ts INTEGER, end_ts INTEGER,        -- epoch UTC
                start_odo REAL, end_odo REAL,            -- km (delta = km rodados)
                start_lat REAL, start_lon REAL,
                end_lat REAL, end_lon REAL,
                soc_start REAL, soc_end REAL,
                depart_home INTEGER, arrive_home INTEGER -- geocerca (NULL sem casa)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_byd_trip_start ON byd_trips(start_ts)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS byd_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS byd_fuel_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER,                  -- epoch UTC da detecção
                level_before REAL, level_after REAL, delta_pp REAL,
                price_per_l REAL             -- R$/L CONGELADO no momento da detecção
            )
        """)
        # Migration: tabela criada antes do preço por evento
        cur_fuel_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(byd_fuel_events)").fetchall()
        }
        if cur_fuel_cols and "price_per_l" not in cur_fuel_cols:
            conn.execute("ALTER TABLE byd_fuel_events ADD COLUMN price_per_l REAL")
        conn.commit()
    finally:
        conn.close()


def _save_cycle(snap: dict, pos: dict | None):
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        # INTEGER PRIMARY KEY exige inteiro: time.time() é float
        ts = int(snap["ts"])
        data_ts = int(snap["data_ts"]) if snap.get("data_ts") else None
        conn.execute(
            """INSERT OR REPLACE INTO byd_snapshots
               (ts, data_ts, soc, range_ev, range_total, range_oil, oil_percent,
                odo_km, speed, charge_state, is_charging, is_connected,
                time_to_full_min, temp_in_car, locked, doors_open, windows_open,
                online, cons_ev_recent)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ts, data_ts, snap.get("soc"),
                snap.get("range_ev"), snap.get("range_total"),
                snap.get("range_oil"), snap.get("oil_percent"),
                snap.get("odo_km"), snap.get("speed"),
                snap.get("charge_state"),
                1 if snap.get("is_charging") else 0,
                1 if snap.get("is_connected") else 0,
                snap.get("time_to_full_min"), snap.get("temp_in_car"),
                None if snap.get("locked") is None else int(bool(snap["locked"])),
                None if snap.get("doors_open") is None else int(bool(snap["doors_open"])),
                None if snap.get("windows_open") is None else int(bool(snap["windows_open"])),
                None if snap.get("online") is None else int(bool(snap["online"])),
                snap.get("cons_ev_recent"),
            ),
        )
        if pos and pos.get("lat") is not None and pos.get("lon") is not None:
            conn.execute(
                """INSERT OR REPLACE INTO byd_positions
                   (ts, gps_ts, lat, lon, speed, heading, odo_km)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    int(pos["ts"]),
                    int(pos["gps_ts"]) if pos.get("gps_ts") else None,
                    pos["lat"], pos["lon"],
                    pos.get("speed"), pos.get("heading"), pos.get("odo_km"),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _prune():
    now = time.time()
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        n1 = conn.execute(
            "DELETE FROM byd_snapshots WHERE ts < ?",
            (now - PRUNE_SNAPSHOT_DAYS * 86400,),
        ).rowcount
        n2 = conn.execute(
            "DELETE FROM byd_positions WHERE ts < ?",
            (now - PRUNE_POSITION_DAYS * 86400,),
        ).rowcount
        conn.commit()
        if n1 or n2:
            print(f"BYD prune: {n1} snapshots, {n2} posições antigas removidas")
    finally:
        conn.close()


# ── Fase 2: meta, geocerca e viagens ──────────────────────────

def _meta_get(conn, key: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM byd_meta WHERE key = ?", (key,)
    ).fetchone()
    return row[0] if row else None


def _meta_set(conn, key: str, value):
    conn.execute(
        "INSERT OR REPLACE INTO byd_meta (key, value) VALUES (?,?)",
        (key, str(value)),
    )


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6371000.0
    p1, p2 = radians(lat1), radians(lat2)
    a = (
        sin((p2 - p1) / 2) ** 2
        + cos(p1) * cos(p2) * sin(radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * r * asin(sqrt(a))


def _model_json(m):
    """Modelo pydantic → dict JSON puro (get_charging_homepage vem em tupla)."""
    if isinstance(m, (tuple, list)):
        return [_model_json(x) for x in m]
    if hasattr(m, "model_dump"):
        return m.model_dump(mode="json", exclude_none=True)
    return m


def _brt_day_bounds(date_str: str) -> tuple[int, int]:
    """'YYYY-MM-DD' local (BRT) → (epoch início, epoch fim) em UTC."""
    y, m, d = (int(x) for x in date_str.split("-"))
    start = calendar.timegm((y, m, d, 0, 0, 0)) - BRT_OFFSET_S
    return start, start + 86400


def _brt_day(ts: float) -> str:
    return datetime.fromtimestamp(ts + BRT_OFFSET_S, tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )


def _home_radius(conn) -> float:
    raw = _meta_get(conn, "home_radius_m")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(HOME_RADIUS_M_DEFAULT)


def home() -> dict | None:
    """Local aprendido onde o carro dorme (byd_meta). None até haver dados."""
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        lat = _meta_get(conn, "home_lat")
        lon = _meta_get(conn, "home_lon")
        if lat is None or lon is None:
            conn.close()
            return None
        out = {
            "lat": float(lat),
            "lon": float(lon),
            "radius_m": _home_radius(conn),
        }
        upd = _meta_get(conn, "home_updated_ts")
        out["updated_ts"] = int(float(upd)) if upd else None
        conn.close()
        return out
    except (sqlite3.OperationalError, TypeError, ValueError):
        return None


def _maybe_learn_home():
    """Reaprende onde o carro dorme: célula modal (~330 m) das posições dos
    últimos 7 dias — o carro passa a maior parte parado em casa, então a
    célula com mais pontos é a casa. No máx. 1x por HOME_REFRESH_DAYS."""
    now = time.time()
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        upd = _meta_get(conn, "home_updated_ts")
        if upd and now - float(upd) < HOME_REFRESH_DAYS * 86400:
            return
        rows = conn.execute(
            "SELECT lat, lon FROM byd_positions "
            "WHERE ts > ? AND lat IS NOT NULL AND lon IS NOT NULL",
            (now - HOME_LOOKBACK_DAYS * 86400,),
        ).fetchall()
        if len(rows) < HOME_MIN_POINTS:
            return
        cells: dict = {}
        for lat, lon in rows:
            cells.setdefault((round(lat, 3), round(lon, 3)), []).append((lat, lon))
        best = max(cells.values(), key=len)
        if len(best) < HOME_MIN_POINTS:
            return
        lats = sorted(p[0] for p in best)
        lons = sorted(p[1] for p in best)
        mid = len(best) // 2
        _meta_set(conn, "home_lat", round(lats[mid], 6))
        _meta_set(conn, "home_lon", round(lons[mid], 6))
        _meta_set(conn, "home_updated_ts", int(now))
        conn.commit()
        print(
            f"BYD: casa aprendida em {round(lats[mid], 5)}, {round(lons[mid], 5)} "
            f"({len(best)} posições nos últimos {HOME_LOOKBACK_DAYS} dias)"
        )
    finally:
        conn.close()


# estado da viagem em construção (thread do poller só)
_trip: dict | None = None
_trip_still = 0
_last_still_odo = None  # último odo lido com o carro parado (âncora de abertura)
_last_still_ts = None   # e o ts/soc desse ciclo (para ancorar a viagem)
_last_still_soc = None
_last_still_point = None  # último fix de GPS visto parado (lugar de onde saiu)
_still_streak = 0       # leituras ≤1,5 km/h seguidas (histerese de parada)


def _moving_decision(raw_moving: bool, odo: float | None) -> tuple[bool, bool]:
    """(moving efetivo, sonda). Duas salvaguardas contra o speed da BYD,
    que chega defasado/zero com a T-Box meio adormecida:

    1. Histerese: UMA leitura ≤1,5 km/h não declara o carro parado (semáforo,
       curva lenta, leitura velha) — só MOVING_STILL_STREAK seguidas. Com o
       poll martelado pelo botão Atualizar (03/11: coleta a cada ~9 s),
       2 ciclos parados de 20 s partiam a ida em 8 viagens de 1–5 km.
    2. Sonda: odômetro avançou ≥ TRIP_MIN_KM desde a última âncora parada →
       o carro andou mesmo com o speed mentindo (03/11 17:56: uma leitura
       baixa derrubou o rastreio por 24 min e o mapa ligou o trabalho
       direto em casa). A sonda é consumida pelo loop após _update_trip."""
    global _still_streak
    if (
        not raw_moving
        and odo is not None and odo > 0
        and _last_still_odo is not None
        and odo - _last_still_odo >= TRIP_MIN_KM
    ):
        _still_streak = 0
        return True, True
    if raw_moving:
        _still_streak = 0
        return True, False
    _still_streak += 1
    return _still_streak < MOVING_STILL_STREAK, False


def _trip_distance_home(point, conn):
    if not point or point.get("lat") is None:
        return None
    lat, lon = _meta_get(conn, "home_lat"), _meta_get(conn, "home_lon")
    if lat is None or lon is None:
        return None
    return haversine_m(point["lat"], point["lon"], float(lat), float(lon))


def _insert_trip(conn, trip: dict, note: str = "viagem"):
    """Grava uma viagem fechada (real ou ancorada pela sonda) em byd_trips."""
    km = (trip.get("end_odo") or 0) - (trip.get("start_odo") or 0)
    # guarda anti-fantasma: o odômetro da BYD é inteiro e às vezes tica +1 com
    # o carro parado (31/10 18:56: 1 km "saiu de casa · chegou em casa").
    # Início e fim no mesmo lugar com < 2 km é ruído, não deslocamento.
    sp, ep = trip.get("start_point"), trip.get("end_point")
    if (
        km < 2.0
        and sp and ep
        and sp.get("lat") is not None and ep.get("lat") is not None
        and haversine_m(sp["lat"], sp["lon"], ep["lat"], ep["lon"]) < PHANTOM_RADIUS_M
    ):
        print(
            f"BYD: descartada viagem de {km:.1f} km (início e fim no mesmo "
            f"lugar, <{PHANTOM_RADIUS_M} m — ruído do odômetro)"
        )
        return
    r = _home_radius(conn)
    d_start = _trip_distance_home(trip.get("start_point"), conn)
    d_end = _trip_distance_home(trip.get("end_point"), conn)
    depart = None if d_start is None else int(d_start <= r)
    arrive = None if d_end is None else int(d_end <= r)
    conn.execute(
        """INSERT INTO byd_trips
           (start_ts, end_ts, start_odo, end_odo,
            start_lat, start_lon, end_lat, end_lon,
            soc_start, soc_end, depart_home, arrive_home)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            int(trip["start_ts"]), int(trip["end_ts"]),
            trip["start_odo"], trip["end_odo"],
            (trip.get("start_point") or {}).get("lat"),
            (trip.get("start_point") or {}).get("lon"),
            (trip.get("end_point") or {}).get("lat"),
            (trip.get("end_point") or {}).get("lon"),
            trip.get("soc_start"), trip.get("soc_end"), depart, arrive,
        ),
    )
    _meta_set(conn, "last_trip_end_ts", int(trip["end_ts"]))
    print(
        f"BYD: {note} {km:.1f} km "
        f"({trip.get('soc_start') and round(trip['soc_start'])}% → "
        f"{trip.get('soc_end') and round(trip['soc_end'])}%) "
        f"{'· saiu de casa' if depart else ''}{'· chegou em casa' if arrive else ''}"
    )


def _update_trip(snap: dict, pos: dict | None, moving: bool):
    """Máquina de viagens: abre em movimento, fecha após 2 ciclos parado E
    ≥ TRIP_END_MIN_S parado (semáforo com poll martelado não parte a viagem
    em micro-trechos — 03/11: 19 km viraram 8 viagens de 1–5 km).
    km vem do Δodômetro (confiável); GPS só contextualiza início/fim.
    O início é ancorado no ÚLTIMO odo lido PARADO: o trecho dirigido antes
    de o speed chegar defasado pela BYD não se perde (a soma das viagens
    passa a fechar com o Δodômetro do dia — antes 31 km viravam 28).
    A retomada invisível (carro andou sem NENHUM poll pegando speed > 1,5 —
    a BYD manda speed 0/defasado com a T-Box dormindo, os 3 percursos de
    24/10) é detectada pela SONDA no loop (_moving_decision): odômetro
    avançou desde a âncora parada → vira movimento, e esta função abre a
    viagem ancorada no odo parado anterior, com fim real (ts/GPS do ciclo)."""
    global _trip, _trip_still, _last_still_odo, _last_still_ts, _last_still_soc
    global _last_still_point
    odo = snap.get("odo_km")
    if odo is None or odo <= 0:
        return  # odo_km = 0 é sentinela da BYD, não é leitura
    if moving:
        _trip_still = 0
        point = {"lat": pos["lat"], "lon": pos["lon"]} if pos else None
        if _trip is None:
            _trip = {
                "start_ts": _last_still_ts or snap["ts"],
                "start_odo": _last_still_odo if _last_still_odo else odo,
                "soc_start": _last_still_soc or snap.get("soc"),
                # partida: o último fix visto parado (de onde saiu); sem fix
                # parado, o primeiro fix em movimento
                "start_point": point or _last_still_point,
                "end_point": point or _last_still_point,
                "end_ts": snap["ts"], "end_odo": odo,
                "soc_end": snap.get("soc"),
            }
        else:
            _trip.update(
                end_ts=snap["ts"], end_odo=odo, soc_end=snap.get("soc")
            )
            if point:
                _trip["end_point"] = point
        return
    if pos:
        _last_still_point = {"lat": pos["lat"], "lon": pos["lon"]}
    _last_still_odo = odo
    _last_still_ts = snap["ts"]
    _last_still_soc = snap.get("soc")
    if _trip is None:
        return
    _trip_still += 1
    if _trip_still < TRIP_END_STILL_CYCLES:
        return
    trip = _trip
    if snap["ts"] - trip["end_ts"] < TRIP_END_MIN_S:
        return  # parado há menos de 3 min: semáforo/balança, não fecha
    _trip, _trip_still = None, 0
    # Corrida do fechamento: o trecho dirigido entre o 1º e o 2º ciclo parado
    # (nenhum poll pegou speed — cadência idle de 15 min) não atualizou o
    # end_odo, e a âncora _last_still_odo já foi reescrita neste ciclo — o km
    # escaparia da viagem E da sonda (7 de 60 km em 25-27/10). O trecho
    # pertence a ESTA viagem: estende o fim até o odômetro atual. O end_ts
    # fica no último ciclo em movimento (quando o carro parou de verdade).
    if odo - (trip.get("end_odo") or 0) >= TRIP_MIN_KM:
        trip.update(end_odo=odo, soc_end=snap.get("soc"))
        if pos:
            trip["end_point"] = {"lat": pos["lat"], "lon": pos["lon"]}
    km = (trip["end_odo"] or 0) - (trip["start_odo"] or 0)
    if km < TRIP_MIN_KM:
        return
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        _insert_trip(conn, trip)
        conn.commit()
    finally:
        conn.close()


async def _maybe_poll_energy(client, vin: str):
    """Gráfico de consumo dos últimos 7 dias direto da BYD — 1x ao dia.
    (A assinatura da lib não aceita powerType: a perna do gráfico é a que a
    BYD mandar — combustível no DM-i; o consumo EV é calculado por ΔSOC.)"""
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        last = _meta_get(conn, "energy_last_ts")
        if last and time.time() - float(last) < ENERGY_POLL_MAX_AGE:
            return
        en = _model_json(await client.get_energy_consumption(vin))
        _meta_set(conn, "energy_graph", json.dumps(en, ensure_ascii=False))
        _meta_set(conn, "energy_last_ts", int(time.time()))
        conn.commit()
        print("BYD: gráfico de consumo 7 dias atualizado")
    finally:
        conn.close()


def _current_fuel_price():
    """Preço padrão do litro (car_fuel_price do tuya_config.json) para congelar
    em novos abastecimentos — leitura tolerante: config é domínio do dashboard,
    mas o carimbo precisa acontecer na DETECÇÃO, não na exibição."""
    try:
        cfg = json.loads(
            (BASE_DIR / "data" / "tuya_config.json").read_text(encoding="utf-8")
        )
        v = cfg.get("car_fuel_price")
        return float(v) if v is not None else None
    except (OSError, ValueError, TypeError):
        return None


# último ponto de GPS VÁLIDO (para descartar saltos impossíveis); a thread
# do poller é a única que mexe, sem lock
_last_good_pos: dict | None = None


def _gps_plausible(pos: dict) -> bool:
    """Filtra lixo de GPS da T-Box: (0,0) — a 'Ilha Nula' que a BYD manda
    quando o fix não existe (viu-se em 19/10 21:08 e esticou o mapa até o
    Atlântico) — e saltos impossíveis (mais rápido que ~250 km/h do último
    ponto válido). Ponto ruim NÃO é gravado nem vira referência."""
    global _last_good_pos
    lat, lon = pos.get("lat"), pos.get("lon")
    if lat is None or lon is None:
        return False
    if abs(lat) < 0.05 and abs(lon) < 0.05:  # (0,0) e vizinhança = sem fix
        return False
    if _last_good_pos is not None:
        dt = pos["ts"] - _last_good_pos["ts"]
        if dt > 0:
            max_m = 250_000 / 3600 * dt + 5_000  # 250 km/h + 5 km de folga
            if haversine_m(lat, lon, _last_good_pos["lat"], _last_good_pos["lon"]) > max_m:
                return False
    _last_good_pos = {"ts": pos["ts"], "lat": lat, "lon": lon}
    return True


def _update_fuel(snap: dict, moving: bool):
    """Detecta abastecimento: salto de ≥ FUEL_EVENT_DELTA_PP no nível do
    tanque (oil_percent) entre leituras com o carro parado. A baseline
    (byd_meta.fuel_level) segue o consumo normal; em movimento não atualiza —
    nível balança e o abastecimento é confirmado no próximo ciclo parado.
    Litros ficam em Δpp — convertidos com car_tank_l na hora de exibir, para
    o dono corrigir a capacidade sem perder histórico."""
    level = snap.get("oil_percent")
    if level is None:
        return
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        raw = _meta_get(conn, "fuel_level")
        if moving:
            return
        prev = float(raw) if raw is not None else None
        if prev is None:
            _meta_set(conn, "fuel_level", level)
            conn.commit()
            return
        delta = level - prev
        if delta >= FUEL_EVENT_DELTA_PP:
            conn.execute(
                "INSERT INTO byd_fuel_events (ts, level_before, level_after, delta_pp, price_per_l)"
                " VALUES (?,?,?,?,?)",
                (int(snap["ts"]), prev, level, round(delta, 1), _current_fuel_price()),
            )
            print(
                f"BYD: ⛽ abastecimento detectado: {prev:.0f}% → {level:.0f}% "
                f"(+{delta:.0f} p.p.)"
            )
        _meta_set(conn, "fuel_level", level)
        conn.commit()
    finally:
        conn.close()


def status() -> dict:
    """Cache thread-safe para os endpoints — nunca toca a rede."""
    with _lock:
        st = {**_st, "snapshot": {**_st["snapshot"]}, "gps": {**_st["gps"]}}
    now = time.time()
    snap = st["snapshot"]
    data_ts = snap.get("data_ts")
    # clamp >= 0: o relógio da placa pode ficar alguns segundos atrás do da BYD
    st["data_age_s"] = max(0, int(now - data_ts)) if data_ts else None
    st["poll_age_s"] = (
        max(0, int(now - st["last_ok_ts"])) if st.get("last_ok_ts") else None
    )
    if snap.get("soc") is None:
        st["soc_fresh"] = False
    else:
        st["soc_fresh"] = (
            st["poll_age_s"] is not None
            and st["poll_age_s"] < POLL_FRESH_MAX_AGE
            and st["data_age_s"] is not None
            and st["data_age_s"] < SOC_FRESH_MAX_AGE
        )
    home_pos = home()
    st["home"] = home_pos
    g = st["gps"]
    if home_pos and g.get("lat") is not None and g.get("lon") is not None:
        d = haversine_m(g["lat"], g["lon"], home_pos["lat"], home_pos["lon"])
        st["at_home"] = d <= home_pos["radius_m"]
        st["home_dist_m"] = int(d)
    else:
        st["at_home"] = None
        st["home_dist_m"] = None
    return st


def fresh_soc() -> float | None:
    """SOC REAL recente, ou None. Usado como âncora do modelo de SOC —
    a regra da η (partida confirmada pelo dono) continua intacta."""
    with _lock:
        snap = {**_st["snapshot"]}
        last_ok = _st["last_ok_ts"]
    soc = snap.get("soc")
    if soc is None or last_ok is None:
        return None
    now = time.time()
    if now - last_ok > POLL_FRESH_MAX_AGE:
        return None
    data_ts = snap.get("data_ts")
    if data_ts and now - data_ts > SOC_FRESH_MAX_AGE:
        return None
    return _f(soc)


def request_poll_now() -> bool:
    """Pedido de coleta IMEDIATA do carro (botão Atualizar do dashboard).

    True = poller vivo, coleta agendada para já. False = poller não está
    rodando (config ausente, login quebrado, thread morta) — nada a forçar;
    o last_error da aba Carro explica o porquê.
    """
    with _lock:
        alive = bool(_st.get("running"))
        loop = _byd_loop
    if not alive or loop is None or loop.is_closed():
        return False
    if _force_poll is None:
        return False
    loop.call_soon_threadsafe(_force_poll.set)
    return True


def history(hours: int = 24) -> list[dict]:
    """Série de snapshots para gráficos. [] se as tabelas ainda não existem."""
    since = time.time() - max(1, int(hours)) * 3600
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT ts, soc, range_ev, odo_km, charge_state, is_charging, oil_percent "
            "FROM byd_snapshots WHERE ts >= ? ORDER BY ts",
            (since,),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "ts": r[0], "soc": r[1], "range_ev": r[2], "odo_km": r[3],
            "charge_state": r[4], "is_charging": r[5], "oil_percent": r[6],
        }
        for r in rows
    ]


def positions_for_range(start_str: str, end_str: str) -> list[dict]:
    """Posições entre dois dias locais (BRT, inclusive) — mapa do diário de
    bordo no modo intervalo."""
    start, _ = _brt_day_bounds(start_str)
    _, end = _brt_day_bounds(end_str)
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT ts, gps_ts, lat, lon, speed, heading, odo_km "
            "FROM byd_positions WHERE ts >= ? AND ts < ? ORDER BY ts",
            (start, end),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "ts": r[0], "gps_ts": r[1], "lat": r[2], "lon": r[3],
            "speed": r[4], "heading": r[5], "odo_km": r[6],
        }
        for r in rows
    ]


def positions_for_day(date_str: str) -> list[dict]:
    """Posições de um dia local (BRT), para o mapa do diário de bordo."""
    return positions_for_range(date_str, date_str)


def trips_for_range(start_str: str, end_str: str) -> list[dict]:
    """Viagens entre dois dias locais (BRT, inclusive) — tabela do diário de
    bordo no modo intervalo."""
    start, _ = _brt_day_bounds(start_str)
    _, end = _brt_day_bounds(end_str)
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT start_ts, end_ts, start_odo, end_odo, start_lat, start_lon, "
            "end_lat, end_lon, soc_start, soc_end, depart_home, arrive_home "
            "FROM byd_trips WHERE start_ts >= ? AND start_ts < ? ORDER BY start_ts",
            (start, end),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        return []
    out = []
    for r in rows:
        out.append(
            {
                "start_ts": r[0], "end_ts": r[1],
                "km": round((r[3] or 0) - (r[2] or 0), 1),
                "start_lat": r[4], "start_lon": r[5],
                "end_lat": r[6], "end_lon": r[7],
                "soc_start": r[8], "soc_end": r[9],
                "depart_home": r[10], "arrive_home": r[11],
            }
        )
    return out


def trips_for_day(date_str: str) -> list[dict]:
    """Viagens derivadas de um dia local (BRT)."""
    return trips_for_range(date_str, date_str)


def _odo_series(days_back: int) -> dict:
    since = time.time() - days_back * 86400
    return _odo_series_between(since, time.time())


def _odo_series_between(start_ts: float, end_ts: float) -> dict:
    """Séries por dia local (BRT) a partir de byd_snapshots entre dois epochs:
    primeiro e último ODÔMETRO VÁLIDO do período (odo_km = 0 é sentinela da
    BYD e é descartado — viu-se em 19/10 e 22/10) e kWh EV = soma dos ΔSOC
    negativos entre pares consecutivos COM o odômetro avançando (dreno
    fantasma de SOC parado, tipo 30→26 na garagem, não é condução e não
    entra)."""
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT ts, odo_km, soc FROM byd_snapshots "
            "WHERE ts >= ? AND ts < ? AND odo_km IS NOT NULL AND odo_km > 0 "
            "ORDER BY ts",
            (start_ts, end_ts),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        return {}
    battery_kwh = 12.9  # mesmo default do dashboard (car_battery_kwh)
    out: dict = {}
    prev = None  # (ts, odo, soc)
    for ts, odo, soc in rows:
        day_key = _brt_day(ts)
        d = out.setdefault(
            day_key, {"odo_first": odo, "odo_last": odo, "kwh_ev": 0.0}
        )
        d["odo_last"] = odo
        if prev is not None:
            p_ts, p_odo, p_soc = prev
            d_odo = odo - p_odo
            if d_odo > 0 and soc is not None and p_soc is not None and soc < p_soc:
                d["kwh_ev"] += (p_soc - soc) / 100.0 * battery_kwh
            elif d_odo > 0 and d["odo_first"] > odo:
                d["odo_first"] = odo
        prev = (ts, odo, soc)
    return out


def daily_trips(days: int = 14) -> dict:
    """Por dia local (BRT): km rodados medidos pelo ODÔMETRO do carro (a
    verdade — a soma de viagens por janelas de movimento perde trechos entre
    polls), kWh EV estimado (ΔSOC só quando o odômetro avança) e contagem/
    duração de viagens (de byd_trips). Janela: últimos N dias."""
    days = max(1, min(int(days), 90))
    return daily_trips_between(
        _brt_day(time.time() - days * 86400), _brt_day(time.time())
    )


def daily_trips_between(start_str: str, end_str: str) -> dict:
    """Mesma série do daily_trips, porém num intervalo local (BRT,
    inclusive) — alimenta o diário de bordo no modo intervalo.

    km por dia: o Δodômetro da série de snapshots é a verdade só quando ela
    enxerga o dia inteiro — um buraco sem snapshot (placa morta, 18/11/2026,
    27h) engole o trecho dirigido e o km some da barra do dia. A viagem que
    cruzou o buraco está em byd_trips com Δodômetro exato, então prevalece a
    soma das viagens iniciadas no dia quando ela passa o Δ da série. Em dia
    bem observado as viagens LADRILHAM o odômetro (ancoradas em pontos
    parados) — a soma nunca passa o Δ, então o max só muda o valor quando há
    trecho cego e nunca infla o dia normal."""
    start, _ = _brt_day_bounds(start_str)
    _, end = _brt_day_bounds(end_str)
    odo = _odo_series_between(start, end)
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT start_ts, end_ts, start_odo, end_odo FROM byd_trips "
            "WHERE start_ts >= ? AND start_ts < ?",
            (start, end),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        rows = []
    out: dict = {}
    for day, o in odo.items():
        out[day] = {
            "km": round(max(0.0, o["odo_last"] - o["odo_first"]), 1),
            "kwh_ev": round(o["kwh_ev"], 2),
            "trips": 0,
            "seconds": 0,
        }
    trip_km: dict = {}
    for start_ts, end_ts, s_odo, e_odo in rows:
        day = _brt_day(start_ts)
        d = out.setdefault(
            day, {"km": 0.0, "kwh_ev": 0.0, "trips": 0, "seconds": 0}
        )
        d["trips"] += 1
        if end_ts and start_ts:
            d["seconds"] += max(0, int(end_ts - start_ts))
        km_t = (e_odo or 0) - (s_odo or 0)
        if km_t > 0:
            trip_km[day] = trip_km.get(day, 0.0) + km_t
    for day, km_t in trip_km.items():
        d = out[day]
        if km_t > d["km"]:
            d["km"] = round(km_t, 1)
    for d in out.values():
        d["kwh_per_100km"] = (
            round(d["kwh_ev"] / d["km"] * 100, 1) if d["km"] >= 2 else None
        )
        d["hours"] = round(d["seconds"] / 3600, 2)
    return out


def last_trip_after(epoch: float | None) -> bool:
    """True se houve viagem concluída após o epoch dado (prova física de
    que o carro foi dirigido — base para a confirmação de partida da η)."""
    if epoch is None:
        return False
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        row = conn.execute(
            "SELECT MAX(end_ts) FROM byd_trips"
        ).fetchone()
        conn.close()
    except sqlite3.OperationalError:
        return False
    return bool(row and row[0] and row[0] > epoch)


def monthly_trips(months: int = 3) -> dict:
    """Agregação mensal (BRT): km medidos pelo ODÔMETRO do carro (odo de
    abertura do 1º dia com dados × odo de fechamento do último), kWh EV por
    ΔSOC com odômetro avançando, viagens/duração de byd_trips."""
    months = max(1, min(int(months), 24))
    odo = _odo_series(months * 31)
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT start_ts, end_ts FROM byd_trips WHERE start_ts >= ?",
            (time.time() - months * 31 * 86400,),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        rows = []
    # _odo_series devolve dias em ordem cronológica de ts: o 1º dia do mês no
    # range carrega o odo de abertura e o último o de fechamento
    out: dict = {}
    for day, o in odo.items():
        month = day[:7]
        if month not in out:
            out[month] = {
                "odo_first": o["odo_first"], "odo_last": o["odo_last"],
                "kwh_ev": 0.0, "trips": 0, "seconds": 0,
            }
        out[month]["odo_last"] = o["odo_last"]
        out[month]["kwh_ev"] += o["kwh_ev"]
    for start_ts, end_ts in rows:
        month = _brt_day(start_ts)[:7]
        if month not in out:
            out[month] = {
                "odo_first": None, "odo_last": None,
                "kwh_ev": 0.0, "trips": 0, "seconds": 0,
            }
        out[month]["trips"] += 1
        if end_ts and start_ts:
            out[month]["seconds"] += max(0, int(end_ts - start_ts))
    final: dict = {}
    for month, m in out.items():
        km = (
            round(max(0.0, m["odo_last"] - m["odo_first"]), 1)
            if m["odo_first"] is not None and m["odo_last"] is not None
            else 0.0
        )
        final[month] = {
            "km": km,
            "kwh_ev": round(m["kwh_ev"], 2),
            "kwh_per_100km": round(m["kwh_ev"] / km * 100, 1) if km >= 2 else None,
            "trips": m["trips"],
            "seconds": m["seconds"],
            "hours": round(m["seconds"] / 3600, 2),
        }
    return final


def fuel_events(days: int = 90) -> list[dict]:
    """Abastecimentos detectados (Δpp de tanque + preço congelado de cada um);
    litros calculados na exibição com car_tank_l do config."""
    since = time.time() - max(1, min(int(days), 365)) * 86400
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        rows = conn.execute(
            "SELECT id, ts, level_before, level_after, delta_pp, price_per_l "
            "FROM byd_fuel_events WHERE ts >= ? ORDER BY ts DESC",
            (since,),
        ).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "id": r[0], "ts": r[1], "level_before": r[2], "level_after": r[3],
            "delta_pp": r[4], "price": r[5],
        }
        for r in rows
    ]


def set_fuel_price(event_id: int, price: float) -> bool:
    """Corrige o preço de UM abastecimento (o valor oscila; cada evento guarda
    o seu). False se o evento não existir (ex.: tabela ainda não criada)."""
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        cur = conn.execute(
            "UPDATE byd_fuel_events SET price_per_l = ? WHERE id = ?",
            (float(price), int(event_id)),
        )
        conn.commit()
        ok = cur.rowcount > 0
        conn.close()
        return ok
    except (sqlite3.OperationalError, TypeError, ValueError):
        return False


def energy_graph() -> dict | None:
    """Último gráfico de consumo 7 dias despejado da BYD (bruto)."""
    try:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        raw = _meta_get(conn, "energy_graph")
        last = _meta_get(conn, "energy_last_ts")
        conn.close()
    except sqlite3.OperationalError:
        return None
    if not raw:
        return None
    try:
        out = json.loads(raw)
        out["fetched_ts"] = int(float(last)) if last else None
        return out
    except (TypeError, ValueError):
        return None


def _build_byd_config(cfg: dict):
    from pybyd.config import BydConfig

    kwargs = {k: cfg[k] for k in CFG_KEYS if cfg.get(k) is not None}
    kwargs["mqtt_enabled"] = bool(cfg.get("mqtt_enabled", False))
    # TTL 0 desliga o re-login proativo de 12 h do pybyd: cada login novo
    # pode invalidar a sessão do app MY BYD do dono. Re-login passa a acontecer
    # só quando a BYD rejeita o token de verdade (BydSessionExpiredError).
    kwargs["session_ttl"] = 0
    return BydConfig(**kwargs)


# ── Coexistência com o app MY BYD do dono ────────────────────────────
# O cloud da BYD liga cada login a uma sessão e um login novo pode derrubar
# a anterior — o relato do dono é exatamente esse (sistema conecta, app cai).
# Estratégia: logar UMA vez e persistir os tokens (data/byd_session.json,
# 0600); restarts e o fim do serviço deixam de gerar login; quando a BYD
# rejeitar o token, o re-login espera uma janela de cortesia para o dono
# conseguir usar o app sem ser chutado de volta.
# pybyd é pinado em 0.0.97 (requirements.txt): `_session` e
# `_call_with_reauth` são privados da lib e conferidos contra essa versão.

_reauth_state: dict | None = None
_last_saved_token: str | None = None


def _session_save(client) -> None:
    s = getattr(client, "_session", None)
    if s is None:
        return
    data = {
        "user_id": s.user_id,
        "sign_token": s.sign_token,
        "encry_token": s.encry_token,
        "saved_ts": time.time(),
    }
    tmp = SESSION_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data))
    tmp.chmod(0o600)
    tmp.replace(SESSION_FILE)


def _session_load() -> dict | None:
    try:
        data = json.loads(SESSION_FILE.read_text())
    except Exception:
        return None
    if all(
        isinstance(data.get(k), str) and data[k]
        for k in ("user_id", "sign_token", "encry_token")
    ):
        return data
    return None


def _session_inject(client) -> bool:
    """Restaura a sessão salva; evita login novo ao reiniciar o serviço."""
    global _last_saved_token
    data = _session_load()
    if not data:
        return False
    try:
        from pybyd.session import Session

        client._session = Session(
            user_id=data["user_id"],
            sign_token=data["sign_token"],
            encry_token=data["encry_token"],
            ttl=float("inf"),
        )
        _last_saved_token = data["sign_token"]
        return True
    except Exception:
        return False


def _session_sync(client) -> None:
    """Persiste a sessão quando o pybyd re-loga por fora (tokens mudaram)."""
    global _last_saved_token
    s = getattr(client, "_session", None)
    if s is None or s.sign_token == _last_saved_token:
        return
    try:
        _session_save(client)
        _last_saved_token = s.sign_token
    except Exception as e:
        print(f"BYD: falha ao persistir sessão: {e}")


def _session_cleanup_on_auth_failure(exc: BaseException, used_saved: bool, proven: bool) -> bool:
    """Sessão salva envenenada → apaga o arquivo (o próximo ciclo loga de verdade).

    Sem isso, um token salvo que a BYD recusa com erro de CRIPTO (e não de
    sessão expirada) seria reinjetado em loop infinito — o login cego de antes
    se recuperava sozinho. Falhas de REDE preservam a sessão: o token continua
    válido. `proven` = alguma coleta já completou com essa sessão.
    """
    if not used_saved or proven:
        return False
    name = type(exc).__name__
    if not ("Crypto" in name or "Auth" in name or "Session" in name):
        return False
    try:
        SESSION_FILE.unlink()
    except OSError:
        return False
    print(f"BYD: sessão salva rejeitada ({name}) — arquivo removido; próximo ciclo loga de novo")
    return True


def _courtesy_reauth(client) -> dict | None:
    """Retarda o re-login automático do pybyd quando o token é rejeitado.

    Sem isso, o dono logar no app invalida nosso token e o pybyd re-loga na
    hora — derrubando o app de volta (ping-pong invisível no service.log).
    A cortesia só é armada depois que a sessão atual já completou uma coleta
    (state['proven']): boot com token morto re-loga direto, sem espera.
    """
    try:
        from pybyd.exceptions import BydSessionExpiredError

        original = client._call_with_reauth
    except Exception:
        return None  # pybyd inesperado: comportamento padrão da lib
    state = {"proven": False, "first_reject": None}

    async def wrapped(fn, *args, **kwargs):
        try:
            return await fn()
        except BydSessionExpiredError:
            if not state["proven"]:
                print("BYD: token salvo rejeitado pela BYD — logando de novo")
                return await original(fn, *args, **kwargs)
            now = time.monotonic()
            if state["first_reject"] is None:
                state["first_reject"] = now
                print(
                    "BYD: token rejeitado (alguém logou na conta?) — "
                    f"aguardando {SESSION_COURTESY_S // 60} min para não derrubar o app do dono"
                )
            if now - state["first_reject"] < SESSION_COURTESY_S:
                raise  # janela de cortesia: o erro sobe para o loop de coleta
            state["first_reject"] = None
            print("BYD: fim da janela de cortesia — re-logando")
            return await original(fn, *args, **kwargs)

    client._call_with_reauth = wrapped
    return state


async def _gps_fix(client, vin: str, snap: dict) -> dict | None:
    """Um fix de GPS da T-Box já filtrado (Ilha Nula e saltos impossíveis)."""
    gps = await client.get_gps_info(vin)
    pos = {
        "ts": snap["ts"],
        "gps_ts": _dt_epoch(getattr(gps, "gps_timestamp", None)),
        "lat": _f(getattr(gps, "latitude", None)),
        "lon": _f(getattr(gps, "longitude", None)),
        "speed": _f(getattr(gps, "speed", None)),
        "heading": _f(getattr(gps, "direction", None)),
        "odo_km": snap["odo_km"],
    }
    if pos["speed"] is None:
        pos["speed"] = snap.get("speed")  # GPS da BYD às vezes não traz speed
    if not _gps_plausible(pos):
        print("BYD: posição de GPS descartada (fix inválido ou salto impossível)")
        return None
    return pos


async def _collect(client, vin: str, gps_i: int, moving_prev: bool):
    """Um ciclo de coleta. Retorna (snapshot, pos|None, moving)."""
    rt = await client.get_vehicle_realtime(vin)
    now = time.time()
    snap = {
        "ts": now,
        "data_ts": _dt_epoch(getattr(rt, "timestamp", None)),
        "soc": _f(getattr(rt, "elec_percent", None)),
        "range_total": _f(getattr(rt, "endurance_mileage", None)),
        "range_ev": _f(getattr(rt, "ev_endurance", None)),
        "range_oil": _f(getattr(rt, "oil_endurance", None)),
        "oil_percent": None if _f(getattr(rt, "oil_percent", None)) == 0 else _f(
            getattr(rt, "oil_percent", None)
        ),  # 0 é sentinela da BYD (carro com 489 km de autonomia não está no 0%)
        # odo_km = 0 é sentinela da BYD (viu-se em 19/10 e 22/10), não leitura
        "odo_km": None if not _f(getattr(rt, "total_mileage", None)) else _f(
            getattr(rt, "total_mileage", None)
        ),
        "speed": _f(getattr(rt, "speed", None)),
        "charge_state": _i(getattr(rt, "charge_state", None)),
        "is_charging": bool(getattr(rt, "is_charging", False)),
        # ATENÇÃO (06/11/2026, 48h de snapshots): is_charger_connected é flag
        # de CONECTIVIDADE do T-Box, não de tomada — fica 1 acordado, até
        # dirigindo (cs=15 & conn=1 a 58 km/h); 0 só quando o carro dorme
        # (cs=-1). Tomada real = is_charging (cs=1). A UI não usa is_connected.
        "is_connected": bool(getattr(rt, "is_charger_connected", False)),
        "time_to_full_min": _i(getattr(rt, "time_to_full_minutes", None)),
        "temp_in_car": _f(getattr(rt, "temp_in_car", None)),
        "locked": getattr(rt, "is_locked", None),
        "doors_open": getattr(rt, "is_any_door_open", None),
        "windows_open": getattr(rt, "is_any_window_open", None),
        "online": bool(getattr(rt, "is_online", False)),
        "cons_ev_recent": _f(getattr(rt, "nearest_energy_consumption", None)),
        # pneus ficam só no cache (mudam devagar; não viram série no DB)
        "tires": [
            _f(getattr(rt, "left_front_tire_pressure", None)),
            _f(getattr(rt, "right_front_tire_pressure", None)),
            _f(getattr(rt, "left_rear_tire_pressure", None)),
            _f(getattr(rt, "right_rear_tire_pressure", None)),
        ],
        "tire_unit": {1: "bar", 2: "psi", 3: "kPa"}.get(
            _i(getattr(rt, "tire_press_unit", None)) or 2, "psi"
        ),
    }
    # envelope vazio da nuvem (carro dormindo/offline): data_ts=None e TODOS
    # os numéricos viram sentinela 0 (soc=0, range=0, temp=0, charge=-1) —
    # gravar isso desenhava um vale falso até o chão no gráfico de SOC e
    # mostrava "0 km"/"0 °C" no status (188 linhas só em 06/11; pior em
    # 02-05/11). data_ts None = a BYD não tem dado NENHUM do carro, então o
    # zero aqui não é leitura (mesma regra da sentinela do odo_km). Só o 0 é
    # descartado — leitura nonzero com data_ts None nunca foi vista e é
    # preservada.
    if snap["data_ts"] is None:
        for k in ("soc", "range_ev", "range_total", "range_oil", "temp_in_car"):
            if snap[k] == 0.0:
                snap[k] = None
    moving = (snap["speed"] or 0.0) > 1.5
    every = GPS_EVERY_MOVING if moving else GPS_EVERY_STILL
    pos = None
    if gps_i % every == 0 or (moving != moving_prev):
        pos = await _gps_fix(client, vin, snap)
    return snap, pos, moving


def _display_pair(prev: dict | None, snap: dict) -> tuple[dict, float | None]:
    """(snapshot, soc) para o PAINEL: envelope vazio (data_ts None, carro
    dormindo) não substitui o último valor real — entre 15:52 e 15:58 de
    06/11 o poll de 15:54 caiu no envelope e o SOC sumiu do dashboard por
    ~4 min (o dono viá '—'/estimativa em vez do último valor lido). O DB
    segue gravando o envelope (com NULLs); só o display retém o anterior.
    data_age_s/soc_fresh derivam do snapshot retido, então envelhecem de
    verdade: sem leitura real por >30 min o SOC cai fora por idade."""
    if snap.get("data_ts") is None:
        p = prev or {}
        return p, p.get("soc")
    return snap, snap.get("soc")


def _dashboard_charging() -> bool:
    """O dashboard está com sessão de carga ativa? O BYD às vezes demora
    minutos para flipar is_charging após o plug (negociação do BMS) — nesse
    intervalo o breaker JÁ está entregando energia e a cadência deve ser
    rápida. Lê o tuya_config.json direto (mesmo esquema de _current_fuel_price)."""
    try:
        cfg = json.loads(
            (BASE_DIR / "data" / "tuya_config.json").read_text(encoding="utf-8")
        )
        return bool(cfg.get("car_charging"))
    except (OSError, ValueError):
        return False


def _next_interval(snap: dict, moving: bool, cycles_since_moving: int = 0) -> float:
    if moving:
        return POLL_MOVING
    if snap.get("is_charging") or _dashboard_charging():
        return POLL_CHARGING
    if cycles_since_moving <= POST_MOVE_POLLS:
        # acabou de rodar: sondagem curta antes de dormir — se o speed veio
        # errado, a retomada é pega em 5 min e não em 15 (03/11 17:56: uma
        # leitura baixa cegou o rastreio por 24 min)
        return POST_MOVE_INTERVAL
    return POLL_IDLE + random.uniform(-POLL_JITTER, POLL_JITTER)


async def _run_loop():
    global _reauth_state, _force_poll, _byd_loop
    # âncoras paradas são escritas no consumo da sonda (abaixo) — sem o
    # global, a atribuição as torna locais e a leitura estoura
    # UnboundLocalError no 1º ciclo em que a sonda dispara
    global _last_still_odo, _last_still_ts, _last_still_soc
    cfg = _load_cfg()
    backoff_k = 0
    err_count = 0
    # Sinalização do "Atualizar" (botão): Event vive NO loop do poller;
    # request_poll_now() o liga de outra thread via call_soon_threadsafe.
    _byd_loop = asyncio.get_running_loop()
    _force_poll = asyncio.Event()
    while True:
        injected_this_run = False
        try:
            # imports de dentro do loop: pybyd ausente ou config inválida vira
            # estado + backoff (visível na aba), não morte silenciosa da thread
            from pybyd import BydClient

            byd_cfg = _build_byd_config(cfg)
            async with BydClient(byd_cfg) as client:
                _reauth_state = _courtesy_reauth(client)
                if _session_inject(client):
                    injected_this_run = True
                    print("BYD: sessão restaurada do disco — sem login novo (app do dono preservado)")
                else:
                    await client.login()
                    _session_sync(client)
                    print("BYD: login efetuado — sessão persistida (esperado só na 1ª execução ou se a BYD invalidar o token)")
                vehicles = await client.get_vehicles()
                vin = cfg.get("vin") or (
                    getattr(vehicles[0], "vin", None) if vehicles else None
                )
                if not vin:
                    raise RuntimeError("nenhum veículo na conta")
                model = None
                for v in vehicles:
                    if getattr(v, "vin", None) == vin:
                        model = getattr(v, "model_name", None) or getattr(
                            v, "modelName", None
                        )
                with _lock:
                    _st.update(running=True, vin=vin, model=model, last_error=None)
                if backoff_k:
                    print(f"BYD: reconectado após {backoff_k} tentativa(s)")
                backoff_k, err_count = 0, 0

                gps_i = 0
                moving_prev = False
                cycles_since_moving = 999
                while True:
                    t0 = time.monotonic()
                    try:
                        snap, pos, raw_moving = await _collect(
                            client, vin, gps_i, moving_prev
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        err_count += 1
                        if err_count == 1 or err_count % ERR_LOG_EVERY == 0:
                            print(f"BYD: erro de coleta ({err_count}x): {e}")
                        with _lock:
                            _st["last_error"] = str(e)
                        await _sleep_or_force(POLL_CHARGING)
                        continue
                    # speed da BYD mente (defasado/zero com a T-Box dormindo):
                    # histerese de parada + sonda de retomada pelo odômetro
                    odo_now = snap.get("odo_km")
                    moving, sonda = _moving_decision(raw_moving, odo_now)
                    if sonda and pos is None:
                        pos = await _gps_fix(client, vin, snap)
                    # coleta OK: sessão provada (cortesia armada) e tokens
                    # novos — de re-login interno do pybyd — são persistidos
                    if _reauth_state is not None:
                        _reauth_state["proven"] = True
                    _session_sync(client)
                    save_err = None
                    try:
                        _save_cycle(snap, pos)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # problema de DB não derruba a sessão BYD: o cache
                        # segue vivo e a gravação tenta de novo no próximo ciclo
                        err_count += 1
                        save_err = f"db: {e}"
                        if err_count == 1 or err_count % ERR_LOG_EVERY == 0:
                            print(f"BYD: erro de gravação ({err_count}x): {e}")
                    # diário de bordo: viagens, casa, gráfico BYD e combustível
                    try:
                        _update_trip(snap, pos, moving)
                        _maybe_learn_home()
                        await _maybe_poll_energy(client, vin)
                        _update_fuel(snap, moving)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        if err_count == 1 or err_count % ERR_LOG_EVERY == 0:
                            print(f"BYD: erro no diário de bordo: {e}")
                    gps_i += 1
                    with _lock:
                        # display retém o último snapshot real quando o poll
                        # cai no envelope vazio (ver _display_pair)
                        disp_snap, disp_soc = _display_pair(
                            _st["snapshot"], snap
                        )
                        _st.update(
                            soc=disp_soc, snapshot=disp_snap,
                            gps=pos or _st["gps"],
                            last_ok_ts=snap["ts"], last_error=save_err,
                            last_attempt_ts=snap["ts"],
                        )
                    if sonda and odo_now is not None and _last_still_odo is not None:
                        print(
                            "BYD: sonda de retomada: odômetro "
                            f"+{odo_now - _last_still_odo:.0f} km com speed ≤1,5 "
                            "— carro em movimento, rastreando"
                        )
                        # consome o avanço: sem isso a sonda re-dispararia a
                        # cada ciclo parado e a viagem nunca fecharia
                        _last_still_odo = odo_now
                        _last_still_ts = snap["ts"]
                        _last_still_soc = snap.get("soc")
                    elif moving != moving_prev:
                        print(f"BYD: carro {'em movimento' if moving else 'parado'}")
                    moving_prev = moving
                    if moving:
                        cycles_since_moving = 0
                    else:
                        cycles_since_moving += 1
                    interval = max(
                        5,
                        _next_interval(snap, moving, cycles_since_moving)
                        - (time.monotonic() - t0),
                    )
                    if await _sleep_or_force(interval):
                        print("BYD: coleta sob demanda (botão Atualizar)")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _session_cleanup_on_auth_failure(
                e, injected_this_run, (_reauth_state or {}).get("proven", False)
            )
            backoff_k += 1
            wait = min(BACKOFF_MAX, BACKOFF_MIN * (2 ** (backoff_k - 1)))
            name = type(e).__name__
            if "Auth" in name:
                wait = BACKOFF_MAX  # credenciais/endpoint errados: sem martelar
            with _lock:
                _st.update(running=False, last_error=f"{name}: {e}")
            print(f"BYD: {name} — retry em {int(wait)}s ({e})")
            await asyncio.sleep(wait)


def _thread_main():
    try:
        asyncio.run(_run_loop())
    except Exception as e:
        with _lock:
            _st.update(running=False, last_error=f"{type(e).__name__}: {e}")
        print(f"BYD: poller parou: {type(e).__name__}: {e}")


def _backfill_trips_from_snapshots():
    """Reconstrói viagens perdidas do histórico de snapshots (gate
    byd_meta/trips_backfill_v1, roda 1x): para cada par consecutivo de
    leituras com odômetro avançando ≥ TRIP_MIN_KM, se NENHUMA viagem
    registrada intersecta o intervalo, cria a viagem reconstruída (km/SOC
    exatos dos extremos; horários aproximados; sem trajeto)."""
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    try:
        if _meta_get(conn, "trips_backfill_v1"):
            return
        rows = conn.execute(
            "SELECT ts, odo_km, soc FROM byd_snapshots "
            "WHERE odo_km IS NOT NULL AND odo_km > 0 ORDER BY ts"
        ).fetchall()
        existing = conn.execute(
            "SELECT start_ts, end_ts FROM byd_trips"
        ).fetchall()
        gaps = []
        prev = None
        for ts, odo, soc in rows:
            if prev is not None and odo - prev[1] >= TRIP_MIN_KM:
                t1, o1, s1 = prev
                if not any(s <= ts and e >= t1 for s, e in existing):
                    gaps.append((t1, ts, o1, odo, s1, soc))
            prev = (ts, odo, soc)
        for t1, t2, o1, o2, s1, s2 in gaps:
            conn.execute(
                """INSERT INTO byd_trips
                   (start_ts, end_ts, start_odo, end_odo,
                    soc_start, soc_end, depart_home, arrive_home)
                   VALUES (?,?,?,?,?,?,NULL,NULL)""",
                (int(t1), int(t2), o1, o2, s1, s2),
            )
        _meta_set(conn, "trips_backfill_v1", "1")
        conn.commit()
        if gaps:
            print(f"BYD: backfill reconstruiu {len(gaps)} viagem(ns) das snapshots")
    finally:
        conn.close()


def start():
    """Sobe o poller (idempotente). Não lança: falha vira estado, não exceção."""
    cfg = _load_cfg()
    with _lock:
        _st["configured"] = cfg is not None
        _st["enabled"] = cfg is not None
    if cfg is None:
        print("BYD: desabilitado (data/byd.json ausente/placeholder/desligado)")
        return
    try:
        init_db()
    except Exception as e:
        print(f"BYD: init_db falhou ({e}) — poller não sobe")
        return
    try:
        _backfill_trips_from_snapshots()
    except Exception as e:
        print(f"BYD: backfill de viagens falhou ({e}) — segue sem ele")
    threading.Thread(target=_thread_main, daemon=True, name="byd-poller").start()
    print(f"BYD: poller iniciado (idle={POLL_IDLE}s, carga/movimento={POLL_CHARGING}s)")
