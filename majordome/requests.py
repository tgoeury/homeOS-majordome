"""
homeos-majordome — majordome/requests.py
Requêtes ponctuelles déposées par le portail dans requests/ (contrat §C4) :
restart, update, backup, check-updates, self-update. Chaque fichier est traité
une fois, son résultat noté dans status.json, puis le fichier est supprimé.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path

from . import backup, fsutil, machine
from .docker import Docker, DockerError
from .reconcile import (COMPOSE, project_name, service_files, service_policy, timestamp, unique_dir,
                        write_override)
from .settings import Settings
from .status import StatusBook, now_iso
from .templates import RESERVED
from .validate import ID_RE, check_xhomeos, validate_compose

log = logging.getLogger(__name__)

MAJORDOME = "majordome"


class RequestError(Exception):
    """Erreur attendue (requête refusée) : son message va tel quel dans status.json."""


class RequestProcessor:
    def __init__(self, settings: Settings, docker: Docker, book: StatusBook,
                 check_updates: Callable[[], None] | None = None,
                 self_update: Callable[[], None] | None = None):
        self.settings = settings
        self.docker = docker
        self.book = book
        self.check_updates = check_updates
        self.self_update = self_update

    @property
    def requests_dir(self) -> Path:
        return self.settings.deploy_dir / "requests"

    def process_all(self) -> None:
        if not self.requests_dir.is_dir():
            return
        # Les fichiers cachés sont des écritures atomiques en cours côté portail.
        for path in sorted(p for p in self.requests_dir.glob("*.json") if not p.name.startswith(".")):
            self.process_one(path)

    def process_one(self, path: Path) -> None:
        req_id = path.stem
        try:
            try:
                req = json.loads(path.read_text())
            except (OSError, ValueError) as exc:
                raise RequestError(f"requête illisible : {exc}") from exc
            if not isinstance(req, dict):
                raise RequestError("requête illisible : un objet JSON est attendu")
            if isinstance(req.get("id"), str) and req["id"]:
                req_id = req["id"]
            message, result = self._dispatch(req)
        except RequestError as exc:
            log.warning("requête %s refusée : %s", req_id, exc)
            self.book.record_request(req_id, "error", str(exc))
        except DockerError as exc:
            log.error("requête %s : %s", req_id, exc)
            self.book.record_request(req_id, "error", str(exc))
        except Exception as exc:
            log.exception("requête %s : erreur inattendue", req_id)
            self.book.record_request(req_id, "error", f"erreur interne : {exc}")
        else:
            log.info("requête %s : %s", req_id, message)
            self.book.record_request(req_id, "done", message, result)
        finally:
            path.unlink(missing_ok=True)

    # ── actions ─────────────────────────────────────────────────────────────
    def _dispatch(self, req: dict) -> tuple[str, dict | None]:
        action = req.get("action")
        service = req.get("service")
        args = req.get("args") or {}
        if not isinstance(args, dict):
            raise RequestError("args doit être un objet")
        if not isinstance(service, str) or not (service == MAJORDOME or ID_RE.match(service)):
            raise RequestError(f"service invalide : {service!r}")

        if action == "check-updates":
            if self.check_updates is None:
                raise RequestError("vérification des mises à jour indisponible")
            self.check_updates()
            return "vérification des mises à jour effectuée", None
        if action == "self-update" or (action == "update" and service == MAJORDOME):
            if self.self_update is None:
                raise RequestError("mise à jour de Majordome indisponible")
            self.self_update()
            return "mise à jour de Majordome lancée (conteneur jetable)", None
        if service == MAJORDOME:
            raise RequestError(f"action {action!r} impossible pour Majordome")
        if action == "restart":
            return self._restart(service)
        if action == "update":
            return self.update_service(service)
        if action == "backup":
            return self._backup(service, args)
        raise RequestError(f"action inconnue : {action!r}")

    def _service_dir(self, service: str) -> Path:
        d = self.settings.deploy_dir / "services" / service
        if not d.is_dir():
            raise RequestError(f"service {service} non installé")
        return d

    def _checked_doc(self, service: str, d: Path) -> dict:
        """Compose relu et revalidé : une requête ne doit pas contourner la garde."""
        try:
            doc = fsutil.read_yaml(d / COMPOSE)
        except ValueError as exc:
            raise RequestError(str(exc)) from exc
        if doc is None:
            raise RequestError(f"service {service} : compose.yml absent")
        if service not in RESERVED:
            errors = validate_compose(doc, d, self.settings.deploy_dir) + check_xhomeos(doc, service)
            if errors:
                raise RequestError(f"compose refusé : {'; '.join(errors)}")
        # Étiquettes à jour avant toute recréation (même règle que la réconciliation).
        try:
            m = machine.load(self.settings.deploy_dir)
        except ValueError:
            m = None
        write_override(d, service, doc, service_policy(d, m), self.settings.uid, self.settings.gid)
        return doc

    def _note(self, service: str, action: str, ok: bool, error: str | None = None, **extra) -> None:
        self.book.set_service(service, last_action={"action": action, "at": now_iso(), "ok": ok},
                              last_error=error, **extra)

    def _restart(self, service: str) -> tuple[str, None]:
        d = self._service_dir(service)
        self._checked_doc(service, d)
        try:
            self.docker.compose_restart(project_name(service), service_files(d), d)
        except DockerError as exc:
            self._note(service, "restart", False, str(exc))
            raise
        self._note(service, "restart", True)
        return f"{service} redémarré", None

    def update_service(self, service: str) -> tuple[str, None]:
        d = self._service_dir(service)
        self._checked_doc(service, d)
        project, files = project_name(service), service_files(d)
        try:
            self.docker.compose_pull(project, files, d)
            # Coupé (horaire, arrêt voulu) : l'image est prête, mais on ne le démarre pas.
            if self.book.services.get(service, {}).get("effective") != "down":
                self.docker.compose_up(project, files, d)
        except DockerError as exc:
            self._note(service, "update", False, str(exc))
            raise
        self._note(service, "update", True, update_available=False)
        return f"{service} mis à jour", None

    def _backup(self, service: str, args: dict) -> tuple[str, dict]:
        d = self._service_dir(service)
        databases = args.get("databases")
        if databases is None:   # repli : les bases déclarées dans le compose
            doc = fsutil.read_yaml(d / COMPOSE) or {}
            databases = (doc.get("x-homeos") or {}).get("databases") or []
        backups = fsutil.ensure_dir(self.settings.deploy_dir / "backups", self.settings.uid, self.settings.gid)
        out = unique_dir(backups, f"{service}-{timestamp()}")
        try:
            files = backup.backup_service(d, databases, out)
        except (ValueError, OSError) as exc:
            raise RequestError(f"sauvegarde de {service} impossible : {exc}") from exc
        fsutil.restrict_tree(out)
        fsutil.chown_tree(out, self.settings.uid, self.settings.gid)
        rel = [str(p.relative_to(self.settings.deploy_dir)) for p in files]
        return f"{len(rel)} fichier(s) sauvegardé(s) dans {out.relative_to(self.settings.deploy_dir)}", {"files": rel}
