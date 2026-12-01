# heatlog v2 — thermopompe vs fournaise

Journal SQLite sur rasp02b :
- énergie électrique (ha_jsy, via les statistiques HA) ;
- températures extérieure et du salon (rtl433), thermostat Venstar T7900 (API locale) ;
- **air de la fournaise** (DS18B20 entrée/sortie + puissances) → chaleur livrée, COP, puissance du ventilateur, encrassement du filtre ;
- ΔP filtre / pression statique (SDP810), optionnel.

## Installation ou mise à jour (rasp02b)

```bash
cd ~/heatlog
python3 -m venv .venv && .venv/bin/pip install websocket-client   # si pas déjà fait
# remplacer heatlog.py ; ajouter dans heatlog.ini les nouvelles clés de [entities] et « publish » de [ha]
.venv/bin/python heatlog.py init        # migre la base v1 sans perte (colonnes ajoutées)
.venv/bin/python heatlog.py param list
```

Cron (`crontab -e`) :

```
* * * * *  cd ~/heatlog && .venv/bin/python heatlog.py poll  >> poll.log  2>&1
30 0 * * * cd ~/heatlog && .venv/bin/python heatlog.py daily >> daily.log 2>&1
```

Toutes les sorties de cron vont dans `poll.log` / `daily.log` au même format que `heatlog.log`
(avertissements et erreurs seulement ; le détail est dans `heatlog.log`).

Pour un échantillon aux 30 s, ajouter une 2e ligne :
`* * * * * sleep 30; cd ~/heatlog && .venv/bin/python heatlog.py poll >> poll.log 2>&1`

## Diagnostic et journal

```bash
heatlog.py diag              # vérifie HA (REST, WebSocket, recorder), chaque entité, les statistiques long terme
heatlog.py -v poll           # trace détaillée (requêtes, valeurs) à la console et au journal
tail -f ~/heatlog/heatlog.log
```

Le journal (`log_file`, rotation 5 × 2 Mo) reçoit tous les avertissements et la trace complète de toute exception.
Niveau par défaut `log_level = INFO` dans `[general]` ; `-v` force DEBUG pour une exécution.
À la console, une ligne par message ; sous cron, seuls les avertissements et erreurs sont écrits dans `poll.log`.

## Paramètres ajustables (datés)

Chaque paramètre a une date d'entrée en vigueur ; un recalcul utilise la valeur valide pour chaque journée.

```bash
heatlog.py param list
heatlog.py param set cfm_hp 1050 --from 2026-12-01 --note "DEL : 10,5 clignotements"
heatlog.py param set dt_offset 0.15                 # sans --from = s'applique à tout l'historique
heatlog.py param history cfm_hp
heatlog.py daily --from 2026-11-28                  # recalcule avec les nouvelles valeurs
```

| Paramètre | Défaut | Rôle |
|---|---|---|
| `cfm_from_power` | 1 | débit tiré de la puissance du ventilateur en modes `hp` et `fan` (0 = débits fixes) |
| `blower_ref_w`, `blower_ref_cfm`, `blower_exp` | 92, 700, 2,57 | courbe P = Pref × (Q/Qref)^n ; Q = Qref × (P/Pref)^(1/n) |
| `cfm_min`, `cfm_max` | 300, 1300 | bornes du débit tiré de la puissance |
| `cfm_aux`, `cfm_hp_aux` | 1000, 1000 | débits avec éléments (DEL 10) : la puissance des éléments masque celle du ventilateur |
| `cfm_hp`, `cfm_fan` | 1000, 700 | débits fixes, utilisés seulement si `cfm_from_power` = 0 |
| `dt_offset` | 0 | écart sortie − entrée sans chauffage |
| `rho_cp` | 1200 | J/(m³·K) |
| `p_aux_w`, `p_tp_on_w`, `p_blower_on_w` | 2000, 300, 60 | seuils de détection du mode |
| `blower_settle_s` | 120 | rampe ignorée après un démarrage |
| `filtre_baseline_jours`, `filtre_seuil` | 3, 1,25 | référence et seuil d'alerte du filtre |

Classement de chaque échantillon : `hp_aux` (TP + éléments), `aux`, `hp`, `fan` (ventilateur seul), `off`.

## Calibrations

**1. Décalage des sondes** : thermostat en ventilation continue, chauffage arrêté, 15 min.

```sql
SELECT ROUND(AVG(t_out - t_in), 2) FROM air_samples
WHERE ts BETWEEN strftime('%s','2026-12-01 14:00:00','utc') AND strftime('%s','2026-12-01 14:15:00','utc');
```
→ `param set dt_offset <valeur>`

**2. Débit en appoint** (thermopompe désactivée, appoint en marche au moins 10 min) :

```sql
SELECT ROUND(AVG(p_f) / (1200 * AVG(t_out - t_in - 0.0)) / 0.000471947) AS cfm
FROM air_samples WHERE p_f > 2000 AND ts > strftime('%s','now','-15 minutes');
```

**Courbe du ventilateur (2026-11-30)** : DEL 4/7/8/10 → 400/700/800/1000 CFM pour environ 28/92/130/230 W.
Le moteur ECM tient le débit commandé ; quand le filtre s'encrasse, il consomme plus pour le même débit.
**Après chaque changement de filtre** : ventilation seule (ventilateur On, chauffage Off), attendre 2 min,
vérifier DEL 7, noter la puissance médiane de la fournaise, puis

```bash
heatlog.py event filtre --note "MERV 11 neuf"
heatlog.py param set blower_ref_w <puissance> --from <date du changement> --note "ventilation seule, DEL 7, filtre neuf"
```

`daily_v` donne aussi `cfm_hp_mean` et `cfm_fan_mean` (débits moyens tirés de la puissance).

**3. Débit par mode avec la DEL verte** du MBVC : 1 clignotement = 100 CFM. Compter en mode thermopompe et en appoint.

## Filtre

Le moteur ECM maintient le débit : quand le filtre s'encrasse, la pression monte et le **moteur consomme plus**.
`blower_w_hp` = médiane de la puissance de la fournaise en mode thermopompe stabilisé (ventilateur seul sur ce circuit).

```bash
heatlog.py event filtre --note "MERV 11 neuf"     # le jour du changement
```

Les `filtre_baseline_jours` jours suivants servent de référence ; ensuite `filtre_ratio` = puissance du jour / référence
(et `filtre_ratio_dp` avec le SDP810). `sensor.heatlog_filtre_alerte` passe à `on` au-delà de `filtre_seuil`.

## Entités publiées dans HA (chaque nuit)

`sensor.heatlog_cop_systeme`, `_cop_tp`, `_chaleur_livree`, `_chauffage_elec`, `_ventilateur_w`, `_filtre_ratio`,
`_filtre_alerte`, `_filtre_dp`. Ces états ne survivent pas à un redémarrage de HA (republiés au prochain `daily`).

## Colonnes de `heatlog.py show`

| Colonne | Définition |
|---|---|
| `date` | journée locale (minuit à minuit, America/Toronto) |
| `mode` | mode retenu : `mode_manual` s'il est fixé avec `set`, sinon détecté : `hybride` (TP ≥ `tp_min_kwh`), `fournaise` (TP < `tp_min_kwh`), `aucun` (chauffage < `heat_min_kwh`) |
| `tr` | 1 = premier jour après un changement de mode (exclu de `monthly_mode`, inertie de la maison) |
| `ex` | 1 = journée exclue des analyses (`set --exclude`) |
| `élec` | électricité de chauffage, kWh = `TP` + `F` |
| `TP` | électricité de la thermopompe (unité extérieure), kWh — statistiques HA du jsy10 |
| `F` | électricité du circuit de la fournaise (éléments + ventilateur + commande), kWh |
| `chaleur` | chaleur livrée à la maison, kWh thermiques = Σ ρ·cp × débit(mode) × (t_sortie − t_entrée − `dt_offset`) |
| `COPsys` | `chaleur` / `élec` de la journée ; vide si les échantillons couvrent moins de 90 % de la journée |
| `COPtp` | COP de la thermopompe (ventilateur inclus), calculé sur les heures complètes sans appoint ni dégivrage électrique |
| `t_ext` | température extérieure moyenne (rtl433 cour arrière), °C |
| `DJ` | degrés-jours de chauffage, base `hdd_base` (18 °C), moyenne horaire |
| `salon` | température moyenne du salon (rtl433), °C |
| `cons` | consigne moyenne du thermostat, °C |
| `min_hp` | minutes en thermopompe seule (échantillons : TP ≥ `p_tp_on_w`, fournaise < `p_aux_w`) |
| `min_aux` | minutes en appoint électrique seul (fournaise ≥ `p_aux_w`, TP arrêtée) |
| `min_hpaux` | minutes thermopompe + éléments en même temps (dégivrage ou 2e étage) |
| `aux1_V` | minutes d'appoint (Aux 1) comptées par le Venstar — n'inclut pas les éléments commandés par l'unité extérieure en dégivrage |
| `vent_W` | puissance médiane du circuit fournaise en thermopompe stabilisée = ventilateur ; sert au suivi du filtre |
| `filtre` | `vent_W` / référence prise après le dernier `event filtre` ; alerte à `filtre_seuil` |

Colonnes vides : donnée non disponible (avant les premiers échantillons air, pas d'événement filtre, couverture insuffisante).

## Tables et vues

- `air_samples` : chaque minute, t_in, t_out, p_tp, p_f, dp_filtre, dp_statique (bruts : tout est recalculable)
- `params`, `events`
- `hourly` : + `q_kwh` (chaleur), minutes par mode, ΔT thermopompe
- `daily` : + `q_kwh`, `q_hp_kwh`, `q_aux_kwh`, `cop_systeme`, `cop_tp` (ventilateur inclus), `blower_w_hp`, `filtre_ratio`, `air_coverage`
- vues `daily_v`, `monthly`, `monthly_mode`, `cop_par_heure` (COP horaire vs température extérieure)

`cop_systeme` n'est calculé que si les échantillons couvrent plus de 90 % de la journée (`air_coverage`).