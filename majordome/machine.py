"""
homeos-majordome — majordome/machine.py
machine.yml : réglages de la machine (contrat §C2). Écrit au premier démarrage,
modifiable ensuite par le portail (politique de mise à jour) ou à la main.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from pathlib import Path
from zoneinfo import ZoneInfo

from . import fsutil
from .settings import Settings

FILENAME = "machine.yml"
DEFAULT_TIMEZONE = "Europe/Paris"
ROLES = ("main", "member")
POLICIES = ("auto", "manual")

HEADER = (
    "# homeOS — réglages de cette machine (contrat §C2).\n"
    "# Écrit par homeos-majordome au premier démarrage ; modifiable depuis le portail.\n"
)


@dataclass
class Machine:
    version: int = 1
    role: str = "main"                  # main | member (rejoint le homeOS d'une autre machine)
    host_label: str = "rpi"
    public_host: str = "127.0.0.1"
    mqtt_host: str | None = None        # main : = public_host
    mqtt_port: int = 1883
    portal_url: str | None = None
    main_portal_url: str | None = None  # member seulement
    update_policy: str = "auto"         # auto | manual
    timezone: str = DEFAULT_TIMEZONE    # fuseau des horaires et des conteneurs du socle

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def valid_timezone(name) -> bool:
    try:
        ZoneInfo(name)
    except (KeyError, ValueError, TypeError, OSError):   # inconnu, chemin absolu, pas un texte, dossier
        return False
    return True


def load(deploy_dir: Path) -> Machine | None:
    doc = fsutil.read_yaml(Path(deploy_dir) / FILENAME)
    if doc is None:
        return None
    known = {f.name for f in fields(Machine)}
    m = Machine(**{k: v for k, v in doc.items() if k in known})
    if m.role not in ROLES:
        raise ValueError(f"machine.yml : role invalide {m.role!r} ({' | '.join(ROLES)})")
    if m.update_policy not in POLICIES:
        raise ValueError(f"machine.yml : update_policy invalide {m.update_policy!r} ({' | '.join(POLICIES)})")
    try:
        m.mqtt_port = int(m.mqtt_port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"machine.yml : mqtt_port invalide {m.mqtt_port!r}") from exc
    for name in ("host_label", "public_host"):
        if not isinstance(getattr(m, name), str) or not getattr(m, name):
            raise ValueError(f"machine.yml : {name} manquant")
    if not valid_timezone(m.timezone):
        raise ValueError(f"machine.yml : timezone inconnu {m.timezone!r} (ex. {DEFAULT_TIMEZONE})")
    if m.role == "member":
        for name in ("mqtt_host", "main_portal_url"):
            if not getattr(m, name):
                raise ValueError(f"machine.yml : {name} obligatoire pour une machine membre")
    return m


def save(deploy_dir: Path, m: Machine, uid: int, gid: int) -> None:
    fsutil.write_atomic(Path(deploy_dir) / FILENAME, HEADER + fsutil.dump_yaml(asdict(m)), uid, gid)


def defaults(settings: Settings, detected_host: str, detected_label: str) -> Machine:
    """Valeurs du premier démarrage : l'environnement prime sur la détection."""
    public_host = settings.public_host or detected_host
    main = settings.role == "main"
    return Machine(
        role=settings.role,
        host_label=settings.host_label or detected_label,
        public_host=public_host,
        mqtt_host=settings.mqtt_host or (public_host if main else None),
        mqtt_port=settings.mqtt_port,
        portal_url=f"http://{public_host}",
        main_portal_url=None if main else settings.main_portal_url,
        update_policy=settings.update_policy,
        timezone=settings.timezone if valid_timezone(settings.timezone) else DEFAULT_TIMEZONE,
    )
