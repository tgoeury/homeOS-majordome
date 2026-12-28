# homeOS Majordome

Porte d'entrée de homeOS : un petit conteneur, **seul composant à parler à Docker**, qui installe le socle (Mosquitto, portail, Watchtower) puis applique ce que le portail lui demande. Le portail n'a jamais accès au socket Docker : il écrit l'**état voulu** dans un dossier, Majordome le valide et l'applique.

- **Rôle** : installateur de base, réconciliation de l'état voulu, sauvegardes, mises à jour
- **Stack** : Python 3.12, PyYAML, watchfiles, httpx ; CLI `docker` + plugin `compose` embarqués
- **Image** : `ghcr.io/tgoeury/homeos-majordome` (amd64 + arm64), aucun port exposé, cible < 40 Mo de RAM

## Fonctionnement

```
 navigateur ──▶ portail (non-root, sans socket)
                   │ écrit services/<id>/, requests/        lit status.json
                   ▼                                              ▲
            /home/pi/homeos/  ◀── surveille ── homeos-majordome ───┘
                                                    │
                                                    └── /var/run/docker.sock
```

1. Majordome surveille le dossier homeOS (inotify, anti-rebond 2 s) et fait en plus une passe complète toutes les 60 s. Quand tous les services (hors socle) sont coupés, il passe **au ralenti** : une passe tous les quarts d'heure, avec réveil à l'heure du prochain changement d'horaire ou dès que le portail écrit une demande.
2. À chaque passe : il traite les requêtes (`requests/`), valide chaque `services/<id>/compose.yml`, lance `docker compose up` / `stop` / `down` selon `.desired`, en respectant les dépendances (`x-homeos.depends_on`).
3. Il écrit `status.json` (état réel, erreurs, mises à jour disponibles), que le portail affiche.

La passe est **idempotente** : un service n'est recréé que si son état réel diffère de l'état voulu, ou si son `compose.yml`, ses étiquettes ou son dossier `config/` ont changé depuis le dernier `up` réussi. Un redémarrage de Majordome en plein travail est sans conséquence : la passe suivante termine.

## Installation (amorçage)

Sur une machine vierge où Docker est installé, **une seule commande** :

```bash
docker run -d --name homeos-majordome --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /home/pi/homeos:/home/pi/homeos \
  -e HOMEOS_DEPLOY_DIR=/home/pi/homeos \
  ghcr.io/tgoeury/homeos-majordome:latest
```

Ajouter `-e HOMEOS_PUBLIC_HOST=192.168.1.19` si l'IP détectée n'est pas la bonne (plusieurs interfaces, VPN…).

Le dossier est monté **au même chemin** dans le conteneur que sur l'hôte : le démon Docker résout les chemins des composes côté hôte. Majordome le vérifie au démarrage avec un fichier témoin et **refuse de démarrer** sinon.

Au premier démarrage, il :

1. crée l'arborescence et le réseau Docker `homeos-net` ;
2. écrit `machine.yml` (IP LAN détectée, nom de l'hôte Docker, rôle `main`, politique `auto`) ;
3. installe le socle : Mosquitto, le portail, Watchtower (si politique `auto`) ;
4. journalise l'adresse du portail : `docker logs homeos-majordome | grep Portail`.

La suite (mot de passe admin, services) se fait dans le portail, sur `http://<ip>/`.

### Ajouter une machine

Un ordinateur peut faire tourner une partie des services (ceux du lab, par exemple), avec **son propre portail** : c'est une machine *membre*. Elle utilise le broker et les profils de la machine principale, et n'installe ni Mosquitto ni Watchtower.

```bash
mkdir -p ~/homeos
docker run -d --name homeos-majordome --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$HOME/homeos:$HOME/homeos" \
  -e HOMEOS_DEPLOY_DIR="$HOME/homeos" \
  -e HOMEOS_ROLE=member \
  -e HOMEOS_MQTT_HOST=192.168.1.19 \
  -e HOMEOS_MAIN_PORTAL=http://192.168.1.19 \
  -e HOMEOS_HOST_LABEL="$(hostname)" \
  ghcr.io/tgoeury/homeos-majordome:latest
```

- **Avant** : mettre à jour Majordome et le portail de la machine principale ; vérifier que le port 80 est libre ici, qu'un seul démon Docker tourne, et que le broker est joignable d'ici.
- `HOMEOS_HOST_LABEL` est le nom affiché partout (« déjà installé sur … »).
- Le portail de cette machine a son propre mot de passe admin. On installe et on règle ses services là ; les autres portails les montrent seulement.
- Dossier homeOS effacé puis recréé : la machine a une nouvelle identité. L'ancienne apparaît éteinte sur l'accueil ; « Oublier cette machine » libère ses services.
- Une machine en veille n'exécute rien : un horaire de nuit suppose qu'elle reste allumée. À son réveil, Majordome applique l'état prévu pour l'heure qu'il est.

### Variables d'environnement

| Variable | Défaut | Rôle |
|---|---|---|
| `HOMEOS_DEPLOY_DIR` | — (obligatoire) | Dossier homeOS, monté au même chemin |
| `HOMEOS_PUBLIC_HOST` | IP LAN détectée | Premier démarrage : `public_host` de `machine.yml` |
| `HOMEOS_HOST_LABEL` | nom de l'hôte Docker | Premier démarrage : `host_label` |
| `HOMEOS_ROLE` | `main` | `member` pour une [machine qui rejoint un homeOS](#ajouter-une-machine) |
| `HOMEOS_MQTT_HOST` / `_PORT` | `public_host` / `1883` | Broker (obligatoire en `member`) |
| `HOMEOS_MAIN_PORTAL` | — | `member` : adresse du portail principal (obligatoire) |
| `TZ` | `Europe/Paris` | Premier démarrage : `timezone` de `machine.yml`, fuseau des horaires |
| `HOMEOS_UPDATE_POLICY` | `auto` | Premier démarrage : `auto` ou `manual` |
| `HOMEOS_UID` / `HOMEOS_GID` | `1000` | Propriétaire des fichiers écrits (le portail tourne en uid 1000) |
| `MAJORDOME_SCAN_INTERVAL` | `60` | Passe complète de sécurité (s) |
| `MAJORDOME_IDLE_INTERVAL` | `900` | Intervalle au ralenti (s), tous services coupés |
| `MAJORDOME_DEBOUNCE` | `2` | Anti-rebond de la surveillance (s) |
| `MAJORDOME_IMAGE` | `ghcr.io/tgoeury/homeos-majordome:latest` | Image utilisée pour les sondes et le self-update |
| `MAJORDOME_CONTAINER` | `homeos-majordome` | Nom du conteneur recréé par le self-update |
| `MAJORDOME_LOG_LEVEL` | `INFO` | Niveau de journalisation |

Une fois `machine.yml` écrit, c'est lui qui fait foi : les variables `HOMEOS_*` de premier démarrage ne sont plus relues.

## Arborescence

```
/home/pi/homeos/
  machine.yml                réglages de la machine (rôle, host_label, public_host, broker,
                             politique de mise à jour)
  services/<id>/
    compose.yml              écrit par le portail (régénéré par Majordome pour le socle)
    config/                  monté dans le conteneur (dossier, pas fichier)
      config.yml
    data/                    données du service
    .desired                 up | down | removed
    .policy                  auto | manual (absent = celle de machine.yml)
    .majordome.override.yml   étiquettes posées par Majordome (ne pas modifier)
    .majordome.applied        empreinte du dernier up réussi (ne pas modifier)
  requests/<horodatage>-<uuid>.json   actions ponctuelles (restart, update, backup,
                                      check-updates, self-update), supprimées une fois traitées
  status.json                écrit par Majordome, lu par le portail
  backups/                   sauvegardes (<id>-AAAAMMJJ-HHMMSS/) et services désinstallés
                             (removed-<id>-AAAAMMJJ-HHMMSS/)
  imports/                   données à reprendre (déposées à la main ou via le portail)
```

`<id>` respecte `[a-z0-9][a-z0-9_.-]{0,63}`. Projet compose : `homeos-<id>` (`.` remplacé par `-`). Réseau partagé : `homeos-net` (externe).

Le `compose.yml` porte une extension ignorée par Docker :

```yaml
x-homeos:
  id: escarcelle            # = nom du dossier
  catalog_version: "1"
  depends_on: [mosquitto]   # démarré seulement quand ses dépendances tournent
  databases: [data/escarcelle.db]
```

Désinstaller (`.desired = removed`) arrête le service (`docker compose down`) puis **déplace** son dossier dans `backups/removed-<id>-<date>/` : aucune donnée n'est supprimée sans trace.

## Sécurité : la garde des composes

Le portail est exposé sur le port 80 du réseau local. S'il était compromis, il ne doit pas pouvoir prendre la main sur l'hôte. Majordome refuse donc (erreur visible dans `status.json`, service non lancé) tout compose qui :

- utilise une image hors de `ghcr.io/tgoeury/*` et de la liste fermée `eclipse-mosquitto`, `koenkk/zigbee2mqtt`, `nickfedor/watchtower` ;
- contient `build`, `privileged`, `cap_add`, `pid`, `ipc`, `network_mode`, `security_opt`, `userns_mode`, `cgroup_parent`, `volumes_from`, `extends`, `cgroup`, `uts`, `device_cgroup_rules`, `runtime` ;
- déclare des volumes nommés ou anonymes (clé `volumes` de premier niveau, montage dont la source n'est pas un chemin), `include`, `configs`, `secrets` ;
- monte un chemin hors des dossiers de services (`services/<id>/…`, le sien ou celui d'un autre service, ex. `../ruche/data:/app/broker:ro`). Les liens symboliques et les `..` sont résolus avant le contrôle. Seule exception : `/etc/localtime` en lecture seule ;
- mentionne `docker.sock` où que ce soit ;
- demande des `devices` hors de l'image `koenkk/zigbee2mqtt` et des chemins `/dev/ttyUSB*`, `/dev/ttyACM*`, `/dev/serial/by-id/*` ;
- utilise un réseau autre que `default` et `homeos-net` (externe) ;
- lit un `env_file` hors du dossier du service ;
- utilise l'interpolation de compose (`$VAR`, `${VAR}` ; écrire `$$` pour un dollar littéral), ou place un fichier `.env` dans le dossier du service : ces valeurs ne seraient pas vues par la garde.

Avant chaque `up`, Majordome crée lui-même (uid 1000) les sources de montage absentes sous `services/`. Docker les créerait sinon en root. Si une source vise un service voisin **non installé** (`../jobsmith/data` sans `services/jobsmith/`), le service n'est pas lancé et `status.json` le dit : un dossier fantôme ferait croire au portail que ce voisin est installé.

Les composes du socle (`portal`, `mosquitto`, `watchtower`) ne sont pas lus : ils sont **toujours régénérés** depuis les modèles internes de Majordome. Le portail peut seulement changer le `.desired` de Watchtower et le `config/` de Mosquitto. Seuls Majordome et Watchtower ont le socket Docker.

Vérifier un compose à la main (utile pour les fiches du catalogue) :

```bash
docker run --rm -v "$PWD:$PWD" -w "$PWD" ghcr.io/tgoeury/homeos-majordome:latest \
  python -m majordome.main validate services/escarcelle/compose.yml   # code 1 si refusé
```

## Horaires et marche manuelle

Le portail écrit deux fichiers facultatifs dans `services/<id>/`. Aucun service n'a d'horaire par défaut.

- `.schedule` : `days` (1 = lundi … 7 = dimanche), `start`, `end` (HH:MM). Fin avant début : la plage finit le lendemain. Hors plage, le service est arrêté. Illisible : erreur dans `status.json`, et le service est laissé tel quel.
- `.manual` : `state` (`up`/`down`), `at`, `until` (facultatif). Prime sur l'horaire jusqu'à `until`. Sans échéance, un arrêt manuel dure jusqu'à la prochaine plage.

Ordre de décision : `.desired=removed`, puis `.manual`, puis `.schedule`, puis `.desired`. L'arrêt est un `docker compose stop` : un travail en cours est interrompu. `portal`, `mosquitto` et `watchtower` n'ont pas d'horaire. `status.json` donne par service `effective`, `reason` et `next_change`, et à la racine `next_pass_at`.

## Mises à jour

La politique se choisit pour la machine (`machine.yml`, modifiable depuis le portail) et peut être surchargée par service (`.policy`) :

- **auto** : chaque conteneur porte `com.centurylinklabs.watchtower.enable=true` ; Watchtower (`--label-enable`, toutes les 10 min) tire et recrée les services à jour. Majordome, lui, n'a pas d'étiquette Watchtower : il vérifie chaque jour sa propre image et, si une version plus récente existe, lance son **self-update**.
- **manual** : étiquette `false`, Watchtower ignore le conteneur. Majordome compare chaque jour l'empreinte de chaque image locale à celle du registre ; le portail affiche « Mise à jour disponible » et un bouton (requête `update` : `pull` puis `up -d`).

**Machine membre** : pas de Watchtower ; Majordome applique lui-même, une fois par jour, les mises à jour des services en `auto`. Un service coupé n'est jamais réveillé pour une mise à jour : son image est tirée avant son prochain démarrage, au plus une fois par jour (sur la machine principale : services à horaire seulement, Watchtower s'occupe des autres).

**Self-update** : Majordome lance un conteneur jetable de sa propre image qui tire la nouvelle image, recrée `homeos-majordome` à l'identique (montages, variables `HOMEOS_*`/`MAJORDOME_*`/`TZ`, politique de redémarrage), puis s'arrête. Si le nouveau conteneur ne démarre pas, l'ancienne image est relancée. Commande terminal équivalente :

```bash
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
  ghcr.io/tgoeury/homeos-majordome:latest \
  python -m majordome.main self-update --container homeos-majordome
```

## Sauvegardes

Requête `backup` (bouton du portail) : copie cohérente de chaque base déclarée, à chaud. Les bases SQLite passent par l'API de sauvegarde de SQLite (WAL compris) puis `PRAGMA integrity_check` ; les autres fichiers et dossiers sont copiés tels quels. Résultat dans `backups/<id>-AAAAMMJJ-HHMMSS/`. Un chemin qui sort du dossier du service est refusé.

## Dépannage

- Journal : `docker logs -f homeos-majordome`
- État : `cat /home/pi/homeos/status.json` — par service : `desired`, `actual`, `validation_errors`, `last_error`, `last_action`
- « n'est pas monté au même chemin » : relancer l'amorçage avec `-v <dossier>:<dossier>` identiques des deux côtés.
- Un service reste `absent` avec `dépendance X non démarrée` : regarder d'abord le statut de `X`.
- Une passe sans changement ne lance qu'un processus `docker` (`docker ps` pour tous les services) ; dès qu'une action modifie un conteneur, la fin de la passe interroge chaque service
- Le conteneur est `unhealthy` : la boucle de Majordome ne donne plus signe de vie, elle est bloquée (une commande docker très longue, ou un démon Docker qui ne répond plus).

## Réinitialisation

Arrêter Majordome **ne touche pas** aux services : ils continuent de tourner.

```bash
docker rm -f homeos-majordome                                   # Majordome seul
docker ps -aq --filter label=org.homeos.service | xargs -r docker rm -f   # tous les services homeOS
```

Les données restent dans `/home/pi/homeos/services/*/data/`. Pour repartir de zéro, mettre le dossier de côté (`mv /home/pi/homeos /home/pi/homeos.old`) puis relancer la commande d'amorçage.

## Bascule depuis l'ancienne prod

Passage des stacks lancées à la main (`/home/pi/homeos-deploy/`) à homeOS installé par Majordome : procédure complète dans [`docs/bascule.md`](docs/bascule.md). Outils (jamais lancés
automatiquement) : `scripts/backup-current.sh` (RPi : arrêt et sauvegarde vérifiée),
`scripts/prepare-imports.sh` (poste : `imports/<id>/` et configs converties dans
`imports/.configs/`), `scripts/old_config.py`. Ils ne font pas partie de l'image.

## Développement

```bash
uv venv -p 3.12 .venv && uv pip install -p .venv -r requirements-dev.txt
.venv/bin/pytest
```

Docker est simulé dans les tests (`tests/fakes.py`) : aucun conteneur n'est lancé. La CI (`.github/workflows/docker.yml`) lance en plus un vrai test de démarrage sur le runner GitHub, puis publie l'image multi-arch sur ghcr.io.
