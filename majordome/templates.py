"""
homeos-majordome — majordome/templates.py
Composes internes du socle (ids réservés, contrat §C6) et override d'étiquettes
posé sur chaque service. Les composes réservés sont TOUJOURS régénérés depuis
ces modèles : tout contenu écrit par un tiers est écrasé.
"""

from __future__ import annotations

from pathlib import Path

from .machine import Machine

RESERVED = ("mosquitto", "portal", "watchtower")   # ordre d'installation
CATALOG_VERSION = "1"
NETWORK = "homeos-net"

PORTAL_IMAGE = "ghcr.io/tgoeury/homeos-portal:latest"
MOSQUITTO_IMAGE = "eclipse-mosquitto:2"
WATCHTOWER_IMAGE = "nickfedor/watchtower:latest"

LABEL_SERVICE = "org.homeos.service"
LABEL_WATCHTOWER = "com.centurylinklabs.watchtower.enable"

# Journaux bornés : la carte SD du RPi n'est pas extensible.
_LOGGING = {"driver": "json-file", "options": {"max-size": "5m", "max-file": "2"}}


def _doc(service_id: str, service: dict, depends_on: list[str], databases: list[str] | None = None) -> dict:
    return {
        "x-homeos": {"id": service_id, "catalog_version": CATALOG_VERSION,
                     "depends_on": depends_on, "databases": databases or []},
        "services": {service_id: service},
        "networks": {NETWORK: {"external": True}},
    }


def _mosquitto(m: Machine, deploy_dir: Path) -> dict:
    return _doc("mosquitto", {
        "image": MOSQUITTO_IMAGE,
        "restart": "unless-stopped",
        "ports": ["1883:1883"],
        "volumes": ["./config:/mosquitto/config:ro", "./data:/mosquitto/data", "./log:/mosquitto/log"],
        "environment": {"TZ": m.timezone},
        "networks": [NETWORK],
        "logging": _LOGGING,
    }, depends_on=[])


def _portal(m: Machine, deploy_dir: Path) -> dict:
    env = {
        "TZ": m.timezone,
        "HOMEOS_MQTT_HOST": m.mqtt_host or m.public_host,
        "HOMEOS_MQTT_PORT": str(m.mqtt_port),
        "HOMEOS_HOST_LABEL": m.host_label,
        "HOMEOS_PUBLIC_HOST": m.public_host,
        "HOMEOS_DEPLOY_DIR": str(deploy_dir),
        "PORTAL_ROLE": m.role,
    }
    if m.role == "member" and m.main_portal_url:
        env["HOMEOS_MAIN_PORTAL_URL"] = m.main_portal_url
    return _doc("portal", {
        "image": PORTAL_IMAGE,
        "restart": "unless-stopped",
        "ports": ["80:8000"],
        # Exception interne : la racine homeOS montée au même chemin (jamais acceptée
        # d'un compose extérieur, voir validate.py). Pas de socket Docker.
        "volumes": ["./data:/app/data", f"{deploy_dir}:{deploy_dir}"],
        "environment": env,
        "mem_limit": "128m",
        "networks": [NETWORK],
        "logging": _LOGGING,
    }, depends_on=["mosquitto"] if m.role == "main" else [], databases=["data/portal.db"])


def _watchtower(m: Machine, deploy_dir: Path) -> dict:
    return _doc("watchtower", {
        "image": WATCHTOWER_IMAGE,
        "restart": "unless-stopped",
        "volumes": ["/var/run/docker.sock:/var/run/docker.sock"],
        # --label-enable : seuls les conteneurs étiquetés watchtower.enable=true sont mis à
        # jour ; Majordome pose l'étiquette selon la politique de chaque service.
        "command": ["--interval", "600", "--cleanup", "--label-enable"],
        "environment": {"TZ": m.timezone},
        "networks": [NETWORK],
        "logging": _LOGGING,
    }, depends_on=[])


_RENDERERS = {"mosquitto": _mosquitto, "portal": _portal, "watchtower": _watchtower}


def render_reserved(service_id: str, m: Machine, deploy_dir: Path) -> dict:
    return _RENDERERS[service_id](m, Path(deploy_dir))


def default_mosquitto_conf() -> str:
    return (
        "# Mosquitto — configuration homeOS par défaut (éditable depuis le portail, mode expert).\n"
        "listener 1883\n"
        "allow_anonymous true\n"
        "persistence true\n"
        "persistence_location /mosquitto/data/\n"
        "log_dest stdout\n"
    )


def render_override(doc: dict, service_id: str, policy: str) -> dict:
    """Fichier .majordome.override.yml : étiquettes posées sur chaque service du compose."""
    labels = {LABEL_SERVICE: service_id, LABEL_WATCHTOWER: "true" if policy == "auto" else "false"}
    return {"services": {name: {"labels": dict(labels)} for name in (doc.get("services") or {})}}
