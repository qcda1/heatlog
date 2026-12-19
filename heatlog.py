#!/usr/bin/env python3
"""heatlog — journal de chauffage (thermopompe + fournaise vs fournaise seule).

Sous-commandes :
  init                         crée / met à jour la base SQLite
  poll                         échantillon Venstar + HA (temp. entrée/sortie, puissances, ΔP) — cron chaque minute
  daily [--date D | --from D [--to D]]
                               agrège (statistiques HA + échantillons) et publie les résultats dans HA
  set D [--mode M] [--exclude|--include] [--note TXT]
                               annotations manuelles d'une journée
  param list | param set NOM VALEUR [--from D] [--note TXT] | param history NOM
                               paramètres de calcul datés (débits, seuils, décalage des sondes...)
  event TYPE [--date D] [--note TXT] | event list
                               événements (ex. « filtre » = filtre changé)
  show [--days N]              dernières journées
  catalogue [--t T]            courbe COP du fabricant (°C) ; COP attendu à T °C
  couts [--days N]             coûts par jour et période de facturation en cours
  publish [--if-missing]       republie dans HA la dernière journée calculée (sans recalcul) ;
                               --if-missing : seulement si les entités ont disparu (redémarrage de HA)
"""
import argparse
import configparser
import json
import logging
import logging.handlers
import os
import statistics
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import sqlite3

log = logging.getLogger("heatlog")

CFM_TO_M3S = 0.000471947

# --------------------------------------------------------------------------- paramètres par défaut
# nom: (valeur, description). Modifiables avec « param set », avec date d'entrée en vigueur.
DEFAULT_PARAMS = {
    "rho_cp": (1200.0, "Capacité thermique volumique de l'air, J/(m³·K)"),
    "cfm_hp": (1000.0, "Débit en thermopompe seule si le débit n'est pas tiré de la puissance"),
    "cfm_aux": (1000.0, "Débit en appoint électrique (DEL 10, 2026-11-30)"),
    "cfm_hp_aux": (1000.0, "Débit thermopompe + appoint, afficheur H2 (DEL 10, 2026-11-30)"),
    "cfm_fan": (700.0, "Débit ventilateur seul si le débit n'est pas tiré de la puissance (DEL 7)"),
    "cfm_from_power": (1.0, "1 = débit tiré de la puissance du ventilateur en modes hp et fan ; 0 = débits fixes"),
    "blower_ref_w": (92.0, "Puissance du ventilateur au débit de référence (W) — à refaire après chaque changement de filtre"),
    "blower_ref_cfm": (700.0, "Débit de référence (CFM, DEL)"),
    "blower_exp": (2.57, "Exposant P ∝ débit^n (ajusté sur 700/800/1000 CFM, 2026-11-30)"),
    "cfm_min": (300.0, "Borne basse du débit tiré de la puissance"),
    "cfm_max": (1300.0, "Borne haute du débit tiré de la puissance"),
    "dt_offset": (0.0, "Décalage sortie - entrée mesuré ventilateur seul, sans chauffage (°C)"),
    "p_aux_w": (2000.0, "Puissance fournaise au-delà de laquelle les éléments chauffent (W)"),
    "p_tp_on_w": (300.0, "Puissance thermopompe au-delà de laquelle le compresseur tourne (W)"),
    "p_blower_on_w": (30.0, "Puissance fournaise au-delà de laquelle le ventilateur tourne (W)"),
    "blower_settle_s": (120.0, "Secondes ignorées après un démarrage pour la puissance du ventilateur"),
    "max_gap_s": (180.0, "Durée maximale attribuée à un échantillon (s)"),
    "filtre_baseline_jours": (3.0, "Jours après un changement de filtre servant de référence"),
    "filtre_seuil": (1.25, "Ratio ventilateur / référence déclenchant l'alerte de filtre"),
    "prix_t1": (0.06905, "Tarif D, 1re tranche ($/kWh, avant taxes)"),
    "prix_t2": (0.10652, "Tarif D, reste de l'énergie ($/kWh, avant taxes)"),
    "seuil_t1_kwh": (40.0, "Tarif D, kWh par jour au prix de la 1re tranche (cumulés sur la période de facturation)"),
    "frais_acces_jour": (0.46154, "Tarif D, frais d'accès au réseau ($/jour)"),
    "taxes": (0.14975, "Taxes (TPS 5 % + TVQ 9,975 %)"),
    "max_kwh_h": (50.0, "Variation horaire maximale plausible d'un compteur (kWh) ; au-delà, l'heure est ignorée"),
    "borne_on_w": (1000.0, "Puissance de la borne au-delà de laquelle une recharge est en cours (W)"),
    "borne_pause_min": (20.0, "Pause maximale à l'intérieur d'une même session de recharge (min)"),
}

# Valeurs datées insérées à l'init (INSERT OR IGNORE) : grilles du tarif D au 1er avril
PARAM_HISTORY = [
    ("prix_t1", "2025-04-01", 0.06905, "Tarif D 2025"),
    ("prix_t2", "2025-04-01", 0.10652, "Tarif D 2025"),
    ("prix_t1", "2026-04-01", 0.07065, "Tarif D 2026"),
    ("prix_t2", "2026-04-01", 0.11142, "Tarif D 2026"),
]

# Courbe COP du fabricant : Amana ASZ160241L + ASPT29B14A + TXV, fiche SS-ASZ16
# (données de chauffage étendues, débit nominal, 70 °F intérieur, puissance totale du système,
# régime établi : sans dégivrage). Paires (°F extérieur, COP). Remplaçable dans heatlog.ini, [catalogue].
COP_CURVE_F = [
    (-5, 1.43), (0, 1.71), (5, 1.98), (10, 2.24), (15, 2.50), (17, 2.60), (20, 2.67),
    (25, 2.80), (30, 2.98), (35, 3.23), (40, 3.54), (45, 3.87), (47, 4.00), (50, 4.17),
    (55, 4.43), (60, 4.68), (65, 4.94),
]


def parse_curve(txt):
    """« -5:1.43, 0:1.71, ... » (°F:COP) -> liste triée de (°C, COP)."""
    pts = []
    for item in txt.replace("\n", ",").split(","):
        if item.strip():
            f, c = item.split(":")
            pts.append((float(f), float(c)))
    return sorted(((f - 32) / 1.8, c) for f, c in pts)


def cop_catalogue(curve, t_c):
    """COP du catalogue à t_c °C, par interpolation linéaire ; bornée aux extrémités de la courbe."""
    if t_c is None or not curve:
        return None
    if t_c <= curve[0][0]:
        return curve[0][1]
    if t_c >= curve[-1][0]:
        return curve[-1][1]
    for (t0, c0), (t1, c1) in zip(curve, curve[1:]):
        if t0 <= t_c <= t1:
            return c0 + (c1 - c0) * (t_c - t0) / (t1 - t0)


SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS venstar_samples(
  ts INTEGER PRIMARY KEY,
  spacetemp REAL, heattemp REAL, cooltemp REAL, outdoor REAL, hum REAL,
  mode INTEGER, state INTEGER, activestage INTEGER, fanstate INTEGER,
  away INTEGER, schedulepart INTEGER
);

CREATE TABLE IF NOT EXISTS air_samples(
  ts INTEGER PRIMARY KEY,            -- epoch UTC
  t_in REAL, t_out REAL,             -- °C retour / alimentation
  p_tp REAL, p_f REAL,               -- W (valeur absolue)
  dp_filtre REAL, dp_statique REAL   -- Pa (optionnel, SDP810)
);

CREATE TABLE IF NOT EXISTS params(
  name TEXT NOT NULL, valid_from TEXT NOT NULL, value REAL NOT NULL, note TEXT,
  PRIMARY KEY (name, valid_from)
);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, type TEXT NOT NULL, note TEXT
);

CREATE TABLE IF NOT EXISTS hourly(
  ts INTEGER PRIMARY KEY, date TEXT NOT NULL,
  tp_kwh REAL, fournaise_kwh REAL, chauffeeau_kwh REAL, borne_kwh REAL,
  t_ext REAL, t_ext_min REAL, t_ext_max REAL,
  t_salon REAL, t_salon_min REAL, t_salon_max REAL,
  t_thermostat REAL, consigne REAL, t_ext_venstar REAL, hum REAL, n_venstar INTEGER
);
CREATE INDEX IF NOT EXISTS hourly_date ON hourly(date);

CREATE TABLE IF NOT EXISTS runtimes(
  date TEXT PRIMARY KEY, heat1 INTEGER, heat2 INTEGER, cool1 INTEGER, cool2 INTEGER,
  aux1 INTEGER, aux2 INTEGER, fc INTEGER, raw_ts INTEGER
);

CREATE TABLE IF NOT EXISTS daily(
  date TEXT PRIMARY KEY,
  hours INTEGER,
  tp_kwh REAL, fournaise_kwh REAL, chauffage_kwh REAL, chauffeeau_kwh REAL, borne_kwh REAL,
  t_ext_mean REAL, t_ext_min REAL, t_ext_max REAL, hdd REAL, t_ext_venstar_mean REAL,
  t_salon_mean REAL, t_salon_min REAL, t_salon_max REAL,
  t_thermostat_mean REAL, t_thermostat_min REAL, t_thermostat_max REAL,
  consigne_mean REAL, consigne_min REAL, consigne_max REAL,
  ecart_salon_consigne REAL, ecart_salon_thermostat REAL, hum_mean REAL,
  rt_heat1 INTEGER, rt_heat2 INTEGER, rt_aux1 INTEGER, rt_aux2 INTEGER,
  mode_auto TEXT, mode_manual TEXT, exclude INTEGER NOT NULL DEFAULT 0, note TEXT,
  updated_at TEXT
);
"""

# colonnes ajoutées en v2 (migration automatique)
HOURLY_V2 = {
    "q_kwh": "REAL", "e_air_kwh": "REAL", "min_hp": "REAL", "min_aux": "REAL",
    "min_hp_aux": "REAL", "min_fan": "REAL", "t_in": "REAL", "t_out": "REAL", "dt_hp": "REAL",
}
DAILY_V2 = {
    "q_kwh": "REAL", "q_hp_kwh": "REAL", "q_aux_kwh": "REAL", "e_hp_kwh": "REAL",
    "cop_systeme": "REAL", "cop_tp": "REAL",
    "min_hp": "REAL", "min_aux": "REAL", "min_hp_aux": "REAL", "min_fan": "REAL",
    "t_in_mean": "REAL", "dt_hp_mean": "REAL", "dt_aux_mean": "REAL", "cfm_hp_mean": "REAL", "cfm_fan_mean": "REAL",
    "blower_w_hp": "REAL", "blower_w_fan": "REAL", "dp_filtre_hp": "REAL", "dp_statique_hp": "REAL",
    "filtre_ratio": "REAL", "filtre_ratio_dp": "REAL", "air_coverage": "REAL",
}
# colonnes ajoutées en v3 : comparaison au catalogue du fabricant
HOURLY_V3 = {"cop_cat": "REAL"}
DAILY_V3 = {"cop_cat": "REAL", "cop_ratio": "REAL", "t_ext_hp": "REAL"}
# v5 : sessions de recharge de la borne
SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS borne_samples(
  ts INTEGER PRIMARY KEY,            -- epoch UTC
  p_w REAL,                          -- puissance (W, valeur absolue, pince jsy11)
  e_kwh REAL,                        -- compteur d'énergie de la pince (kWh)
  e_technove_kwh REAL,               -- compteur de la borne TechnoVE (optionnel)
  etat TEXT                          -- état de la borne TechnoVE (optionnel)
);
CREATE TABLE IF NOT EXISTS borne_sessions(
  debut INTEGER PRIMARY KEY,         -- epoch UTC du premier échantillon en recharge
  fin INTEGER,                       -- epoch UTC du dernier échantillon en recharge
  date TEXT NOT NULL,                -- journée locale du début
  duree_min REAL, kwh REAL, kwh_technove REAL, p_max_w REAL, p_moy_w REAL,
  kwh_plages_pointe REAL,            -- kWh pris de 6 h à 9 h et de 16 h à 20 h (plages du défi hivernal)
  prix_marginal_kwh REAL, cout_marginal REAL,   -- coût réel : kWh × prix du kWh de plus (taxes incl.)
  prix_moyen_kwh REAL, cout_moyen REAL,         -- au prix moyen de la journée
  note TEXT
);
CREATE INDEX IF NOT EXISTS borne_sessions_date ON borne_sessions(date);
"""
PLAGES_POINTE = ((6, 9), (16, 20))

# v4 : coûts
HOURLY_V4 = {"maison_kwh": "REAL", "cuisiniere_kwh": "REAL", "secheuse_kwh": "REAL"}
CHARGES = ("tp", "fournaise", "chauffeeau", "borne", "cuisiniere", "secheuse")
DAILY_V4 = {"maison_kwh": "REAL", "cuisiniere_kwh": "REAL", "secheuse_kwh": "REAL", "autres_kwh": "REAL",
            "kwh_t2": "REAL", "prix_moyen_kwh": "REAL", "cout_energie": "REAL", "cout_jour": "REAL",
            "cout_chauffage": "REAL", "cout_chauffage_marginal": "REAL", "cout_autres": "REAL",
            **{f"cout_{c}": "REAL" for c in CHARGES}}

VIEWS = """
DROP VIEW IF EXISTS daily_v;
CREATE VIEW daily_v AS
SELECT d.*,
  COALESCE(mode_manual, mode_auto) AS mode,
  CASE WHEN COALESCE(mode_manual, mode_auto)
            <> LAG(COALESCE(mode_manual, mode_auto)) OVER (ORDER BY date)
       THEN 1 ELSE 0 END AS transition,
  ROUND(chauffage_kwh / NULLIF(hdd, 0), 3) AS kwh_par_dj,
  ROUND(q_kwh / NULLIF(hdd, 0), 3) AS q_par_dj
FROM daily d;

DROP VIEW IF EXISTS monthly;
CREATE VIEW monthly AS
SELECT substr(date, 1, 7) AS mois, COUNT(*) AS jours,
  ROUND(SUM(chauffage_kwh), 1) AS total_kwh,
  ROUND(AVG(chauffage_kwh), 1) AS moy_kwh_jour,
  ROUND(MIN(chauffage_kwh), 1) AS min_kwh_jour,
  ROUND(MAX(chauffage_kwh), 1) AS max_kwh_jour,
  ROUND(SUM(tp_kwh), 1) AS tp_kwh, ROUND(SUM(fournaise_kwh), 1) AS fournaise_kwh,
  ROUND(SUM(q_kwh), 1) AS chaleur_kwh,
  ROUND(SUM(q_kwh) / NULLIF(SUM(chauffage_kwh), 0), 2) AS cop_systeme,
  ROUND(AVG(t_ext_mean), 1) AS t_ext_moy, MIN(t_ext_min) AS t_ext_min, MAX(t_ext_max) AS t_ext_max,
  ROUND(SUM(hdd), 0) AS degres_jours,
  ROUND(SUM(chauffage_kwh) / NULLIF(SUM(hdd), 0), 3) AS kwh_par_dj,
  ROUND(AVG(t_salon_mean), 1) AS t_salon_moy, MIN(t_salon_min) AS t_salon_min, MAX(t_salon_max) AS t_salon_max,
  ROUND(AVG(t_thermostat_mean), 1) AS t_thermostat_moy,
  ROUND(AVG(consigne_mean), 1) AS consigne_moy,
  ROUND(AVG(ecart_salon_consigne), 2) AS ecart_salon_consigne,
  ROUND(AVG(blower_w_hp), 0) AS ventilateur_w_moy,
  ROUND(AVG(cop_tp), 2) AS cop_tp_moy,
  ROUND(AVG(cop_ratio), 2) AS cop_ratio_moy
FROM daily_v WHERE exclude = 0
GROUP BY mois;

DROP VIEW IF EXISTS monthly_mode;
CREATE VIEW monthly_mode AS
SELECT substr(date, 1, 7) AS mois, mode, COUNT(*) AS jours,
  ROUND(SUM(chauffage_kwh), 1) AS total_kwh,
  ROUND(AVG(chauffage_kwh), 1) AS moy_kwh_jour,
  ROUND(SUM(q_kwh) / NULLIF(SUM(chauffage_kwh), 0), 2) AS cop_systeme,
  ROUND(AVG(t_ext_mean), 1) AS t_ext_moy,
  ROUND(SUM(hdd), 0) AS degres_jours,
  ROUND(SUM(chauffage_kwh) / NULLIF(SUM(hdd), 0), 3) AS kwh_par_dj
FROM daily_v WHERE exclude = 0 AND transition = 0
GROUP BY mois, mode;

DROP VIEW IF EXISTS cop_par_heure;
CREATE VIEW cop_par_heure AS
SELECT ts, date, t_ext, min_hp, min_aux, min_hp_aux, q_kwh,
  COALESCE(tp_kwh, 0) + COALESCE(fournaise_kwh, 0) AS e_kwh,
  ROUND(q_kwh / NULLIF(COALESCE(tp_kwh, 0) + COALESCE(fournaise_kwh, 0), 0), 2) AS cop,
  ROUND(cop_cat, 2) AS cop_cat,
  CASE WHEN min_hp > 0 AND COALESCE(min_aux, 0) = 0 AND COALESCE(min_hp_aux, 0) = 0
       THEN ROUND(q_kwh / NULLIF(e_air_kwh, 0) / NULLIF(cop_cat, 0), 2) END AS cop_ratio
FROM hourly WHERE q_kwh IS NOT NULL;
"""

METERS = [
    ("tp_kwh", "tp_neg", "tp_pos"),
    ("fournaise_kwh", "fournaise_neg", "fournaise_pos"),
    ("chauffeeau_kwh", "chauffeeau_neg", "chauffeeau_pos"),
    ("borne_kwh", "borne_neg", "borne_pos"),
    ("cuisiniere_kwh", "cuisiniere_neg", "cuisiniere_pos"),
    ("secheuse_kwh", "secheuse_neg", "secheuse_pos"),
    ("maison_kwh", "maison", "maison_neg"),   # compteur de la maison : énergie positive
]


# --------------------------------------------------------------------------- config / db

class Cfg:
    def __init__(self, path):
        c = configparser.ConfigParser()
        if not c.read(path):
            sys.exit(f"Config introuvable : {path}")
        g = c["general"]
        self.db = os.path.expanduser(g.get("db", "~/heatlog/heatlog.db"))
        self.tz = ZoneInfo(g.get("timezone", "America/Toronto"))
        self.hdd_base = g.getfloat("hdd_base", 18.0)
        self.log_file = os.path.expanduser(g.get("log_file", "~/heatlog/heatlog.log"))
        self.log_level = g.get("log_level", "INFO").upper()
        self.ha_url = c["ha"]["url"].rstrip("/")
        self.ha_token = c["ha"]["token"]
        self.ha_publish = c["ha"].getboolean("publish", True)
        v = c["venstar"]
        self.v_url = v["url"].rstrip("/")
        self.v_user = v.get("user", "")
        self.v_pass = v.get("password", "")
        self.v_day_end = v.getboolean("runtime_ts_is_day_end", True)
        self.v_source = v.get("source", "ha").strip()  # ha = échantillons via HA ; direct = API du thermostat
        self.ent = {k: val.strip() for k, val in c["entities"].items()}
        self.tp_min_kwh = c.getfloat("mode", "tp_min_kwh", fallback=0.5)
        self.heat_min_kwh = c.getfloat("mode", "heat_min_kwh", fallback=1.0)
        pts = c.get("catalogue", "points_f", fallback="").strip()
        self.cop_curve = parse_curve(pts) if pts else sorted(((f - 32) / 1.8, v) for f, v in COP_CURVE_F)


def db_connect(cfg):
    os.makedirs(os.path.dirname(cfg.db) or ".", exist_ok=True)
    con = sqlite3.connect(cfg.db, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def ensure_columns(con, table, cols):
    have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    for c, t in cols.items():
        if c not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {c} {t}")


def init_db(con):
    con.executescript(SCHEMA)
    ensure_columns(con, "hourly", HOURLY_V2)
    ensure_columns(con, "daily", DAILY_V2)
    ensure_columns(con, "hourly", HOURLY_V3)
    ensure_columns(con, "daily", DAILY_V3)
    ensure_columns(con, "hourly", HOURLY_V4)
    ensure_columns(con, "daily", DAILY_V4)
    con.executescript(SCHEMA_V5)
    con.executescript(VIEWS)
    for name, (val, note) in DEFAULT_PARAMS.items():
        con.execute("INSERT OR IGNORE INTO params (name, valid_from, value, note) VALUES (?, '2000-01-01', ?, ?)",
                    (name, val, note))
    for name, vf, val, note in PARAM_HISTORY:
        con.execute("INSERT OR IGNORE INTO params (name, valid_from, value, note) VALUES (?,?,?,?)",
                    (name, vf, val, note))
    con.commit()


class Params:
    """Paramètres en vigueur à une date donnée (le plus récent valid_from <= date)."""

    def __init__(self, con):
        self.rows = {}
        for r in con.execute("SELECT name, valid_from, value FROM params ORDER BY valid_from"):
            self.rows.setdefault(r["name"], []).append((r["valid_from"], r["value"]))

    def at(self, d):
        ds = d if isinstance(d, str) else d.isoformat()
        out = {}
        for name, hist in self.rows.items():
            v = None
            for vf, val in hist:
                if vf <= ds:
                    v = val
            out[name] = v
        return out


# --------------------------------------------------------------------------- HTTP

def venstar_get(cfg, path):
    log.debug("Venstar GET %s", path)
    handlers = []
    if cfg.v_user:
        pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        pm.add_password(None, cfg.v_url, cfg.v_user, cfg.v_pass)
        handlers += [urllib.request.HTTPDigestAuthHandler(pm), urllib.request.HTTPBasicAuthHandler(pm)]
    with urllib.request.build_opener(*handlers).open(cfg.v_url + path, timeout=10) as r:
        return json.loads(r.read().decode())


def ha_request(cfg, path, payload=None):
    log.debug("HA %s %s", "POST" if payload is not None else "GET", path)
    req = urllib.request.Request(
        cfg.ha_url + path,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {cfg.ha_token}", "Content-Type": "application/json"},
        method="GET" if payload is None else "POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


HA_ERRORS = []  # (entité, cause) accumulées pendant l'exécution ; poll en fait une synthèse


def _ha_fail(entity_id, cause):
    HA_ERRORS.append((entity_id, str(cause)))
    log.debug("HA %s : %s", entity_id, cause)


def ha_value(cfg, entity_id):
    if not entity_id:
        return None
    try:
        st = ha_request(cfg, f"/api/states/{entity_id}")["state"]
    except Exception as ex:
        _ha_fail(entity_id, ex)
        return None
    try:
        return float(st)
    except (TypeError, ValueError):
        _ha_fail(entity_id, f"état « {st} »")  # unavailable / unknown
        return None


def ha_stats(cfg, ids, start, end):
    """Statistiques horaires (mean/min/max/change) via l'API WebSocket de HA."""
    import websocket  # pip install websocket-client
    ws_url = cfg.ha_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
    ws = websocket.create_connection(ws_url, timeout=60)
    try:
        hello = json.loads(ws.recv())
        ws.send(json.dumps({"type": "auth", "access_token": cfg.ha_token}))
        r = json.loads(ws.recv())
        if r.get("type") != "auth_ok":
            raise RuntimeError(f"Authentification HA refusée : {r}")
        ws.send(json.dumps({
            "id": 1, "type": "recorder/statistics_during_period",
            "start_time": start.isoformat(), "end_time": end.isoformat(),
            "statistic_ids": ids, "period": "hour",
            "types": ["mean", "min", "max", "change"],
        }))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == 1:
                break
        if not r.get("success"):
            raise RuntimeError(f"Erreur statistiques HA ({ws_url}, HA {hello.get('ha_version')}) : {r.get('error')}")
        return r["result"]
    finally:
        ws.close()


def _stat_ts(v):
    if isinstance(v, (int, float)):
        return int(v / 1000) if v > 1e11 else int(v)
    return int(datetime.fromisoformat(v).timestamp())


# --------------------------------------------------------------------------- poll

HVAC_ACTION = {"idle": 0, "off": 0, "heating": 1, "cooling": 2, "fan": 0, "preheating": 1, "defrosting": 1}
HVAC_MODE = {"off": 0, "heat": 1, "cool": 2, "heat_cool": 3, "auto": 3}
STAGE = {"none": 0, "first_stage": 1, "second_stage": 2}


def ha_state(cfg, entity_id):
    if not entity_id:
        return None
    try:
        return ha_request(cfg, f"/api/states/{entity_id}")
    except Exception as ex:
        _ha_fail(entity_id, ex)
        return None


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def venstar_via_ha(cfg):
    """Mêmes champs que /query/info + outdoor, lus dans HA (intégration Venstar)."""
    e = cfg.ent
    cl = ha_state(cfg, e.get("venstar_climate"))
    if not cl:
        raise RuntimeError("HA injoignable")
    if cl.get("state") in (None, "unavailable", "unknown"):
        _ha_fail(e.get("venstar_climate"), f"état « {cl.get('state')} »")
        raise RuntimeError(f"{e.get('venstar_climate')} est « {cl.get('state')} » dans HA")
    a = cl.get("attributes", {})
    st = ha_state(cfg, e.get("venstar_stage"))
    return {
        "spacetemp": _f(a.get("current_temperature")),
        "heattemp": _f(a.get("temperature") if a.get("temperature") is not None else a.get("target_temp_low")),
        "cooltemp": _f(a.get("target_temp_high")),
        "hum": _f(a.get("current_humidity")),
        "mode": HVAC_MODE.get(cl.get("state")),
        "state": HVAC_ACTION.get(a.get("hvac_action")),
        "activestage": STAGE.get(st.get("state")) if st else None,
        "fanstate": None, "away": None, "schedulepart": None,
    }, ha_value(cfg, e.get("venstar_outdoor"))


def cmd_poll(cfg, con):
    ts = int(datetime.now(timezone.utc).timestamp())
    def direct():
        info = venstar_get(cfg, "/query/info")
        sensors = venstar_get(cfg, "/query/sensors").get("sensors", [])
        return info, next((s.get("temp") for s in sensors if s.get("name") == "Outdoor"), None)

    try:
        if cfg.v_source == "ha":
            try:
                info, outdoor = venstar_via_ha(cfg)
            except Exception as ex:
                log.info("Venstar via HA indisponible (%s) : lecture directe du thermostat", ex)
                info, outdoor = direct()
        else:
            info, outdoor = direct()
        con.execute(
            """INSERT OR REPLACE INTO venstar_samples
               (ts, spacetemp, heattemp, cooltemp, outdoor, hum, mode, state, activestage, fanstate, away, schedulepart)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ts, info.get("spacetemp"), info.get("heattemp"), info.get("cooltemp"), outdoor,
             info.get("hum"), info.get("mode"), info.get("state"), info.get("activestage"),
             info.get("fanstate"), info.get("away"), info.get("schedulepart")))
    except Exception as ex:
        log.warning("Échantillon Venstar : %s", ex)

    e = cfg.ent
    vals = {k: ha_value(cfg, e.get(k)) for k in ("t_entree", "t_sortie", "p_tp", "p_fournaise",
                                                  "dp_filtre", "dp_statique")}
    log.debug("poll air : %s", vals)
    expected = [k for k in vals if e.get(k)]
    missing = [k for k in expected if vals[k] is None]
    if HA_ERRORS and (missing or len(HA_ERRORS) > 1):
        causes = sorted({c for _, c in HA_ERRORS})
        log.warning("Échantillon : %d/%d valeurs air manquantes (%s) ; erreurs HA : %s",
                    len(missing), len(expected), ", ".join(missing) or "aucune",
                    " | ".join(f"{eid} → {c}" for eid, c in HA_ERRORS[:4])
                    if len(causes) > 1 else f"{len(HA_ERRORS)} × {causes[0]}")
    if e.get("p_borne") or e.get("e_borne"):
        pb, eb = ha_value(cfg, e.get("p_borne")), ha_value(cfg, e.get("e_borne"))
        et = ha_value(cfg, e.get("e_borne_technove"))
        st = ha_state(cfg, e.get("borne_etat")) if e.get("borne_etat") else None
        if pb is not None or eb is not None:
            con.execute("INSERT OR REPLACE INTO borne_samples (ts, p_w, e_kwh, e_technove_kwh, etat) VALUES (?,?,?,?,?)",
                        (ts, None if pb is None else abs(pb), eb, et, st.get("state") if st else None))
    if any(v is not None for v in vals.values()):
        ab = lambda x: None if x is None else abs(x)
        con.execute(
            "INSERT OR REPLACE INTO air_samples (ts, t_in, t_out, p_tp, p_f, dp_filtre, dp_statique) VALUES (?,?,?,?,?,?,?)",
            (ts, vals["t_entree"], vals["t_sortie"], ab(vals["p_tp"]), ab(vals["p_fournaise"]),
             vals["dp_filtre"], vals["dp_statique"]))
    con.commit()


def update_runtimes(cfg, con):
    data = venstar_get(cfg, "/query/runtimes").get("runtimes", [])
    for r in data:
        ts = r["ts"]
        if ts % 86400:
            continue  # journée en cours
        d = datetime.fromtimestamp(ts, timezone.utc).date()
        if cfg.v_day_end:
            d -= timedelta(days=1)
        con.execute(
            """INSERT OR REPLACE INTO runtimes (date, heat1, heat2, cool1, cool2, aux1, aux2, fc, raw_ts)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (d.isoformat(), r.get("heat1"), r.get("heat2"), r.get("cool1"), r.get("cool2"),
             r.get("aux1"), r.get("aux2"), r.get("fc"), ts))
    con.commit()


# --------------------------------------------------------------------------- calculs air

def classify(p, s):
    """Mode d'un échantillon d'après les puissances."""
    pf, ptp = s["p_f"] or 0.0, s["p_tp"] or 0.0
    aux = pf >= p["p_aux_w"]
    hp = ptp >= p["p_tp_on_w"]
    if aux and hp:
        return "hp_aux"
    if aux:
        return "aux"
    if hp:
        return "hp"
    if pf >= p["p_blower_on_w"]:
        return "fan"
    return "off"


def air_samples_for(cfg, con, start, end):
    """Échantillons enrichis : mode, durée attribuée, chaleur (W), énergie électrique."""
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM air_samples WHERE ts >= ? AND ts < ? ORDER BY ts",
        (int(start.timestamp()), int(end.timestamp())))]
    params = Params(con)
    out, run_mode, run_start = [], None, None
    for i, s in enumerate(rows):
        d = datetime.fromtimestamp(s["ts"], cfg.tz).date()
        p = params.at(d)
        nxt = rows[i + 1]["ts"] if i + 1 < len(rows) else s["ts"] + 60
        dt_s = min(nxt - s["ts"], p["max_gap_s"])
        mode = classify(p, s)
        if mode != run_mode:
            run_mode, run_start = mode, s["ts"]
        cfm = {"hp": p["cfm_hp"], "aux": p["cfm_aux"], "hp_aux": p["cfm_hp_aux"],
               "fan": p["cfm_fan"]}.get(mode, 0.0)
        if mode in ("hp", "fan") and p.get("cfm_from_power") and s["p_f"]:
            # circuit fournaise = ventilateur seul : débit tiré de la courbe P = Pref × (Q/Qref)^n
            q = p["blower_ref_cfm"] * (s["p_f"] / p["blower_ref_w"]) ** (1.0 / p["blower_exp"])
            cfm = min(max(q, p["cfm_min"]), p["cfm_max"])
        s["cfm"] = cfm
        q_w = None
        if s["t_in"] is not None and s["t_out"] is not None:
            dT = s["t_out"] - s["t_in"] - p["dt_offset"]
            s["dT"] = dT
            q_w = p["rho_cp"] * cfm * CFM_TO_M3S * dT if mode != "off" else 0.0
        else:
            s["dT"] = None
        s.update(mode=mode, dt_s=dt_s, q_w=q_w, settled=(s["ts"] - run_start) >= p["blower_settle_s"],
                 e_w=(s["p_tp"] or 0.0) + (s["p_f"] or 0.0), local_date=d.isoformat())
        out.append(s)
    return out


def hourly_air(samples):
    """Agrégats horaires des échantillons air."""
    H = {}
    for s in samples:
        h = H.setdefault((s["ts"] // 3600) * 3600, {"q": 0.0, "e": 0.0, "n_q": 0, "t_in": [], "t_out": [],
                                                    "dt_hp": [], "min": {}})
        if s["q_w"] is not None:
            h["q"] += s["q_w"] * s["dt_s"] / 3.6e6
            h["n_q"] += 1
        h["e"] += s["e_w"] * s["dt_s"] / 3.6e6
        h["min"][s["mode"]] = h["min"].get(s["mode"], 0.0) + s["dt_s"] / 60
        if s["t_in"] is not None:
            h["t_in"].append(s["t_in"])
        if s["t_out"] is not None:
            h["t_out"].append(s["t_out"])
        if s["mode"] == "hp" and s["settled"] and s["dT"] is not None:
            h["dt_hp"].append(s["dT"])
    return H


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _r(x, n=2):
    return None if x is None else round(x, n)


# --------------------------------------------------------------------------- agrégation

def day_bounds(cfg, d):
    start = datetime(d.year, d.month, d.day, tzinfo=cfg.tz)
    nd = d + timedelta(days=1)
    return start, datetime(nd.year, nd.month, nd.day, tzinfo=cfg.tz)


def build_hourly(cfg, con, d0, d1):
    start, _ = day_bounds(cfg, d0)
    _, end = day_bounds(cfg, d1)
    e = cfg.ent
    ids = [e[k] for _, kn, kp in METERS for k in (kn, kp) if e.get(k)] + [e["t_ext"], e["t_salon"]]
    stats = ha_stats(cfg, ids, start, end)
    hours = {}

    def row(ts):
        if ts not in hours:
            hours[ts] = {"ts": ts, "date": datetime.fromtimestamp(ts, cfg.tz).date().isoformat()}
        return hours[ts]

    max_h = Params(con).at(d1)["max_kwh_h"] or 50.0
    for col, kn, kp in METERS:
        for k, sign in ((kn, 1), (kp, -1)):
            sid = e.get(k)
            for s in stats.get(sid, []) if sid else []:
                if s.get("change") is None:
                    continue
                if abs(s["change"]) > max_h:
                    # saut du compteur (remise à zéro ou valeur aberrante) : l'heure est ignorée
                    log.warning("%s : variation aberrante de %.1f kWh à %s, heure ignorée", sid, s["change"],
                                datetime.fromtimestamp(_stat_ts(s["start"]), cfg.tz).strftime("%Y-%m-%d %H:%M"))
                    continue
                h = row(_stat_ts(s["start"]))
                h[col] = (h.get(col) or 0.0) + sign * s["change"]
    for col, sid in (("t_ext", e["t_ext"]), ("t_salon", e["t_salon"])):
        for s in stats.get(sid, []):
            h = row(_stat_ts(s["start"]))
            h[col], h[col + "_min"], h[col + "_max"] = s.get("mean"), s.get("min"), s.get("max")

    s_ts, e_ts = int(start.timestamp()), int(end.timestamp())
    for v in con.execute(
            """SELECT (ts / 3600) * 3600 AS h, AVG(spacetemp) t, AVG(heattemp) c, AVG(outdoor) o,
                      AVG(hum) hu, COUNT(*) n FROM venstar_samples WHERE ts >= ? AND ts < ? GROUP BY h""",
            (s_ts, e_ts)):
        row(v["h"]).update(t_thermostat=v["t"], consigne=v["c"], t_ext_venstar=v["o"], hum=v["hu"],
                           n_venstar=v["n"])

    for ts, a in hourly_air(air_samples_for(cfg, con, start, end)).items():
        h = row(ts)
        h.update(q_kwh=a["q"] if a["n_q"] else None, e_air_kwh=a["e"],
                 min_hp=a["min"].get("hp", 0.0), min_aux=a["min"].get("aux", 0.0),
                 min_hp_aux=a["min"].get("hp_aux", 0.0), min_fan=a["min"].get("fan", 0.0),
                 t_in=_mean(a["t_in"]), t_out=_mean(a["t_out"]), dt_hp=_mean(a["dt_hp"]))

    for h in hours.values():
        t = h.get("t_ext") if h.get("t_ext") is not None else h.get("t_ext_venstar")
        h["cop_cat"] = cop_catalogue(cfg.cop_curve, t)

    cols = ["ts", "date", "tp_kwh", "fournaise_kwh", "chauffeeau_kwh", "borne_kwh",
            "t_ext", "t_ext_min", "t_ext_max", "t_salon", "t_salon_min", "t_salon_max",
            "t_thermostat", "consigne", "t_ext_venstar", "hum", "n_venstar"] + list(HOURLY_V2) + list(HOURLY_V3) \
        + list(HOURLY_V4)
    con.executemany(
        f"INSERT OR REPLACE INTO hourly ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        [tuple(h.get(c) for c in cols) for h in hours.values()])
    con.commit()


def filter_ratios(con, ds, p, blower_w, dp):
    """Ratio ventilateur (et ΔP) par rapport à la référence prise après le dernier changement de filtre."""
    ev = con.execute("SELECT date FROM events WHERE type = 'filtre' AND date <= ? ORDER BY date DESC LIMIT 1",
                     (ds,)).fetchone()
    if not ev:
        return None, None
    d0 = date.fromisoformat(ev["date"])
    n = int(p["filtre_baseline_jours"])
    base = con.execute(
        "SELECT AVG(blower_w_hp) bw, AVG(dp_filtre_hp) dp, COUNT(blower_w_hp) n FROM daily "
        "WHERE date > ? AND date <= ? AND exclude = 0",
        (d0.isoformat(), (d0 + timedelta(days=n)).isoformat())).fetchone()
    if not base or base["n"] < n or ds <= (d0 + timedelta(days=n)).isoformat():
        return None, None
    r1 = _r(blower_w / base["bw"], 3) if blower_w and base["bw"] else None
    r2 = _r(dp / base["dp"], 3) if dp and base["dp"] else None
    return r1, r2


def cout_energie(p, kwh, jours=1):
    """Coût de l'énergie au tarif D, taxes incluses, sans les frais d'accès."""
    if kwh is None:
        return None
    t1 = min(kwh, p["seuil_t1_kwh"] * jours)
    return (t1 * p["prix_t1"] + max(0.0, kwh - t1) * p["prix_t2"]) * (1 + p["taxes"])


def couts_jour(p, kwh):
    """Coûts d'une journée. Chaque charge paie le prix moyen du kWh de la journée (la somme des charges
    et des « autres » redonne exactement le coût de l'énergie) ; le coût marginal du chauffage est
    ce que la journée aurait coûté de moins sans lui."""
    m = kwh.get("maison")
    if not m:
        return {}
    ce = cout_energie(p, m)
    pm = ce / m
    mesure = sum(kwh.get(c) or 0.0 for c in CHARGES)
    autres = max(0.0, m - mesure)
    chauffage = (kwh.get("tp") or 0.0) + (kwh.get("fournaise") or 0.0)
    out = {"autres_kwh": _r(autres, 3), "kwh_t2": _r(max(0.0, m - p["seuil_t1_kwh"]), 3),
           "prix_moyen_kwh": _r(pm, 4), "cout_energie": _r(ce),
           "cout_jour": _r(ce + p["frais_acces_jour"] * (1 + p["taxes"])),
           "cout_chauffage": _r(chauffage * pm),
           "cout_chauffage_marginal": _r(ce - cout_energie(p, max(0.0, m - chauffage))),
           "cout_autres": _r(autres * pm)}
    for c in CHARGES:
        out[f"cout_{c}"] = _r(kwh[c] * pm) if kwh.get(c) is not None else None
    return out


def build_daily(cfg, con, d):
    ds = d.isoformat()
    H = [dict(r) for r in con.execute("SELECT * FROM hourly WHERE date = ? ORDER BY ts", (ds,))]
    if not H:
        log.warning("%s : aucune donnée horaire", ds)
        return None
    p = Params(con).at(d)

    def tot(col, nd=3):
        xs = [h[col] for h in H if h.get(col) is not None]
        return round(sum(xs), nd) if xs else None

    def agg(col, mn=None, mx=None):
        xs = [h[col] for h in H if h.get(col) is not None]
        lo = [h[mn] for h in H if mn and h.get(mn) is not None] or xs
        hi = [h[mx] for h in H if mx and h.get(mx) is not None] or xs
        return (_r(_mean(xs)), _r(min(lo)) if lo else None, _r(max(hi)) if hi else None)

    tp, fo = tot("tp_kwh"), tot("fournaise_kwh")
    kwh = {"tp": tp, "fournaise": fo, "chauffeeau": tot("chauffeeau_kwh"), "borne": tot("borne_kwh"),
           "cuisiniere": tot("cuisiniere_kwh"), "secheuse": tot("secheuse_kwh"), "maison": tot("maison_kwh")}
    chauffage = round((tp or 0) + (fo or 0), 3)
    t_ext = agg("t_ext", "t_ext_min", "t_ext_max")
    t_sal = agg("t_salon", "t_salon_min", "t_salon_max")
    s, e = day_bounds(cfg, d)
    v = con.execute("SELECT MIN(spacetemp), MAX(spacetemp), MIN(heattemp), MAX(heattemp) FROM venstar_samples "
                    "WHERE ts >= ? AND ts < ?", (int(s.timestamp()), int(e.timestamp()))).fetchone()
    t_th = (_r(_mean([h["t_thermostat"] for h in H])), v[0], v[1])
    cons = (_r(_mean([h["consigne"] for h in H])), v[2], v[3])
    hdd_h = [max(0.0, cfg.hdd_base - h["t_ext"]) for h in H if h.get("t_ext") is not None]
    hdd = round(sum(hdd_h) / len(hdd_h), 2) if hdd_h else None
    ecart_c = _mean([h["t_salon"] - h["consigne"] for h in H
                     if h.get("t_salon") is not None and h.get("consigne") is not None])
    ecart_t = _mean([h["t_salon"] - h["t_thermostat"] for h in H
                     if h.get("t_salon") is not None and h.get("t_thermostat") is not None])
    rt = con.execute("SELECT * FROM runtimes WHERE date = ?", (ds,)).fetchone()
    rt = dict(rt) if rt else {}

    # --- air : chaleur livrée, COP, ventilateur, filtre
    S = air_samples_for(cfg, con, s, e)
    q_mode = {}
    e_hp = 0.0
    for x in S:
        if x["q_w"] is not None:
            q_mode[x["mode"]] = q_mode.get(x["mode"], 0.0) + x["q_w"] * x["dt_s"] / 3.6e6
        if x["mode"] == "hp":
            e_hp += x["e_w"] * x["dt_s"] / 3.6e6
    q = sum(q_mode.values()) if S else None
    # COP thermopompe par heures complètes sans appoint : inclut la chaleur livrée après l'arrêt
    # du compresseur (ventilateur, inertie du serpentin et des sondes), ignorée par le classement à la minute
    hp_hours = [h for h in H if (h.get("min_hp") or 0) > 0 and not (h.get("min_aux") or 0)
                and not (h.get("min_hp_aux") or 0) and h.get("q_kwh") is not None and h.get("e_air_kwh")]
    q_hp_h = sum(h["q_kwh"] for h in hp_hours)
    e_hp_h = sum(h["e_air_kwh"] for h in hp_hours)
    cop_tp = _r(q_hp_h / e_hp_h) if e_hp_h > 0.5 else None
    # COP attendu du catalogue sur les mêmes heures : électricité attendue = Σ q_h / COP_cat(t_ext_h),
    # donc COP attendu = Σ q_h / Σ (q_h / COP_cat). Pondère naturellement vers les heures où la TP travaille.
    cat_h = [h for h in hp_hours if h.get("cop_cat") and h["q_kwh"] > 0]
    q_cat = sum(h["q_kwh"] for h in cat_h)
    e_cat = sum(h["q_kwh"] / h["cop_cat"] for h in cat_h)
    cop_cat = _r(q_cat / e_cat) if cop_tp is not None and e_cat > 0 else None
    cop_ratio = _r(cop_tp / cop_cat, 3) if cop_cat else None
    t_ext_hp = _r(sum(h["q_kwh"] * (h["t_ext"] if h.get("t_ext") is not None else h["t_ext_venstar"])
                      for h in cat_h if h.get("t_ext") is not None or h.get("t_ext_venstar") is not None)
                  / q_cat, 1) if cop_cat and q_cat else None
    mins = {m: sum(x["dt_s"] for x in S if x["mode"] == m) / 60 for m in ("hp", "aux", "hp_aux", "fan")}
    blower_hp = _median([x["p_f"] for x in S if x["mode"] == "hp" and x["settled"]])
    blower_fan = _median([x["p_f"] for x in S if x["mode"] == "fan" and x["settled"]])
    dp_f = _median([x["dp_filtre"] for x in S if x["mode"] == "hp" and x["settled"]])
    dp_s = _median([x["dp_statique"] for x in S if x["mode"] == "hp" and x["settled"]])
    coverage = sum(x["dt_s"] for x in S) / (e - s).total_seconds() if S else 0.0
    fr, frdp = filter_ratios(con, ds, p, blower_hp, dp_f)

    if chauffage < cfg.heat_min_kwh:
        mode = "aucun"
    elif (tp or 0) < cfg.tp_min_kwh:
        mode = "fournaise"
    else:
        mode = "hybride"

    rec = {
        "date": ds, "hours": sum(1 for h in H if h.get("tp_kwh") is not None or h.get("fournaise_kwh") is not None),
        "tp_kwh": tp, "fournaise_kwh": fo, "chauffage_kwh": chauffage,
        "chauffeeau_kwh": tot("chauffeeau_kwh"), "borne_kwh": tot("borne_kwh"),
        "t_ext_mean": t_ext[0], "t_ext_min": t_ext[1], "t_ext_max": t_ext[2], "hdd": hdd,
        "t_ext_venstar_mean": _r(_mean([h["t_ext_venstar"] for h in H])),
        "t_salon_mean": t_sal[0], "t_salon_min": t_sal[1], "t_salon_max": t_sal[2],
        "t_thermostat_mean": t_th[0], "t_thermostat_min": t_th[1], "t_thermostat_max": t_th[2],
        "consigne_mean": cons[0], "consigne_min": cons[1], "consigne_max": cons[2],
        "ecart_salon_consigne": _r(ecart_c), "ecart_salon_thermostat": _r(ecart_t),
        "hum_mean": _r(_mean([h["hum"] for h in H]), 1),
        "rt_heat1": rt.get("heat1"), "rt_heat2": rt.get("heat2"), "rt_aux1": rt.get("aux1"), "rt_aux2": rt.get("aux2"),
        "mode_auto": mode, "updated_at": datetime.now(cfg.tz).isoformat(timespec="seconds"),
        "q_kwh": _r(q, 3), "q_hp_kwh": _r(q_mode.get("hp"), 3),
        "q_aux_kwh": _r((q_mode.get("aux") or 0) + (q_mode.get("hp_aux") or 0), 3) if S else None,
        "e_hp_kwh": _r(e_hp, 3) if S else None,
        "cop_systeme": _r(q / chauffage) if q is not None and chauffage > 0 and coverage > 0.9 else None,
        "cop_tp": cop_tp, "cop_cat": cop_cat, "cop_ratio": cop_ratio, "t_ext_hp": t_ext_hp,
        "min_hp": _r(mins["hp"], 1) if S else None, "min_aux": _r(mins["aux"], 1) if S else None,
        "min_hp_aux": _r(mins["hp_aux"], 1) if S else None, "min_fan": _r(mins["fan"], 1) if S else None,
        "t_in_mean": _r(_mean([x["t_in"] for x in S])),
        "dt_hp_mean": _r(_mean([x["dT"] for x in S if x["mode"] == "hp" and x["settled"]])),
        "cfm_hp_mean": _r(_mean([x["cfm"] for x in S if x["mode"] == "hp" and x["settled"]]), 0),
        "cfm_fan_mean": _r(_mean([x["cfm"] for x in S if x["mode"] == "fan" and x["settled"]]), 0),
        "dt_aux_mean": _r(_mean([x["dT"] for x in S if x["mode"] == "aux" and x["settled"]])),
        "blower_w_hp": _r(blower_hp, 1), "blower_w_fan": _r(blower_fan, 1),
        "dp_filtre_hp": _r(dp_f, 1), "dp_statique_hp": _r(dp_s, 1),
        "filtre_ratio": fr, "filtre_ratio_dp": frdp, "air_coverage": _r(coverage, 3),
        "maison_kwh": kwh["maison"], "cuisiniere_kwh": kwh["cuisiniere"], "secheuse_kwh": kwh["secheuse"],
        **{k: None for k in DAILY_V4 if k not in ("maison_kwh", "cuisiniere_kwh", "secheuse_kwh")},
    }
    rec.update(couts_jour(p, kwh))
    cols = list(rec)
    upd = ",".join(f"{c}=excluded.{c}" for c in cols if c != "date")
    con.execute(f"INSERT INTO daily ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                f"ON CONFLICT(date) DO UPDATE SET {upd}", tuple(rec.values()))
    con.commit()
    log.info(f"{ds} : {mode:9s} élec {chauffage:6.2f} kWh (TP {tp or 0:.2f} / F {fo or 0:.2f}), "
          f"chaleur {rec['q_kwh']} kWh, COP sys {rec['cop_systeme']} / TP {rec['cop_tp']} "
          f"(catalogue {cop_cat} à {t_ext_hp} °C, ratio {cop_ratio}), "
          f"ext {t_ext[0]} °C, ventilateur {rec['blower_w_hp']} W, filtre {fr}, "
          f"maison {kwh['maison']} kWh, coût {rec['cout_jour']} $ (chauffage {rec['cout_chauffage']} $)")
    return rec

def build_borne_sessions(cfg, con, d0, d1):
    """Détecte les sessions de recharge dans borne_samples (de la veille de d0 jusqu'à la fin de d1),
    calcule leur énergie (compteur de la pince, sinon intégration de la puissance) et leur coût.
    Une session encore en cours (dernier échantillon en recharge trop récent) est laissée pour plus tard."""
    start, _ = day_bounds(cfg, d0 - timedelta(days=1))
    _, end = day_bounds(cfg, d1 + timedelta(days=1))   # une recharge de nuit déborde après minuit
    rows = [dict(r) for r in con.execute("SELECT * FROM borne_samples WHERE ts >= ? AND ts < ? ORDER BY ts",
                                         (int(start.timestamp()), int(end.timestamp())))]
    if not rows:
        return 0
    p = Params(con).at(d1)
    on_w, pause = p["borne_on_w"] or 1000.0, (p["borne_pause_min"] or 20.0) * 60
    now = int(datetime.now(timezone.utc).timestamp())
    sessions, cur = [], None
    for i, r in enumerate(rows):
        if (r["p_w"] or 0.0) >= on_w:
            if cur and r["ts"] - cur["last"] > pause:
                sessions.append(cur)
                cur = None
            if not cur:
                cur = {"first_i": i, "first": r["ts"], "last": r["ts"], "last_i": i}
            cur["last"], cur["last_i"] = r["ts"], i
    if cur:
        sessions.append(cur)
    n = 0
    for sx in sessions:
        if datetime.fromtimestamp(sx["first"], cfg.tz).date() > d1:
            continue                                   # commencée après la période traitée
        if now - sx["last"] < pause:
            log.info("Session de recharge en cours depuis %s : calcul remis",
                     datetime.fromtimestamp(sx["first"], cfg.tz).isoformat(timespec="minutes"))
            continue
        i0, i1 = sx["first_i"], sx["last_i"]
        before = rows[i0 - 1] if i0 > 0 else rows[i0]
        after = rows[i1 + 1] if i1 + 1 < len(rows) else rows[i1]
        kwh = None
        if before["e_kwh"] is not None and after["e_kwh"] is not None and after["e_kwh"] >= before["e_kwh"]:
            kwh = after["e_kwh"] - before["e_kwh"]
        kwh_tv = None
        if before["e_technove_kwh"] is not None and after["e_technove_kwh"] is not None:
            kwh_tv = after["e_technove_kwh"] - before["e_technove_kwh"]
        integ, pointe, pw = 0.0, 0.0, []
        for j in range(max(i0 - 1, 0), i1 + 1):
            a, b = rows[j], rows[j + 1] if j + 1 < len(rows) else rows[j]
            dt = min(b["ts"] - a["ts"], pause) / 3600
            w = a["p_w"] or 0.0
            integ += w * dt / 1000
            if w >= on_w:
                pw.append(w)
            h = datetime.fromtimestamp(a["ts"], cfg.tz).hour
            if any(h0 <= h < h1 for h0, h1 in PLAGES_POINTE):
                pointe += w * dt / 1000
        if kwh is None:
            kwh = integ
        elif integ > 0:
            pointe *= kwh / integ          # répartit l'énergie mesurée au compteur selon le profil de puissance
        d = datetime.fromtimestamp(sx["first"], cfg.tz).date()
        con.execute(
            """INSERT INTO borne_sessions (debut, fin, date, duree_min, kwh, kwh_technove, p_max_w, p_moy_w, kwh_plages_pointe)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(debut) DO UPDATE SET fin=excluded.fin, date=excluded.date, duree_min=excluded.duree_min,
                 kwh=excluded.kwh, kwh_technove=excluded.kwh_technove, p_max_w=excluded.p_max_w,
                 p_moy_w=excluded.p_moy_w, kwh_plages_pointe=excluded.kwh_plages_pointe""",
            (sx["first"], sx["last"], d.isoformat(), _r((sx["last"] - sx["first"]) / 60 + 1, 1), _r(kwh, 3),
             _r(kwh_tv, 3), _r(max(pw), 0) if pw else None, _r(sum(pw) / len(pw), 0) if pw else None, _r(pointe, 3)))
        n += 1
    con.commit()
    return n


def cout_borne_sessions(cfg, con, d0, d1):
    """Coût des sessions commencées entre d0 et d1 : prix marginal de la période de facturation
    (2e tranche dès que le seuil cumulé est dépassé) et prix moyen de la journée, taxes incluses."""
    for r in con.execute("SELECT debut, date, kwh FROM borne_sessions WHERE date >= ? AND date <= ?",
                         (d0.isoformat(), d1.isoformat())).fetchall():
        d = date.fromisoformat(r["date"])
        p = Params(con).at(d)
        per = couts_periode(cfg, con, d)
        pm = per["prix_marginal_kwh"] if per else p["prix_t2"] * (1 + p["taxes"])
        jr = con.execute("SELECT prix_moyen_kwh FROM daily WHERE date = ?", (r["date"],)).fetchone()
        pmoy = jr["prix_moyen_kwh"] if jr and jr["prix_moyen_kwh"] else None
        con.execute("""UPDATE borne_sessions SET prix_marginal_kwh = ?, cout_marginal = ?,
                       prix_moyen_kwh = ?, cout_moyen = ? WHERE debut = ?""",
                    (_r(pm, 4), _r((r["kwh"] or 0) * pm), pmoy, _r((r["kwh"] or 0) * pmoy) if pmoy else None, r["debut"]))
    con.commit()


def borne_annee(con, annee):
    r = con.execute("""SELECT COUNT(*) n, SUM(kwh) kwh, SUM(cout_marginal) cm, SUM(cout_moyen) cmoy,
                              SUM(kwh_plages_pointe) kp FROM borne_sessions WHERE substr(date, 1, 4) = ?""",
                    (str(annee),)).fetchone()
    return {"annee": annee, "sessions": r["n"], "kwh": _r(r["kwh"] or 0, 1), "cout_marginal": _r(r["cm"] or 0),
            "cout_moyen": _r(r["cmoy"] or 0), "kwh_plages_pointe": _r(r["kp"] or 0, 1),
            "prix_kwh": _r((r["cm"] or 0) / r["kwh"], 4) if r["kwh"] else None}


def debut_periode(cfg, con, d):
    """Début de la période de facturation contenant d : dernier événement « facture ».
    Si l'entité HA du jour de période est configurée, l'événement est créé automatiquement."""
    eid = cfg.ent.get("hq_jour_periode")
    if eid and d == datetime.now(cfg.tz).date() - timedelta(days=1):
        n = ha_value(cfg, eid)
        if n:
            dd = datetime.now(cfg.tz).date() - timedelta(days=int(n) - 1)
            proche = con.execute("SELECT 1 FROM events WHERE type = 'facture' AND date BETWEEN ? AND ?",
                                 ((dd - timedelta(days=3)).isoformat(), (dd + timedelta(days=3)).isoformat())).fetchone()
            if not proche:
                con.execute("INSERT INTO events (date, type, note) VALUES (?, 'facture', 'auto (Hydro-Québec)')",
                            (dd.isoformat(),))
                con.commit()
    ev = con.execute("SELECT date FROM events WHERE type = 'facture' AND date <= ? ORDER BY date DESC LIMIT 1",
                     (d.isoformat(),)).fetchone()
    return date.fromisoformat(ev["date"]) if ev else None


def couts_periode(cfg, con, d):
    """Coût de la période de facturation jusqu'à d inclusivement, avec la 1re tranche cumulée
    (seuil × jours) comme sur la facture. Les charges paient le prix moyen de la période."""
    d0 = debut_periode(cfg, con, d)
    if not d0:
        return None
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM daily WHERE date >= ? AND date <= ? AND maison_kwh IS NOT NULL",
        (d0.isoformat(), d.isoformat()))]
    if not rows:
        return None
    p = Params(con).at(d)
    jours = (d - d0).days + 1
    m = sum(r["maison_kwh"] for r in rows)
    ce = cout_energie(p, m, jours)
    pm = ce / m if m else 0.0
    out = {"debut": d0.isoformat(), "jours": jours, "jours_mesures": len(rows), "kwh": _r(m, 1),
           "kwh_t1_disponible": _r(p["seuil_t1_kwh"] * jours, 0), "prix_moyen_kwh": _r(pm, 4),
           "cout_energie": _r(ce), "cout_total": _r(ce + jours * p["frais_acces_jour"] * (1 + p["taxes"]))}
    for c in CHARGES + ("autres",):
        k = sum(r[f"{c}_kwh"] or 0.0 for r in rows)
        out[f"{c}_kwh"], out[f"cout_{c}"] = _r(k, 1), _r(k * pm)
    out["cout_chauffage"] = _r((out["tp_kwh"] + out["fournaise_kwh"]) * pm)
    tx = 1 + p["taxes"]
    out["kwh_au_dela_seuil"] = _r(m - p["seuil_t1_kwh"] * jours, 1)   # négatif = marge restante en 1re tranche
    out["prix_marginal_kwh"] = _r((p["prix_t2"] if m > p["seuil_t1_kwh"] * jours else p["prix_t1"]) * tx, 4)
    # série cumulative jour par jour depuis le début de la période (seuil cumulé, comme sur la facture)
    serie, cum = [], 0.0
    for r in rows:
        cum += r["maison_kwh"]
        j = (date.fromisoformat(r["date"]) - d0).days + 1
        seuil = p["seuil_t1_kwh"] * j
        serie.append({"date": r["date"], "kwh": _r(cum, 1), "seuil": _r(seuil, 0),
                      "t1": _r(min(cum, seuil) * p["prix_t1"] * tx),
                      "t2": _r(max(0.0, cum - seuil) * p["prix_t2"] * tx),
                      "acces": _r(j * p["frais_acces_jour"] * tx)})
    out["serie"] = serie
    out["cout_chauffage_marginal"] = _r(ce - cout_energie(p, max(0.0, m - out["tp_kwh"] - out["fournaise_kwh"]), jours))
    return out


SERIE_COUTS = {"cout_tp": "tp", "cout_fournaise": "fournaise", "cout_chauffeeau": "chauffeeau",
               "cout_borne": "borne", "cout_cuisiniere": "cuisiniere", "cout_secheuse": "secheuse",
               "cout_autres": "autres", "cout_jour": "jour", "maison_kwh": "kwh", "prix_moyen_kwh": "prix"}


def serie_couts(con, n=60):
    """Série compacte (clés courtes) pour sensor.heatlog_cout_jour."""
    rows = con.execute("SELECT * FROM daily WHERE maison_kwh IS NOT NULL ORDER BY date DESC LIMIT ?",
                       (n,)).fetchall()
    return [dict({"date": r["date"]}, **{v: r[k] for k, v in SERIE_COUTS.items()}) for r in reversed(rows)]


SERIE_CHAMPS = ("date", "cop_systeme", "cop_tp", "cop_cat", "cop_ratio", "t_ext_hp", "t_ext_mean",
                "q_kwh", "chauffage_kwh", "blower_w_hp", "filtre_ratio")

def serie_jours(con, n=60):
    """Les n dernières journées (hors jours exclus), en ordre chronologique."""
    cur = con.execute("SELECT * FROM daily ORDER BY date DESC LIMIT ?", (n,))
    cols = [c[0] for c in cur.description]
    out = []
    for row in cur.fetchall():
        r = dict(zip(cols, row))
        if r.get("exclude"):
            continue
        out.append({k: r.get(k) for k in SERIE_CHAMPS})
    return list(reversed(out))

def publish(cfg, con, rec):
    """Expose les résultats de la journée comme entités HA (sensor.heatlog_*)."""
    if not cfg.ha_publish or not rec:
        return
    p = Params(con).at(rec["date"])
    attrs = {"date": rec["date"], "source": "heatlog"}
    items = [
        ("cop_systeme", rec["cop_systeme"], None, "COP système (hier)"),
        ("cop_tp", rec["cop_tp"], None, "COP thermopompe (hier)"),
        ("cop_catalogue", rec["cop_cat"], None, "COP catalogue attendu (hier)"),
        ("cop_ratio", rec["cop_ratio"], None, "COP mesuré / catalogue (hier)"),
        ("chaleur_livree", rec["q_kwh"], "kWh", "Chaleur livrée (hier)"),
        ("chauffage_elec", rec["chauffage_kwh"], "kWh", "Électricité chauffage (hier)"),
        ("ventilateur_w", rec["blower_w_hp"], "W", "Puissance ventilateur en thermopompe (hier)"),
        ("filtre_ratio", rec["filtre_ratio"], None, "Encrassement filtre (ratio)"),
        ("filtre_alerte", "on" if (rec["filtre_ratio"] or 0) >= p["filtre_seuil"] else "off", None,
         "Filtre à changer"),
    ]
    if rec["dp_filtre_hp"] is not None:
        items.append(("filtre_dp", rec["dp_filtre_hp"], "Pa", "ΔP filtre (hier)"))
    per = couts_periode(cfg, con, date.fromisoformat(rec["date"]))
    if rec.get("cout_jour") is not None:
        items += [
            ("cout_jour", rec["cout_jour"], "CAD", "Coût électricité (hier)"),
            ("cout_chauffage", rec["cout_chauffage"], "CAD", "Coût chauffage (hier)"),
            ("prix_moyen_kwh", rec["prix_moyen_kwh"], "CAD/kWh", "Prix moyen du kWh (hier)"),
            ("maison_kwh", rec["maison_kwh"], "kWh", "Consommation maison (hier)"),
        ]
    if per:
        items += [
            ("cout_periode", per["cout_total"], "CAD", "Coût période de facturation (estimé)"),
            ("cout_chauffage_periode", per["cout_chauffage"], "CAD", "Coût chauffage, période"),
            ("kwh_au_dela_seuil", per["kwh_au_dela_seuil"], "kWh", "kWh au-delà du seuil cumulé, période"),
            ("prix_marginal_kwh", per["prix_marginal_kwh"], "CAD/kWh", "Prix d'un kWh de plus (taxes incl.)"),
        ]
    last = con.execute("SELECT * FROM borne_sessions WHERE cout_marginal IS NOT NULL ORDER BY debut DESC LIMIT 1").fetchone()
    if last:
        an = borne_annee(con, date.fromisoformat(rec["date"]).year)
        items += [("borne_derniere_recharge", last["cout_marginal"], "CAD", "Coût dernière recharge"),
                  ("borne_cout_annee", an["cout_marginal"], "CAD", f"Coût recharges {an['annee']}")]
    for key, val, unit, name in items:
        a = dict(attrs, friendly_name=f"Heatlog {name}")
        if key == "borne_derniere_recharge":
            a.update({k: last[k] for k in ("date", "duree_min", "kwh", "kwh_technove", "p_max_w",
                                            "kwh_plages_pointe", "prix_marginal_kwh", "cout_moyen")})
            a["debut"] = datetime.fromtimestamp(last["debut"], cfg.tz).isoformat(timespec="minutes")
            a["fin"] = datetime.fromtimestamp(last["fin"], cfg.tz).isoformat(timespec="minutes")
        if key == "borne_cout_annee":
            a.update(an)
            a["serie"] = [{"date": r["date"], "kwh": r["kwh"], "cout": r["cout_marginal"]} for r in con.execute(
                "SELECT date, SUM(kwh) kwh, ROUND(SUM(cout_marginal), 2) cout_marginal FROM borne_sessions "
                "WHERE date >= date(?, '-60 day') GROUP BY date ORDER BY date", (rec["date"],))]
        if key == "cop_systeme":
            a["serie"] = serie_jours(con)
        if key in ("cop_catalogue", "cop_ratio"):
            a["t_ext_hp"] = rec["t_ext_hp"]  # T° ext. pondérée par la chaleur livrée en TP
        if key == "cout_jour":
            a["serie"] = serie_couts(con)
            a.update({k: rec[k] for k in ("cout_chauffage_marginal", "kwh_t2", "autres_kwh")})
            a.update({f"cout_{c}": rec[f"cout_{c}"] for c in CHARGES + ("autres",)})
        if key == "cout_periode":
            a.update(per)
        if unit:
            a["unit_of_measurement"] = unit
        try:
            ha_request(cfg, f"/api/states/sensor.heatlog_{key}",
                       {"state": "unknown" if val is None else val, "attributes": a})
        except Exception as ex:
            log.warning("Publication HA %s : %s", key, ex)


# --------------------------------------------------------------------------- commandes

def cmd_daily(cfg, con, args):
    today = datetime.now(cfg.tz).date()
    if args.date:
        d0 = d1 = date.fromisoformat(args.date)
    elif args.from_:
        d0 = date.fromisoformat(args.from_)
        d1 = date.fromisoformat(args.to) if args.to else today - timedelta(days=1)
    else:
        # hier, plus rattrapage des 7 derniers jours absents ou incomplets (nuit manquée, HA injoignable...)
        d1 = today - timedelta(days=1)
        d0 = d1
        for i in range(7, 0, -1):
            d = today - timedelta(days=i)
            r = con.execute("SELECT hours FROM daily WHERE date = ?", (d.isoformat(),)).fetchone()
            if not r or (r["hours"] or 0) < 20:
                d0 = d
                break
        if d0 < d1:
            log.info("Rattrapage depuis le %s", d0.isoformat())
    try:
        update_runtimes(cfg, con)
    except Exception as ex:
        log.warning("Runtimes Venstar indisponibles : %s", ex)
    build_hourly(cfg, con, d0, d1)
    rec, d = None, d0
    while d <= d1:
        rec = build_daily(cfg, con, d)
        d += timedelta(days=1)
    try:
        n = build_borne_sessions(cfg, con, d0, d1)
        cout_borne_sessions(cfg, con, d0 - timedelta(days=1), d1)
        if n:
            log.info("%d session(s) de recharge traitée(s)", n)
    except Exception as ex:
        log.warning("Sessions de recharge : %s", ex)
    if d1 == today - timedelta(days=1):
        publish(cfg, con, rec)


def cmd_set(cfg, con, args):
    ds = date.fromisoformat(args.date).isoformat()
    con.execute("INSERT OR IGNORE INTO daily (date) VALUES (?)", (ds,))
    if args.mode is not None:
        con.execute("UPDATE daily SET mode_manual = ? WHERE date = ?", (args.mode or None, ds))
    if args.exclude:
        con.execute("UPDATE daily SET exclude = 1 WHERE date = ?", (ds,))
    if args.include:
        con.execute("UPDATE daily SET exclude = 0 WHERE date = ?", (ds,))
    if args.note is not None:
        con.execute("UPDATE daily SET note = ? WHERE date = ?", (args.note, ds))
    con.commit()


def cmd_param(cfg, con, args):
    if args.action == "list":
        cur = Params(con).at(date.today())
        notes = {r["name"]: r["note"] for r in con.execute(
            "SELECT name, note FROM params WHERE valid_from = '2000-01-01'")}
        for k in sorted(cur):
            print(f"{k:22s} {cur[k]:>10g}   {notes.get(k) or ''}")
    elif args.action == "history":
        for r in con.execute("SELECT * FROM params WHERE name = ? ORDER BY valid_from", (args.name,)):
            print(f"{r['valid_from']}  {r['value']:>10g}  {r['note'] or ''}")
    elif args.action == "set":
        if args.name not in DEFAULT_PARAMS:
            sys.exit(f"Paramètre inconnu : {args.name}")
        vf = date.fromisoformat(args.from_).isoformat() if args.from_ else "2000-01-01"
        con.execute("INSERT OR REPLACE INTO params (name, valid_from, value, note) VALUES (?,?,?,?)",
                    (args.name, vf, float(args.value), args.note or DEFAULT_PARAMS[args.name][1]))
        con.commit()
        portee = "tout l'historique" if vf == "2000-01-01" else f"à partir du {vf}"
        print(f"{args.name} = {args.value} ({portee}). Recalculer les journées touchées avec « daily --from <date> ».")


def cmd_event(cfg, con, args):
    if args.type == "list":
        for r in con.execute("SELECT * FROM events ORDER BY date"):
            print(f"{r['date']}  {r['type']:10s} {r['note'] or ''}")
        return
    d = date.fromisoformat(args.date) if args.date else datetime.now(cfg.tz).date()
    con.execute("INSERT INTO events (date, type, note) VALUES (?,?,?)", (d.isoformat(), args.type, args.note))
    con.commit()


def ws_call(cfg, msgs):
    """Envoie une liste de commandes WebSocket ; retourne (message d'accueil, réponses)."""
    import websocket
    ws_url = cfg.ha_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
    ws = websocket.create_connection(ws_url, timeout=30)
    try:
        hello = json.loads(ws.recv())
        ws.send(json.dumps({"type": "auth", "access_token": cfg.ha_token}))
        auth = json.loads(ws.recv())
        out = []
        if auth.get("type") == "auth_ok":
            for i, m in enumerate(msgs, 1):
                ws.send(json.dumps(dict(m, id=i)))
                while True:
                    r = json.loads(ws.recv())
                    if r.get("id") == i:
                        break
                out.append(r)
        return ws_url, hello, auth, out
    finally:
        ws.close()


def cmd_diag(cfg, con):
    ok = lambda b: "OK " if b else "ÉCHEC"
    print(f"URL HA : {cfg.ha_url}")
    try:
        r = ha_request(cfg, "/api/")
        print(f"{ok(True)} REST /api/ : {r}")
    except Exception as ex:
        print(f"{ok(False)} REST /api/ : {ex}")
    try:
        c = ha_request(cfg, "/api/config")
        print(f"{ok(True)} REST /api/config : {c.get('location_name')} — HA {c.get('version')} — "
              f"recorder chargé : {'recorder' in c.get('components', [])}")
    except Exception as ex:
        print(f"{ok(False)} REST /api/config : {ex}")
    e = cfg.ent
    ids = [v for k, v in e.items() if v and v.split(".")[0] in ("sensor", "climate")]
    for eid in ids:
        st = ha_state(cfg, eid)
        why = next((c for i, c in reversed(HA_ERRORS) if i == eid), "")
        print(f"{ok(st is not None)} {eid:50s} {st.get('state') if st else why}")
    try:
        stat_ids = [e[k] for _, kn, kp in METERS for k in (kn, kp) if e.get(k)] + [e["t_ext"], e["t_salon"]]
        url, hello, auth, res = ws_call(cfg, [
            {"type": "get_config"},
            {"type": "recorder/list_statistic_ids"},
            {"type": "recorder/statistics_during_period",
             "start_time": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
             "statistic_ids": stat_ids[:1], "period": "hour", "types": ["change", "mean"]},
        ])
        print(f"WebSocket {url} : accueil {hello}, auth {auth.get('type')}")
        if res:
            print(f"{ok(res[0].get('success'))} get_config : HA {res[0].get('result', {}).get('version')} "
                  f"{res[0].get('error') or ''}")
            have = {x["statistic_id"] for x in res[1].get("result", [])} if res[1].get("success") else set()
            print(f"{ok(res[1].get('success'))} recorder/list_statistic_ids : {len(have)} ids {res[1].get('error') or ''}")
            for sid in stat_ids:
                print(f"    {ok(sid in have)} statistiques long terme pour {sid}")
            print(f"{ok(res[2].get('success'))} recorder/statistics_during_period : "
                  f"{res[2].get('error') or str(res[2].get('result'))[:120]}")
    except Exception as ex:
        print(f"{ok(False)} WebSocket : {ex}")
    n = con.execute("SELECT COUNT(*) FROM air_samples").fetchone()[0]
    m = con.execute("SELECT COUNT(*) FROM venstar_samples").fetchone()[0]
    print(f"Base : {n} échantillons air, {m} échantillons Venstar")


def cmd_show(cfg, con, args):
    rows = con.execute(
        """SELECT date, mode, transition, exclude, chauffage_kwh, tp_kwh, fournaise_kwh, q_kwh,
                  cop_systeme, cop_tp, cop_cat, cop_ratio, t_ext_mean, hdd, t_salon_mean, consigne_mean,
                  min_hp, min_aux, min_hp_aux, rt_aux1, blower_w_hp, filtre_ratio
           FROM daily_v ORDER BY date DESC LIMIT ?""", (args.days,)).fetchall()
    hdr = ("date", "mode", "tr", "ex", "élec", "TP", "F", "chaleur", "COPsys", "COPtp", "COPcat", "ratio", "t_ext", "DJ",
           "salon", "cons", "min_hp", "min_aux", "min_hpaux", "aux1_V", "vent_W", "filtre")
    print(" ".join(f"{h:>9}" for h in hdr))
    for r in reversed(rows):
        print(" ".join(f"{'' if x is None else (round(x, 2) if isinstance(x, float) else x):>9}" for x in tuple(r)))


def cmd_publish(cfg, con, args):
    if args.if_missing:
        st = ha_state(cfg, "sensor.heatlog_cop_systeme")
        if st is not None:
            log.debug("Entités heatlog présentes dans HA : rien à republier")
            return
        if HA_ERRORS and "404" not in HA_ERRORS[-1][1]:
            log.warning("HA injoignable, republication remise : %s", HA_ERRORS[-1][1])
            return
    row = con.execute("SELECT * FROM daily WHERE date < ? ORDER BY date DESC LIMIT 1",
                      (datetime.now(cfg.tz).date().isoformat(),)).fetchone()
    if not row:
        log.warning("Aucune journée calculée à publier")
        return
    publish(cfg, con, dict(row))
    log.info("Entités heatlog republiées (journée %s)", row["date"])


def cmd_couts(cfg, con, args):
    rows = con.execute(
        """SELECT date, maison_kwh, kwh_t2, prix_moyen_kwh, cout_jour, cout_chauffage, cout_chauffage_marginal,
                  cout_tp, cout_fournaise, cout_chauffeeau, cout_borne, cout_cuisiniere, cout_secheuse, cout_autres
           FROM daily WHERE maison_kwh IS NOT NULL ORDER BY date DESC LIMIT ?""", (args.days,)).fetchall()
    hdr = ("date", "kWh", ">seuil", "$/kWh", "jour", "chauff", "ch.marg", "TP", "F", "CE", "borne",
           "cuisinière", "sécheuse", "autres")
    print(" ".join(f"{h:>9}" for h in hdr))
    for r in reversed(rows):
        print(" ".join(f"{'' if x is None else (round(x, 3) if isinstance(x, float) else x):>9}" for x in tuple(r)))
    per = couts_periode(cfg, con, datetime.now(cfg.tz).date() - timedelta(days=1))
    if per:
        print(f"\nPériode depuis le {per['debut']} ({per['jours']} j, {per['jours_mesures']} mesurés) : "
              f"{per['kwh']} kWh (1re tranche disponible {per['kwh_t1_disponible']} kWh), "
              f"{per['prix_moyen_kwh']} $/kWh, total {per['cout_total']} $ taxes incluses, "
              f"chauffage {per['cout_chauffage']} $ (marginal {per['cout_chauffage_marginal']} $)")
    else:
        print("\nPériode : aucun événement « facture » (heatlog.py event facture --date AAAA-MM-JJ)")


def cmd_borne(cfg, con, args):
    """Sessions de recharge : tableau, bilan annuel, export CSV."""
    if args.recalc:
        d0 = date.fromisoformat(args.recalc)
        d1 = datetime.now(cfg.tz).date() - timedelta(days=1)
        n = build_borne_sessions(cfg, con, d0, d1)
        cout_borne_sessions(cfg, con, d0 - timedelta(days=1), d1)
        print(f"{n} session(s) recalculée(s) depuis le {d0}")
    annee = args.annee or datetime.now(cfg.tz).year
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM borne_sessions WHERE substr(date, 1, 4) = ? ORDER BY debut", (str(annee),))]
    cols = ("date", "debut", "fin", "duree_min", "kwh", "kwh_technove", "p_max_w", "kwh_plages_pointe",
            "prix_marginal_kwh", "cout_marginal", "prix_moyen_kwh", "cout_moyen")
    def hm(ts):
        return datetime.fromtimestamp(ts, cfg.tz).strftime("%H:%M") if ts else ""
    if args.csv:
        import csv
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for r in rows:
                w.writerow([hm(r[c]) if c in ("debut", "fin") else r[c] for c in cols])
        print(f"{len(rows)} session(s) écrite(s) dans {args.csv}")
        return
    hdr = ("date", "début", "fin", "min", "kWh", "kWh TV", "kW max", "kWh pte", "$/kWh", "coût $", "$/kWh moy", "coût moy")
    print(" ".join(f"{h:>10}" for h in hdr))
    for r in rows[-args.n:]:
        vals = [r["date"], hm(r["debut"]), hm(r["fin"]), r["duree_min"], r["kwh"], r["kwh_technove"],
                _r((r["p_max_w"] or 0) / 1000, 1), r["kwh_plages_pointe"], r["prix_marginal_kwh"],
                r["cout_marginal"], r["prix_moyen_kwh"], r["cout_moyen"]]
        print(" ".join(f"{'' if v is None else v:>10}" for v in vals))
    an = borne_annee(con, annee)
    print(f"\n{annee} : {an['sessions']} session(s), {an['kwh']} kWh, {an['cout_marginal']} $ au prix marginal "
          f"({an['prix_kwh']} $/kWh), {an['cout_moyen']} $ au prix moyen ; {an['kwh_plages_pointe']} kWh "
          f"pris dans les plages 6-9 h / 16-20 h")


def cmd_catalogue(cfg, con, args):
    if args.t is not None:
        print(f"COP catalogue à {args.t:g} °C : {cop_catalogue(cfg.cop_curve, args.t):.2f}")
        return
    for t, c in cfg.cop_curve:
        print(f"{t:7.1f} °C   COP {c:.2f}")


class _ShortFormatter(logging.Formatter):
    """Console : une ligne, sans trace (la trace complète va dans le fichier)."""

    def format(self, record):
        exc, record.exc_info, record.exc_text = record.exc_info, None, None
        try:
            msg = super().format(record)
        finally:
            record.exc_info = exc
        return msg + (" (trace complète dans le journal)" if exc else "")


def setup_logging(cfg, verbose=False):
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(process)d] %(funcName)s: %(message)s")
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    os.makedirs(os.path.dirname(cfg.log_file) or ".", exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(cfg.log_file, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.DEBUG if verbose else getattr(logging, cfg.log_level, logging.INFO))
    log.addHandler(fh)
    ch = logging.StreamHandler()  # console : messages courts
    ch.setFormatter(_ShortFormatter("%(levelname)s %(message)s") if sys.stderr.isatty() else fmt)
    ch.setLevel(logging.DEBUG if verbose else (logging.INFO if sys.stderr.isatty() else logging.WARNING))
    log.addHandler(ch)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=os.path.expanduser("~/heatlog/heatlog.ini"))
    ap.add_argument("-v", "--verbose", action="store_true", help="journal détaillé (DEBUG) : requêtes, valeurs")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("init")
    sp.add_parser("poll")
    sp.add_parser("diag")
    pd = sp.add_parser("daily")
    pd.add_argument("--date")
    pd.add_argument("--from", dest="from_")
    pd.add_argument("--to")
    ps = sp.add_parser("set")
    ps.add_argument("date")
    ps.add_argument("--mode", help="hybride | fournaise | aucun | '' pour effacer")
    ps.add_argument("--exclude", action="store_true")
    ps.add_argument("--include", action="store_true")
    ps.add_argument("--note")
    pp = sp.add_parser("param")
    pp.add_argument("action", choices=["list", "set", "history"])
    pp.add_argument("name", nargs="?")
    pp.add_argument("value", nargs="?")
    pp.add_argument("--from", dest="from_")
    pp.add_argument("--note")
    pe = sp.add_parser("event")
    pe.add_argument("type", help="filtre | facture (début de période) | autre texte | list")
    pe.add_argument("--date")
    pe.add_argument("--note")
    pw = sp.add_parser("show")
    pw.add_argument("--days", type=int, default=14)
    pu = sp.add_parser("publish")
    pu.add_argument("--if-missing", action="store_true")
    pk = sp.add_parser("couts")
    pk.add_argument("--days", type=int, default=14)
    pb = sp.add_parser("borne")
    pb.add_argument("--annee", type=int, help="année (défaut : l'année en cours)")
    pb.add_argument("--n", type=int, default=30, help="nombre de sessions affichées")
    pb.add_argument("--csv", help="exporte les sessions de l'année dans ce fichier CSV")
    pb.add_argument("--recalc", metavar="DATE", help="recalcule les sessions depuis cette date")
    pc = sp.add_parser("catalogue")
    pc.add_argument("--t", type=float, help="température extérieure (°C)")
    args = ap.parse_args()

    cfg = Cfg(args.config)
    setup_logging(cfg, args.verbose)
    log.debug("Commande %s : %s", args.cmd, vars(args))
    actions = {
        "init": lambda: None, "poll": lambda: cmd_poll(cfg, con), "daily": lambda: cmd_daily(cfg, con, args),
        "set": lambda: cmd_set(cfg, con, args), "param": lambda: cmd_param(cfg, con, args),
        "event": lambda: cmd_event(cfg, con, args), "show": lambda: cmd_show(cfg, con, args),
        "diag": lambda: cmd_diag(cfg, con), "catalogue": lambda: cmd_catalogue(cfg, con, args),
        "couts": lambda: cmd_couts(cfg, con, args), "publish": lambda: cmd_publish(cfg, con, args),
        "borne": lambda: cmd_borne(cfg, con, args)}
    try:
        con = db_connect(cfg)
        init_db(con)
        actions[args.cmd]()
    except KeyboardInterrupt:
        log.warning("Interrompu")
        sys.exit(130)
    except Exception as ex:
        log.exception("Échec de « %s » : %s", args.cmd, ex)  # trace complète dans le fichier journal
        sys.exit(1)


if __name__ == "__main__":
    main()