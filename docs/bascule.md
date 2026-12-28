# Bascule de la prod vers homeOS installé par le deployer

Procédure pour passer le RPi des stacks lancées à la main (`/home/pi/homeos-deploy/*/`) à
homeOS piloté par le deployer et le store du portail (`/home/pi/homeos/`). **Tout se lance à la
main, par Thomas** : aucun script n'agit seul sur le RPi.

Principe : l'ancien dossier `/home/pi/homeos-deploy/` n'est **jamais modifié** (on l'arrête, on
le sauvegarde, on en lit une copie). Le retour arrière consiste donc à relancer les anciennes
stacks.

| Outil | Où | Rôle |
|---|---|---|
| `scripts/backup-current.sh` | RPi (root) | Arrête les stacks, sauvegarde tout (bases vérifiées, archive, volume Mosquitto, sommes SHA-256) |
| `scripts/prepare-imports.sh` | poste (dépôt homeOS) | Range les données dans `imports/<id>/`, convertit les anciennes configs dans `imports/.configs/<id>.yml` |
| `scripts/old_config.py` | (appelé par le précédent) | Configs tirées des anciens composes : escarcelle, datasette, zigbee2mqtt, jobsmith |

## Prérequis

- Les images sont publiées sur ghcr (amd64 + arm64) par la CI, en `:latest` :
  `homeos-deployer`, `homeos-portal` (version avec store et profils), `homeos-databroker`,
  `homeos-dashboard`, `homeos-extendeddashboard`, `homeos-datasette`, `homeos-file-transfer`,
  `jobsmith`, `homeos-escarcelle-server`, `homeos-vigie-edge`. Vérifier sur le RPi :
  `docker pull ghcr.io/tgoeury/homeos-deployer:latest` (et de même pour les autres, ce qui
  avance aussi les téléchargements).
- Sur le poste : les venvs des services à jour (`promote.sh --rebuild <projet>` au besoin) ; les
  convertisseurs s'exécutent avec le venv de leur projet.
- Place libre sur le RPi : environ deux fois la taille de `/home/pi/homeos-deploy` (archive +
  données reprises). `du -sh /home/pi/homeos-deploy`.
- Un créneau calme : de l'étape 1 à la fin de l'étape 5, la domotique et les dashboards sont
  coupés (compter une heure ; les capteurs Zigbee continuent d'émettre, les mesures de la
  coupure sont perdues).
- **Répétition conseillée** : `sudo ./backup-current.sh --restart` fait une sauvegarde complète
  puis relance les stacks ; s'en servir pour essayer `prepare-imports.sh` sur le poste sans
  couper la prod. Avant la vraie bascule, refaire une sauvegarde sans `--restart`.

## 1. Sauvegarde

Copier `prod/deployer/scripts/backup-current.sh` sur le RPi, puis :

```bash
sudo ./backup-current.sh --dry-run     # stacks, bases SQLite, volumes : vérifier la liste
sudo ./backup-current.sh               # arrête les stacks, sauvegarde ; elles restent arrêtées
```

Résultat : `/home/pi/homeos-bascule-<AAAAMMJJ-HHMMSS>/` (0700, propriétaire `pi`). Le script
sort en erreur si une base n'a pas passé `integrity_check` : **ne pas continuer** dans ce cas
(relancer les stacks, examiner la base).

**Copier la sauvegarde sur le NAS avant toute autre étape**, puis sur le poste :

```bash
rsync -a pi@192.168.1.19:/home/pi/homeos-bascule-<date>/ ~/homeos-bascule-<date>/
```

Elle contient tous les secrets de la prod (configs, `vigie.env`, `.env`) : ni dépôt, ni
partage, ni pièce jointe.

## 2. Arrêt définitif des anciennes stacks

Les ports (80, 1883, 8001, 8050…8110, 8080) doivent être libres pour les nouveaux services :

```bash
for d in /home/pi/homeos-deploy/*/; do (cd "$d" && docker compose down); done
docker ps -a        # plus aucun ancien conteneur (homeos-agents compris, voir plus bas)
```

`down` sans `-v` : le volume Mosquitto et tous les dossiers restent en place pour le retour
arrière.

## 3. Amorçage du deployer

```bash
docker run -d --name homeos-deployer --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /home/pi/homeos:/home/pi/homeos \
  -e HOMEOS_DEPLOY_DIR=/home/pi/homeos \
  -e HOMEOS_PUBLIC_HOST=192.168.1.19 \
  -e HOMEOS_HOST_LABEL=rpi \
  ghcr.io/tgoeury/homeos-deployer:latest
docker logs -f homeos-deployer       # attendre « Portail : http://192.168.1.19/ »
```

Le deployer installe le socle : Mosquitto (1883), le portail (80), Watchtower. Voir
`prod/deployer/README.md` (amorçage, dépannage).

## 4. Mot de passe admin et données à reprendre

1. `http://192.168.1.19/admin` → « Créer le mot de passe admin ».
2. Sur le poste, préparer les reprises (`--dry-run` d'abord) :

   ```bash
   mkdir -p ~/homeos-staging
   prod/deployer/scripts/prepare-imports.sh --dry-run ~/homeos-bascule-<date> ~/homeos-staging
   prod/deployer/scripts/prepare-imports.sh ~/homeos-bascule-<date> ~/homeos-staging
   rsync -a ~/homeos-staging/imports/ pi@192.168.1.19:/home/pi/homeos/imports/
   ```

   `pi` est l'uid 1000, celui du portail : les fichiers lui appartiennent sans autre réglage.

Ce que prépare le script :

| Reprise (`imports/`) | Source dans l'ancienne prod |
|---|---|
| `data_broker/` | `dashboard/dashboard_data/` (cache.db, downloads/, weather_daily_mean.txt) |
| `main_dashboard/` | `dashboard/home_model/*.onnx` |
| `escarcelle/` | `services/escarcelle_data/` (dashboard.secret compris : le cookie du PIN reste valable) |
| `jobsmith/` | `services/jobsmith/data/` |
| `vigie/` | `services/vigie/data/` |
| `zigbee2mqtt/` | `infra/z2m-data/` (configuration.yaml, clé réseau, appareils appairés) |

Les bases SQLite reprises sont les **copies vérifiées** de la sauvegarde (`db/`), jamais la copie
brute avec un journal `-wal` orphelin.

| Config (`imports/.configs/`) | Convertie depuis |
|---|---|
| `data_broker.yml`, `main_dashboard.yml`, `extended_dashboard.yml` | `dashboard/config_dashboard.py` (`tools/convert_config.py` de chaque service) |
| `file_transfer.yml` | `dashboard/config_filetransfer.py` (anciens jobs → liste `folders` : service + sous-dossier) |
| `vigie.yml` | `services/vigie.env` (`tools/convert_env.py`) |
| `escarcelle.yml` | variables `ESCARCELLE_*` de `services/docker-compose.yml` |
| `datasette.yml` | jeton (résolu avec `dashboard/.env`), `--setting`, `datasette/metadata.json` |
| `zigbee2mqtt.yml` | `devices` de `infra/docker-compose.yml` |
| `jobsmith.yml` | `config.json` de l'ancienne image (copié par la sauvegarde) |

`imports/.configs/` est masqué dans le portail (nom en « . ») et jamais copié dans `data/`.
Un service sans fichier converti reçoit la config par défaut de sa fiche.

**Non repris, volontairement** : le volume Mosquitto (messages retenus de l'ancien registre, aux
fiches périmées : les services se réannoncent, Zigbee2MQTT republie l'état des appareils) et
l'ancien `portal/data` (registre seulement, reconstruit par les annonces). Les deux restent dans
la sauvegarde.

## 5. Installation, dans cet ordre

Pour chaque service : Store → fiche → **Installer**. À l'étape « Configuration », mode expert :
coller le contenu de `imports/.configs/<id>.yml` (afficher sur le RPi :
`cat /home/pi/homeos/imports/.configs/<id>.yml`). À l'étape « Reprendre des données
existantes » : choisir `imports/<id>`. Ports : garder ceux proposés (ceux de l'ancienne prod).

1. **Mosquitto** : déjà installé (socle).
2. **zigbee2mqtt** (reprise `zigbee2mqtt`) : `adapter_path` repris tel quel (`/dev/ttyUSB0`) ;
   mieux, le remplacer par le chemin stable `ls -l /dev/serial/by-id/`.
3. **data_broker** (reprise `data_broker`, la plus grosse : cache.db).
4. **main_dashboard** (reprise `main_dashboard` : modèles ONNX), **extended_dashboard**,
   **datasette** (pas de reprise : il lit la base de data_broker).
5. **jobsmith**, **escarcelle**, **vigie** (reprise de chacun).
6. **file_transfer** : installable **à tout moment**. Sa config convertie liste des dossiers
   (`folders`) de data_broker, jobsmith et escarcelle : le portail refuse un dossier dont le
   service n'est pas encore installé et le dit (`folders[i].service : « x » n'est pas
   installé`). Soit l'installer après ces services, soit retirer ces dossiers de la config
   collée puis les rajouter plus tard depuis sa page (`http://192.168.1.19:8120`, mot de
   passe admin du portail).

Le rapport de reprise de l'assistant liste les fichiers repris et l'état de chaque base
(`integrity_check`). Une base corrompue annule l'installation sans rien démarrer.

Une fois tout installé : supprimer les configs converties, sur le RPi et sur le poste.

```bash
rm -rf /home/pi/homeos/imports/.configs        # RPi
rm -rf ~/homeos-staging                        # poste
```

## 6. Vérifications

Page **Installés** : chaque service `running`, sans erreur de validation ; la page d'accueil du
portail montre toutes les cartes (registre MQTT), cliquables. Puis, service par service :

| Service | Vérifier |
|---|---|
| zigbee2mqtt | `http://192.168.1.19:8080` : appareils présents, « dernier vu » qui avance |
| data_broker | `curl http://192.168.1.19:8060/health` → `ok` ; nouvelles mesures dans cache.db |
| main_dashboard | `:8050` : courbes à jour, historique d'avant la bascule présent ; « Modèle » chargé |
| extended_dashboard | `:8070` : pages et météo |
| datasette | `:8001` avec le jeton (`Authorization: Bearer …`) ; sans jeton : refus |
| jobsmith | `:8090` : annonces et CV présents |
| escarcelle | `:8100` : données ; les téléphones synchronisent sans nouvel appairage |
| vigie | `:8110` : historique ; l'appli se connecte ; un message Synology Chat reçoit un accusé |
| file_transfer | `:8120` : dossiers listés ; après la première passe, « Dernières sauvegardes » en « Réussie » (sinon le détail de l'échec) ; `curl :8120/health` → `ok` |

Puis **Tout sauvegarder** (page Installés) : première sauvegarde du nouvel homeOS.

## 7. Retour arrière

Les anciens dossiers n'ont pas été touchés :

```bash
docker rm -f homeos-deployer
docker ps -aq --filter label=org.homeos.service | xargs -r docker rm -f   # services posés par le deployer
cd /home/pi/homeos-deploy/infra && docker compose up -d           # Mosquitto, Zigbee2MQTT d'abord
for d in portal dashboard services brain; do (cd /home/pi/homeos-deploy/$d && docker compose up -d); done
```

`/home/pi/homeos/` reste en place (pour une nouvelle tentative : `mv /home/pi/homeos
/home/pi/homeos.essai1`, puis reprendre à l'étape 3). Si un ancien dossier avait été abîmé, la
sauvegarde de l'étape 1 le restitue : `sudo tar --numeric-owner -xzf homeos-deploy.tar.gz -C
/home/pi` (après `sha256sum -c SHA256SUMS`).

## Points d'attention

- **Port 80** : tenu par l'ancien portail jusqu'à l'étape 2. Si l'amorçage échoue sur un port
  occupé : `sudo ss -ltnp | grep -E ':(80|1883) '`.
- **Clé Zigbee** : un seul conteneur peut l'ouvrir. L'ancien zigbee2mqtt doit être arrêté
  (étape 2) ; avec `/dev/serial/by-id/…`, un changement de port USB ne casse plus rien. Le
  dossier repris garde la clé réseau et la liste des appareils appairés : **ne pas** laisser
  Zigbee2MQTT démarrer sans la reprise (il créerait un nouveau réseau, et il faudrait réappairer
  chaque appareil).
- **Appareils appairés** (escarcelle, Vigie) : même adresse (`192.168.1.19`), mêmes ports, mêmes
  bases : rien à refaire sur les téléphones. Les applis demandent ensuite « Qui êtes-vous ? »
  (profils homeOS).
- **homeos-agents** (`brain/`) : hors catalogue. Il montait
  `homeos-deploy/dashboard/dashboard_data/cache.db` : s'il doit tourner après la bascule, pointer
  son montage vers `/home/pi/homeos/services/data_broker/data/cache.db` (sans `:ro` : base en
  WAL) dans son compose, puis `docker compose up -d` dans `brain/`.
- **Mémoire** : le RPi a peu de RAM libre ; installer les services un par un et attendre que
  chacun soit `running` avant le suivant.
- **Modèles ONNX** : s'ils n'ont pas été repris, les renvoyer depuis le lab
  (`dev/home_model/push_model.py`, voir son README) une fois `models.push_token` posé dans la
  config de main_dashboard.
