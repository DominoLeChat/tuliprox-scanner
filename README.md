# tuliprox-scanner

Teste en arrière-plan toutes les sources de chaque chaîne d'une cible Tuliprox et range chaque groupe de secours
(failover) dans le bon ordre : la meilleure source **qui marche** en premier, un secours du même codec juste
derrière, et les sources lentes, coupées ou au son dégradé à la fin.

L'ordre est envoyé à Tuliprox par son API (le même chemin que l'éditeur de l'interface web). Il est appliqué à
chaud, sans redémarrage.

## Ce qu'il fait

| Quand | Quoi |
|---|---|
| Chaque nuit (01:00–06:30 par défaut) | **Analyse complète** : chaque source est lue ~40 s chez le fournisseur, sur tous les comptes en parallèle (réglable). Une erreur de connexion est réessayée une fois, comme le fait Tuliprox. L’ordre est envoyé à Tuliprox toutes les 2 min pendant l’analyse. |
| En journée, toutes les 3 h | **Contrôle rapide** : la 1re source de chaque chaîne est lue 20 s, sur le compte de secours seulement. Si elle ne démarre pas, la suivante est essayée et passe devant. |
| Le soir (19:00–22:30 par défaut) | **Test du soir** : les 3 meilleures sources des chaînes prioritaires sont lues comme la nuit, à l'heure où les fournisseurs sont chargés. |
| Au démarrage du conteneur | Analyse complète si la dernière date de plus de 24 h. |
| À la demande | Boutons dans l'interface : analyse complète, contrôle rapide, une seule chaîne, recommencer l'analyse depuis le début, tout réinitialiser (efface l'historique des tests). |
| Dès que quelqu'un regarde | Les tests s'arrêtent tout de suite (moins de 2 s) et reprennent 15 min après le dernier visionnage. |

Pour chaque source il mesure :
- le délai avant la 1re image ;
- la vitesse tenue après la rafale de démarrage (sous 0,9x, Tuliprox change de source) ;
- les coupures et les gels qu'un lecteur aurait subis ;
- le codec, la résolution, les images/s, et les débits vidéo et audio.

Les pannes que Tuliprox a vues pendant un vrai visionnage comptent aussi.

La fiabilité combine tous les tests, les récents pesant plus (demi-vie de 3 jours). Les sources au-dessus du seuil
(90 %) sont classées par qualité, les autres viennent après, par fiabilité.

## Installation (Docker Compose / Dockhand)

```yaml
services:
  tuliprox-scanner:
    image: ghcr.io/dominolechat/tuliprox-scanner:latest
    container_name: tuliprox-scanner
    restart: unless-stopped
    ports:
      - "8097:8080"
    environment:
      - TZ=Europe/Paris
      - TULIPROX_URL=http://tuliprox:8901
      - TULIPROX_UTILISATEUR=admin              # identifiant de l'interface web de Tuliprox
      - TULIPROX_MOT_DE_PASSE=motdepasse
      - TULIPROX_CIBLE=france_tv                # la cible dont on range les groupes
      # - MOT_DE_PASSE_UI=...                   # protège l'interface du scanner (facultatif)
    volumes:
      - /DATA/AppData/tuliprox-scanner:/data
      - /DATA/AppData/tuliprox/config/source.yml:/tuliprox/source.yml   # en écriture : changement d'URL
      - /DATA/AppData/tuliprox/config/api-proxy.yml:/tuliprox/api-proxy.yml   # en écriture : chaînes masquées
      - /var/run/docker.sock:/var/run/docker.sock                       # redémarrage de Tuliprox (facultatif)
    networks:
      - tuliprox

networks:
  tuliprox:
    external: true
    name: tuliprox_default
```

Le scanner lit les comptes du fournisseur (entrées et alias, `${env:…}` compris) dans le `source.yml` de Tuliprox.
Il ne l'écrit que pour changer l'URL d'un compte (onglet Serveurs). Sans ce besoin, montez-le en `:ro` et retirez le
socket Docker. On peut aussi les donner dans `COMPTES_FOURNISSEUR` (JSON :
`[{"entree":"motherboard","nom":"motherboard","url":"http://…","utilisateur":"…","mot_de_passe":"…","priorite":0}]`).

### À régler dans Tuliprox

- **`probe_live: false`** sur l'entrée. Avec la politique `priority`, les sondages de Tuliprox ne changent pas
  l'ordre, et ils occupent la connexion du fournisseur. Le scanner attend alors qu'elle se libère.
- Les groupes de secours doivent être actifs sur la cible (`failover_groups`).
- Le scanner remplace l'ordre (`order`) des groupes dans `failover.yml`. Le reste du fichier est gardé : groupes
  manuels à sélecteurs, exclusions, noms. Le contenu d'origine est sauvegardé une fois dans
  `/data/sauvegarde-ordre-avant-scanner.json`.

### Comparaison des serveurs

Un fournisseur donne souvent plusieurs URL, interchangeables entre ses comptes, et elles ne se valent pas. Dans
**Réglages › Serveurs**, collez-les (une par ligne, ou le message du revendeur tel quel). Chaque URL est essayée avec
chaque compte de Tuliprox (identifiants lus dans `source.yml`) ; celles qui refusent un compte sont écartées pour lui.
L'URL actuelle de chaque compte est ajoutée d'office.

La comparaison :
1. teste la connexion de chaque URL (API `player_api.php`) et écarte celles qui ne répondent pas ;
2. mesure le temps de réponse des autres (médiane de 5 appels) ;
3. teste des chaînes tirées au hasard, avec toutes leurs sources, sur chaque URL (2 chaînes par défaut) ;
4. classe les URL qui marchent (note, puis vitesse, puis temps de réponse) et, si l'ordre change, même d'un point,
   écrit cette liste dans `source.yml` sous forme de bloc `provider:` (`url: provider://scanner_<compte>`) : Tuliprox
   utilise la première et passe à la suivante si elle tombe (copie de l'ancien fichier dans `/data/sauvegardes`) ;
5. attend que personne ne regarde, redémarre Tuliprox, et relance une analyse complète si la 1re URL a changé
   (l'historique des tests est gardé).

Elle se lance à la main (page d'accueil ou onglet Serveurs) et d'elle-même avant l'analyse de nuit tous les 7 jours (réglable).
Le redémarrage passe par le socket Docker : quiconque y accède contrôle tout Docker sur la machine, donc gardez
l'interface sur le réseau local ou protégez-la avec `MOT_DE_PASSE_UI`. Sans socket, le fichier est modifié et le
scanner demande de redémarrer Tuliprox à la main.

### Sources gratuites (entrées M3U, iptv-org)

Un groupe de secours peut aussi contenir des chaînes d'une entrée M3U de Tuliprox, par exemple la liste iptv-org
filtrée que sert [xmltvfr-tuliprox](https://github.com/DominoLeChat/xmltvfr-tuliprox) (`/iptvorg.m3u`). Le scanner
lit l'adresse de la liste dans `source.yml` (entrée `type: m3u`), y retrouve chaque source par son titre et la teste
à sa propre adresse, comme les autres : délai, vitesse, coupures, codec, résolution. Elle est donc classée face aux
sources du fournisseur et ne passe devant que si elle est meilleure ou si celles du fournisseur tombent.

**Ajout automatique.** Collez l'adresse de la liste dans **Réglages › Sources gratuites**
(ex. `http://192.168.0.16:8095/iptvorg.m3u`). Le scanner :
1. ajoute à `source.yml` (monté sans `:ro`) une entrée M3U `iptvorg`, avec le guide `xmltvfr.xml.gz` du même service,
   et la rattache à la source de la cible ; le reste du fichier est gardé à l'identique (copie dans
   `/data/sauvegardes`), puis Tuliprox est redémarré, jamais pendant un visionnage ;
2. ajoute chaque flux de la liste au groupe de secours manuel de sa chaîne, reconnu par l'identifiant du guide
   (`xfr.Arte.fr`) ou par le nom, sous forme de sélecteur `{ input: iptvorg, name: "Arte (iptv-org)" }` : il
   survit à un changement d'identifiant du flux dans Tuliprox. Le scanner le classe ensuite avec les autres sources.
   Les groupes manuels à sélecteurs écrits à la main (`name_regex`…) et les groupes automatiques ne sont pas touchés.

Les sources HLS (`.m3u8`) sont lues comme par un lecteur : meilleure qualité de la playlist, départ 3 segments avant
le direct, puis chaque nouveau segment. Ces sources ne passent ni par le limiteur ni par les pauses de sécurité du
fournisseur (chacune est sur son propre serveur) et ne sont pas concernées par la comparaison des serveurs.

### Fournisseurs (essais et comparaison)

L'onglet **Fournisseurs** compare ceux de Tuliprox et ceux que vous essayez, et s'occupe des essais de bout en bout.

**Ajouter un fournisseur à l'essai** (« + Ajouter un fournisseur ») :
- **Xtream** : collez le message du revendeur tel quel. Les serveurs et les identifiants sont repris des liens
  `get.php?username=…&password=…` et des lignes « Utilisateur : … / Mot de passe : … » ; sinon remplissez les champs.
- **Liste M3U** : son adresse. Le bouton « Toutes les chaînes gratuites iptv-org » remplit la liste iptv-org complète
  de la France, non filtrée (`https://iptv-org.github.io/iptv/countries/fr.m3u`), pour la comparer à la liste filtrée
  et aux fournisseurs payants.
- Prix par mois, dates de début (aujourd'hui par défaut) et de fin d'essai, note.

À l'enregistrement, le scanner choisit le serveur le plus rapide qui accepte le compte, lit le catalogue (une seule
requête) et y retrouve les chaînes de la cible de Tuliprox : par l'identifiant du guide, puis par le nom (« FR: TF1
FHD », « |FR| TF1 » et « TF1 (1080p) » sont TF1). Pour chaque chaîne il garde les 2 meilleurs flux annoncés
(catégorie française, puis 4K, FHD, HD ; réglable). La page du fournisseur montre les chaînes retrouvées et la liste de
celles qu'il n'a pas. Identifiants gardés dans `/data`, jamais renvoyés à l'interface.

**Dans Tuliprox, le meilleur flux tous fournisseurs confondus** (case « Utiliser dans Tuliprox », cochée par défaut) :
une fois le catalogue vérifié, le scanner ajoute l'essai comme entrée de Tuliprox (`essai_<nom>`, marquée d'un
commentaire `# ajouté par tuliprox-scanner`) dans `source.yml` et dans la source de la cible, avec le serveur choisi,
garde une copie de l'ancien fichier dans `/data/sauvegardes` et redémarre Tuliprox. Ses flux retrouvés rejoignent les
groupes de secours (sélecteurs `{input, name}`, dans `members` des groupes manuels et `order` des groupes auto) et sont
classés avec ceux des autres fournisseurs : si TF1 marche mieux sur iptv-org, M6 sur le fournisseur 2 et ARTE sur le
3, chacun passe en premier sur sa chaîne, et c'est lui que lit Stremio. Décocher la case ou supprimer l'essai retire
son entrée (et seulement les entrées marquées). Rien n'est écrit si les comptes sont donnés en JSON
(`TULIPROX_COMPTES`) ou si `source.yml` est en lecture seule : l'erreur s'affiche dans la fiche de l'essai.

**Comparaison** : « Comparer maintenant », ou d'elle-même chaque nuit juste après l'analyse de nuit, jusqu'à 09:00
(Réglages › Essais). Les flux des essais sont lus comme ceux de Tuliprox (même durée, même notation), chaque fournisseur
avec sa propre limite de connexions ; personne ne regarde pendant les tests (sinon ils attendent). Ce qui n'est pas fini
reprend la nuit suivante par les flux testés il y a le plus longtemps. Interrompue par une réparation ou un « Tester »,
elle reprend ensuite là où elle en était, avec la même heure limite. À la fin, un **bilan** : classement par score,
chaînes en panne par nuit, qualité, et l'écart de chaque essai avec le meilleur fournisseur actuel. Il s'affiche en haut
de l'onglet et part sur Telegram (notification « Bilan de la comparaison des fournisseurs »).

**Comparatif** : tous les fournisseurs côte à côte sur 7 jours, 30 jours, depuis le début des essais ou sur tout
l'historique (60 jours), avec une pastille « meilleur » sur chaque ligne :

| Indicateur | Comment il est calculé |
|---|---|
| Score global (sur 100) | 40 % disponibilité, 30 % qualité, 15 % stabilité, 15 % démarrage |
| Chaînes en panne en moyenne | Chaque nuit, les chaînes du fournisseur dont aucune source n'a marché, en moyenne (et en %) ; pire nuit |
| Qualité moyenne (sur 100) | La meilleure source qui marche de chaque chaîne : résolution, images/s, débit vidéo et son |
| Stabilité | Note moyenne de tous les tests (gels, lenteur, coupures comptent) |
| Démarrage, vitesse, gels | Médiane du délai avant la 1re image, vitesse moyenne, gels par test |
| Tests en échec, refus du fournisseur | Part des tests sans image ; part des refus (HTTP 401, 403, 429, 5xx, connexion impossible), signe de saturation |
| Pannes pendant un visionnage | Signalées par Tuliprox (fournisseurs de Tuliprox seulement) |
| 1080p, 50 images/s, HEVC | Part des chaînes dont la meilleure source l'est |
| Chaînes proposées, exclusives, en 1re place | Chaînes de la cible qu'il a, celles que lui seul a, celles où sa source passe en premier dans Tuliprox |
| Prix, prix par chaîne qui marche | À partir du prix par mois saisi |
| Connexions max, fin d'abonnement | Lues chez le fournisseur ; comptes refusés signalés |

Seuls les tests complets comptent (analyse de nuit, comparaison des essais, réparations, bouton « Tester ») : le
contrôle rapide de journée ne lit que la 1re source. « Chaînes communes à tous » compare les fournisseurs sur les mêmes
chaînes ; « Listes gratuites » ajoute ou retire les listes M3U. Chaque fournisseur a sa page : chaînes en panne nuit par
nuit, celles qui tombent le plus souvent, **chacun de ses flux comme sur la page Chaînes** (sûreté, meilleur flux,
image, son, dernier test, historique en cliquant) avec **sa place dans Tuliprox** (« 1re sur 4 : c'est lui que lit
Stremio », ou le fournisseur qui passe devant), et sa fiche (prix, dates, note). La fin d'essai est rappelée la veille par
Telegram.

Un fournisseur peut aussi être comparé en l'ajoutant comme entrée de Tuliprox (source.yml, cible, groupes de secours) :
il est alors testé par l'analyse de nuit, avec ses comptes et sa limite de connexions, et classé avec les autres. Les
URL collées dans Réglages › Serveurs sont essayées avec tous les comptes de Tuliprox : celles d'un autre fournisseur
refusent le compte et sont écartées pour lui.

### Sécurité (anti-bannissement)

Toutes les connexions du scanner à un fournisseur (flux et appels d'API, tous ses comptes confondus) passent par un
limiteur : 10 par minute au plus, espacées régulièrement. Chaque fournisseur (entrée de Tuliprox) a le sien. Après 4 refus de suite pour un compte (HTTP 401, 403, 5xx
ou connexion impossible ; une chaîne absente, HTTP 404, ne compte pas), ce compte est mis en pause 15 min, puis 30,
60… jusqu'à 4 h en cas de récidive. HTTP 429 met en pause tout de suite. La pause s'affiche sur l'accueil et peut
être levée à la main. Tout se règle dans Réglages › Sécurité. Tuliprox lui-même n'est pas concerné.

### Reprise de l'analyse

Une analyse complète interrompue (redémarrage du conteneur, mise à jour, bouton Arrêter) reprend là où elle en était,
tant que la façon de mesurer, la cible, les comptes et leurs serveurs n'ont pas changé, et pendant 3 jours. Après un
redémarrage, elle reprend d'elle-même ; après « Arrêter », le bouton « Reprendre l'analyse » la relance.
La nuit, « Arrêter » vaut jusqu'au lendemain : ni l'analyse de nuit ni la comparaison des essais ne repartent.
« Recommencer l'analyse depuis le début » (Réglages › Avancé) repart de zéro en gardant l'historique.

### Chaînes masquées

Une chaîne dont aucune source ne marche à la fin d'une analyse complète est retirée de la liste (M3U, Xtream, guide)
de tous les utilisateurs de la cible. Le scanner ajoute pour cela un filtre de contenu à chaque utilisateur de la cible
dans `api-proxy.yml`, que Tuliprox recharge à chaud : pas de mise à jour de playlist ni de redémarrage. Un filtre déjà
présent sur un utilisateur est gardé (`(son filtre) AND (filtre du scanner)`). La chaîne reste dans les groupes de
secours : elle est retestée à chaque analyse et revient dès qu'un test (analyse, contrôle, réparation, bouton
« Tester ») lui trouve une source qui marche. Par sécurité, rien de plus n'est masqué si plus de 30 % des chaînes
sont en panne en même temps (panne du fournisseur). Une copie de l'ancien fichier est gardée dans
`/data/sauvegardes`. Réglages › Classement pour désactiver ou ajuster.

### Test du soir

L'analyse complète a lieu la nuit, quand les fournisseurs sont peu chargés. Une fois par soirée, si personne ne regarde
depuis 15 min, le scanner reteste donc les meilleures sources des chaînes prioritaires (Réglages › Classement ; sans
chaîne prioritaire, les 15 premières de la liste) : toutes les 1res sources d'abord, puis les 2es… Ces tests comptent dans
la fiabilité comme ceux de la nuit : une source saturée le soir perd sa place. Ils n'entrent pas dans la comparaison des
fournisseurs. Si quelqu'un allume la TV, le test s'arrête et reprend plus tard dans la soirée. Réglages › Planning pour
les heures, le nombre de chaînes et de sources, ou pour le désactiver.

### Réparation rapide

Quand une source lâche pendant qu'on regarde (Tuliprox le signale dans son état de santé), la chaîne est retestée
2 min après la fin du visionnage (réglable), avant tout le reste : une analyse complète en cours est mise de côté puis
reprend là où elle en était. Le nouvel ordre est envoyé à Tuliprox aussitôt. Une même chaîne n'est pas réparée plus
d'une fois toutes les 30 min.

### Suivi des visionnages

Le scanner note le nombre d'utilisateurs et de connexions fournisseur ouvertes par Tuliprox (relevé toutes les 2 à
10 s, gardé 60 jours). La carte **Visionnage** de l'accueil donne, sur 7 jours, le maximum atteint, les passages au-dessus de la
limite (**Réglages › Visionnage**, 2 par défaut) et les pannes de source que Tuliprox a vues. Au-delà de 15 s, un
dépassement part sur Telegram. Le scanner observe seulement : il ne coupe personne, et ne voit pas les saccades propres
au lecteur ou au réseau du spectateur.

### Notifications Telegram

Dans **Réglages › Notifications**, collez le jeton du bot et l'identifiant du chat (ceux de Tuliprox conviennent :
`config.yml › messaging › telegram`), puis cochez ce qui vous intéresse : chaîne réparée, chaînes sans source qui
marche, pause de sécurité, changement de serveur, Tuliprox injoignable (après 5 min), abonnement qui expire (moins de
24 h avant la date donnée par le fournisseur), trop d'utilisateurs en même temps, fin d'analyse, mise à jour du scanner. Un bouton envoie un message de
test.

## Interface

`http://<serveur>:8097`

Les onglets sont en haut de page et l'onglet ouvert reste le même après un rechargement (`#chaines`, `#reglages`…).
Hors de l'accueil, l'état de Tuliprox et l'opération en cours tiennent dans un bandeau.

- **Accueil** : l'état de Tuliprox, l'opération en cours avec le temps restant estimé et l'heure de fin (avec
  Arrêter ; pendant une comparaison des serveurs, le détail URL par URL en direct), puis deux cartes : **Chaînes** (chaînes
  fiables, prochaines analyses, boutons « Analyser toutes les chaînes » ou « Reprendre l'analyse » et « Contrôle
  rapide ») et **Serveurs** (serveur actuel et date d'expiration de chaque compte, dernière comparaison, « Comparer les serveurs »).
  La carte **Cette nuit** montre ce que la dernière analyse de nuit a changé : 1res sources remplacées, chaînes tombées
  en panne, chaînes revenues.
- **Chaînes** : tri (moins sûres, test le plus ancien ou le plus récent) et filtre par thème. « Tester » lance le test d'une chaîne tout de suite, avant la file, l'analyse et le contrôle en cours (qui
  reprend ensuite), sans le délai après un visionnage. Si quelqu'un regarde, une confirmation propose de tester
  quand même (son image peut se couper quelques secondes) ou d'attendre la fin du visionnage. La sûreté estimée de chaque chaîne, sa 1re source, et en dépliant, toutes les sources avec leur
  fiabilité, leur qualité, leur dernier test et la raison de leur place. Un clic sur une source affiche son
  historique.
- **Fournisseurs** : bilan des essais et « Comparer maintenant », comparatif côte à côte (score, chaînes en panne,
  qualité…), une page par fournisseur, et « + Ajouter un fournisseur » pour un essai.
- **Serveurs** : résultat de la dernière comparaison des URL, compte par compte.
- **Réglages** : une recherche et des onglets (Planning, Mesure, Classement, Serveurs, Visionnage, Notifications, Sécurité…). L'onglet **Avancé** regroupe
  les actions rares : lever une pause de sécurité, appliquer l'ordre, recharger la liste des chaînes, recommencer l'analyse depuis le début, tout
  réinitialiser (avec confirmation).
- **Journal** : les derniers évènements.
- En haut, la version de l'image et si une mise à jour est disponible (vérifié toutes les 6 h auprès de GitHub).

## Variables d'environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `TULIPROX_URL` | `http://tuliprox:8901` | Adresse de Tuliprox |
| `TULIPROX_UTILISATEUR` / `TULIPROX_MOT_DE_PASSE` | | Identifiant de l'interface web de Tuliprox |
| `TULIPROX_CIBLE` | `france_tv` | Cible (target) à ranger |
| `SOURCE_YML` | `/tuliprox/source.yml` | Fichier des entrées de Tuliprox |
| `COMPTES_FOURNISSEUR` | | Comptes en JSON, à la place du source.yml |
| `MOT_DE_PASSE_UI` | | Mot de passe de l'interface (n'importe quel identifiant) |
| `TULIPROX_CONTENEUR` | `tuliprox` | Nom du conteneur à redémarrer |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Socket Docker |
| `PORT` | `8080` | Port de l'interface dans le conteneur |

Les commandes de l'API (`POST /api/…`) exigent `Content-Type: application/json` : une page d'un autre site ne peut pas
en envoyer au scanner à votre insu.

## Développement

```bash
pip install pyyaml
python -m unittest discover tests
```

`tests/faux_fournisseur.py` et `tests/faux_tuliprox.py` simulent un fournisseur (sources bonnes, lentes, coupées,
muettes, son dégradé…) et l'API de Tuliprox, pour essayer le tout de bout en bout.
