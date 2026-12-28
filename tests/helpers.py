"""Aides de test : dossier de déploiement factice."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

from majordome import machine
from majordome.machine import Machine

MACHINE = Machine(role="main", host_label="rpi", public_host="192.168.1.19", mqtt_host="192.168.1.19",
                  mqtt_port=1883, portal_url="http://192.168.1.19", update_policy="auto")


def make_deploy(tmp_path: Path, m: Machine = MACHINE) -> Path:
    d = tmp_path / "homeos"
    for sub in ("services", "requests", "backups", "imports"):
        (d / sub).mkdir(parents=True)
    machine.save(d, m, os.getuid(), os.getgid())
    return d


def compose_for(sid: str, image: str | None = None, deps: list[str] | None = None,
                services: list[str] | None = None) -> dict:
    image = image or f"ghcr.io/tgoeury/homeos-{sid}:latest"
    return {
        "x-homeos": {"id": sid, "catalog_version": "1", "depends_on": deps or [],
                     "databases": [f"data/{sid}.db"]},
        "services": {name: {"image": image, "restart": "unless-stopped",
                            "volumes": ["./data:/app/data", "./config:/app/config:ro"],
                            "networks": ["homeos-net"]}
                     for name in (services or [sid])},
        "networks": {"homeos-net": {"external": True}},
    }


def make_service(deploy: Path, sid: str, desired: str | None = "up", doc: dict | None = None,
                 raw: str | None = None, config: str = "theme: sombre\n", **kw) -> Path:
    d = deploy / "services" / sid
    (d / "config").mkdir(parents=True, exist_ok=True)
    (d / "data").mkdir(exist_ok=True)
    if raw is not None:
        (d / "compose.yml").write_text(raw)
    else:
        (d / "compose.yml").write_text(yaml.safe_dump(doc or compose_for(sid, **kw), sort_keys=False))
    (d / "config" / "config.yml").write_text(config)
    if desired is not None:
        (d / ".desired").write_text(desired + "\n")
    return d
