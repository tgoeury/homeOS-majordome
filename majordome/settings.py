"""
homeos-majordome — majordome/settings.py
Réglages lus dans l'environnement du conteneur. Seul HOMEOS_DEPLOY_DIR est
obligatoire ; les autres servent surtout au premier démarrage (machine.yml).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


def _get(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


@dataclass(frozen=True)
class Settings:
    # Racine homeOS, montée au MÊME chemin dans le conteneur que sur l'hôte.
    deploy_dir: Path
    # Propriétaire des fichiers écrits (le portail tourne en uid 1000).
    uid: int = 1000
    gid: int = 1000
    # Valeurs de premier démarrage ; une fois machine.yml écrit, c'est lui qui fait foi.
    public_host: str | None = None
    host_label: str | None = None
    role: str = "main"
    mqtt_host: str | None = None
    mqtt_port: int = 1883
    main_portal_url: str | None = None
    update_policy: str = "auto"
    timezone: str = "Europe/Paris"
    # Boucle : passe complète de sécurité et anti-rebond de la surveillance.
    scan_interval: float = 60.0      # quand un service tourne
    idle_interval: float = 900.0     # quand tout est coupé
    debounce: float = 2.0
    # Image et nom du conteneur de Majordome (sondes, self-update).
    own_image: str = "ghcr.io/tgoeury/homeos-majordome:latest"
    container_name: str = "homeos-majordome"
    # Touché à chaque coup d'œil à l'horloge, lu par le HEALTHCHECK de l'image.
    alive_file: Path = Path("/tmp/majordome-alive")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        deploy_dir = _get(env, "HOMEOS_DEPLOY_DIR")
        if not deploy_dir:
            raise SystemExit("HOMEOS_DEPLOY_DIR est obligatoire (ex. /home/pi/homeos)")
        role = (_get(env, "HOMEOS_ROLE") or "main").lower()
        if role not in ("main", "member"):
            raise SystemExit(f"HOMEOS_ROLE invalide : {role!r} (main | member)")
        policy = (_get(env, "HOMEOS_UPDATE_POLICY") or "auto").lower()
        if policy not in ("auto", "manual"):
            raise SystemExit(f"HOMEOS_UPDATE_POLICY invalide : {policy!r} (auto | manual)")
        return cls(
            deploy_dir=Path(deploy_dir),
            uid=int(_get(env, "HOMEOS_UID") or 1000),
            gid=int(_get(env, "HOMEOS_GID") or 1000),
            public_host=_get(env, "HOMEOS_PUBLIC_HOST"),
            host_label=_get(env, "HOMEOS_HOST_LABEL"),
            role=role,
            mqtt_host=_get(env, "HOMEOS_MQTT_HOST"),
            mqtt_port=int(_get(env, "HOMEOS_MQTT_PORT") or 1883),
            main_portal_url=_get(env, "HOMEOS_MAIN_PORTAL"),
            update_policy=policy,
            timezone=_get(env, "TZ") or "Europe/Paris",
            scan_interval=float(_get(env, "MAJORDOME_SCAN_INTERVAL") or 60),
            idle_interval=float(_get(env, "MAJORDOME_IDLE_INTERVAL") or 900),
            debounce=float(_get(env, "MAJORDOME_DEBOUNCE") or 2),
            own_image=_get(env, "MAJORDOME_IMAGE") or "ghcr.io/tgoeury/homeos-majordome:latest",
            container_name=_get(env, "MAJORDOME_CONTAINER") or "homeos-majordome",
        )
