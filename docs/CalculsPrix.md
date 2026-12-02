## Calcul du prix de l'électricité d'Hydro-Québec en 2026

La règle de l'établissement du prix tient en trois composantes.

1. Deux prix pour l'énergie. Le tarif D, c'est 7,065 ¢ par kWh consommé, jusqu'à concurrence de 40 kWh multipliés par le nombre de jours de la période de consommation, puis 11,142 ¢ par kWh pour le reste. Une fois les taxes ajoutées (TPS 5 % et TVQ 9,975 %, soit × 1,14975), ces prix deviennent les deux repères de la charte : 

hydroquebec

- 7,065 ¢ × 1,14975 = 8,12 ¢ ;
- 11,142 ¢ × 1,14975 = 12,81 ¢.

2. Un montant fixe par jour. S'y ajoutent 46,154 ¢ par jour de frais d'accès au réseau, soit 53 ¢ taxes comprises, peu importe ta consommation. 
leprix

3. Les 40 kWh se cumulent sur toute la période. Le seuil n'est pas appliqué jour par jour : c'est un total pour la période de facturation. Pour tes 32 jours, ça donne 32 × 40 = 1 280 kWh à 8,12 ¢, puis tout le reste à 12,81 ¢. Une journée tranquille à 20 kWh laisse donc 20 kWh au premier prix, qui serviront une journée froide. Tant que ta moyenne reste sous 40 kWh par jour, tout ton kWh est au premier prix, même si certaines journées dépassent le seuil.

Avec tes chiffres de la période (1 989 kWh sur 32 jours) :

|	            | kWh      | Prix (taxes incl.) | Montant  |
| ------------- | -------- | ------------------ | -------- |
| 1re tranche   | 1 280    | 8,12 ¢             | 103,97 $ |
| 2e tranche    | 709      | 12,81 ¢            | 90,83 $  |
| Frais d'accès	| 32 jours | 53,07 ¢            | 16,98 $  |
| Total         |          |                    | 211,78 $ |

Le prix moyen du kWh sur la période est de 9,79 ¢, ou 10,65 ¢ si on inclut les frais d'accès. Ce dernier correspond au « 0,11 $/kWh » qu'affiche Hydro-Québec.

Ce que ça veut dire pour ta charte

La ligne grise applique les 40 kWh à chaque journée prise seule. C'est utile pour situer une journée, mais la facture compense entre les jours. Les journées sous la ligne de 40 kWh du début novembre ont laissé du kWh au premier prix, qui a absorbé une partie des pics des 13, 16 et 28 novembre. C'est pour ça que le calcul de la période (heatlog_cout_periode) est le chiffre exact, et la ligne quotidienne un indicateur.

La conséquence pratique, c'est qu'en hiver ta moyenne dépasse nettement 40 kWh par jour. Chaque kWh que tu ajoutes ou que tu économises vaut alors 12,81 ¢, peu importe l'appareil ou l'heure de la journée. C'est le sens du coût marginal du chauffage.

![Consommation vs seuil de 40 kWh et prix moyen du kWh](ChartePrix.png)
![Tarifs 2026](HQ_Tarifs_2026.png)