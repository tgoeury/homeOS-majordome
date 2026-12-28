"""
homeos-majordome — majordome/bootstrap.py
Premier démarrage : contrôle du montage au même chemin, arborescence (contrat
§C), réseau homeos-net, machine.yml, puis état voulu du socle (Mosquitto,
portail, Watchtower). Rien n'est écrasé : relancer l'amorçage est sans risque.
"""

from __future__ import annotations

import logging
import secrets

from . import fsutil, machine as machine_mod
from .docker import Docker, DockerError
from .machine import Machine
from .settings import Settings

log = logging.getLogger(__name__)

NETWORK = "homeos-net"
SUBDIRS = ("services", "requests", "backups", "imports")

# Lancé avec --network host : l'adresse source choisie pour joindre une IP de test
# (192.0.2.1, jamais routée réellement : UDP connect n'envoie rien) est l'IP LAN de l'hôte.
_DETECT_IP = (
    "import socket\n"
    "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
    "s.connect(('192.0.2.1', 9))\n"
    "print(s.getsockname()[0])\n"
)


def detect_host(docker: Docker, settings: Settings) -> tuple[str, str]:
    public_host = settings.public_host
    if not public_host:
        try:
            public_host = docker.run_ephemeral(settings.own_image, ["python", "-c", _DETECT_IP],
                                               network="host").strip().splitlines()[-1]
        except (DockerError, IndexError) as exc:
            log.warning("IP LAN non détectée (%s) : 127.0.0.1 par défaut, "
                        "corriger public_host dans machine.yml ou poser HOMEOS_PUBLIC_HOST", exc)
            public_host = "127.0.0.1"
    host_label = settings.host_label
    if not host_label:
        try:
            host_label = docker.info_name() or "homeos"
        except DockerError:
            host_label = "homeos"
    return public_host, host_label


def check_same_path(docker: Docker, settings: Settings) -> None:
    """Le dossier doit être monté au MÊME chemin dans le conteneur que sur l'hôte : le démon
    Docker résout les chemins des composes côté hôte."""
    d = settings.deploy_dir
    d.mkdir(parents=True, exist_ok=True)
    probe = d / f".majordome-probe-{secrets.token_hex(6)}"
    probe.write_text("homeos-majordome\n")
    try:
        docker.run_ephemeral(settings.own_image, ["test", "-f", str(probe)], binds=[f"{d}:{d}:ro"])
    except DockerError as exc:
        raise SystemExit(
            f"Le dossier {d} n'est pas monté au même chemin sur l'hôte et dans le conteneur "
            f"(ou l'image {settings.own_image} est introuvable : poser MAJORDOME_IMAGE).\n"
            f"Lancer Majordome avec : -v {d}:{d} -e HOMEOS_DEPLOY_DIR={d}\n"
            f"Détail : {exc}") from None
    finally:
        probe.unlink(missing_ok=True)


def socle_for(m: Machine) -> list[str]:
    if m.role == "member":      # broker de la machine principale ; Majordome fait les mises à jour
        return ["portal"]
    ids = ["mosquitto", "portal"]
    if m.update_policy == "auto":
        ids.append("watchtower")
    return ids


def _check_member(settings: Settings) -> None:
    if settings.role != "member":
        return
    for value, name, what in ((settings.mqtt_host, "HOMEOS_MQTT_HOST", "adresse du broker"),
                              (settings.main_portal_url, "HOMEOS_MAIN_PORTAL", "adresse du portail principal")):
        if not value:
            raise SystemExit(f"HOMEOS_ROLE=member : {name} est obligatoire ({what} du homeOS à rejoindre)")


def first_run(settings: Settings, docker: Docker) -> Machine:
    uid, gid = settings.uid, settings.gid
    d = settings.deploy_dir
    fsutil.ensure_dir(d, uid, gid)
    for sub in SUBDIRS:
        fsutil.ensure_dir(d / sub, uid, gid)
    docker.network_ensure(NETWORK)

    try:
        m = machine_mod.load(d)
    except ValueError as exc:
        raise SystemExit(f"{exc} — corriger {d / machine_mod.FILENAME}") from None
    if m is None:
        _check_member(settings)
        m = machine_mod.defaults(settings, *detect_host(docker, settings))
        machine_mod.save(d, m, uid, gid)
        log.info("machine.yml créé (rôle %s, %s, politique %s)", m.role, m.public_host, m.update_policy)

    for rid in socle_for(m):
        sdir = d / "services" / rid
        if sdir.exists():          # déjà installé, ou état voulu changé depuis le portail
            continue
        fsutil.ensure_dir(sdir, uid, gid)
        fsutil.write_atomic(sdir / ".desired", "up\n", uid, gid)
        log.info("socle : %s à installer", rid)

    log.info("Portail : %s/", (m.portal_url or f"http://{m.public_host}").rstrip("/"))
    return m
