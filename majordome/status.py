"""
homeos-majordome — majordome/status.py
status.json (contrat §C5) : écrit atomiquement après chaque passe, lu par le
portail. Le StatusBook garde l'état en mémoire entre deux écritures et le
reprend au redémarrage (mises à jour, historique des requêtes).
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path

from . import __version__, fsutil
from .machine import Machine

FILENAME = "status.json"
MAX_REQUESTS = 50

SERVICE_DEFAULTS = {
    "desired": "down",
    "actual": "absent",
    "policy": "auto",
    "containers": [],
    "validation_errors": [],
    "last_error": None,
    "last_action": None,
    "update_available": False,
    "last_update_check": None,
    # Horaires : état réellement appliqué, sa raison (desired | schedule | manual) et la
    # date du prochain changement prévu.
    "effective": None,          # inconnu avant la première passe
    "reason": "desired",
    "next_change": None,
    "schedule": None,
    "last_pull": None,
}
# Champs conservés d'un redémarrage à l'autre (le reste est recalculé à chaque passe).
_PERSISTED = ("update_available", "last_update_check", "last_action", "last_pull", "effective")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class StatusBook:
    def __init__(self) -> None:
        self.services: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}
        # Extension au contrat §C5 : état de mise à jour de Majordome lui-même
        # (ligne « Majordome » de la page Installés du portail).
        # Passe suivante prévue : au-delà, le portail considère Majordome silencieux.
        self.next_pass_at: str | None = None
        self.majordome: dict = {"image": None, "update_available": None, "last_update_check": None}

    # ── services ────────────────────────────────────────────────────────────
    def set_service(self, service_id: str, **fields) -> dict:
        unknown = set(fields) - set(SERVICE_DEFAULTS)
        if unknown:
            raise ValueError(f"champs de statut inconnus : {sorted(unknown)}")
        entry = self.services.setdefault(service_id, copy.deepcopy(SERVICE_DEFAULTS))
        entry.update(fields)
        return entry

    def drop_missing(self, ids: set[str]) -> None:
        for sid in list(self.services):
            if sid not in ids:
                del self.services[sid]

    # ── requêtes ────────────────────────────────────────────────────────────
    def record_request(self, req_id: str, state: str, message: str, result: dict | None = None) -> None:
        self.requests.pop(req_id, None)
        self.requests[req_id] = {"state": state, "message": message, "finished_at": now_iso(),
                                 "result": result}
        while len(self.requests) > MAX_REQUESTS:
            del self.requests[next(iter(self.requests))]

    # ── fichier ─────────────────────────────────────────────────────────────
    def to_dict(self, m: Machine | None) -> dict:
        return {
            "version": 1,
            "majordome_version": __version__,
            "updated_at": now_iso(),
            "next_pass_at": self.next_pass_at,
            "machine": ({"role": m.role, "host_label": m.host_label, "update_policy": m.update_policy}
                        if m else None),
            "services": self.services,
            "requests": self.requests,
            "majordome": self.majordome,
        }

    def write(self, deploy_dir: Path, uid: int, gid: int, m: Machine | None) -> None:
        text = json.dumps(self.to_dict(m), ensure_ascii=False, indent=2)
        fsutil.write_atomic(Path(deploy_dir) / FILENAME, text + "\n", uid, gid)

    @classmethod
    def load(cls, deploy_dir: Path) -> "StatusBook":
        """Reprend ce qui doit survivre à un redémarrage ; fichier absent ou illisible → vide."""
        book = cls()
        try:
            data = json.loads((Path(deploy_dir) / FILENAME).read_text())
        except (OSError, ValueError):
            return book
        if not isinstance(data, dict):
            return book
        for sid, entry in (data.get("services") or {}).items():
            if isinstance(entry, dict):
                book.set_service(sid, **{k: entry[k] for k in _PERSISTED if k in entry})
        requests = data.get("requests") or {}
        if isinstance(requests, dict):
            book.requests = {k: v for k, v in list(requests.items())[-MAX_REQUESTS:] if isinstance(v, dict)}
        if isinstance(data.get("majordome"), dict):
            book.majordome.update({k: data["majordome"].get(k) for k in book.majordome})
        return book
