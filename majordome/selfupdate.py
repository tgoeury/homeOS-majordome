"""
homeos-majordome — majordome/selfupdate.py
Mise à jour de Majordome par lui-même : il lance un conteneur jetable de sa
propre image (commande `self-update`) qui tire la nouvelle image, recrée le
conteneur `homeos-majordome` à l'identique, puis s'arrête (--rm).

Équivalent terminal :
  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
    ghcr.io/tgoeury/homeos-majordome:latest \
    python -m majordome.main self-update --container homeos-majordome
"""

from __future__ import annotations

import logging

from .docker import Docker, DockerError
from .settings import Settings

log = logging.getLogger(__name__)

SOCKET = "/var/run/docker.sock"
HELPER_NAME = "homeos-majordome-selfupdate"
# Variables reprises sur le nouveau conteneur : celles posées à l'amorçage. Les autres
# (PATH, PYTHON_VERSION…) viennent de l'image et doivent suivre la nouvelle version.
_KEPT_ENV_PREFIXES = ("HOMEOS_", "MAJORDOME_")
_KEPT_ENV = ("TZ",)
_IMAGE_LABEL_PREFIX = "org.opencontainers.image."


def launch_helper(docker: Docker, settings: Settings) -> None:
    docker.run_ephemeral(
        settings.own_image,
        ["python", "-m", "majordome.main", "self-update", "--container", settings.container_name],
        binds=[f"{SOCKET}:{SOCKET}"], detach=True, name=HELPER_NAME)


def spec_from_inspect(info: dict) -> dict:
    config = info.get("Config") or {}
    host = info.get("HostConfig") or {}
    env = [e for e in config.get("Env") or []
           if e.split("=", 1)[0].startswith(_KEPT_ENV_PREFIXES) or e.split("=", 1)[0] in _KEPT_ENV]
    labels = {k: v for k, v in (config.get("Labels") or {}).items()
              if not k.startswith(_IMAGE_LABEL_PREFIX)}
    network = host.get("NetworkMode")
    return {
        "name": (info.get("Name") or "").lstrip("/"),
        "image": config.get("Image"),
        "env": env,
        "binds": list(host.get("Binds") or []),
        "restart": (host.get("RestartPolicy") or {}).get("Name") or "unless-stopped",
        "labels": labels,
        "network": None if network in (None, "", "default") else network,
    }


def recreate(docker: Docker, container: str, image: str | None = None) -> int:
    """Exécuté DANS le conteneur jetable. Code de sortie : 0 si succès, 1 sinon."""
    try:
        info = docker.inspect_container(container)
    except DockerError as exc:
        log.error("inspection de %s impossible : %s", container, exc)
        return 1
    if info is None:
        log.error("conteneur %s introuvable", container)
        return 1
    spec = spec_from_inspect(info)
    new_image = image or spec["image"]
    old_image = info.get("Image") or spec["image"]   # identifiant sha256 de l'image actuelle
    try:
        docker.pull_image(new_image)
    except DockerError as exc:
        log.error("téléchargement de %s impossible, rien n'a été modifié : %s", new_image, exc)
        return 1
    docker.remove_container(spec["name"])
    try:
        docker.run_container({**spec, "image": new_image})
    except DockerError as exc:
        log.error("nouveau conteneur impossible (%s) : retour à l'image précédente", exc)
        try:
            docker.run_container({**spec, "image": old_image})
        except DockerError as exc2:
            log.critical("repli impossible : %s. Relancer la commande d'amorçage du README.", exc2)
        return 1
    log.info("%s recréé avec %s", spec["name"], new_image)
    return 0
