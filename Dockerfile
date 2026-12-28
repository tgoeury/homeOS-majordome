# syntax=docker/dockerfile:1
#
# homeos-majordome — installateur de base de homeOS, seul composant à parler à Docker.
# Multi-arch : linux/amd64 et linux/arm64 (RPi 3 avec OS 64 bits).
#
#   docker build -t homeos-majordome .
#   docker run -d --name homeos-majordome --restart unless-stopped \
#     -v /var/run/docker.sock:/var/run/docker.sock \
#     -v /home/pi/homeos:/home/pi/homeos \
#     -e HOMEOS_DEPLOY_DIR=/home/pi/homeos \
#     ghcr.io/tgoeury/homeos-majordome:latest
#
# Aucun port exposé. Le dossier homeOS est monté au MÊME chemin que sur l'hôte.

FROM docker:27-cli AS dockercli

FROM python:3.12-slim

# CLI docker + plugin compose, copiés depuis l'image officielle (pas de paquet apt :
# image plus petite, versions maîtrisées).
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY VERSION .
COPY majordome ./majordome
COPY README.md .

# Tourne en root : c'est le seul moyen d'utiliser /var/run/docker.sock sans dépendre du
# gid du groupe docker de l'hôte. Majordome n'expose aucun port et valide tout compose
# avant de le passer à Docker ; les fichiers qu'il écrit sont rendus à HOMEOS_UID:HOMEOS_GID.

# Vivant = status.json réécrit à chaque passe (au moins toutes les 60 s).
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s --retries=3 \
  CMD test $(( $(date +%s) - $(stat -c %Y "$HOMEOS_DEPLOY_DIR/status.json") )) -lt 300 || exit 1

CMD ["python", "-m", "majordome.main", "run"]
