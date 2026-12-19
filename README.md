# heatlog — thermopompe vs fournaise, performance et coûts

Journal SQLite sur rasp02b :
- énergie électrique par charge (ha_jsy, via les statistiques HA) et de toute la maison ;
- températures extérieure et du salon (rtl433), thermostat Venstar T7900 (via HA ou API locale) ;
- **air de la fournaise** (DS18B20 entrée/sortie + puissances) → chaleur livrée, COP, puissance du ventilateur, encrassement du filtre ;
- **COP comparé au catalogue** du fabricant (Amana ASZ160241L) à la même température extérieure ;
- **coûts au tarif D d'Hydro-Québec** par jour, par charge et pour la période de facturation en cours ;
- ΔP filtre / pression statique (SDP810), optionnel.

## Installation (rasp02b)

```bash
git clone git@github.com:qcda1/heatlog.git ~/heatlog
cd ~/heatlog
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp heatlog.ini.example heatlog.ini && chmod 600 heatlog.ini   # puis y mettre le jeton HA et les entités
.venv/bin/python heatlog.py init
.venv/bin/python heatlog.py diag
```

`heatlog.ini`, la base (`*.db`), les journaux et `.venv/` sont exclus du dépôt (`.gitignore`) :
`heatlog.ini` contient le jeton d'accès à HA. Garder `heatlog.ini.example` à jour, sans jeton ni mot de passe,
quand une clé est ajoutée.

## Mise à jour

```bash
cd ~/heatlog && git pull
.venv/bin/python heatlog.py init        # migre la base sans perte (colonnes et paramètres ajoutés)
.venv/bin/python heatlog.py daily --from <date>   # recalcule les journées touchées
```

Cron (`crontab -e`) :

```
* * * * *  cd ~/heatlog && .venv/bin/python heatlog.py poll  >> poll.log  2>&1
30 0 * * * cd ~/heatlog && .venv/bin/python heatlog.py daily >> daily.log 2>&1
*/10 * * * * cd ~/heatlog && .venv/bin/python heatlog.py publish --if-missing >> poll.log 2>&1
```

La 3e ligne republie les entités `sensor.heatlog_*` si elles ont disparu de HA (redémarrage) :
`publish` renvoie la dernière journée calculée, sans recalcul ; `--if-missing` ne fait rien si
`sensor.heatlog_cop_systeme` existe, et attend le passage suivant si HA est injoignable.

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

## Configuration (`heatlog.ini`)

Sections `[general]`, `[ha]`, `[venstar]`, `[mode]` : voir `heatlog.ini.example`.

Clés de `[entities]` (les compteurs d'énergie absents sont ignorés) :

| Clé | Rôle |
|---|---|
| `tp_neg`, `tp_pos`, `fournaise_neg`, `fournaise_pos` | énergie thermopompe et fournaise (jsy10) |
| `chauffeeau_neg`, `chauffeeau_pos`, `borne_neg`, `borne_pos` | énergie chauffe-eau et borne (2e JSY) |
| `secheuse_neg`, `secheuse_pos`, `cuisiniere_neg`, `cuisiniere_pos` | énergie sécheuse et cuisinière (jsy12) |
| `maison` | énergie de toute la maison (kWh, avec statistiques long terme) : base du calcul des coûts |
| `t_ext`, `t_salon` | températures rtl433 |
| `venstar_climate`, `venstar_outdoor`, `venstar_stage` | thermostat via HA (`[venstar] source = ha`) |
| `t_entree`, `t_sortie`, `p_tp`, `p_fournaise`, `dp_filtre`, `dp_statique` | échantillons air (`poll`) |
| `p_borne`, `e_borne` | puissance et compteur d'énergie de la pince de la borne (jsy11) : sessions de recharge (`poll`) |
| `e_borne_technove`, `borne_etat` | facultatifs : compteur et état de la borne TechnoVE, pour comparaison |
| `hq_jour_periode` | `sensor.maison_hydro_quebec_maison_jour_periode_facturation` : début de la période de facturation |

Pour chaque compteur JSY, `*_neg` est compté en positif et `*_pos` en négatif (pinces inversées).

Section facultative `[catalogue]` : remplace la courbe COP intégrée (paires °F:COP).

```ini
[catalogue]
points_f = -5:1.43, 0:1.71, 5:1.98, 10:2.24, 15:2.50, 17:2.60, 20:2.67, 25:2.80, 30:2.98,
           35:3.23, 40:3.54, 45:3.87, 47:4.00, 50:4.17, 55:4.43, 60:4.68, 65:4.94
```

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
| `prix_t1`, `prix_t2` | 0,07065, 0,11142 $/kWh (2026) | tarif D, 1re tranche et reste de l'énergie, avant taxes |
| `seuil_t1_kwh` | 40 | kWh par jour au prix de la 1re tranche |
| `frais_acces_jour` | 0,46154 $ | frais d'accès au réseau par jour |
| `taxes` | 0,14975 | TPS 5 % + TVQ 9,975 % |

Les prix du tarif D changent chaque 1er avril. Les grilles 2025 et 2026 sont inscrites par `init` ;
pour la suivante :

```bash
heatlog.py param set prix_t1 0.07221 --from 2027-04-01 --note "Tarif D 2027"
heatlog.py param set prix_t2 <prix> --from 2027-04-01 --note "Tarif D 2027"
```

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

## COP comparé au catalogue

La courbe du fabricant (fiche SS-ASZ16 : ASZ160241L + ASPT29B14A + TXV, débit nominal, 70 °F intérieur,
puissance totale du système, régime établi **sans dégivrage**) est intégrée en °F et convertie en °C.

```bash
heatlog.py catalogue          # la courbe en °C
heatlog.py catalogue --t 5.9  # COP attendu à 5,9 °C
```

- `hourly.cop_cat` : COP du catalogue à la température extérieure de l'heure (rtl433, sinon Venstar),
  interpolé linéairement et borné aux extrémités de la courbe.
- `daily.cop_cat` : COP attendu sur les **mêmes heures que `cop_tp`** (thermopompe seule, sans appoint),
  = Σ chaleur ÷ Σ (chaleur ÷ COP catalogue). Les heures où la thermopompe livre le plus comptent le plus.
- `daily.cop_ratio` = `cop_tp` / `cop_cat` ; `daily.t_ext_hp` = température extérieure pondérée par la chaleur livrée.

Un ratio autour de 0,8 à 0,9 est réaliste (dégivrage, cycles de démarrage, montage différent de la combinaison testée).
Sous 0,7 de façon soutenue, vérifier d'abord le débit d'air : la chaleur calculée lui est proportionnelle.

## Coûts (tarif D)

Le tarif D n'a pas de prix selon l'heure : la 1re tranche couvre `seuil_t1_kwh` × nombre de jours de la période
de facturation, **cumulés sur la période**. Avec les frais d'accès et les taxes, ce calcul redonne le total à ce jour
de l'intégration Hydro-Québec (vérifié : 1 989 kWh sur 32 jours → 211,78 $).

**Par jour** (`daily`, approximation : seuil de 40 kWh appliqué à la journée) :
- `prix_moyen_kwh` = coût de l'énergie du jour ÷ kWh de la maison, taxes incluses ;
- `cout_tp`, `cout_fournaise`, `cout_chauffeeau`, `cout_borne`, `cout_secheuse`, `cout_cuisiniere` = kWh × prix moyen ;
  `cout_autres` pour le reste de la maison (`autres_kwh` = maison − charges mesurées). La somme redonne `cout_energie` ;
- `cout_jour` = `cout_energie` + frais d'accès du jour ;
- `cout_chauffage` = TP + fournaise au prix moyen ;
- `cout_chauffage_marginal` = ce que la journée aurait coûté de moins sans chauffage. Plus élevé que le coût moyen
  dès que la maison dépasse 40 kWh : chaque kWh de chauffage est alors payé au prix de la 2e tranche ;
- `kwh_t2` = kWh au-delà de 40 kWh dans la journée.

**Période de facturation** (calcul exact, seuil cumulé) : du dernier événement `facture` jusqu'à hier.
L'événement est créé automatiquement à partir de `hq_jour_periode` ; sinon :

```bash
heatlog.py event facture --date 2026-10-31
heatlog.py couts              # coûts des 14 derniers jours et bilan de la période
heatlog.py couts --days 30
```

Le crédit hivernal n'est pas réparti entre les charges : Hydro-Québec le calcule sur toute la maison
par rapport à une consommation de référence. Il est affiché tel que l'intégration le fournit.

## Sessions de recharge de la borne

`poll` enregistre chaque minute la puissance et le compteur de la pince de la borne (`borne_samples`).
`daily` découpe ensuite les sessions : une session commence quand la puissance dépasse `borne_on_w` (1 000 W)
et se termine après une pause de plus de `borne_pause_min` (20 min). Une recharge de nuit qui passe minuit
reste une seule session, datée du jour de son début ; une session encore en cours est traitée la nuit suivante.

Par session (`borne_sessions`) :
- `kwh` = différence du compteur de la pince (sinon, intégration de la puissance) ; `kwh_technove` = même calcul
  avec le compteur de la borne, pour comparer (pertes de câblage, précision) ;
- `prix_marginal_kwh`, `cout_marginal` : coût réel de la recharge. Tant que le seuil cumulé de la période de
  facturation est dépassé, chaque kWh de plus est payé au prix de la 2e tranche, taxes incluses ;
- `prix_moyen_kwh`, `cout_moyen` : au prix moyen de la journée (comparable à `cout_borne` des coûts par jour) ;
- `kwh_plages_pointe` : kWh pris de 6 h à 9 h et de 16 h à 20 h, les plages des événements du crédit hivernal.
  Le crédit lui-même n'est pas réparti : ces kWh servent à juger l'effet des heures de recharge.

```bash
heatlog.py borne                       # 30 dernières sessions de l'année et bilan annuel
heatlog.py borne --annee 2027 --n 100
heatlog.py borne --annee 2027 --csv ~/recharges_2027.csv   # pour le chiffrier
heatlog.py borne --recalc 2027-01-01   # recalcule les sessions (après un changement de paramètre)
```

## Entités publiées dans HA (chaque nuit)

| Entité `sensor.heatlog_…` | Contenu |
|---|---|
| `cop_systeme` | COP système d'hier ; attribut `serie` : 60 derniers jours (`cop_systeme`, `cop_tp`, `cop_cat`, `cop_ratio`, `t_ext_hp`, `t_ext_mean`, `q_kwh`, `chauffage_kwh`, `blower_w_hp`, `filtre_ratio`) |
| `cop_tp`, `cop_catalogue`, `cop_ratio` | COP thermopompe, COP attendu, ratio ; attribut `t_ext_hp` |
| `chaleur_livree`, `chauffage_elec` | kWh thermiques et électriques du chauffage |
| `ventilateur_w`, `filtre_ratio`, `filtre_alerte`, `filtre_dp` | suivi du filtre |
| `cout_jour` | coût d'hier, taxes et frais d'accès inclus ; attributs : coût par charge, `cout_chauffage_marginal`, `kwh_t2`, `autres_kwh`, et `serie` (60 jours, clés courtes `tp`, `fournaise`, `chauffeeau`, `borne`, `secheuse`, `cuisiniere`, `autres`, `jour`, `kwh`, `prix`) |
| `cout_chauffage`, `prix_moyen_kwh`, `maison_kwh` | coût du chauffage, prix moyen du kWh et consommation d'hier |
| `cout_periode` | coût estimé de la période de facturation ; attributs : début, jours, kWh, 1re tranche disponible, coût par charge |
| `cout_chauffage_periode` | coût du chauffage sur la période (prix moyen) |
| `borne_derniere_recharge` | coût (prix marginal) de la dernière session ; attributs : début, fin, durée, kWh, kWh TechnoVE, puissance max, kWh en plages de pointe, prix, coût moyen |
| `borne_cout_annee` | coût des recharges de l'année ; attributs : sessions, kWh, coût moyen, prix du kWh, et `serie` (60 jours : `date`, `kwh`, `cout`) |

Ces états sont créés par l'API REST : ils ne survivent pas à un redémarrage de HA.
Pour les republier aussitôt : `heatlog.py publish` (automatique aux 10 min avec `--if-missing`, voir Cron). Les chartes du tableau de bord lisent les attributs `serie`
(apexcharts-card, `data_generator`) : aucune dépendance à la rétention du recorder.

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
| `COPcat` | COP du catalogue attendu sur les mêmes heures |
| `ratio` | `COPtp` / `COPcat` |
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

## Colonnes de `heatlog.py couts`

| Colonne | Définition |
|---|---|
| `kWh` | consommation de la maison |
| `>seuil` | kWh au-delà de 40 kWh dans la journée |
| `$/kWh` | prix moyen du kWh, taxes incluses |
| `jour` | coût de la journée, frais d'accès et taxes inclus |
| `chauff`, `ch.marg` | coût du chauffage, moyen et marginal |
| `TP`, `F`, `CE`, `borne`, `cuisinière`, `sécheuse`, `autres` | coût par charge au prix moyen |

## Tables et vues

- `air_samples` : chaque minute, t_in, t_out, p_tp, p_f, dp_filtre, dp_statique (bruts : tout est recalculable)
- `params`, `events`
- `hourly` : énergie par charge et de la maison, températures, `q_kwh` (chaleur), minutes par mode, ΔT thermopompe, `cop_cat`
- `daily` : agrégats du jour, `q_kwh`, `q_hp_kwh`, `q_aux_kwh`, `cop_systeme`, `cop_tp` (ventilateur inclus),
  `cop_cat`, `cop_ratio`, `t_ext_hp`, `blower_w_hp`, `filtre_ratio`, `air_coverage`, colonnes de coûts (`cout_*`, `prix_moyen_kwh`, `kwh_t2`)
- `runtimes` : durées de fonctionnement quotidiennes du Venstar
- `borne_samples` : chaque minute, puissance et compteurs de la borne ; `borne_sessions` : une ligne par recharge
- vues `daily_v`, `monthly` (dont `cop_tp_moy`, `cop_ratio_moy`), `monthly_mode`,
  `cop_par_heure` (COP horaire, COP catalogue et ratio vs température extérieure)

Événements (`event`) : `filtre` (filtre changé), `facture` (début d'une période de facturation), ou tout autre texte.

`cop_systeme` n'est calculé que si les échantillons couvrent plus de 90 % de la journée (`air_coverage`).